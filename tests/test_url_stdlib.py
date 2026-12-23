"""stdlib/url.rvl (issue #4039): `url_split` names the host a client connects to.

The answers themselves are in tests/fixtures/stdlib_url_table.rvl, whose `test`
blocks hold every tier to the same answers. This file runs them on each tier,
and holds the hosts of the same table against two URL readers that HTTP clients
use: Python's `urllib.parse.urlsplit` (RFC 3986) and node's `URL` (WHATWG).

  * Where `url_split` answers `Ok`, both readers must name that host. For the
    rows in `MAY_REFUSE` a reader may refuse the URL instead, and must never
    name another host.
  * Where it answers `Err` and a reader still names a host, the row is listed in
    `REFUSED` with what each reader says, so a new disagreement is seen here.
"""

from __future__ import annotations

import ipaddress
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from _backend_import import backend_emitter  # noqa: E402
from revl import compile_files  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

TABLE = ROOT / "tests" / "fixtures" / "stdlib_url_table.rvl"

#: Accepted by `url_split`, and refused by some versions of a reader.
MAY_REFUSE = {
    # not valid punycode: node 22 and 25 refuse the URL, node 26 reads `xn--a`
    "http://xn--a/",
}

#: Refused by `url_split` although a client reads a host: (Python's, node's).
REFUSED = {
    # the two clients connect to different hosts
    "http://ok.example\\@evil.test/": ("evil.test", "ok.example"),
    "http://evil.test\\@ok.example/": ("ok.example", "evil.test"),
    "http://ok.example\\evil": ("ok.example\\evil", "ok.example"),
    "http://\\ok.example/": ("\\ok.example", "ok.example"),
    "http://ok.example ": ("ok.example ", "ok.example"),
    "http://ok.example\x01": ("ok.example\x01", "ok.example"),
    "http://ok%2eexample/": ("ok%2eexample", "ok.example"),
    "http://\u00e9.example/": ("\u00e9.example", "xn--9ca.example"),
    "http://\uff4fk.example/": ("\uff4fk.example", "ok.example"),
    "http://ok\u3002example/": ("ok\u3002example", "ok.example"),
    "http://127.1/": ("127.1", "127.0.0.1"),
    "http://0x7f.1/": ("0x7f.1", "127.0.0.1"),
    "http://0X7F000001/": ("0x7f000001", "127.0.0.1"),
    "http://2130706433/": ("2130706433", "127.0.0.1"),
    "http://0177.0.0.1/": ("0177.0.0.1", "127.0.0.1"),
    "http://127.0.0.1./": ("127.0.0.1.", "127.0.0.1"),
    # only node reads a host
    "http:ok.example/": (None, "ok.example"),
    "http:/ok.example/": (None, "ok.example"),
    "http:///ok.example/": (None, "ok.example"),
    "http:\\\\ok.example/": (None, "ok.example"),
    "http://[::1]@ok.example/": (None, "ok.example"),
    "http://[@ok.example/": (None, "ok.example"),
    "http://]@ok.example/": (None, "ok.example"),
    "http://\uff20@ok.example/": (None, "ok.example"),
    # only Python reads a host
    "//ok.example/": ("ok.example", None),
    "file://localhost/etc/hosts": ("localhost", None),
    "http://o k/": ("o k", None),
    "http://ok\x7f.example/": ("ok\x7f.example", None),
    "http://ok.example%00/": ("ok.example%00", None),
    "http://256.0.0.1/": ("256.0.0.1", None),
    "http://1.2.3.4.5/": ("1.2.3.4.5", None),
    "http://a.1/": ("a.1", None),
    "http://a.0x/": ("a.0x", None),
    "http://[fe80::1%25en0]/": ("fe80::1%25en0", None),
    "http://[fe80::1%en0]/": ("fe80::1%en0", None),
    "http://[v1.x]/": ("v1.x", None),
    # both read one host, and url_split is stricter: the path differs, the name
    # is not one a resolver can look up, or the userinfo is not ASCII
    "http://ok.example/a\\b": ("ok.example", "ok.example"),
    "http://ok.example/a\x01b": ("ok.example", "ok.example"),
    "http://./": (".", "."),
    "http://ok..example/": ("ok..example", "ok..example"),
    "http://ok.example../": ("ok.example..", "ok.example.."),
    "http://\u00e9@ok.example/": ("ok.example", "ok.example"),
    "http://a.example,b.example/": ("a.example,b.example",
                                    "a.example,b.example"),
}


