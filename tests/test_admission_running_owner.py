"""Admission checks an untrusted author's replacement of a provider against
the running owner of that provision.

A candidate component whose name matches a running one replaces it, and
`replacing=` withdraws further running components in the same admission. The
compile decides whether the author may stand where the running provider stood:
an author who may declare no host code does not replace a provider that
reaches host code, and an author bounded by a granted set replaces no running
provider. The refusal is the one the per-turn admit door gives (G2, kind
`replace`), and it is given by the compile, so every door that admits against
a running composition answers the same way. A trusted author's replacement by
name is how a swap works and is unchanged.
"""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))
_BACKEND = _ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from revl import AdmissionProfile, compile_files, compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.plain import plain  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="a swap boots a composition and needs the cordis-py runtime: "
           "install it with `sh backends/python/setup.sh`")

_FS = "service Fs { fn read(p: Str) -> Str }\n"
_AUDIT = "service Audit { fn look(p: Str) -> Str }\n"
_LOG = "service Log { fn note(s: Str) -> Str }\n"
_KV = "service Kv { fn get(k: Str) -> Str }\n"

_HOST_PROVIDER = (
    "extern pure fn host_read(p: Str) -> Str = @py {\n"
    "    return 'host:' + p\n"
    "}\n"
    "component FsProvider provides fs: Fs {\n"
    "  provide fs { fn read(p) = host_read(p) }\n"
    "}\n"
)
_AUDITOR = (
    "component Auditor requires fs: Fs provides audit: Audit {\n"
    "  provide audit { fn look(p) = fs.read(p) }\n"
    "}\n"
)
_PLAIN = (
    "component Plain provides log: Log {\n"
    "  provide log { fn note(s) = s }\n"
    "}\n"
)
# the running composition: a provider of `fs` that reaches host code, a
# consumer of it, and a provider that reaches none
_BASE = _FS + _AUDIT + _LOG + _HOST_PROVIDER + _AUDITOR + _PLAIN

_KV_COMPONENT = (
    "component Kv requires fs: Fs provides kv: Kv {\n"
    "  provide kv { fn get(k) = fs.read(k) }\n"
    "}\n"
)


def _fs_provider(name: str) -> str:
    return (f"component {name} provides fs: Fs {{\n"
            f'  provide fs {{ fn read(p) = "own:" + p }}\n'
            f"}}\n")


_UNTRUSTED = AdmissionProfile.untrusted_author(["Kv"])
# the authoring door's default: every untrusted-author rule, allowlist off
_UNTRUSTED_NO_ALLOWLIST = replace(AdmissionProfile.untrusted_author(()),
                                  granted=None)


def _admit(source: str, profile, *, replacing: tuple = (), base: dict | None = None):
    return compile_source(
        source, "<candidate>.rvl",
        manifest=base if base is not None else compile_source(_BASE, "base.rvl"),
        replacing=replacing, profile=profile)


def _refusal(source: str, profile, **kwargs) -> RevlError:
    with pytest.raises(RevlError) as caught:
        _admit(source, profile, **kwargs)
    return caught.value


def _assert_replace_refusal(error: RevlError, name: str) -> None:
    assert error.code == "G2", str(error)
    assert f"would replace running component(s) {name}" in str(error), str(error)
    assert error.plain == plain("G2", "replace", name), error.plain


# --------------------------------------------------------------------------- #
# the compile
# --------------------------------------------------------------------------- #

def test_requirement_with_no_provider_of_its_own_keeps_r2():
    error = _refusal(_FS + _KV + _KV_COMPONENT, _UNTRUSTED)
    assert error.code == "R2", str(error)


def test_own_provider_under_a_new_name_keeps_the_link_refusal():
    error = _refusal(_FS + _KV + _KV_COMPONENT + _fs_provider("MyFs"), _UNTRUSTED)
    assert "provision conflict" in str(error) and "(G2)" in str(error), str(error)
    assert "would replace" not in str(error), str(error)


def test_own_provider_under_the_running_name_is_refused():
    error = _refusal(_FS + _KV + _KV_COMPONENT + _fs_provider("FsProvider"),
                     _UNTRUSTED)
    _assert_replace_refusal(error, "FsProvider")


def test_running_name_is_refused_without_a_requirement_too():
    error = _refusal(_FS + _fs_provider("FsProvider"), _UNTRUSTED)
    _assert_replace_refusal(error, "FsProvider")


