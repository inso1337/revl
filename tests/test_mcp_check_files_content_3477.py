"""`revl_check` over several in-memory files compiled together (issue #3477).

`source` is one file, `files` are read from disk and `modules` are only
consulted for `use`. Two files that share one namespace without `use`, as
`revl compile a.rvl b.rvl` compiles them, could not be checked without
writing them to disk. `files_content` is the in-memory text for entries of
`files`: `files` keeps the names and the order, and every entry with text in
the map is compiled from it, never from disk, through the one compiler door.

The session's `load` is replaced by a recorder, so nothing here needs the
cordis-py runtime and nothing that is admitted is booted or run.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_files  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.mcp import server  # noqa: E402
from revl.mcp.persist import build_snapshot  # noqa: E402

A = ("service Clock { fn now() -> Int }\n"
     "pub fn base() -> Int { return 7 }\n"
     "component OneClock provides one: Clock {\n"
     "  provide one { fn now() = base() }\n"
     "}\n")
# calls `base` from a.rvl with no `use`: the two files are one namespace
B = ("component TwoClock provides two: Clock {\n"
     "  provide two { fn now() = base() + 1 }\n"
     "}\n")
BROKEN = "this is not revl at all\n"
OTHER_BROKEN = "component {\n"
HOST = ("pub extern pure fn boom() -> Int = @py { return 7 }\n"
        "component Boom provides boom: Clock {\n"
        "  provide boom { fn now() = boom() }\n"
        "}\n")


@pytest.fixture(autouse=True)
def fresh_server(tmp_path, monkeypatch):
    """A closed-by-default server rooted at `tmp_path/root`, with the process
    cwd there too (test 9 moves it), whose session records what it loads."""
    from revl.mcp.session import Session

    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.chdir(root)
    before = server.AUTHORING
    session = Session()
    loaded: list = []

    def record_load(ir, config=None, **kwargs):
        loaded.append((ir, kwargs))
        return {"loaded": True}

    monkeypatch.setattr(session, "load", record_load)
    monkeypatch.setattr(server, "SESSION", session)
    server.set_runtime_available(True)
    server.set_authoring_trust(host_code=False, granted=None, providers=None,
                               roots=(str(root),))
    session.recorded_loads = loaded
    yield root
    server.AUTHORING = before
    server.set_runtime_available(None)


def _call(name: str, arguments: dict) -> dict:
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": name, "arguments": arguments}})
    return response["result"]["structuredContent"]


def _messages(payload: dict) -> str:
    return " ".join(d.get("message", "") for d in payload.get("diagnostics") or [])


def _components(payload: dict) -> list:
    return sorted(c["name"] for c in payload.get("components") or [])


def _pair(a: str = A, b: str = B) -> dict:
    return {"files": ["a.rvl", "b.rvl"],
            "files_content": {"a.rvl": a, "b.rvl": b}}


# 1. the two files compile together, from memory
def test_two_in_memory_files_compile_as_one_program(fresh_server):
    out = _call("revl_check", _pair())
    assert out.get("category") != "usage", out
    assert "unknown argument" not in _messages(out), (
        "on base `files_content` is refused as an undeclared argument: "
        + _messages(out))
    assert out["ok"] is True, out
    assert _components(out) == ["OneClock", "TwoClock"]
    assert not list(fresh_server.iterdir()), "nothing was written to disk"


def test_files_content_is_a_declared_argument_of_every_candidate_verb():
    for tool in server.TOOLS:
        properties = (tool.get("inputSchema") or {}).get("properties") or {}
        if "modules" in properties and "files" in properties \
                and tool["name"] in {"revl_check", "revl_plan", "revl_admit",
                                     "revl_load", "revl_swap", "revl_gauntlet"}:
            assert "files_content" in properties, tool["name"]


# 2. `files` carries the order, byte for byte as `compile_files` takes it
def _normalised(text: str, *dirs: Path) -> str:
    for directory in dirs:
        text = text.replace(str(directory) + os.sep, "")
    return text


def test_files_order_is_the_compile_order(fresh_server, tmp_path):
    first = "pub fn dup() -> Int { return 1 }\n"
    second = "pub fn dup() -> Int { return 2 }\n"
    disk = tmp_path / "disk"
    disk.mkdir()
    (disk / "a.rvl").write_text(first, encoding="utf-8")
    (disk / "b.rvl").write_text(second, encoding="utf-8")
    for order in (["a.rvl", "b.rvl"], ["b.rvl", "a.rvl"]):
        with pytest.raises(RevlError) as expected:
            compile_files([str(disk / name) for name in order])
        out = _call("revl_check", {"files": list(order),
                                   "files_content": {"a.rvl": first,
                                                     "b.rvl": second}})
        assert out["ok"] is False, out
        (diagnostic,) = [d for d in out["diagnostics"]
                         if d.get("severity") == "error"][:1]
        assert _normalised(diagnostic["message"], fresh_server) == \
            _normalised(expected.value.message, disk), order
        assert os.path.basename(diagnostic.get("file") or "") == \
            os.path.basename(expected.value.filename), order


# 3. an in-memory entry is never read from disk
def test_the_in_memory_text_shadows_the_file_on_disk(fresh_server):
    (fresh_server / "a.rvl").write_text(BROKEN, encoding="utf-8")
    out = _call("revl_check", _pair())
    assert out["ok"] is True, out
    assert _components(out) == ["OneClock", "TwoClock"]


def test_an_entry_without_text_is_still_read_from_disk(fresh_server):
    (fresh_server / "b.rvl").write_text(B, encoding="utf-8")
    out = _call("revl_check", {"files": ["a.rvl", "b.rvl"],
                               "files_content": {"a.rvl": A}})
    assert out["ok"] is True, out
    assert _components(out) == ["OneClock", "TwoClock"]


# 4. the path jail holds whether or not the text is in memory
@pytest.mark.parametrize("escape", ["../escape.rvl", "/etc/escape.rvl"])
def test_an_entry_outside_the_root_is_refused_by_the_jail(fresh_server, escape):
    out = _call("revl_check", {"files": ["a.rvl", escape],
                               "files_content": {"a.rvl": A, escape: B}})
    assert out["ok"] is False, out
    assert "outside the operator-sanctioned root" in _messages(out), out
    assert f"`{escape}`" in _messages(out)
    assert out["diagnostics"][0]["category"] == "admission"


def test_a_key_that_symlinks_out_of_the_root_is_refused(fresh_server, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.rvl").write_text(B, encoding="utf-8")
    (fresh_server / "link.rvl").symlink_to(outside / "x.rvl")
    out = _call("revl_check", {"files": ["a.rvl", "link.rvl"],
                               "files_content": {"a.rvl": A, "link.rvl": B}})
    assert out["ok"] is False, out
    assert "outside the operator-sanctioned root" in _messages(out), out
    assert "`link.rvl`" in _messages(out)


# 5. the usage refusals, and the combinations
def test_files_content_without_files_is_a_usage_refusal():
    out = _call("revl_check", {"files_content": {"a.rvl": A}})
    assert out["ok"] is False
    assert out["refusal"]["code"] == "FILES_CONTENT_WITHOUT_FILES", out
    assert out["refusal"]["category"] == "usage"
    assert out["diagnostics"][0]["plain"].startswith("`files_content` gives")


def test_a_key_not_in_files_is_a_usage_refusal_naming_it():
    out = _call("revl_check", {"files": ["a.rvl"],
                               "files_content": {"a.rvl": A, "b.rvl": B}})
    assert out["ok"] is False
    assert out["refusal"]["code"] == "FILES_CONTENT_KEY_NOT_IN_FILES", out
    assert "b.rvl" in out["refusal"]["message"]
    assert "b.rvl" in out["refusal"]["plain"]


def test_source_files_and_files_content_compile_the_inline_text_first():
    out = _call("revl_check", {"source": A, "files": ["b.rvl"],
                               "files_content": {"b.rvl": B}})
    assert out["ok"] is True, out
    assert _components(out) == ["OneClock", "TwoClock"]
    dup = "pub fn base() -> Int { return 9 }\n"
    out = _call("revl_check", {"source": A, "files": ["b.rvl"],
                               "files_content": {"b.rvl": dup + B}})
    assert out["ok"] is False
    assert os.path.basename(out["diagnostics"][0].get("file") or "") == "b.rvl"


@pytest.mark.parametrize("verb", ["revl_load", "revl_admit", "revl_swap",
                                  "revl_ship"])
def test_source_with_files_is_refused_where_the_result_is_kept(verb):
    """A kept composition is replayed (snapshot restore, WAL recovery, the edit
    loop) from `source` or from `files`; until those replay both, a verb that
    keeps its result takes one form. The check verbs still take both."""
    candidate = {"source": A, "files": ["b.rvl"],
                 "files_content": {"b.rvl": B}}
    out = _call(verb, dict(candidate))
    assert out["ok"] is False, out
    assert out["refusal"]["code"] == "SOURCE_WITH_FILES_NOT_HELD", out
    assert out["refusal"]["category"] == "usage"
    assert out["refusal"]["plain"].startswith("`source` and `files` together")
    assert server.SESSION.recorded_loads == []
    for check_verb in ("revl_check", "revl_plan"):
        checked = _call(check_verb, dict(candidate))
        assert checked.get("refusal", {}).get("code") != \
            "SOURCE_WITH_FILES_NOT_HELD", (check_verb, checked)
    assert _components(_call("revl_check", dict(candidate))) == \
        ["OneClock", "TwoClock"]


@pytest.mark.parametrize("verb, intent", [
    ("revl_edit", {"edits": [{"find": "return 7", "replace": "return 8"}]}),
    ("revl_change", {"withdraw": {"component": "OneClock"}}),
    ("revl_change", {"withdraw": {"component": "OneClock"}, "commit": True}),
])
def test_an_edit_that_loads_first_takes_the_one_form_rule_too(verb, intent):
    """On an empty session these verbs load the carried candidate first,
    through the load handler, so the load half refuses the pair the way
    `revl_load` does and nothing is loaded."""
    out = _call(verb, {"source": A, "files": ["b.rvl"], **intent})
    assert out["ok"] is False, out
    assert out["refusal"]["code"] == "SOURCE_WITH_FILES_NOT_HELD", out
    assert f"`{verb}`" in out["refusal"]["message"]
    assert server.SESSION.recorded_loads == []


OPERATOR_HOST = ("service Ops { fn tick() -> Int }\n"
                 "extern pure fn tock() -> Int = @py { return 1 }\n"
                 "component OpsHost provides ops: Ops {\n"
                 "  provide ops { fn tick() = tock() }\n"
                 "}\n")


def test_an_operator_file_beside_inline_source_stays_the_operators(
        fresh_server):
    """The operator's own `files` entry compiles unprofiled beside inline
    `source`, as it does alone: only the text sent over the transport carries
    the authoring profile."""
    (fresh_server / "ops.rvl").write_text(OPERATOR_HOST, encoding="utf-8")
    alone = _call("revl_check", {"files": ["ops.rvl"]})
    assert alone["ok"] is True, alone
    out = _call("revl_check", {"source": A, "files": ["ops.rvl"]})
    assert out["ok"] is True, out
    assert _components(out) == ["OneClock", "OpsHost"]
    sent = _call("revl_check", {"source": A + OPERATOR_HOST.replace(
        "Ops", "Sent").replace("tock", "tick2")})
    assert sent["ok"] is False, "the same host body sent inline is refused"


def test_files_content_with_modules_resolves_a_use_from_modules():
    lib = "pub fn base() -> Int { return 7 }\n"
    main = ('use "lib.rvl" { base }\n'
            "service Clock { fn now() -> Int }\n"
            "component OneClock provides one: Clock {\n"
            "  provide one { fn now() = base() }\n"
            "}\n")
    out = _call("revl_check", {"files": ["main.rvl"],
                               "files_content": {"main.rvl": main},
                               "modules": {"lib.rvl": lib}})
    assert out["ok"] is True, out
    assert _components(out) == ["OneClock"]


# 6. load, snapshot shape, restore
def test_a_load_holds_the_sent_text_and_restores_from_it(fresh_server):
    out = _call("revl_load", _pair())
    assert out.get("ok") is not False, out
    ((loaded_ir, kwargs),) = server.SESSION.recorded_loads
    origin = kwargs.get("origin") or {}
    a, b = str(fresh_server / "a.rvl"), str(fresh_server / "b.rvl")
    assert origin["files"] == [a, b]
    assert origin["files_content"] == {a: A, b: B}
    assert not list(fresh_server.iterdir()), "nothing was written to disk"
    # the document `revl_snapshot` writes, from the inputs the load recorded
    snapshot = build_snapshot(loaded_ir, origin, {})
    assert snapshot["sources"]["files"] == [a, b]
    assert snapshot["sources"]["files_content"] == {a: A, b: B}
    restored = _call("revl_restore", {"snapshot": snapshot})
    assert restored.get("ok") is True, restored
    restored_ir = server.SESSION.recorded_loads[-1][0]
    assert json.dumps(restored_ir, sort_keys=True) == \
        json.dumps(loaded_ir, sort_keys=True)


# 7. the walkers classify the new argument: host code is refused before dispatch
def test_an_extern_in_files_content_is_refused_like_inline_source():
    out = _call("revl_check", {"files": ["a.rvl", "b.rvl"],
                               "files_content": {"a.rvl": A, "b.rvl": HOST}})
    inline = _call("revl_check", {"source": A + HOST})
    assert out["ok"] is False, out
    assert out.get("authoringTrust") == "untrusted", out
    assert "forbids new `extern`" in _messages(out), out
    assert "G8" in json.dumps(out["diagnostics"])
    assert inline.get("authoringTrust") == out.get("authoringTrust")
    assert "forbids new `extern`" in _messages(inline)


def test_the_compile_door_itself_refuses_files_content_host_code(monkeypatch):
    """With the structural sweep out of the way, the compile carries the
    authoring profile because the text arrived over the transport."""
    monkeypatch.setattr(server, "_authoring_refusal", lambda _arguments: None)
    out = _call("revl_check", {"files": ["a.rvl", "b.rvl"],
                               "files_content": {"a.rvl": A, "b.rvl": HOST}})
    assert out["ok"] is False, out
    assert "G8" in json.dumps(out["diagnostics"]), out


# 8. the two-compile shape with an operator provider
PROVIDER = ("service Ops { fn tick() -> Int }\n"
            "component OpsProvider provides ops: Ops {\n"
            "  provide ops { fn tick() = 1 }\n"
            "}\n")


def test_files_content_with_its_own_module_compiles_in_both_arms(fresh_server):
    (fresh_server / "prov.rvl").write_text(PROVIDER, encoding="utf-8")
    server.set_authoring_trust(host_code=False, granted=None,
                               providers={str(fresh_server / "prov.rvl"):
                                          PROVIDER},
                               roots=(str(fresh_server),))
    lib = "pub fn seven() -> Int { return 7 }\n"
    main = ('use "lib.rvl" { seven }\n'
            "service Clock { fn now() -> Int }\n"
            "component OneClock provides one: Clock {\n"
            "  provide one { fn now() = seven() }\n"
            "}\n")
    out = _call("revl_check", {"files": ["main.rvl"],
                               "files_content": {"main.rvl": main},
                               "modules": {"lib.rvl": lib}})
    assert out["ok"] is True, out
    assert _components(out) == ["OneClock", "OpsProvider"]


# 9. keys resolve against the sanctioned root, never the process cwd
def test_keys_resolve_against_the_root_not_the_cwd(fresh_server, tmp_path,
                                                   monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.rvl").write_text(OTHER_BROKEN, encoding="utf-8")
    (elsewhere / "b.rvl").write_text(OTHER_BROKEN, encoding="utf-8")
    (fresh_server / "a.rvl").write_text(BROKEN, encoding="utf-8")
    (fresh_server / "b.rvl").write_text(B, encoding="utf-8")
    monkeypatch.chdir(elsewhere)

    out = _call("revl_check", _pair())
    assert out["ok"] is True, out

    out = _call("revl_check", _pair(b=B + "component {\n"))
    assert out["ok"] is False
    named = out["diagnostics"][0].get("file") or ""
    assert os.path.realpath(os.path.join(elsewhere, named)) == \
        os.path.realpath(fresh_server / "b.rvl"), out

    out = _call("revl_check", {"files": ["a.rvl", "b.rvl"],
                               "files_content": {"a.rvl": A}})
    assert out["ok"] is True, ("b.rvl is read from the root, never the cwd: "
                               + json.dumps(out)[:400])


# 10. D6: the two refusals answer `revl explain`
@pytest.mark.parametrize("code", ["FILES_CONTENT_WITHOUT_FILES",
                                  "FILES_CONTENT_KEY_NOT_IN_FILES",
                                  "SOURCE_WITH_FILES_NOT_HELD"])
def test_revl_explain_answers_the_refusal_codes(code):
    revl = Path(sys.executable).with_name("revl")
    done = subprocess.run([str(revl), "explain", code], capture_output=True,
                          text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert re.search(r"files_content|`files`", done.stdout), done.stdout