@pytest.fixture(scope="module")
def ir():
    return compile_files([str(TABLE)])


@pytest.fixture(scope="module")
def rows(ir):
    """The table as `(url, host or None)`, computed by the py tier."""
    class Ok:
        def __init__(self, value):
            self.value = value

    class Err:
        def __init__(self, value):
            self.value = value

    stub = types.ModuleType("runtime")
    stub.Ok, stub.Err = Ok, Err
    stub.__getattr__ = lambda name: (lambda *a, **k: None)
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        ns: dict = {}
        exec(compile(backend_emitter("python").emit(ir), "url_table.py", "exec"), ns)
    finally:
        if previous is None:
            del sys.modules["runtime"]
        else:
            sys.modules["runtime"] = previous
    out = []
    for row in ns["table"]():
        got = ns["answer"](row["url"])
        assert got == row["want"], row["url"]
        # a "|" in the userinfo would move the columns; the table has none
        out.append((row["url"], None if got[0] == "!" else got.split("|")[2]))
    return out


def _plain(host: str | None) -> str | None:
    """One spelling for a host: lower case, IPv6 bracketed in its short form."""
    if not host:
        return None
    host = host.lower()
    bare = host.strip("[]")
    if ":" in bare and "%" not in bare:
        return f"[{ipaddress.ip_address(bare).compressed}]"
    return host


def _same(a: str | None, b: str | None) -> bool:
    if a and b and a.startswith("[") and b.startswith("["):
        # `[::ffff:127.0.0.1]` and `[::ffff:7f00:1]` are one address
        return ipaddress.ip_address(a[1:-1]) == ipaddress.ip_address(b[1:-1])
    return a == b


def _python_host(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        parts.port  # an unreadable port raises here, before any connection
        return _plain(parts.hostname)
    except ValueError:
        return None


@pytest.fixture(scope="module")
def node_hosts(rows):
    node = shutil.which("node")
    if node is None:
        pytest.skip("no node on PATH")
    script = (
        "const urls = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "console.log(JSON.stringify(urls.map((u) => {"
        "try { return new URL(u).hostname } catch { return null } })))")
    done = subprocess.run([node, "-e", script], text=True, check=True,
                          input=json.dumps([url for url, _ in rows]),
                          capture_output=True)
    return [_plain(host) for host in json.loads(done.stdout)]


def test_the_module_is_pure_revl(ir):
    assert ir.get("externs", []) == []


@pytest.mark.parametrize("tier", ["py", "ts", "go", "rust", "java", "wasm"])
def test_the_table_passes_on_every_tier(ir, tier):
    status, message = RUNNERS[tier](ir)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier} failed: {message}"


def test_every_accepted_host_is_the_one_both_clients_read(rows, node_hosts):
    accepted = [(url, host, node) for (url, host), node
                in zip(rows, node_hosts) if host is not None]
    assert len(accepted) > 40
    assert MAY_REFUSE <= {url for url, _, _ in accepted}
    differ = {}
    for url, host, node_host in accepted:
        for client, read in (("python", _python_host(url)),
                             ("node", node_host)):
            if read is None and url in MAY_REFUSE:
                continue
            if not _same(read, host):
                differ[url, client] = (host, read)
    assert differ == {}


def test_every_refusal_a_client_would_still_connect_for_is_listed(
        rows, node_hosts):
    refused = {url: (_python_host(url), node) for (url, host), node
               in zip(rows, node_hosts)
               if host is None and (_python_host(url) or node)}
    assert refused == REFUSED