def test_new_name_with_the_running_provider_withdrawn_is_refused():
    error = _refusal(_FS + _KV + _KV_COMPONENT + _fs_provider("MyFs"),
                     _UNTRUSTED, replacing=("FsProvider",))
    _assert_replace_refusal(error, "FsProvider")


def test_allowlist_off_still_refuses_a_provider_that_reaches_host_code():
    error = _refusal(_FS + _fs_provider("FsProvider"), _UNTRUSTED_NO_ALLOWLIST)
    _assert_replace_refusal(error, "FsProvider")
    error = _refusal(_FS + _fs_provider("MyFs"), _UNTRUSTED_NO_ALLOWLIST,
                     replacing=("FsProvider",))
    _assert_replace_refusal(error, "FsProvider")


def test_allowlist_off_admits_replacing_a_provider_that_reaches_no_host_code():
    document = _admit(_LOG + _PLAIN, _UNTRUSTED_NO_ALLOWLIST)
    assert [c["name"] for c in document["components"]] == ["Plain"]


def test_granted_set_refuses_replacing_any_running_provider():
    error = _refusal(_LOG + _PLAIN, _UNTRUSTED)
    _assert_replace_refusal(error, "Plain")


def test_bare_manifest_cannot_show_no_host_code_and_is_refused():
    running = compile_source(_BASE, "base.rvl")
    bare = {"manifest": running["manifest"], "services": running["services"]}
    error = _refusal(_LOG + _PLAIN, _UNTRUSTED_NO_ALLOWLIST, base=bare)
    _assert_replace_refusal(error, "Plain")


_HOST_EXTERN = _HOST_PROVIDER[:_HOST_PROVIDER.index("component")]
_SPAWNING = _FS + _HOST_EXTERN + (
    "component HostWorker provides raw: Fs {\n"
    "  provide raw { fn read(p) = host_read(p) }\n"
    "}\n"
    "component FsProvider provides fs: Fs {\n"
    "  let w = effect spawn HostWorker with { } undo w.dispose()\n"
    "  provide fs { fn read(p) = w.raw.read(p) }\n"
    "}\n"
)
_HELPER = "fn helper(p: Str) -> Str = host_read(p)\n"
_THROUGH_HELPER = _FS + _LOG + _HOST_EXTERN + _HELPER + (
    "fn tag(s: Str) -> Str = s\n"
    "component FsProvider provides fs: Fs {\n"
    "  provide fs { fn read(p) = helper(p) }\n"
    "}\n"
    "component Plain provides log: Log {\n"
    "  provide log { fn note(s) = tag(s) }\n"
    "}\n"
)


def test_provider_that_reaches_host_code_through_a_spawned_template():
    base = compile_source(_SPAWNING, "base.rvl")
    error = _refusal(_FS + _fs_provider("FsProvider"), _UNTRUSTED_NO_ALLOWLIST,
                     base=base)
    _assert_replace_refusal(error, "FsProvider")


def _edit_file(tmp_path, operator: str, edited: str, profile):
    path = str(tmp_path / "base.rvl")
    (tmp_path / "base.rvl").write_text(operator, encoding="utf-8")
    running = compile_files([path])
    return compile_files([path], manifest=running, sources={path: edited},
                         operator_sources={path: operator}, profile=profile)


def test_rewritten_helper_of_an_unchanged_host_provider_is_refused(tmp_path):
    edited = _THROUGH_HELPER.replace(
        _HELPER, 'fn helper(p: Str) -> Str = "own:" + p\n')
    assert edited != _THROUGH_HELPER
    with pytest.raises(RevlError) as caught:
        _edit_file(tmp_path, _THROUGH_HELPER, edited, _UNTRUSTED_NO_ALLOWLIST)
    _assert_replace_refusal(caught.value, "FsProvider")


def test_rewritten_helper_of_a_provider_without_host_code_is_admitted(tmp_path):
    edited = _THROUGH_HELPER.replace(
        "fn tag(s: Str) -> Str = s\n", 'fn tag(s: Str) -> Str = "t:" + s\n')
    assert edited != _THROUGH_HELPER
    document = _edit_file(tmp_path, _THROUGH_HELPER, edited,
                          _UNTRUSTED_NO_ALLOWLIST)
    assert {c["name"] for c in document["components"]} == {"FsProvider", "Plain"}


# The provider's own text is unchanged in each of these: what the name it
# calls resolves to is not.
_HOST_LIB = _HOST_EXTERN + "pub fn helper(p: Str) -> Str = host_read(p)\n"
_OTHER_LIB = 'pub fn helper(p: Str) -> Str = "other:" + p\n'
_VIA_USE = 'use "lib.rvl" { helper }\n' + _FS + (
    "component FsProvider provides fs: Fs {\n"
    "  provide fs { fn read(p) = helper(p) }\n"
    "}\n"
)
_DIRECT = _FS + _HOST_PROVIDER


