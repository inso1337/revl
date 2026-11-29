#!/usr/bin/env python3
"""Re-score committed benchmark generations against the current compiler.

This is *not* a model run. It costs nothing and calls no provider: it takes
the `.rvl` files already committed under `bench/results/<run>/` and compiles
each one with the checker in this working tree, so that a change to the
language can be measured against a fixed corpus of generations.

The headline number is **first-pass compile rate** — `attempt-1.rvl` only,
the file the model produced before it ever saw a compiler message. Later
attempts are the error-feedback loop and are not what this measures.

Each run also gets a per-spec table over every attempt that counts the
declaration-family refusals (DECLARATION_CODES) apart from all others, with
admission, autofix admission and mean retries beside them.

Usage:
  python3 bench/rescore.py                                   # default run
  python3 bench/rescore.py --run baseline-deepseek-v4-pro
  python3 bench/rescore.py --run all
  python3 bench/rescore.py --attempt 1 --json out.jsonl
  python3 bench/rescore.py --compiler-root DIR               # score another tree

Every table it prints names the compiler commit it was measured at, so a
published number can always be traced back to a sha.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

BENCH = Path(__file__).resolve().parent
ROOT = BENCH.parent
RESULTS = BENCH / "results"

# runs produced by a real model; the `mock-*`/`pilot-*` directories are
# pipeline self-checks and partial pilots, not scoreable corpora.
MODEL_RUNS = ["typed-deepseek-v4-pro", "baseline-deepseek-v4-pro"]
VARIANTS = ["v1", "v2", "v2host"]

# The declaration family (issue #2755): refusals about what a program declares
# rather than how it is spelled or typed. G1 an undeclared requirement, G4 a
# missing or wrong undo, an unmarked emission or an emission through a key the
# declaration does not name, G5 a deferred or witnessed obligation, G8 an
# unclassified boundary, G9 untrusted input reaching a trusted sink (spec
# 34-build-system puts one in front of the shell on purpose). The family is
# decided by the code alone; the category the compiler attaches is shown beside
# it. demand.py imports this constant, so the two scripts cannot drift.
DECLARATION_CODES = frozenset({"G1", "G4", "G5", "G8", "G9"})


def refusal_family(code: str) -> str:
    """`declaration` for a code in DECLARATION_CODES, `other` for the rest
    (types, syntax, crashes and the unclassified `REVL` fallback)."""
    return "declaration" if code in DECLARATION_CODES else "other"


def compiler_sha(root: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=30)
        sha = out.stdout.strip() or "unknown"
        dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain",
                                "--", "src/revl"],
                               capture_output=True, text=True, timeout=30)
        return sha + ("-dirty" if dirty.stdout.strip() else "")
    except Exception:
        return "unknown"


def _revl_loaded_from(root: Path) -> bool:
    """Whether the `revl` this process already imported is `root`'s."""
    module = sys.modules.get("revl")
    path = getattr(module, "__file__", None) if module is not None else None
    if not path:
        return False
    return Path(path).resolve().parent == (root / "src" / "revl").resolve()


def load_compiler(root: Path):
    """The compiler in `root`, imported from `root/src`.

    When this process already runs `root`'s `revl`, that one is returned as
    is. Purging it to import a second copy of the same tree split the process
    in two (issue #1800): code that had imported `revl` earlier kept the old
    `RevlError`, while every later lazy import inside the compiler resolved to
    the new copy, so `except RevlError` stopped catching the compiler's own
    refusals. A different `root` is still a fresh import, because that is what
    `--compiler-root` asks for."""
    if not _revl_loaded_from(root):
        src = str(root / "src")
        if src in sys.path:
            sys.path.remove(src)
        sys.path.insert(0, src)
        for mod in [m for m in list(sys.modules) if m == "revl" or m.startswith("revl.")]:
            del sys.modules[mod]
    from revl import RevlError, compile_source  # noqa: PLC0415
    from revl.diagnostics import classify  # noqa: PLC0415
    return compile_source, RevlError, classify


