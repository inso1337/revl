"""The stdlib URL module (stdlib/url.rvl): WHATWG-compatible URL splitting.

The stdlib had no URL parser, so every program that checks an address against
an allow-list cut the authority, userinfo, host and port by hand — and got the
edge cases differently each time. `http://evil.test@ok.example/` passed an
allow-list for `ok.example` because a hand-cut parser took the first
`@`-separated piece as the host; `:0` was read as the default port because an
absent port and port 0 were conflated.

`url_split(u)` returns the components as a typed `Url` record: userinfo is a
separate field from the host (split on the LAST `@`), the port is `Opt[Int]`
(absent vs explicit, 0 representable), and the host keeps its `[...]` brackets
for IPv6. Tab, LF and CR are stripped from the input, leading/trailing C0
controls and space are trimmed, and backslash is treated as forward slash for
special schemes (ftp, file, http, https, ws, wss) — the WHATWG rules for the
cases where HTTP clients disagree.

The module is PURE revl (no `@py`, no `@<backend>` body, no extern at all),
built on the base Str/Int surface, so it lowers on every tier the day it lands.
The py tier is executed here against the SHARED test table in
tests/data/url_split_cases.json — the same table any future ts tier reads, so
every tier sees the same host from the same input. The revl tier runs the inline
tests in stdlib/url.rvl via `revl test stdlib/url.rvl`.

Checked here:
  * the module imports through `use`, its public names reach the IR, it
    introduces NO externs, and the file is the documented public surface;
  * every case in the shared JSON table: Ok cases assert every field, Err
    cases assert the result is an Err;
  * the two motivating cases from the ticket: userinfo/host split on the last
    `@`, and port 0 representable as distinct from an absent port.
"""

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from _builtin_cases import serve_builtin_cases  # noqa: E402

MODULE = ROOT / "stdlib" / "url.rvl"
CASES = ROOT / "tests" / "data" / "url_split_cases.json"

#: a consumer that reaches every public name through one named `use`.
CONSUMER = """\
use "stdlib/url.rvl" { Url, url_split }

fn split(u: Str) -> Result[Url, Str] { return url_split(u) }
"""