def _edit_project(tmp_path, files: dict, edited: str, profile):
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    path = str(tmp_path / "base.rvl")
    running = compile_files([path])
    return compile_files([path], manifest=running, sources={path: edited},
                         operator_sources={path: files["base.rvl"]},
                         profile=profile)


@pytest.mark.parametrize("profile", [_UNTRUSTED_NO_ALLOWLIST, _UNTRUSTED],
                         ids=["allowlist-off", "granted-set"])
def test_callee_rebound_by_a_use_alias_is_refused(tmp_path, profile):
    edited = ('use "stdlib/str.rvl" { upper as host_read }\n'
              + _DIRECT.replace(_HOST_EXTERN, ""))
    with pytest.raises(RevlError) as caught:
        _edit_project(tmp_path, {"base.rvl": _DIRECT}, edited, profile)
    _assert_replace_refusal(caught.value, "FsProvider")


@pytest.mark.parametrize("profile", [_UNTRUSTED_NO_ALLOWLIST, _UNTRUSTED],
                         ids=["allowlist-off", "granted-set"])
def test_use_repointed_to_another_module_is_refused(tmp_path, profile):
    edited = _VIA_USE.replace("lib.rvl", "other.rvl")
    assert edited != _VIA_USE
    with pytest.raises(RevlError) as caught:
        _edit_project(tmp_path, {"base.rvl": _VIA_USE, "lib.rvl": _HOST_LIB,
                                 "other.rvl": _OTHER_LIB}, edited, profile)
    _assert_replace_refusal(caught.value, "FsProvider")


def test_edit_that_only_moves_the_host_provider_down_is_admitted(tmp_path):
    edited = _THROUGH_HELPER.replace(
        "fn tag(s: Str) -> Str = s\n",
        "fn tag(s: Str) -> Str {\n  let t = s\n  return t\n}\n")
    assert edited != _THROUGH_HELPER
    document = _edit_file(tmp_path, _THROUGH_HELPER, edited,
                          _UNTRUSTED_NO_ALLOWLIST)
    assert {c["name"] for c in document["components"]} == {"FsProvider", "Plain"}


# Names the lowering gives a parameter (`str` lowers to `str_`), and scopes a
# parameter can sit in. The rule compares every name a lowered declaration
# holds, a parameter's included. These hold it: they pass before this change too.
_READ = "component FsProvider provides fs: Fs {\n  provide fs { fn read(p) = %s }\n}\n"
_WORKER = ("fn g(str: Str) -> Str = str_(str)\n"
           "component Worker provides raw: Fs {\n  provide raw { fn read(p) = g(p) }\n}\n"
           "component FsProvider provides fs: Fs {\n"
           "  let w = effect spawn Worker with { } undo w.dispose()\n"
           "  provide fs { fn read(p) = w.raw.read(p) }\n}\n")


@pytest.mark.parametrize("callee, rest", [
    ("str_", "fn g(str: Str) -> Str = str_(str)\n" + _READ % "g(p)"),
    ("len_", "fn g(len: Str) -> Str = len_(len)\n" + _READ % "g(p)"),
    ("str_", "fn ap(f: (Str) -> Str, s: Str) -> Str = f(s)\n"
             + "fn g(s: Str) -> Str = ap((str) => str_(str), s)\n" + _READ % "g(p)"),
    ("str_", "fn g(str: Str) -> Str {\n  let t = str_(str)\n  return t\n}\n" + _READ % "g(p)"),
    ("str_", _WORKER),
    ("helper", "fn g(helper: Str) -> Str = helper\n" + _READ % "g(helper(p))"),
], ids=["str", "len", "arrow", "block", "template", "parameter-elsewhere"])
def test_rewritten_callee_is_compared_whatever_the_parameters(tmp_path, callee, rest):
    own = f"fn {callee}(p: Str) -> Str = host_read(p)\n"
    operator = _FS + _HOST_EXTERN + own + rest
    with pytest.raises(RevlError) as caught:
        _edit_file(tmp_path, operator, operator.replace(own, own.replace("host_read(p)", "p")),
                   _UNTRUSTED_NO_ALLOWLIST)
    assert "FsProvider" in str(caught.value) and caught.value.code == "G2"