def score_one(path: Path, compile_source, RevlError, classify) -> dict:
    code = path.read_text(encoding="utf-8")
    try:
        compile_source(code, path.parent.parent.name + ".rvl")
        return {"ok": True}
    except RevlError as exc:
        record = classify(exc)
        return {"ok": False, "code": record["code"], "category": record["category"],
                "message": record["message"], "line": record.get("line")}
    except Exception as exc:  # a crash is a failure, and a compiler bug
        return {"ok": False, "code": "CRASH", "category": "compiler-crash",
                "message": f"{type(exc).__name__}: {exc}", "line": None}


class SelfScoreError(AssertionError):
    """A number was about to be produced with a grader that is not model-free.

    See docs/eval-protocol.md section 3 (noSelfScore). This is a hard stop, not
    a warning: an eval number that fails these checks does not exist under the
    protocol.
    """


def assert_model_free(cells, compile_source, RevlError, classify) -> None:
    """Enforce the mechanical core of the noSelfScore rule before scoring.

    docs/eval-protocol.md section 3 states three things a machine can check.
    This guard checks exactly those three and no more:

      1. model-free grading input: every cell is a committed file on disk under
         bench/results/, not text handed back from a live model call;
      2. the grader is the compiler: the scoring callable resolves to the revl
         compiler entrypoint, never a generation driver or a model client;
      3. determinism: scoring one cell twice yields the same result.

    It cannot and does not check the ladder's review step (section 5); that is a
    process rule kept honest by the review record, not by this program.
    """
    # (2) the grader is the compiler, not a generator or a model client.
    mod = getattr(compile_source, "__module__", "") or ""
    name = getattr(compile_source, "__name__", "") or ""
    if not (mod == "revl" or mod.startswith("revl.")):
        raise SelfScoreError(
            f"grader must be the revl compiler; got a callable from {mod!r}")
    if name != "compile_source":
        raise SelfScoreError(
            f"grader must be revl.compile_source; got {name!r}")
    for banned in ("run_cline", "run_local", "run_mock", "complete", "generate"):
        if hasattr(compile_source, banned):
            raise SelfScoreError(
                f"grader exposes a generation entrypoint {banned!r}; "
                "the generator must never be the grader")

    # (1) model-free grading input: every cell is a committed file under RESULTS.
    for _spec, _variant, path in cells:
        p = Path(path).resolve()
        if not p.is_file():
            raise SelfScoreError(f"grading input is not a file on disk: {p}")
        if RESULTS.resolve() not in p.parents:
            raise SelfScoreError(
                f"grading input is outside the committed corpus {RESULTS}: {p}")

    # (3) determinism: score the first cell twice, results must match.
    if cells:
        _spec, _variant, path = cells[0]
        first = score_one(path, compile_source, RevlError, classify)
        again = score_one(path, compile_source, RevlError, classify)
        if first != again:
            raise SelfScoreError(
                "grader is non-deterministic on a fixed input; a compiler is a "
                f"pure function of (bytes, commit): {first} != {again}")


def collect(run: str, attempt: int) -> list[tuple[str, str, Path]]:
    run_dir = RESULTS / run
    if not run_dir.is_dir():
        raise SystemExit(f"no such run: {run_dir}")
    cells = []
    for spec_dir in sorted(p for p in run_dir.iterdir() if p.is_dir()):
        for variant in VARIANTS:
            path = spec_dir / variant / f"attempt-{attempt}.rvl"
            if path.is_file():
                cells.append((spec_dir.name, variant, path))
    return cells


def _attempt_number(path: Path) -> int:
    return int(path.stem.split("-", 1)[1])


def _autofixed_attempts(run_dir: Path) -> dict[tuple[str, str, int], bool]:
    """(spec, variant, attempt) -> the row's recorded `ok`, for every attempt
    row run.py marked as repaired by the compiler's own verified edits (the
    `autofixed` key, non-empty)."""
    path = run_dir / "results.jsonl"
    if not path.is_file():
        return {}
    marked = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("summary") or not row.get("autofixed"):
            continue
        marked[(row["spec"], row["variant"], int(row["attempt"]))] = bool(row.get("ok"))
    return marked


