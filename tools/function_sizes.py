"""Function-size ratchet for the complexity hot spots (issue #2202).

Walks the AST of each budgeted file and measures every function: its length in
lines (`def` line to last line, decorators excluded) and its branch count
(`if`/`for`/`while`/`try`/`with`/`match`/`IfExp`/`BoolOp`/`except` nodes,
nested functions included).

The budget file (`tests/fixtures/function_size_budget.json`) records, per file,
each function over the limit (150 lines) as `{"recorded", "ceiling", "raised"}`:

* a recorded function may not grow past its ceiling;
* a function not in the budget may not exceed the limit;
* `raised` is the ordered history of the ceiling, starting from `recorded`:
  a raise is `{"to": N, "why": "<one line>", "pr": <number>}` above the current
  value, a `--tighten` step is `{"to": N, "tightened": true}` below it. The
  ceiling must equal the result, so a quiet raise fails;
* an entry whose function no longer exists fails until `--tighten` drops it,
  so a new function cannot inherit the old name's ceiling;
* `recorded` is frozen (the test pins the stage-0 values); a function that
  enters the budget later enters with `recorded` equal to the limit and a raise.
  An entry dropped by `--tighten` must also leave the frozen map, so a later
  re-add counts as new.

A function that shrinks never fails; `--tighten` lowers its ceiling to the
measured size, and drops entries that are gone or back under the limit.

    python3 tools/function_sizes.py                 # check, exit 1 on a violation
    python3 tools/function_sizes.py --report        # largest functions per file
    python3 tools/function_sizes.py --tighten       # lower the budget, never raise it
    python3 tools/function_sizes.py --snapshot      # write a fresh budget of HOT_SPOTS
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUDGET = ROOT / "tests" / "fixtures" / "function_size_budget.json"
LIMIT = 150
# The Python files of the issue #2202 hot-spot table (selfhost/lower.rvl is the
# mirror and is not Python).
HOT_SPOTS = [
    "src/revl/lower.py", "backends/python/emit.py", "backends/rust/emit.py",
    "src/revl/parser.py", "src/revl/__main__.py", "backends/typescript/emit.py",
    "backends/go/emit.py", "backends/java/emit.py", "src/revl/mcp/session.py",
    "src/revl/cli/parser.py", "src/revl/placement.py",
    # stage 3 moved `_run_audit` here from `__main__.py`
    "src/revl/cli/audit.py",
]

_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With,
             ast.AsyncWith, ast.Match, ast.IfExp, ast.BoolOp, ast.ExceptHandler)
if hasattr(ast, "TryStar"):
    _BRANCHES += (ast.TryStar,)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def measure(source: str) -> dict[str, tuple[int, int]]:
    """Map each function's qualified name to (lines, branches).

    Methods are `Class.name`, nested functions `outer.inner`; a name defined
    twice in the same scope gets `#2`, `#3` in source order.
    """
    out: dict[str, tuple[int, int]] = {}
    used: set[str] = set()

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, _FUNCS + (ast.ClassDef,)):
                walk(child, prefix)
                continue
            key, n = prefix + child.name, 1
            while key in used:
                n += 1
                key = f"{prefix}{child.name}#{n}"
            used.add(key)
            if isinstance(child, _FUNCS):
                lines = child.end_lineno - child.lineno + 1
                branches = sum(isinstance(x, _BRANCHES) for x in ast.walk(child))
                out[key] = (lines, branches)
            walk(child, key + ".")

    walk(ast.parse(source), "")
    return out


def load_budget(path: Path = BUDGET) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def ceiling_errors(name: str, entry: dict) -> list[str]:
    """Replay one entry's history from `recorded`; return the problems found."""
    recorded = entry.get("recorded")
    if not isinstance(recorded, int):
        return [f"{name}: entry needs an int `recorded`"]
    errors, expected = [], recorded
    for rec in entry.get("raised", []):
        to = rec.get("to")
        if not isinstance(to, int):
            errors.append(f"{name}: history record needs an int `to`: {rec}")
        elif rec.get("tightened") is True:
            if to >= expected:
                errors.append(f"{name}: tightened to {to}, not below {expected}")
            expected = to
        elif not (isinstance(rec.get("pr"), int) and isinstance(rec.get("why"), str)
                  and rec["why"].strip()):
            errors.append(f"{name}: raise record needs int `to`, int `pr` and a `why`: {rec}")
        else:
            if to <= expected:
                errors.append(f"{name}: raise to {to} is not above {expected}")
            expected = to
    if entry.get("ceiling") != expected:
        errors.append(f"{name}: ceiling {entry.get('ceiling')} but the history says {expected}; "
                      "a raise needs a `raised` entry {to, why, pr}")
    return errors


