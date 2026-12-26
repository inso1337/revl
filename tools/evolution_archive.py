#!/usr/bin/env python3
"""Best-per-cell archive of retained evolution candidates (slice 1, offline).

WHY THIS EXISTS
---------------
The loop keeps a candidate or drops it. A variant that is worse on the main
cost but better on one axis is lost as a parent, and in the search this item
cites the best candidate descended from exactly such a variant. This tool keeps
the best retained candidate per CELL over axes the operator names, so later
proposals can draw parents from different cells.

INPUT
-----
A JSON list of entries. Each entry is an object with two keys:

  scorecard   what `tools/evolution_reward.py --json` writes for a candidate
  authority   the controller's authority stage record for the same candidate,
              the object whose `diff` `evolution_controller.authority_moved`
              reads (keyed by the axes of `AUTHORITY_AXES`)

The scorecard does not carry the authority diff, so it travels beside it.

THE RULES
---------
* Authority is a hard constraint and never an axis. An entry enters only if
  its scorecard says `retained: true` (the literal boolean) AND its authority
  diff is empty on every axis. An absent `diff` or an absent axis counts as
  moved, exactly as the controller reads it. Numbers are not read for an
  entry that fails either rule, so a better cost never buys a wider reach.
  Naming an authority axis as an archive axis is refused.
* Axes are measured numbers: the head `value` (failing members) of a progress
  counter in the scorecard's `progress.deltas`. No axis is a model's estimate.
  An entry whose counter is missing or unreadable is refused by name rather
  than placed in a guessed cell.
* A cell is the tuple of axis values, each divided by `--bin`. Within a cell
  the entry with the lower `--objective` counter value holds it; a tie goes to
  the lexicographically smaller candidate name, so the result does not depend
  on input order.

Every refusal is named: MALFORMED, NOT_RETAINED, AUTHORITY_MOVED, UNMEASURED.

USAGE
-----
    python3 tools/evolution_archive.py --entries entries.json \
        --axis census-allowance --axis reach-ledger --objective native-residual
    ... --bin 5 --json archive.json

Exit status: 0 when at least one cell is held, 1 when none is, 2 when the
input or the arguments cannot be read.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from evolution_controller import AUTHORITY_AXES, authority_moved  # noqa: E402

MALFORMED = "MALFORMED"
NOT_RETAINED = "NOT_RETAINED"
AUTHORITY_MOVED = "AUTHORITY_MOVED"
UNMEASURED = "UNMEASURED"


@dataclass(frozen=True)
class Rejection:
    candidate: str
    code: str
    reason: str

    def as_dict(self) -> dict:
        return {"candidate": self.candidate, "code": self.code,
                "reason": self.reason}


@dataclass(frozen=True)
class Entry:
    candidate: str
    values: tuple
    objective: int

    def beats(self, other: "Entry") -> bool:
        return (self.objective, self.candidate) < (other.objective,
                                                   other.candidate)


def counter_value(scorecard: dict, counter: str):
    """The head failing count of `counter`, or None when it was not measured.

    Only a non-negative int is a measurement; a bool, a string or a null is
    not, and the entry is refused rather than coerced.
    """
    block = scorecard.get("progress")
    if not isinstance(block, dict):
        return None
    deltas = block.get("deltas")
    if not isinstance(deltas, list):
        return None
    for delta in deltas:
        if isinstance(delta, dict) and delta.get("counter") == counter:
            head = delta.get("head")
            value = head.get("value") if isinstance(head, dict) else None
            if isinstance(value, int) and not isinstance(value, bool) \
                    and value >= 0:
                return value
            return None
    return None


def admit(item, axes, objective: str, index: int = 0):
    """An `Entry` for `item`, or the named `Rejection`.

    Retention and authority are decided before any number is read.
    """
    if not isinstance(item, dict) or not isinstance(item.get("scorecard"),
                                                    dict):
        return Rejection(f"entry-{index}", MALFORMED,
                         "the entry is not an object with a `scorecard` object")
    scorecard = item["scorecard"]
    name = str(scorecard.get("candidate") or f"entry-{index}")
    if scorecard.get("retained") is not True:
        return Rejection(name, NOT_RETAINED,
                         "the scorecard does not say `retained: true`; "
                         "blockers: " + (", ".join(
                             str(b) for b in scorecard.get("blockers") or ())
                             or "none named"))
    authority = item.get("authority")
    if not isinstance(authority, dict):
        moved, why = list(AUTHORITY_AXES), "the entry carries no authority record"
    else:
        moved, why = authority_moved(authority)
    if moved:
        return Rejection(name, AUTHORITY_MOVED,
                         "the authority diff is not empty on: "
                         + ", ".join(moved) + (f" ({why})" if why else "")
                         + ". No measured number admits a wider reach")
    values = []
    for counter in list(axes) + [objective]:
        value = counter_value(scorecard, counter)
        if value is None:
            return Rejection(name, UNMEASURED,
                             f"the progress counter `{counter}` has no "
                             "readable head value in the scorecard")
        values.append(value)
    return Entry(name, tuple(values[:-1]), values[-1])


@dataclass
class Archive:
    axes: tuple
    objective: str
    bin: int
    cells: dict
    rejected: list

    def as_dict(self) -> dict:
        return {
            "axes": list(self.axes), "objective": self.objective,
            "bin": self.bin,
            "cells": [{"cell": dict(zip(self.axes, cell)),
                       "candidate": e.candidate,
                       "values": dict(zip(self.axes, e.values)),
                       "objective": e.objective}
                      for cell, e in sorted(self.cells.items())],
            "rejected": [r.as_dict() for r in self.rejected],
        }

    def holder(self, candidate: str):
        """The cell `candidate` holds, or None."""
        for cell, entry in self.cells.items():
            if entry.candidate == candidate:
                return cell
        return None

    def render(self) -> str:
        lines = [f"evolution archive over {', '.join(self.axes)} "
                 f"(bin {self.bin}), objective {self.objective} (lower wins)",
                 ""]
        for cell, e in sorted(self.cells.items()):
            where = ", ".join(f"{a}={c}" for a, c in zip(self.axes, cell))
            vals = ", ".join(f"{a}={v}" for a, v in zip(self.axes, e.values))
            lines.append(f"  cell ({where})  {e.candidate}  [{vals}; "
                         f"{self.objective}={e.objective}]")
        if not self.cells:
            lines.append("  (no cell held)")
        for r in self.rejected:
            lines.append(f"  REJECT {r.code} {r.candidate}: {r.reason}")
        return "\n".join(lines)


def build(entries, axes, objective: str, bin_width: int = 1) -> Archive:
    axes = tuple(str(a) for a in axes)
    if not axes:
        raise ValueError("name at least one axis")
    if len(set(axes)) != len(axes):
        raise ValueError("an axis is named twice")
    banned = sorted(set(axes) & set(AUTHORITY_AXES) | ({objective} & set(
        AUTHORITY_AXES)))
    if banned:
        raise ValueError("authority is a constraint, never an axis: "
                         + ", ".join(banned))
    if not isinstance(bin_width, int) or isinstance(bin_width, bool) \
            or bin_width < 1:
        raise ValueError("the bin width must be a positive integer")
    cells, rejected = {}, []
    for index, item in enumerate(entries):
        result = admit(item, axes, objective, index)
        if isinstance(result, Rejection):
            rejected.append(result)
            continue
        cell = tuple(v // bin_width for v in result.values)
        held = cells.get(cell)
        if held is None or result.beats(held):
            cells[cell] = result
    return Archive(axes, objective, bin_width, cells, rejected)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--entries", type=Path, required=True,
                    help="a JSON list of {scorecard, authority} entries")
    ap.add_argument("--axis", action="append", default=[],
                    help="a progress counter to bin on (repeatable)")
    ap.add_argument("--objective", required=True,
                    help="the progress counter that decides a cell (lower wins)")
    ap.add_argument("--bin", type=int, default=1, help="cell width")
    ap.add_argument("--json", type=Path, help="write the archive here")
    args = ap.parse_args(argv)
    try:
        entries = json.loads(args.entries.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"evolution_archive: cannot read {args.entries}: {exc}",
              file=sys.stderr)
        return 2
    if not isinstance(entries, list):
        print("evolution_archive: --entries must hold a JSON list",
              file=sys.stderr)
        return 2
    try:
        archive = build(entries, args.axis, args.objective, args.bin)
    except ValueError as exc:
        print(f"evolution_archive: {exc}", file=sys.stderr)
        return 2
    print(archive.render())
    if args.json:
        args.json.write_text(json.dumps(archive.as_dict(), indent=1,
                                        sort_keys=True) + "\n",
                             encoding="utf-8")
    return 0 if archive.cells else 1


if __name__ == "__main__":
    raise SystemExit(main())