def collect_cells(run: str) -> list[tuple[str, str, list[Path], dict[int, Path | bool]]]:
    """Every (spec, variant) cell of a run with all its attempt files in order,
    and the compiler-patched `autofix-N.rvl` files run.py kept beside them for
    the attempts its results.jsonl marks `autofixed`. A run that kept no such
    file leaves the row's recorded `ok` in its place, which is not rescored."""
    run_dir = RESULTS / run
    if not run_dir.is_dir():
        raise SystemExit(f"no such run: {run_dir}")
    marked = _autofixed_attempts(run_dir)
    cells = []
    for spec_dir in sorted(p for p in run_dir.iterdir() if p.is_dir()):
        for variant in VARIANTS:
            vdir = spec_dir / variant
            attempts = sorted(vdir.glob("attempt-*.rvl"), key=_attempt_number)
            if not attempts:
                continue
            fixes = {}
            for path in attempts:
                n = _attempt_number(path)
                fixed = vdir / f"autofix-{n}.rvl"
                key = (spec_dir.name, variant, n)
                if key in marked:
                    fixes[n] = fixed if fixed.is_file() else marked[key]
            cells.append((spec_dir.name, variant, attempts, fixes))
    return cells


def score_cell(attempts: list[Path], fixes: dict[int, Path | bool],
               compile_source, RevlError, classify) -> dict:
    """Walk one cell's attempts in order, as the retry loop produced them.

    Every refused attempt is the model's own text and counts as one refusal,
    in its family. The cell is admitted at the first attempt that compiles; if
    instead the compiler's verified edit of a refused attempt compiles, the
    cell is admitted by autofix, which is not a model success."""
    refusals, admitted_at, by_autofix = [], None, False
    for path in attempts:
        n = _attempt_number(path)
        result = score_one(path, compile_source, RevlError, classify)
        if result["ok"]:
            admitted_at = n
            break
        refusals.append({"attempt": n, "code": result["code"],
                         "category": result["category"],
                         "family": refusal_family(result["code"])})
        fix = fixes.get(n, False)
        if fix is True or (isinstance(fix, Path) and score_one(
                fix, compile_source, RevlError, classify)["ok"]):
            admitted_at, by_autofix = n, True
            break
    return {"admitted_at": admitted_at, "by_autofix": by_autofix,
            "refusals": refusals}


def declaration_cells(run: str, compile_source, RevlError, classify) -> list[dict]:
    """score_cell over every cell of `run`, after the same noSelfScore check
    the first-pass table gets, over every file the walk may compile."""
    cells = collect_cells(run)
    files = [(spec, variant, p) for spec, variant, attempts, fixes in cells
             for p in [*attempts, *fixes.values()] if isinstance(p, Path)]
    assert_model_free(files, compile_source, RevlError, classify)
    return [{"spec": spec, "variant": variant,
             **score_cell(attempts, fixes, compile_source, RevlError, classify)}
            for spec, variant, attempts, fixes in cells]


def render_declarations(run: str, cells: list[dict]) -> list[str]:
    """Per spec: admission, mean retries and refusals split by family."""
    header = "/".join(sorted(DECLARATION_CODES))
    lines = [f"### declaration refusals, all attempts ({run})", "",
             "admitted: cells whose model-written attempt compiled. via autofix: "
             "cells admitted only by the compiler's own verified edit. mean "
             "retries: refused attempts before admission, over admitted cells.",
             "",
             f"| spec | admitted | via autofix | mean retries "
             f"| declaration refusals ({header}) | other |",
             "|---|---|---|---|---|---|"]
    for spec in sorted({c["spec"] for c in cells}):
        mine = [c for c in cells if c["spec"] == spec]
        by_model = sum(1 for c in mine if c["admitted_at"] and not c["by_autofix"])
        by_fix = sum(1 for c in mine if c["by_autofix"])
        admitted = [c for c in mine if c["admitted_at"]]
        retries = (f"{sum(c['admitted_at'] - 1 for c in admitted) / len(admitted):.1f}"
                   if admitted else "—")
        refused = [r for c in mine for r in c["refusals"]]
        decl = [r for r in refused if r["family"] == "declaration"]
        kinds = Counter(f"{r['code']} {r['category']}" for r in decl)
        decl_cell = str(len(decl))
        if decl:
            decl_cell += " (" + ", ".join(
                k if v == 1 else f"{k} ×{v}" for k, v in sorted(kinds.items())) + ")"
        lines.append(f"| {spec} | {by_model}/{len(mine)} | {by_fix}/{len(mine)} "
                     f"| {retries} | {decl_cell} | {len(refused) - len(decl)} |")
    return lines