def frozen_errors(budget: dict, frozen: dict[str, dict[str, int]]) -> list[str]:
    """`recorded` matches the frozen stage-0 value; a later entry starts at the limit."""
    limit = budget.get("limit", LIMIT)
    errors = []
    for rel, entries in budget["files"].items():
        for fn, entry in entries.items():
            want = frozen.get(rel, {}).get(fn)
            got = entry.get("recorded")
            if want is not None:
                if got != want:
                    errors.append(f"{rel}::{fn}: recorded {got}, frozen at {want}; "
                                  "raise the ceiling with a `raised` record instead")
            elif got != limit or not any(not r.get("tightened") for r in entry.get("raised", [])):
                errors.append(f"{rel}::{fn}: a new entry needs recorded {limit} and a "
                              "`raised` record {to, why, pr}")
    for rel, names in frozen.items():
        for fn in names:
            if fn not in budget["files"].get(rel, {}):
                errors.append(f"{rel}::{fn} left the budget; delete its FROZEN line in "
                              "tests/test_function_size_budget.py so a re-add counts as new")
    return errors


def check(budget: dict, root: Path = ROOT) -> list[str]:
    """Return one line per violation; empty means the ratchet holds."""
    limit = budget.get("limit", LIMIT)
    errors: list[str] = []
    for rel, entries in budget["files"].items():
        sizes = measure((root / rel).read_text(encoding="utf-8"))
        for fn, entry in entries.items():
            errors += ceiling_errors(f"{rel}::{fn}", entry)
            if fn not in sizes:
                errors.append(f"{rel}::{fn} no longer exists; run "
                              "`python3 tools/function_sizes.py --tighten` to drop it")
        for fn, (lines, _) in sizes.items():
            entry = entries.get(fn)
            if entry is None:
                if lines > limit:
                    errors.append(f"{rel}::{fn} is {lines} lines, over the {limit}-line "
                                  "limit for a function not in the budget")
            elif isinstance(entry.get("ceiling"), int) and lines > entry["ceiling"]:
                errors.append(f"{rel}::{fn} grew to {lines} lines, ceiling {entry['ceiling']}")
    return errors


def tighten(budget: dict, root: Path = ROOT) -> dict:
    """Lower every ceiling to the measured size; never raise one."""
    limit = budget.get("limit", LIMIT)
    for rel, entries in budget["files"].items():
        sizes = measure((root / rel).read_text(encoding="utf-8"))
        for fn in list(entries):
            lines = sizes.get(fn, (0, 0))[0]
            if lines <= limit:
                del entries[fn]
            elif lines < entries[fn]["ceiling"]:
                entries[fn]["raised"].append({"to": lines, "tightened": True})
                entries[fn]["ceiling"] = lines
    return budget


def snapshot(files: list[str], root: Path = ROOT, limit: int = LIMIT) -> dict:
    """A fresh budget recording every function over the limit."""
    out: dict = {"limit": limit, "files": {}}
    for rel in files:
        sizes = measure((root / rel).read_text(encoding="utf-8"))
        out["files"][rel] = {
            fn: {"recorded": n, "ceiling": n, "raised": []}
            for fn, (n, _) in sorted(sizes.items(), key=lambda kv: -kv[1][0]) if n > limit
        }
    return out


def write_budget(budget: dict, path: Path = BUDGET) -> None:
    path.write_text(json.dumps(budget, indent=1) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--budget", type=Path, default=BUDGET)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--report", action="store_true", help="print the largest functions")
    mode.add_argument("--tighten", action="store_true", help="lower ceilings to measured sizes")
    mode.add_argument("--snapshot", action="store_true",
                      help="overwrite the budget with a fresh snapshot of HOT_SPOTS")
    args = ap.parse_args(argv)
    if args.snapshot:
        write_budget(snapshot(HOT_SPOTS), args.budget)
        return 0
    budget = load_budget(args.budget)
    if args.report:
        for rel in budget["files"]:
            sizes = measure((ROOT / rel).read_text(encoding="utf-8"))
            top = sorted(sizes.items(), key=lambda kv: -kv[1][0])[:5]
            print(rel + ": " + "; ".join(f"{fn} {n}/{b}" for fn, (n, b) in top))
        return 0
    if args.tighten:
        write_budget(tighten(budget), args.budget)
        return 0
    errors = check(budget)
    for line in errors:
        print(line, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