def test_unchanged_operator_text_is_admitted_under_a_granted_set(tmp_path):
    document = _edit_file(tmp_path, _THROUGH_HELPER, _THROUGH_HELPER, _UNTRUSTED)
    assert {c["name"] for c in document["components"]} == {"FsProvider", "Plain"}


def test_trusted_author_replaces_by_name_as_before():
    candidate = _FS + _KV + _KV_COMPONENT + _fs_provider("FsProvider")
    document = _admit(candidate, None)
    assert {c["name"] for c in document["components"]} == {"Kv", "FsProvider"}
    providers = {entry["name"] for entry in document["manifest"]["components"]
                 if "fs" in entry["provides"]}
    assert providers == {"FsProvider"}
    renamed = _admit(_FS + _fs_provider("MyFs"), None, replacing=("FsProvider",))
    assert [c["name"] for c in renamed["components"]] == ["MyFs"]


def test_addition_beside_the_running_providers_is_admitted():
    extra = ("service Extra { fn hi() -> Str }\n"
             "component ExtraC provides extra: Extra {\n"
             '  provide extra { fn hi() = "hi" }\n'
             "}\n")
    document = _admit(extra, _UNTRUSTED)
    assert [c["name"] for c in document["components"]] == ["ExtraC"]


# --------------------------------------------------------------------------- #
# through the authoring door
# --------------------------------------------------------------------------- #

@pytest.fixture
def loaded(tmp_path, monkeypatch):
    from revl.mcp import server as server_mod  # noqa: PLC0415

    monkeypatch.chdir(tmp_path)
    old = server_mod.AUTHORING
    session = server_mod.SESSION
    server_mod.set_authoring_trust(roots=(str(tmp_path),))
    path = tmp_path / "base.rvl"
    path.write_text(_BASE, encoding="utf-8")
    assert _call("revl_load", {"files": [str(path)]})["ok"] is True
    yield server_mod
    if session.loaded:
        session.unload()
    session.proposals = {}
    session.pending_draft = None
    session.draft = None
    server_mod.AUTHORING = old


def _call(tool: str, arguments: dict) -> dict:
    from revl.mcp.server import handle  # noqa: PLC0415

    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


def _look() -> str:
    return _call("revl_call", {"key": "audit", "method": "look",
                               "args": ["x"]})["result"]


def _assert_door_refused(result: dict) -> None:
    assert result["ok"] is False, result
    assert result.get("admitted") is False, result
    assert result.get("swapped") is False, result
    refusal = next(d for d in result["diagnostics"]
                   if "would replace running component(s) FsProvider"
                   in d["message"])
    assert refusal.get("code") == "G2", refusal
    assert _look() == "host:x"


@needs_cordis
def test_edit_of_the_running_host_provider_is_refused(loaded):
    assert loaded.AUTHORING.profile() is not None
    assert _look() == "host:x"
    result = _call("revl_edit", {"edits": [
        {"symbol": "FsProvider", "replacement": _fs_provider("FsProvider")}]})
    _assert_door_refused(result)


@needs_cordis
def test_inline_swap_over_the_running_host_provider_is_refused(loaded):
    candidate = _FS + _AUDIT + _fs_provider("FsProvider") + _AUDITOR
    result = _call("revl_swap", {"source": candidate})
    _assert_door_refused(result)


@needs_cordis
def test_edit_of_a_provider_without_host_code_still_swaps(loaded):
    edited = _PLAIN.replace("fn note(s) = s", 'fn note(s) = "n:" + s')
    result = _call("revl_edit", {"edits": [
        {"symbol": "Plain", "replacement": edited}]})
    assert result["ok"] is True and result.get("swapped") is True, result
    assert _call("revl_call", {"key": "log", "method": "note",
                               "args": ["a"]})["result"] == "n:a"
    assert _look() == "host:x"


@needs_cordis
def test_trusted_edit_of_the_running_host_provider_still_swaps(loaded):
    loaded.set_authoring_trust(host_code=True)
    assert loaded.AUTHORING.profile() is None
    result = _call("revl_edit", {"edits": [
        {"symbol": "FsProvider", "replacement": _fs_provider("FsProvider")}]})
    assert result["ok"] is True and result.get("swapped") is True, result
    assert _look() == "own:x"


@needs_cordis
def test_edit_rebinding_the_host_providers_callee_is_refused(loaded):
    result = _call("revl_edit", {"edits": [
        {"symbol": "host_read",
         "replacement": 'use "stdlib/str.rvl" { upper as host_read }'}]})
    _assert_door_refused(result)