def render(run: str, rows: list[dict], sha: str, attempt: int) -> list[str]:
    lines = [f"## {run} — attempt-{attempt} re-score",
             f"compiler: `{sha}`  ·  reproduce: `python3 bench/rescore.py --run {run}`",
             "",
             "| variant | first-pass compile |",
             "|---|---|"]
    for variant in VARIANTS:
        vs = [r for r in rows if r["variant"] == variant]
        if not vs:
            continue
        ok = sum(1 for r in vs if r["ok"])
        lines.append(f"| {variant} | {ok}/{len(vs)} ({100 * ok / len(vs):.0f}%) |")

    fails = [r for r in rows if not r["ok"]]
    lines += ["", f"### failure taxonomy ({len(fails)} of {len(rows)} cells)", ""]
    if not fails:
        lines.append("_no failures._")
        return lines
    lines += ["| code | category | count | variants | example |", "|---|---|---|---|---|"]
    buckets = Counter((r["code"], r["category"]) for r in fails)
    for (code, category), count in buckets.most_common():
        members = [r for r in fails if (r["code"], r["category"]) == (code, category)]
        spread = ", ".join(
            f"{v}×{sum(1 for m in members if m['variant'] == v)}"
            for v in VARIANTS if any(m["variant"] == v for m in members))
        example = members[0]["message"].splitlines()[0]
        example = example.replace("|", "\\|")
        if len(example) > 90:
            example = example[:87] + "..."
        lines.append(f"| {code} | {category} | {count} | {spread} | {example} |")
    lines += ["", "Failing cells:", ""]
    for r in sorted(fails, key=lambda r: (r["variant"], r["spec"])):
        lines.append(f"- `{r['variant']}/{r['spec']}` — {r['code']}/{r['category']}: "
                     f"{r['message'].splitlines()[0]}")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", default="typed-deepseek-v4-pro",
                    help="run directory under bench/results, or 'all' for "
                         f"{' + '.join(MODEL_RUNS)}")
    ap.add_argument("--attempt", type=int, default=1,
                    help="which attempt to score (default 1 — the first-pass number)")
    ap.add_argument("--compiler-root", default=None,
                    help="score against <dir>/src/revl instead of this tree")
    ap.add_argument("--json", default=None, help="also write per-cell records as JSONL")
    args = ap.parse_args()

    root = Path(args.compiler_root).resolve() if args.compiler_root else ROOT
    if not (root / "src" / "revl").is_dir():
        raise SystemExit(f"no src/revl under {root}")
    compile_source, RevlError, classify = load_compiler(root)
    sha = compiler_sha(root)

    runs = MODEL_RUNS if args.run == "all" else [args.run]
    out, all_rows = [], []
    for run in runs:
        cells = collect(run, args.attempt)
        # noSelfScore: prove the grading is model-free before it produces a
        # number (docs/eval-protocol.md section 3).
        assert_model_free(cells, compile_source, RevlError, classify)
        rows = []
        for spec, variant, path in cells:
            result = score_one(path, compile_source, RevlError, classify)
            rows.append({"run": run, "spec": spec, "variant": variant,
                         "path": str(path.relative_to(ROOT)), **result})
        all_rows += rows
        out += render(run, rows, sha, args.attempt) + [""]
        out += render_declarations(
            run, declaration_cells(run, compile_source, RevlError, classify)) + [""]

    print("\n".join(out))
    if args.json:
        Path(args.json).write_text("\n".join(json.dumps(r) for r in all_rows) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