@pytest.fixture(scope="module")
def consumer_ir(tmp_path_factory):
    # the module resolves relative to the importing file, so the stdlib file
    # sits beside the consumer fixture (its repo content is pinned by
    # test_module_file_is_the_documented_surface).
    d = tmp_path_factory.mktemp("url_consumer")
    (d / "stdlib").mkdir()
    (d / "stdlib" / "url.rvl").write_text(MODULE.read_text(encoding="utf-8"),
                                          encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(CONSUMER, encoding="utf-8")
    return compile_files([str(main)])


# ---------------------------------------------------------------- the module

def test_module_imports_and_functions_reach_the_ir(consumer_ir):
    names = {f["name"] for f in consumer_ir["functions"]}
    assert {"split"} <= names
    # PURE revl: no @py / @ts externs are introduced by the kit
    assert consumer_ir.get("externs", []) == []


def test_module_is_pure_revl_no_backend_body():
    text = MODULE.read_text(encoding="utf-8")
    for marker in ("= @py", "= @ts", "= @rs", "= @go", "= @java", "= @wasm",
                   "extern fn", "extern pure fn"):
        assert marker not in text, f"the module must stay pure revl, found {marker!r}"


def test_module_file_is_the_documented_surface():
    text = MODULE.read_text(encoding="utf-8")
    assert "pub type Url = {" in text
    assert "pub fn url_split(u: Str) -> Result[Url, Str]" in text


# ---------------------------------------------------------------- py tier

def _exec_python(ir: dict):
    spec = importlib.util.spec_from_file_location(
        "pyemit_url", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    # the emitted module imports the builtin sum cases from the shared runtime
    # instead of defining them itself, so the stub must serve the real Ok/Err
    # (a None placeholder breaks the lowered match).
    serve_builtin_cases(stub)
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "url.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def ns(consumer_ir):
    return _exec_python(consumer_ir)


def _ok(result):
    """The payload of an Ok, asserted to be one (Ok/Err are __slots__ tagged)."""
    assert type(result).__name__ == "Ok", f"expected Ok, got {result!r}"
    return result.value


def _err(result):
    """The error string of an Err, asserted to be one."""
    assert type(result).__name__ == "Err", f"expected Err, got {result!r}"
    return result.value


# ---------------------------------------------------------------- shared table

def _load_cases():
    with open(CASES, encoding="utf-8") as f:
        return json.load(f)["cases"]


CASES_LIST = _load_cases()
OK_CASES = [c for c in CASES_LIST if c["ok"]]
ERR_CASES = [c for c in CASES_LIST if not c["ok"]]


def _opt_fields(record, case):
    """Assert every Opt field of the parsed Url against the case table.

    The py emission lowers `Opt[Str]` to the bare value or None, and `Opt[Int]`
    to the bare int or None, so a direct equality against the JSON null/value
    is the assertion.
    """
    assert record["userinfo"] == case["userinfo"], (
        f"userinfo: expected {case['userinfo']!r}, got {record['userinfo']!r}")
    assert record["port"] == case["port"], (
        f"port: expected {case['port']!r}, got {record['port']!r}")
    assert record["query"] == case["query"], (
        f"query: expected {case['query']!r}, got {record['query']!r}")
    assert record["fragment"] == case["fragment"], (
        f"fragment: expected {case['fragment']!r}, got {record['fragment']!r}")


@pytest.mark.parametrize("case", OK_CASES, ids=[c["name"] for c in OK_CASES])
def test_shared_table_ok_cases(ns, case):
    result = ns["split"](case["input"])
    url = _ok(result)
    assert url["scheme"] == case["scheme"], (
        f"scheme: expected {case['scheme']!r}, got {url['scheme']!r}")
    assert url["host"] == case["host"], (
        f"host: expected {case['host']!r}, got {url['host']!r}")
    assert url["path"] == case["path"], (
        f"path: expected {case['path']!r}, got {url['path']!r}")
    _opt_fields(url, case)


@pytest.mark.parametrize("case", ERR_CASES, ids=[c["name"] for c in ERR_CASES])
def test_shared_table_err_cases(ns, case):
    result = ns["split"](case["input"])
    err = _err(result)
    assert isinstance(err, str) and len(err) > 0


# ---------------------------------------------------------------- ticket cases

def test_userinfo_host_split_on_last_at(ns):
    """The allow-list bypass: http://evil.test@ok.example/ must yield host
    ok.example, not evil.test."""
    url = _ok(ns["split"]("http://evil.test@ok.example/"))
    assert url["userinfo"] == "evil.test"
    assert url["host"] == "ok.example"


def test_port_zero_is_representable(ns):
    """`:0` was read as the default port because absent and 0 were conflated.
    Here port 0 is 0 (Some), distinct from None (absent)."""
    url_zero = _ok(ns["split"]("http://example.com:0/"))
    assert url_zero["port"] == 0
    url_none = _ok(ns["split"]("http://example.com/"))
    assert url_none["port"] is None


def test_tab_lf_cr_stripped(ns):
    """WHATWG strips tab, LF and CR from the input before parsing."""
    url = _ok(ns["split"]("ht\ttp://exa\nmple.com/pa\rth"))
    assert url["scheme"] == "http"
    assert url["host"] == "example.com"
    assert url["path"] == "/path"


def test_backslash_as_slash_for_special_schemes(ns):
    """WHATWG treats backslash as forward slash for special schemes."""
    url = _ok(ns["split"]("http:\\\\example.com\\path"))
    assert url["scheme"] == "http"
    assert url["host"] == "example.com"
    assert url["path"] == "/path"


def test_ipv6_host_keeps_brackets(ns):
    url = _ok(ns["split"]("http://[::1]:8080/"))
    assert url["host"] == "[::1]"
    assert url["port"] == 8080
