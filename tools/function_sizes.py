"""Function-size ratchet for the complexity hot spots (issue #2202).

Walks the AST of each budgeted file and measures every function: its length in
lines (`def` line to last line, decorators excluded) and its branch count
(`if`/`for`/`while`/`try`/`with`/`match`/`IfExp`/`BoolOp`/`except` nodes,
nested functions included).

The budget file (`tests/fixtures/function_size_budget.json`) records, per file,
each function over the limit (150 lines). Its recorded length is a ceiling:

* a recorded function may not grow past its ceiling;
* a function not in the budget may not exceed the limit;
* a ceiling may only rise with a `"raised"` record
  `{"to": N, "why": "<one line>", "pr": <number>}`; the ceiling must equal the
  last record's `to` (or `recorded` when there is none), so a quiet raise fails.

A function that shrinks or disappears never fails; `--tighten` lowers the
ceilings to the measured sizes and drops entries back under the limit.

    python3 tools/function_sizes.py                 # check, exit 1 on a violation
    python3 tools/function_sizes.py --report        # largest functions per file
    python3 tools/function_sizes.py --tighten       # rewrite the budget downwards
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
    return json.loads(path.read_text())


def ceiling_errors(name: str, entry: dict) -> list[str]:
    """Check one entry's raise records; return the problems found."""
    errors = []
    recorded, raised = entry.get("recorded"), entry.get("raised", [])
    expected = recorded
    for rec in raised:
        if not (isinstance(rec.get("to"), int) and isinstance(rec.get("pr"), int)
                and isinstance(rec.get("why"), str) and rec["why"].strip()):
            errors.append(f"{name}: raise record needs int `to`, int `pr` and a `why`: {rec}")
            continue
        if rec["to"] <= expected:
            errors.append(f"{name}: raise to {rec['to']} is not above {expected}")
        expected = rec["to"]
    if entry.get("ceiling") != expected:
        errors.append(f"{name}: ceiling {entry.get('ceiling')} but the record says {expected}; "
                      "a raise needs a `raised` entry {to, why, pr}")
    return errors


def check(budget: dict, root: Path = ROOT) -> list[str]:
    """Return one line per violation; empty means the ratchet holds."""
    limit = budget.get("limit", LIMIT)
    errors: list[str] = []
    for rel, entries in budget["files"].items():
        sizes = measure((root / rel).read_text())
        for fn, entry in entries.items():
            errors += ceiling_errors(f"{rel}::{fn}", entry)
        for fn, (lines, _) in sizes.items():
            entry = entries.get(fn)
            if entry is None:
                if lines > limit:
                    errors.append(f"{rel}::{fn} is {lines} lines, over the {limit}-line "
                                  "limit for a function not in the budget")
            elif lines > entry.get("ceiling", 0):
                errors.append(f"{rel}::{fn} grew to {lines} lines, ceiling "
                              f"{entry.get('ceiling')}")
    return errors


def tighten(budget: dict, root: Path = ROOT) -> dict:
    """Lower every ceiling to the measured size; never raise one."""
    limit = budget.get("limit", LIMIT)
    for rel, entries in budget["files"].items():
        sizes = measure((root / rel).read_text())
        for fn in list(entries):
            lines = sizes.get(fn, (0, 0))[0]
            if lines <= limit:
                del entries[fn]
            elif lines < entries[fn]["ceiling"]:
                entries[fn] = {"recorded": lines, "ceiling": lines, "raised": []}
    return budget


def snapshot(files: list[str], root: Path = ROOT, limit: int = LIMIT) -> dict:
    """A fresh budget recording every function over the limit."""
    out: dict = {"limit": limit, "files": {}}
    for rel in files:
        sizes = measure((root / rel).read_text())
        out["files"][rel] = {
            fn: {"recorded": n, "ceiling": n, "raised": []}
            for fn, (n, _) in sorted(sizes.items(), key=lambda kv: -kv[1][0]) if n > limit
        }
    return out


def write_budget(budget: dict, path: Path = BUDGET) -> None:
    path.write_text(json.dumps(budget, indent=1) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--budget", type=Path, default=BUDGET)
    ap.add_argument("--report", action="store_true", help="print the largest functions")
    ap.add_argument("--tighten", action="store_true", help="lower ceilings to measured sizes")
    args = ap.parse_args(argv)
    budget = load_budget(args.budget)
    if args.report:
        for rel in budget["files"]:
            sizes = measure((ROOT / rel).read_text())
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
