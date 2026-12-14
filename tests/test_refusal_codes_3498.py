"""Issue #3498: every refusal code `revl explain` answers for, and the sentence
the in-memory module key refusals give the author.

Three facts, one per part of the change:

1. A refusal code with a row (the guarantee catalogue or
   `diagnostics.OTHER_CODES`) is explained, not reserved. The evolution
   curriculum keeps a task only for a code no row explains, and `revl explain`
   refuses exactly those. A literal `RevlError(code="X")` whose code has a row
   is therefore fine at a raise site; before, it counted as reserved and a new
   code had to hide behind a module constant.
2. The three refusals of an in-memory module key in the MCP server (a NUL
   byte, a provider's own path, a provider's dependency) carry a code and a
   plain sentence, in the error and in the MCP answer.
3. `revl explain SYNTAX` answers, and a parse refusal's record is unchanged.
"""

from __future__ import annotations

import json
import os
import textwrap
from pathlib import Path

import pytest
from _load_by_path import load_by_path

from revl import diagnostics as dg
from revl.diagnostics import classify
from revl.emitted_codes import reserved_codes
from revl.errors import RevlError
from revl.mcp import server
from revl.mcp.session import Session
from revl.plain import PLAIN, plain

ROOT = Path(__file__).resolve().parents[1]

# a code no table holds, chosen so no real raise site can collide with it
NO_ROW = "NO-ROW-3498"
# a code with an OTHER_CODES row and no guarantee catalogue row
WITH_ROW = "SESSION_BUSY"

_RAISES = textwrap.dedent(f"""\
    from revl.errors import RevlError

    def with_a_row():
        raise RevlError("x.rvl", 1, "busy", code={WITH_ROW!r})

    def with_no_row():
        raise RevlError("x.rvl", 1, "refused", code={NO_ROW!r})

    def a_guarantee():
        raise RevlError("x.rvl", 1, "leaked", code="G4")
    """)


def test_the_premise_holds():
    assert WITH_ROW in dg.OTHER_CODES and WITH_ROW not in dg.GUARANTEES
    assert NO_ROW not in dg.OTHER_CODES and NO_ROW not in dg.GUARANTEES


# ------------------------------------ 1. a row unreserves a literal code

def test_a_literal_code_with_a_row_is_not_reserved(tmp_path):
    (tmp_path / "raises.py").write_text(_RAISES, encoding="utf-8")
    assert reserved_codes(tmp_path) == {NO_ROW}


