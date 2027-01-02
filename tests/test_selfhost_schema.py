"""Differential oracle for selfhost/schema.rvl (part of #84, wave 2).

The self-hosted port of `revl.type_schema`, `revl.decode_grammar` and
`revl.tool_schema` is compiled by revl, emitted through the python backend,
executed, and compared byte-for-byte (`json.dumps` without key sorting, so key
ORDER counts) against the reference modules over:

* every input the reference modules' own tests use (the 1500+ type sweep and
  the flagship types of test_decode_grammar_513.py, the refusal nodes of its
  renderer test, the service sources of test_tool_schema_2704.py);
* every type and every service operation of the example corpus, and every
  `response_schema` the reference compiler binds there.

The Python modules stay as the reference until the reference is deleted.
"""

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402
from revl import decode_grammar as dg  # noqa: E402
from revl import tool_schema as tsch  # noqa: E402
from revl import type_schema as ts  # noqa: E402


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GRAMMAR_TESTS = _load("selfhost_schema_dg513", ROOT / "tests" / "test_decode_grammar_513.py")
_TOOL_TESTS = _load("selfhost_schema_ts2704", ROOT / "tests" / "test_tool_schema_2704.py")


class _Ok:
    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value


class _Err:
    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value


@pytest.fixture(scope="module")
def sh():
    """Compile selfhost/schema.rvl, emit python, exec it. `Ok`/`Err` come from
    a stub `runtime`; nothing else of the runtime is reached."""
    ir = compile_files([str(ROOT / "selfhost" / "schema.rvl")])
    emit = _load("pyemit_selfhost_schema", ROOT / "backends" / "python" / "emit.py")
    stub = types.ModuleType("runtime")
    stub.Ok, stub.Err = _Ok, _Err
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(emit.emit(ir), "selfhost_schema.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


def _d(v) -> str:
    return json.dumps(v)


def _ref(fn, *args, **kw):
    """The reference's answer as ("ok", value) or ("err", message)."""
    try:
        return ("ok", _d(fn(*args, **kw)))
    except (dg.GrammarDerivationError, tsch.ToolSchemaError) as exc:
        return ("err", str(exc))


def _port(result):
    if isinstance(result, _Ok):
        return ("ok", _d(result.value))
    assert isinstance(result, _Err), result
    return ("err", result.value)


def _check_type(sh, t, table):
    """Every type_schema / decode_grammar entry point on one surface type."""
    for validated in (True, False):
        ref_schema = ts.json_schema_for(t, table, validated=validated)
        port_schema = sh["json_schema_for"](t, table, validated)
        assert _d(port_schema) == _d(ref_schema), (t, validated)
        assert sh["has_revl_stub"](port_schema) == ts.has_revl_stub(ref_schema), t
        assert _port(sh["gbnf_from_schema"](port_schema)) == _ref(dg.gbnf_from_schema, ref_schema), t
        assert _d(sh["json_schema_grammar_for"](port_schema)) == _d(dg.json_schema_grammar_for(ref_schema)), t
        assert sh["schema_digest"](port_schema) == dg.schema_digest(ref_schema), t
    assert sh["admits_json_null"](t) == ts.admits_json_null(t), t
    assert sh["fully_expressible"](t, table) == ts.fully_expressible(t, table), t
    assert sh["expressibility_reason"](t, table) == ts.expressibility_reason(t, table), t
    assert sh["grammar_refusal_reason"](t, table) == dg.grammar_refusal_reason(t, table), t
    if ts.fully_expressible(t, table):
        schema = ts.json_schema_for(t, table, validated=True)
        assert _port(sh["decode_grammar_for"](schema)) == _ref(dg.decode_grammar_for, schema), t


def test_sweep_pool_matches_reference(sh):
    """The 1500+ constructed types of test_decode_grammar_513.py's sweep."""
    pool = _GRAMMAR_TESTS._sweep_pool()
    table = _GRAMMAR_TESTS._SWEEP_TYPES
    assert len(pool) > 1500
    for t in pool:
        _check_type(sh, t, table)


def test_flagship_and_named_inputs_match_reference(sh):
    flagship = _GRAMMAR_TESTS.FLAGSHIP
    recursive = {"Json": {"kind": "variant", "cases": [
        {"name": "Null", "payload": None}, {"name": "Arr", "payload": "List[Json]"}]}}
    row = {"Row": {"kind": "record", "fields": {"id": "Str", "note": "Opt[Opt[Str]]"}},
           "Wrap": {"kind": "variant", "cases": [{"name": "W", "payload": "Row"}]}}
    pair = {"Pair": {"kind": "record", "fields": {"a": "Call", "b": "Call"}},
            "Call": _GRAMMAR_TESTS.CALL}
    enum = {"Color": {"kind": "variant", "cases": [{"name": "Red"}, {"name": "Blue", "payload": None}]},
            "Empty": {"kind": "record", "fields": {}}}
    cases = [(n, flagship) for n in flagship] + [("Json", recursive), ("Row", row),
             ("Wrap", row), ("Pair", pair), ("Color", enum), ("Empty", enum)]
    cases += [(t, {}) for t in ("", "Str", "Opt[Opt[Str]]", "Opt[Unit]", "List[Opt[Int]]",
                                "Map[Str, Opt[Str]]", "Opt[List[Opt[Str]]]", "Map[Int, Str]",
                                "Result[Int, Str]", "Nope", "List[Int, Str]", "Map[ Str , Int ]")]
    for t, table in cases:
        _check_type(sh, t, table)


@pytest.mark.parametrize("node", [
    {"x-revlType": "Foo"}, {"oneOf": []}, {}, {"type": "widget"},
    {"nullable": True}, {"type": "array"}, {"type": "object"},
])
def test_renderer_refusals_match_reference(sh, node):
    got = _port(sh["gbnf_from_schema"](node))
    assert got[0] == "err"
    assert got == _ref(dg.gbnf_from_schema, node)


def _corpus_irs():
    out = []
    paths = sorted((ROOT / "examples").rglob("*.rvl")) + sorted((ROOT / "tests" / "fixtures").glob("*.rvl"))
    for path in paths:
        try:
            out.append((path.name, compile_files([str(path)])))
        except Exception:  # noqa: BLE001 - a file the reference refuses has no IR to compare
            continue
    for name in ("PLAIN", "MAIL", "RECORD_ARG", "BARE"):
        out.append((name, compile_source(getattr(_TOOL_TESTS, name), "tool.rvl")))
    return out


@pytest.fixture(scope="module")
def corpus():
    return _corpus_irs()


def test_corpus_types_operations_and_responses_match_reference(sh, corpus):
    irs = corpus
    n_types = n_ops = n_responses = 0
    for name, ir in irs:
        table = ir.get("types") or {}
        for t in table:
            _check_type(sh, t, table)
            n_types += 1
        for sname, svc in (ir.get("services") or {}).items():
            for mname, spec in (svc.get("methods") or {}).items():
                assert _port(sh["tool_contract"](ir, sname, mname)) == \
                    _ref(tsch.tool_contract, ir, sname, mname), (name, sname, mname)
                n_ops += 1
                for p in spec.get("params") or []:
                    _check_type(sh, p.get("type"), table)
                if "response_schema" in spec:
                    schema = spec["response_schema"]
                    got = _port(sh["decode_grammar_for"](schema))
                    assert got == ("ok", _d(spec["response_grammar"])), (name, mname)
                    n_responses += 1
    assert n_types > 50 and n_ops > 200 and n_responses > 0, (n_types, n_ops, n_responses)


@pytest.mark.parametrize("svc,op", [("Files", "write"), ("Nope", "read"), ("Files", "read")])
def test_tool_contract_errors_match_reference(sh, svc, op):
    ir = compile_source(_TOOL_TESTS.PLAIN, "tool.rvl")
    assert _port(sh["tool_contract"](ir, svc, op)) == _ref(tsch.tool_contract, ir, svc, op)
    assert _port(sh["argument_schema"](ir, svc, op)) == _ref(tsch.argument_schema, ir, svc, op)
    empty = {"services": {"S": {}}}
    assert _port(sh["tool_contract"](empty, "S", op)) == _ref(tsch.tool_contract, empty, "S", op)
    assert _port(sh["tool_contract"]({}, svc, op)) == _ref(tsch.tool_contract, {}, svc, op)


def test_inexpressible_argument_refusal_matches_reference(sh, corpus):
    src = "service Files {\n  fn read(path: Opt[Unit], mode: Result[Int, Str]) -> Bool\n}\n"
    try:
        ir = compile_source(src, "tool.rvl")
    except Exception:  # noqa: BLE001
        ir = {"types": {}, "services": {"Files": {"methods": {"read": {"params": [
            {"name": "path", "type": "Opt[Unit]"}, {"name": "mode", "type": "Int"}]}}}}}
    got = _port(sh["argument_schema"](ir, "Files", "read"))
    assert got[0] == "err"
    assert got == _ref(tsch.argument_schema, ir, "Files", "read")
    mail = dict(corpus)["MAIL"]
    cap = sh["operation_capabilities"](mail, "Mail", "send")
    assert _port(cap) == ("ok", _d(tsch.operation_capabilities(mail, "Mail", "send")))
