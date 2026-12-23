"""The self-hosted audit-bound analyses (selfhost/audit_bounds.rvl, self-host
rewrite wave 2, #84): compiled by revl, emitted through the python backend,
executed, and cross-checked BYTE-FOR-BYTE against the reference modules
src/revl/inverse.py, src/revl/resources.py, src/revl/distribute.py and
src/revl/boundary.py.

Class: oracle. The reference modules stay until the reference wave deletes
them.

Inputs: every argument the existing tests of those modules hand the reference
functions (tests/fixtures/selfhost_audit_bounds_corpus.json, recorded from a
run of those tests; `calls` maps a reference function to its recorded
argument lists), plus a sample of the examples corpus compiled here, each IR
run through every entry point. A python `set` result is compared as its sorted
list, a `None` string as "", and a dict or list result as its `json.dumps`
text against the port's text.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.boundary import _boundary  # noqa: E402
from revl.distribute import distributability  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.inverse import inverse_class, inverse_rank  # noqa: E402
from revl import resources as rs  # noqa: E402

CORPUS = json.loads(
    (ROOT / "tests" / "fixtures" / "selfhost_audit_bounds_corpus.json")
    .read_text(encoding="utf-8"))

# A sample of the examples corpus: every other accepted example (the
# rejections directory holds programs the frontend refuses), sorted, so the
# sample is stable and spread over the tree.
EXAMPLES = sorted(p for p in (ROOT / "examples").rglob("*.rvl")
                  if "rejections" not in p.parts)[::2]


# Programs that reach the boundary branches the recorded calls do not: a
# compensated emission, an `await` count and a component taint record.
BRANCH_SAMPLE = [ROOT / p for p in (
    "bench/results/baseline-deepseek-v4-pro/04-migrator/v1/attempt-1.rvl",
    "bench/results/baseline-deepseek-v4-pro/14-health-check/v2/attempt-1.rvl",
    "bench/results/baseline-deepseek-v4-pro/21-two-stage-boot/v2host/attempt-1.rvl",
    "bench/results/gpt-oss-20b-oneshot/04-migrator/v2host/attempt-1.rvl",
    "bench/results/gpt-oss-20b-oneshot/26-log-rotator/v2/attempt-1.rvl",
    "bench/results/gpt-oss-20b-oneshot/30-saga-transfer/v1/attempt-1.rvl",
    "bench/results/mock-declarations/31-web-handler/v2/attempt-2.rvl",
    "bench/results/mock-declarations/34-build-system/v2/attempt-3.rvl",
    "bench/results/rerun-deepseek-v4-pro-20260826/09-warmup-cache/v2/attempt-1.rvl",
    "bench/results/rerun-deepseek-v4-pro-20260826/17-billing-ledger/v1/attempt-1.rvl",
    "bench/results/typed-deepseek-v4-pro/12-replicator/v1/attempt-1.rvl",
    "bench/saga_defects/sagas/failing_compensation.rvl",
    "examples/app/notes_sqlite.rvl",
    "examples/memory_service.rvl",
)]

def _exec_emitted() -> dict:
    ir = compile_files([str(ROOT / "selfhost" / "audit_bounds.rvl")])
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_audit_bounds", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_audit_bounds.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def ns():
    return _exec_emitted()


def _pair(ns, name: str, args: list) -> tuple:
    """(reference answer, port answer) for one recorded call, both as text."""
    if name == "inverse_class":
        return inverse_class(args[0]), ns["inverse_class"](args[0])
    if name == "inverse_rank":
        return str(inverse_rank(args[0])), str(ns["inverse_rank"](args[0] or ""))
    if name == "acquire_return_is_nominal_handle":
        return (str(rs.acquire_return_is_nominal_handle(args[0])),
                str(ns["acquire_return_is_nominal_handle"](args[0] or "")))
    if name == "resource_in":
        want = rs.resource_in(args[0], set(args[1] or ())) or ""
        return want, ns["resource_in"](args[0] or "", list(args[1] or ()))
    if name in ("resource_base", "closing_ops"):
        want = json.dumps(sorted(getattr(rs, name)(args[0])))
        return want, json.dumps(list(ns[name](args[0])))
    if name == "resource_taint":
        want = json.dumps(sorted(rs.resource_taint(args[0], args[1])))
        return want, json.dumps(list(ns["resource_taint"](args[0], args[1])))
    if name == "retention_surface":
        return (json.dumps(rs.retention_surface(*args)),
                ns["retention_surface"](*args))
    if name == "distributability":
        return json.dumps(distributability(args[0])), ns["distributability"](args[0])
    if name == "boundary":
        return json.dumps(_boundary(args[0])), ns["boundary"](args[0])
    raise AssertionError(f"no entry point for {name}")


RECORDED = [(name, i, args) for name, calls in CORPUS["calls"].items()
            for i, args in enumerate(calls)]


@pytest.mark.parametrize("name,index,args", RECORDED,
                         ids=[f"{n}-{i:03d}" for n, i, _ in RECORDED])
def test_recorded_call_is_byte_identical(ns, name, index, args):
    want, got = _pair(ns, name, args)
    assert got == want, f"{name}[{index}] diverged"


def _ir_calls(ir: dict) -> list:
    externs = ir.get("externs") or []
    calls = [("boundary", [ir]), ("distributability", [ir]),
             ("retention_surface", [externs, ir.get("types"), ir.get("services")]),
             ("resource_taint", [externs, ir.get("types")]),
             ("resource_base", [externs]), ("closing_ops", [externs]),
             ("inverse_class", [None])]
    for ext in externs:
        calls.append(("inverse_class", [ext]))
        calls.append(("acquire_return_is_nominal_handle", [ext.get("returns")]))
    return calls


@pytest.mark.parametrize("path", EXAMPLES + BRANCH_SAMPLE,
                         ids=[p.relative_to(ROOT).as_posix() for p in EXAMPLES + BRANCH_SAMPLE])
def test_corpus_sample_is_byte_identical(ns, path):
    try:
        ir = compile_files([str(path)])
    except RevlError:
        pytest.skip("the example is a rejection")
    ir = json.loads(json.dumps(ir, default=sorted))
    for name, args in _ir_calls(ir):
        want, got = _pair(ns, name, args)
        assert got == want, f"{name} diverged on {path.name}"


def test_the_recorded_corpus_reaches_every_entry_point():
    """Non-vacuity: every ported entry point has recorded inputs, and the
    boundary and resource answers are not all empty."""
    calls = CORPUS["calls"]
    for name in ("inverse_class", "acquire_return_is_nominal_handle", "resource_in",
                 "resource_taint", "closing_ops", "retention_surface",
                 "distributability", "boundary"):
        assert calls.get(name), name
    assert any(rs.retention_surface(*args) for args in calls["retention_surface"])
    assert any(any(c["externs"] for c in _boundary(a[0]).values())
               for a in calls["boundary"])


def test_the_branch_sample_reaches_its_branches():
    """Non-vacuity of BRANCH_SAMPLE: compensated, awaits and taint all occur."""
    seen = set()
    for path in BRANCH_SAMPLE:
        for entry in _boundary(compile_files([str(path)])).values():
            seen |= {k for k in ("compensated", "awaits", "taint") if entry.get(k)}
    assert seen == {"compensated", "awaits", "taint"}


def test_in_file_tests_pass(ns):
    tests = ns.get("REVL_TESTS")
    assert tests and len(tests) >= 3
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()
