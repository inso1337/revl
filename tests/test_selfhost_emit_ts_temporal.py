"""The self-hosted Temporal emission target (selfhost/emit_ts_temporal.rvl,
slice 1.9 of the self-host rewrite, #84): compiled by revl, emitted through the
python backend, executed, and cross-checked BYTE-FOR-BYTE against the reference
sink (backends/typescript/emit_temporal.py, reached through
``emit(ir, target="temporal")``).

Class: oracle. The reference stays until the reference wave deletes it.

Corpus: every document backends/typescript/test_temporal_target.py and
tests/test_emit_temporal_leaves_no_global_state.py compile
(tests/fixtures/selfhost_emit_ts_temporal_corpus.json, recorded from those two
modules). A document the reference emits must emit the same bytes; a document
the reference refuses must be refused with the reference's exact message (the
port answers ``<<REFUSED>>`` followed by that message, since revl has no
exceptions).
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
sys.path.insert(0, str(ROOT / "backends" / "typescript"))

from revl import compile_files, compile_source  # noqa: E402
from _load_by_path import load_by_path  # noqa: E402

CORPUS = json.loads(
    (ROOT / "tests" / "fixtures" / "selfhost_emit_ts_temporal_corpus.json")
    .read_text(encoding="utf-8"))
REFUSED = "<<REFUSED>>"


def _exec_emitted() -> dict:
    ir = compile_files([str(ROOT / "selfhost" / "emit_ts_temporal.rvl")])
    spec = importlib.util.spec_from_file_location(
        "tstemporal_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_emit_ts_temporal.py", "exec"), namespace)
    finally:
        if had_runtime:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def emitted():
    return _exec_emitted()


@pytest.fixture(scope="module")
def reference():
    """The reference emitter under a name nothing else binds. Its first
    temporal render imports the sink as `sys.modules["emit_temporal"]`, bound to
    THIS load's `EmitError`; the entry is restored on teardown so a later module
    that loads the emitter itself (backends/typescript/test_temporal_target.py)
    gets its own sink and its own refusal classes, and a sink an earlier
    module left behind is set aside for the same reason."""
    had = "emit_temporal" in sys.modules
    previous = sys.modules.pop("emit_temporal", None)
    yield load_by_path("revl_ts_emit_temporal_oracle", ROOT / "backends" / "typescript" / "emit.py")
    if had:
        sys.modules["emit_temporal"] = previous
    else:
        sys.modules.pop("emit_temporal", None)


def _want(reference, ir) -> str:
    try:
        return reference.emit(ir, target="temporal")
    except reference.EmitError as exc:  # TemporalRefusal is a subclass
        return REFUSED + str(exc)


@pytest.mark.parametrize("doc", CORPUS, ids=[f"{i:03d}-{d['file']}" for i, d in enumerate(CORPUS)])
def test_selfhosted_temporal_target_is_byte_identical(emitted, reference, doc):
    ir = compile_source(doc["source"], doc["file"])
    want = _want(reference, ir)
    got = emitted["emit_ts_temporal_src"](ir)
    assert got == want, f"diverged on {doc['file']}"


def test_corpus_covers_both_outcomes(emitted, reference):
    """The corpus holds emitted workflows and refusals both, so neither half
    of the oracle is vacuous."""
    outcomes = {_want(reference, compile_source(d["source"], d["file"])).startswith(REFUSED)
                for d in CORPUS}
    assert outcomes == {True, False}


def test_runtime_import_is_a_parameter(emitted, reference):
    """`emit_temporal(ir, runtime_import=...)` has a twin: the import line names
    the given package and nothing else moves."""
    doc = next(d for d in CORPUS if d["file"] == "booktrip.revl")
    ir = compile_source(doc["source"], doc["file"])
    sink = sys.modules["emit_temporal"]
    want = sink.emit_temporal(ir, runtime_import="./stub-workflow")
    assert emitted["emit_ts_temporal_with"](ir, "./stub-workflow") == want
