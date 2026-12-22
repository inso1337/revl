"""The self-hosted source map composer (selfhost/sourcemap.rvl) against the
reference (src/revl/sourcemap.py).

The port is compiled by revl, emitted through the python backend and executed.
Every input the reference's own tests hand `compose` is recorded by running
those tests' checks through a recording shim, and each one is then composed by
both: a composed document must be byte-equal to what `revl sourcemap compose`
writes for the reference's result (`json.dumps(doc, separators=(",", ":"))`),
and a refusal must carry the reference's message. Every `mappings` string seen
on the way (inputs and outputs) is also decoded, re-encoded and resolved by
both.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_files  # noqa: E402
from revl import sourcemap as reference  # noqa: E402


def _exec_emitted(path: Path, tag: str) -> dict:
    ir = compile_files([str(path)])
    spec = importlib.util.spec_from_file_location(
        f"pyemit_selfhost_{tag}", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), f"selfhost_{tag}.py", "exec"), namespace)
    finally:
        if had_runtime:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


def _load_test_module(name: str):
    spec = importlib.util.spec_from_file_location(
        f"_oracle_{name}", ROOT / "tests" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def ns():
    return _exec_emitted(ROOT / "selfhost" / "sourcemap.rvl", "sourcemap")


def _hand_cases() -> list[tuple]:
    """Inputs the reference tests do not reach: text that needs JSON escapes,
    the falsy `sourceRoot` spellings, a float version, null and duplicated
    sources, and the refusals not covered there."""
    inner = {"version": 3, "file": "gen.ts", "sources": ["tpl/é.tpl", None],
             "sourcesContent": ["caf\u00e9 \u2713 \U0001f600\n\t\"x\"\\\x7f", None],
             "names": ["n\u00e9", "plain"],
             "mappings": "AAAAA,EAAEC,CAAC;AACA,GAAGD;;AAAA"}
    outer = {"version": 3.0, "file": "bundle \u00e9.js",
             "sources": ["vendor.js", "./x/../gen.ts", "vendor.js", None],
             "sourcesContent": [None, "gen", {"k": [1, 2.5, True]}, None],
             "names": ["outer"],
             "mappings": "AAAAA,CCAC,ECAAA,CDAA,GAAA;ACCA,IAAI,AAAA,E;;ACAA"}
    out = [(outer, inner, None), (outer, inner, "gen.ts")]
    for root in ("", 0, False, None, [], {}, "/r/", "r//"):
        out.append(({**outer, "sourceRoot": root}, inner, None))
    for bad in (1, [1]):
        out.append(({**outer, "sourceRoot": bad}, inner, None))
    out += [
        ([], inner, None),
        (outer, "x", None),
        ({**outer, "version": True}, inner, None),
        ({**outer, "version": None}, inner, None),
        ({**outer, "version": [3, "a'b"]}, inner, None),
        ({**outer, "sources": "x"}, inner, None),
        ({**outer, "sources": [1]}, inner, None),
        ({**outer, "sourcesContent": "x"}, inner, None),
        ({**outer, "names": None}, inner, None),
        ({**outer, "names": [1]}, inner, None),
        ({k: v for k, v in outer.items() if k != "names"}, inner, None),
        ({**outer, "sources": []}, inner, "gen.ts"),
        ({**outer, "sources": ["\U0001f468\u200d\U0001f469.js", "\ufeffa\u3000b"],
          "sourcesContent": [None, None]}, inner, "gen\u2000.ts"),
        ({**outer, "mappings": "AAAB"}, inner, None),
        ({**outer, "mappings": "D"}, inner, None),
        ({**outer, "mappings": "AAAAD"}, inner, None),
        ({**outer, "mappings": "AA"}, inner, None),
        ({**outer, "mappings": "A\u00e9"}, inner, None),
        (outer, {**inner, "mappings": "AAAAE"}, None),
        (outer, {**inner, "mappings": "AEAA"}, None),
        (outer, {**inner, "file": ""}, None),
        (outer, {**inner, "file": 5}, None),
    ]
    return out


@pytest.fixture(scope="module")
def recorded():
    """Every (outer, inner, generated) the reference's tests compose."""
    calls: list[tuple] = []

    def compose(outer, inner, generated=None):
        calls.append(copy.deepcopy((outer, inner, generated)))
        return reference.compose(outer, inner, generated)

    shim = types.SimpleNamespace(SourceMapError=reference.SourceMapError,
                                 compose=compose)
    chain = _load_test_module("test_sourcemap_chain_459")
    for _, check in chain.CHECKS:
        check(shim)
    bound = _load_test_module("test_sourcemap_compose_bound_3195")
    bound.compose = compose
    bound.test_an_out_of_order_inner_line_is_still_answered_in_document_order()
    outer, inner = bound._one_line_maps(64)
    compose(outer, inner, "gen.ts")
    calls += _hand_cases()
    return calls


def _reference(outer, inner, generated):
    try:
        doc = reference.compose(copy.deepcopy(outer), copy.deepcopy(inner),
                                generated)
    except reference.SourceMapError as error:
        return False, str(error)
    return True, json.dumps(doc, separators=(",", ":"))


def test_every_composition_the_reference_tests_make_is_byte_equal(ns, recorded):
    assert len(recorded) >= 60, len(recorded)
    refusals = 0
    for outer, inner, generated in recorded:
        want = _reference(outer, inner, generated)
        got = ns["sourcemap_compose"](outer, inner, generated)
        assert (got["ok"], got["text"]) == want, (outer, inner, generated)
        refusals += not want[0]
    assert refusals >= 20, refusals


def _mappings_seen(recorded) -> list[str]:
    seen: list[str] = []
    for outer, inner, generated in recorded:
        for doc in (outer, inner):
            if isinstance(doc, dict) and isinstance(doc.get("mappings"), str):
                seen.append(doc["mappings"])
        ok, text = _reference(outer, inner, generated)
        if ok:
            seen.append(json.loads(text)["mappings"])
    return sorted(set(seen))


def test_every_mappings_string_decodes_and_re_encodes_the_same(ns, recorded):
    seen = _mappings_seen(recorded)
    assert len(seen) >= 20, len(seen)
    for mappings in seen + ["", ";;", "A,", "ggggggggB", "!", "AAAAAA"]:
        try:
            lines = reference.decode_mappings(mappings, "m")
        except reference.SourceMapError as error:
            want = (False, str(error))
        else:
            want = (True, json.dumps(lines, separators=(",", ":")))
        got = ns["sourcemap_decode"](mappings, "m")
        assert (got["ok"], got["text"]) == want, mappings
        if want[0]:
            again = ns["sourcemap_reencode"](mappings)
            assert again["text"] == reference.encode_mappings(
                reference.decode_mappings(mappings)), mappings


def test_resolve_answers_like_the_reference(ns, recorded):
    checked = 0
    for mappings in _mappings_seen(recorded):
        try:
            lines = reference.decode_mappings(mappings)
        except reference.SourceMapError:
            continue
        checked += 1
        for line in range(-1, len(lines) + 1):
            for column in (0, 1, 3, 7, 40):
                want = reference.resolve(lines, line, column)
                got = ns["sourcemap_resolve"](mappings, line, column)
                assert json.loads(got["text"]) == (
                    None if want is None else list(want)), (mappings, line, column)
    assert checked >= 15, checked