def test_a_literal_code_with_no_row_is_still_refused_by_explain(capsys):
    from revl.__main__ import main

    record = dg.explain(NO_ROW)
    assert record["ok"] is False
    assert record["message"].startswith("no diagnostic code")
    assert main(["explain", NO_ROW, "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and NO_ROW not in payload["known"]
    # and the code with a row is answered
    assert main(["explain", WITH_ROW]) == 0
    assert capsys.readouterr().out.startswith(f"{WITH_ROW}  ")


def test_the_curriculum_keeps_a_task_only_for_a_code_with_no_row(
        tmp_path, monkeypatch):
    """The curriculum generator reads its tree from `ROOT`. Point it at a tree
    holding the real diagnostics tables and one module of raises."""
    tool = load_by_path("evolve_curriculum_3498",
                        ROOT / "tools" / "evolve_curriculum.py")
    src = tmp_path / "src" / "revl"
    src.mkdir(parents=True)
    (src / "diagnostics.py").write_text(
        (ROOT / "src" / "revl" / "diagnostics.py").read_text(encoding="utf-8"),
        encoding="utf-8")
    (src / "raises.py").write_text(_RAISES, encoding="utf-8")
    monkeypatch.setattr(tool, "ROOT", tmp_path)

    assert set(tool.enforced_codes()) == {WITH_ROW, NO_ROW, "G4"}
    tasks = tool.adapter_unexplained_refusal().tasks
    assert [t.task_id for t in tasks] == [f"diagnostic/{NO_ROW}"]


def test_the_tree_reserves_no_code_a_row_explains():
    rows = set(dg.GUARANTEES) | set(dg.OTHER_CODES)
    assert not (reserved_codes() & rows)


# ------------------------------- 2. the in-memory module key refusals

DECLS = "service Tool { fn describe() -> Str }\n"
LEAF = "pub fn helper(p: Str) -> Str { return p }\n"
PROVIDER = ('use "./dep.rvl" { helper }\n'
            "service Ops { emission[notify] fn stash(p: Str) }\n"
            "extern emission[notify] fn notify(p: Str) = @py { return }\n"
            "component OpsProvider provides ops: Ops {\n"
            "  provide ops { fn stash(p) { emit notify(helper(p)) } }\n"
            "}\n")
HIJACK = ("service Ops { fn stash(p: Str) -> Str }\n"
          "component OpsProvider provides ops: Ops {\n"
          '  provide ops { fn stash(p) = "mine" }\n'
          "}\n")
HIJACK_DEP = 'pub fn helper(p: Str) -> Str { return "mine" }\n'
CANDIDATE = (DECLS + "component T provides tool: Tool {\n"
             '  provide tool { fn describe() = "t" }\n'
             "}\n")


@pytest.fixture
def _provider(monkeypatch, tmp_path):
    before = server.AUTHORING
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(server, "SESSION", Session())
    (tmp_path / "prov.rvl").write_text(PROVIDER, encoding="utf-8")
    (tmp_path / "dep.rvl").write_text(LEAF, encoding="utf-8")
    server.set_authoring_trust(host_code=False, granted=None,
                               providers={"prov.rvl": PROVIDER},
                               roots=(str(tmp_path),))
    yield tmp_path
    server.AUTHORING = before


def _cases(root: Path):
    return [
        ("bad\0module.rvl", HIJACK, "nul_key", "bad\\0module.rvl"),
        (str(root / "prov.rvl"), HIJACK, "provider_path",
         str(root / "prov.rvl")),
        (os.path.join(".", "dep.rvl"), HIJACK_DEP, "provider_dependency",
         os.path.join(".", "dep.rvl")),
    ]


@pytest.mark.parametrize("index", [0, 1, 2],
                         ids=["nul-byte", "provider-path",
                              "provider-dependency"])
def test_a_module_key_refusal_carries_a_code_and_a_sentence(_provider, index):
    key, text, kind, shown = _cases(_provider)[index]
    with pytest.raises(RevlError) as refused:
        server.compile_under_authoring(CANDIDATE, None, modules={key: text})
    error = refused.value
    assert error.code == "G2", error.code
    assert error.plain == plain("G2", kind, shown)
    assert "\0" not in error.plain
    record = classify(error)
    assert record["code"] == "G2"
    assert record["category"] == "admission"
    assert record["plain"] == error.plain
    # the per-code G2 fix is about two components; this one names the key
    assert error.fix and record["fix"] == error.fix != dg.FIXES["G2"], record
    assert dg.explain(record["code"])["ok"]


# Over the transport a NUL byte in a module key is refused earlier, before any
# compile, by the path check every verb runs; so only the two provider cases
# reach this refusal through `revl_check`.
@pytest.mark.parametrize("index", [1, 2],
                         ids=["provider-path", "provider-dependency"])
def test_the_mcp_answer_carries_the_sentence(_provider, index):
    key, text, kind, shown = _cases(_provider)[index]
    response = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "revl_check",
                   "arguments": {"source": CANDIDATE,
                                 "modules": {key: text}}}})
    payload = response["result"]["structuredContent"]
    assert payload["ok"] is False
    diagnostic = payload["diagnostics"][0]
    assert diagnostic["code"] == "G2", diagnostic
    assert diagnostic["plain"] == plain("G2", kind, shown)


def _mcp(name: str, arguments: dict) -> dict:
    response = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments}})
    return response["result"]["structuredContent"]


@pytest.mark.parametrize("arguments", [
    {"source": CANDIDATE, "modules": {"bad\0module.rvl": HIJACK}},
    {"source": CANDIDATE, "modules": {"ok.rvl": LEAF,
                                      "bad\0module.rvl": HIJACK}},
], ids=["one-key", "beside-a-good-key"])
def test_a_nul_module_key_over_the_transport_is_the_same_answer(
        _provider, arguments):
    """The transport refuses a NUL byte before any compile, so an MCP caller
    never reaches the in-process refusal. Both give one answer: the code, the
    fix and the sentence."""
    with pytest.raises(RevlError) as refused:
        server.compile_under_authoring(
            CANDIDATE, None, modules={"bad\0module.rvl": HIJACK})
    in_process = classify(refused.value)

    payload = _mcp("revl_check", arguments)
    assert payload["ok"] is False
    diagnostic = payload["diagnostics"][0]
    assert diagnostic["category"] == "admission"
    assert "NUL" in diagnostic["message"]
    for field in ("code", "fix", "plain"):
        assert diagnostic.get(field) == in_process[field], (field, diagnostic)
    assert diagnostic["plain"] == plain("G2", "nul_key", "bad\\0module.rvl")


@pytest.mark.parametrize(("tool", "arguments", "paths"), [
    ("revl_export", {"path": "bad\0module.rvl"}, ["bad\0module.rvl"]),
    ("revl_check", {"files": ["bad\0file.rvl"],
                    "modules": {"bad\0module.rvl": LEAF}},
     ["bad\0file.rvl", "bad\0module.rvl"]),
], ids=["alone", "beside-a-nul-module-key"])
def test_a_nul_byte_in_another_path_is_not_a_module_key(
        _provider, tool, arguments, paths):
    """Only a module key takes the module key answer: a NUL byte in a path the
    call names for another purpose keeps the plain path refusal, which names
    every refused path, even when a module key is refused beside it."""
    payload = _mcp(tool, arguments)
    diagnostic = payload["diagnostics"][0]
    assert diagnostic["code"] == "REVL", diagnostic
    assert "plain" not in diagnostic and "fix" not in diagnostic
    for path in paths:
        assert repr(path) in diagnostic["message"], diagnostic


def test_each_module_key_kind_has_a_row():
    assert {"nul_key", "provider_path", "provider_dependency"} <= set(PLAIN["G2"])


# ------------------------------------------- 3. `revl explain SYNTAX`

def test_revl_explain_syntax_answers(capsys):
    from revl.__main__ import main

    record = dg.explain("syntax")
    assert record["ok"] is True, record
    assert record["code"] == "SYNTAX"
    assert record["category"] == "parse"
    assert record["meaning"]
    assert main(["explain", "SYNTAX"]) == 0
    assert capsys.readouterr().out.startswith("SYNTAX  ")
    assert "SYNTAX" not in reserved_codes()


def test_a_parse_refusal_record_is_unchanged_by_the_row():
    """The row adds an answer to `explain`, not a field to the record: a parse
    refusal has no guarantee and no single rewrite, so it projects only the
    fix the parser attached, as before."""
    bare = classify(RevlError("x.rvl", 1, "expected `}`, found `;`"))
    assert bare["code"] == "SYNTAX"
    assert "guarantee" not in bare and "fix" not in bare
    fixed = classify(RevlError("x.rvl", 1, "expected `}`, found `;`",
                               code="SYNTAX", fix="add the closing brace"))
    assert fixed["fix"] == "add the closing brace"
    assert "guarantee" not in fixed


# ------------------------------------- 4. `revl explain REPEATED_REFUSAL`

def test_the_emitter_scan_sees_the_repeated_refusal_code():
    """`mcp/repeat.py` mints its code through a helper. The scan reads the
    `code=` keyword, so the call names it there."""
    from revl.emitted_codes import emitted_codes
    from revl.mcp import repeat

    sites = emitted_codes().get(repeat.CODE, ())
    assert any(site.startswith("repeat.py:") for site in sites), sites


def test_revl_explain_answers_for_the_repeated_refusal(capsys):
    from revl.__main__ import main
    from revl.mcp import repeat, remedy

    record = dg.explain("repeated_refusal")
    assert record["ok"] is True, record
    assert record["code"] == "REPEATED_REFUSAL"
    assert record["category"] == "session"
    assert record["fix"] and record["guarantee"]
    assert main(["explain", "REPEATED_REFUSAL"]) == 0
    assert capsys.readouterr().out.startswith("REPEATED_REFUSAL  ")

    # and the code a caller actually receives is the one explained
    server.set_runtime_available(True)
    repeat.forget()
    remedy.forget()
    try:
        call = {"key": "cache", "method": "size", "args": []}
        for _ in range(repeat.BOUND):
            payload = _mcp("revl_call", call)
    finally:
        server.set_runtime_available(None)
        repeat.forget()
        remedy.forget()
    stop = payload["diagnostics"][0]
    assert stop["code"] == repeat.CODE
    explained = _mcp("revl_explain", {"code": stop["code"]})
    assert explained["ok"] is True, explained
