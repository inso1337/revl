"""The stdlib NET module - the outbound HTTPS client (the SaaS back-end plan,
section 7.2; stdlib/net.rvl, docs/capabilities.md for the capability scope).

The module is the missing provider-integration primitive: a typed HTTPS client
for JSON and application/x-www-form-urlencoded bodies, with custom headers, a
timeout, a bounded response, no redirect following, and the status, headers and
error returned AS DATA. What this suite pins:

  * the module imports through `use`, and its extern reaches the IR with the
    DESIGNED classification and destination: `emission` (a request leaves the
    system and cannot be reverted) with the argument-bound scope
    `net(host=host)` (issue #1985), so `revl audit` prints that the destination
    is the caller's `host` argument instead of an unnameable `*`;
  * py is the only tier with a body; emitting any other tier is refused at
    compile time and the refusal names `host_request` and the backend (the
    stdlib/auth.rvl per-tier pattern);
  * a real loopback HTTPS server (self-signed test certs, openssl) proves the
    wire contract: a JSON POST and a form POST arrive with the right method,
    headers and body; status and response headers come back as data; plain http,
    a host mismatch, a timeout and an oversized response are typed refusals
    before/without a wrong exchange; a redirect is returned, not followed; error
    text never carries the Authorization value;
  * the STREAMED variant (issue #3920) is proven against a streaming stand-in
    on the same loopback server: the reply is read as its chunks (one per
    server flush) under an idle bound (`stream_idle_timeout` between chunks,
    with the chunk that arrived before the silence still delivered) and a
    whole bound (`stream_deadline` mid-trickle), the whole-body byte bound is
    refused as `response_too_large`, and a connection that closes mid-body is
    `body_truncated` (bytes arrived) where one that closes before any body
    byte is `connection_closed` — two distinguishable errors, each carrying
    the bytes/chunks received before the failure;
  * the STATIC per-host reach (a trusted-module wrapper with
    `emission[net(host="127.0.0.1")]`, the documented pattern) is named on the
    `revl audit` surface, and its runtime destination check refuses another
    host before a socket opens;
  * the honest limits of this pin are pinned too: a static named reach is a
    trusted-module CONVENTION, not a compiler guarantee (a user-origin body can
    declare one with an unchecked body), and the shared engine is preloaded on
    the paths that withdraw the backend loader, so `revl run` works rather than
    only the test harness.

Every test in this file fails on the base commit for the same reason: the
module does not exist there, so the compile step cannot resolve
`stdlib/net.rvl`.
"""

from __future__ import annotations

import http.server
import json
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

from _backend_import import backend_emitter  # noqa: E402
from revl import compiler as _compiler  # noqa: E402
from revl import compile_files  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.test import run_py  # noqa: E402

STDLIB = ROOT / "stdlib" / "net.rvl"
HTTP_STDLIB = ROOT / "stdlib" / "http.rvl"

if shutil.which("openssl") is None:  # the loopback test certs need the CLI
    pytest.skip("openssl CLI not available for loopback test certificates",
                allow_module_level=True)


# ---------------------------------------------------------------------------
# a loopback HTTPS server and its recording of what actually arrived
# ---------------------------------------------------------------------------

RECORDS: list[dict] = []


def _header(headers: dict, name: str):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _reply_header(headers: list, name: str):
    for row in headers:
        if row["name"].lower() == name.lower():
            return row["value"]
    return None


_CHUNKED = [("Transfer-Encoding", "chunked")]

#: path -> (status, headers, bytes after the headers), sent as written.
RAW_REPLIES = {
    "/empty": (200, [("Content-Length", "0")], b""),
    "/no-content": (204, [], b""),
    # a 304 may declare the length of the body it does not send
    "/not-modified": (304, [("Content-Length", "40")], b""),
    "/no-length": (200, [], b"until close"),
    "/chunked": (200, _CHUNKED, b"5\r\nhello\r\n0\r\n\r\n"),
    "/chunked-cut-inside": (200, _CHUNKED, b"a\r\nhello"),
    "/chunked-cut-between": (200, _CHUNKED, b"5\r\nhello\r\n"),
    "/chunked-cut-big": (200, _CHUNKED, b"1388\r\n" + b"x" * 200),
    "/length-twice-equal": (200, [("Content-Length", "5")] * 2, b"hello"),
    "/chunked-bad-length": (200, [*_CHUNKED, ("Content-Length", "abc")],
                            b"5\r\nhello\r\n0\r\n\r\n"),
    # a complete body whose last character is incomplete
    "/bad-tail": (200, [("Content-Length", "4")], b"012\xc3"),
}

#: Content-Length values that are not one decimal length, each with a body.
BAD_LENGTHS = {
    "negative": ["-5"],
    "word": ["abc"],
    "blank": [""],
    "huge": ["9" * 5000],
    "long": ["9" * 20],
    "list": ["5, 40"],
    "conflict": ["5", "40"],
    "plus": ["+5"],
    "underscore": ["0_5"],
}
RAW_REPLIES.update({
    "/bad-length-" + name: (200, [("Content-Length", v) for v in values], b"hello")
    for name, values in BAD_LENGTHS.items()})


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - base signature
        pass

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, body: bytes, headers=()) -> None:
        try:
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # a client that timed out already hung up

    def _send_stream(self, chunks: list, gap: float = 0.12,
                     stall: float = 0.0) -> None:
        """A close-delimited event stream: each chunk is flushed the moment it
        is produced, so a client that reads as the body arrives sees the
        chunks one at a time instead of one buffered body."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for i, chunk in enumerate(chunks):
                self.wfile.write(chunk)
                self.wfile.flush()
                if i < len(chunks) - 1:
                    time.sleep(stall if stall else gap)
            if stall:
                time.sleep(stall)  # then the connection just ends
        except (BrokenPipeError, ConnectionResetError):
            pass  # a client whose idle bound fired already hung up
        self.close_connection = True

    def _send_cut(self, sent: bytes, declared: int) -> None:
        """A body the server promises (`Content-Length: declared`) but does
        not finish: the connection ends after `sent` (possibly zero) bytes."""
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(declared))
            self.send_header("Connection", "close")
            self.end_headers()
            if sent:
                self.wfile.write(sent)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _send_raw(self, status: int, headers, body: bytes = b"") -> None:
        """Exactly these headers and bytes, then the connection ends: nothing
        is added to make the response complete."""
        try:
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler spelling
        self._dispatch()

    def do_POST(self):  # noqa: N802
        self._dispatch()

    def _dispatch(self) -> None:
        body = self._read_body()
        path = self.path
        RECORDS.append({
            "method": self.command,
            "path": path,
            "headers": dict(self.headers.items()),
            "body": body,
        })
        path = path.partition("?")[0]
        if path == "/json":
            self._send(201, b'{"received":true}',
                       [("Content-Type", "application/json"),
                        ("X-Reply", "json-ok")])
        elif path == "/form":
            self._send(200, b'{"received":true}',
                       [("Content-Type", "application/json")])
        elif path == "/status":
            self._send(418, b"teapot", [("X-Reply", "teapot")])
        elif path == "/slow":
            time.sleep(0.6)
            self._send(200, b"slow")
        elif path == "/big":
            self._send(200, b"x" * 5000)
        elif path == "/redirect":
            self._send(302, b"moved", [("Location", "/target")])
        elif path == "/redirect-external":
            # a 3xx whose Location names a non-loopback host: the client must
            # return it as data and never open a second connection.
            self._send(302, b"moved", [("Location", "http://example.com/target")])
        elif path == "/target":
            self._send(200, b"reached")
        elif path == "/stream":
            self._send_stream([b"data: one\n\n", b"data: two\n\n",
                               b"data: three\n\n"])
        elif path == "/stall":
            # one chunk, then silence: an idle bound fires, a whole bound can.
            self._send_stream([b"data: first\n\n"], stall=1.0)
        elif path == "/slowstream":
            # a steady trickle: inside the idle bound, past a small whole bound.
            self._send_stream([b"tick\n"] * 6, gap=0.15)
        elif path == "/cut":
            self._send_cut(b"0123456789", declared=40)
        elif path == "/cut-empty":
            self._send_cut(b"", declared=40)
        elif path == "/cut-char":
            # the cut falls inside a two-byte character
            self._send_cut(b"012\xc3", declared=40)
        elif path == "/cut-big":
            self._send_cut(b"x" * 200, declared=5000)
        elif path in RAW_REPLIES:
            self._send_raw(*RAW_REPLIES[path])
        else:
            self._send(200, b"hello")


class _TLSServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # a timed-out client's broken pipe is not a test failure


class _PlainServer(http.server.ThreadingHTTPServer):
    """The same handler without TLS: the loopback plain-http stand-in."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class _PlainServerV6(_PlainServer):
    address_family = socket.AF_INET6


class _Plain:
    """Two plain-http loopback servers: 127.0.0.1 and, when the host has it,
    ::1 (so the IPv6 literal path is exercised end to end)."""

    def __init__(self, port: int, port6: int | None):
        self.port = port
        self.port6 = port6
        self.host = "127.0.0.1"

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def url6(self, path: str) -> str:
        assert self.port6 is not None
        return f"http://[::1]:{self.port6}{path}"


@pytest.fixture(scope="module")
def plain_loopback():
    RECORDS.clear()
    v4 = _PlainServer(("127.0.0.1", 0), _Handler)
    try:
        v6 = _PlainServerV6(("::1", 0), _Handler)
        port6 = v6.server_address[1]
    except OSError:
        v6 = None
        port6 = None  # no IPv6 loopback on this host; the ::1 test skips
    servers = [v4] + ([v6] if v6 is not None else [])
    threads = []
    for server in servers:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        threads.append(thread)
    try:
        yield _Plain(v4.server_address[1], port6)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)


class _Loopback:
    def __init__(self, port: int, ca: Path):
        self.port = port
        self.ca = ca
        self.host = "127.0.0.1"

    def url(self, path: str) -> str:
        return f"https://127.0.0.1:{self.port}{path}"


@pytest.fixture(scope="module")
def loopback(tmp_path_factory):
    from revl.placement import generate_seam_certs  # openssl CLI, test material
    certs = generate_seam_certs(tmp_path_factory.mktemp("net_certs"), ["server"])
    RECORDS.clear()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(certs["server"]["cert"], certs["server"]["key"])
    server = _TLSServer(("127.0.0.1", 0), _Handler)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield _Loopback(port, Path(certs["server"]["ca"]))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# consumers
#
# No stdlib byte-copy: `use "stdlib/net.rvl"` resolves through the compiler's
# stdlib search path to the REAL module, whose `@py` body is trusted to import
# the backends/python engine. The module file's content is pinned separately
# (test_module_file_is_the_documented_surface), so this is the same module.
# ---------------------------------------------------------------------------

def _ca_literal(path: Path) -> str:
    return json.dumps(str(path))  # a revl string literal; no quotes appear here


def _options(name: str, ca: Path, timeout_ms: int, max_bytes: int) -> str:
    return (
        f"fn {name}() -> NetOptions {{ return {{ timeout_ms: {timeout_ms}, "
        f"max_bytes: {max_bytes}, ca_file: Some({_ca_literal(ca)}) }} }}"
    )


def _live_consumer(base: str, ca: Path) -> str:
    return f'''\
use "stdlib/http.rvl" {{ Header }}
use "stdlib/net.rvl" {{
  NetField, NetError, NetOptions, NetResponse,
  get, post_json, post_form,
}}

{_options("options", ca, 2000, 1000000)}

{_options("tight_timeout", ca, 100, 1000000)}

{_options("tiny_bound", ca, 2000, 100)}

pub fn do_get(host: Str, url: Str, headers: List[Header])
    -> Result[NetResponse, NetError] {{
  return get(host, url, headers, options())
}}

pub fn do_get_with(host: Str, url: Str, headers: List[Header], opts: NetOptions)
    -> Result[NetResponse, NetError] {{
  return get(host, url, headers, opts)
}}

pub fn do_post_json(host: Str, url: Str, body: Str, headers: List[Header])
    -> Result[NetResponse, NetError] {{
  return post_json(host, url, body, headers, options())
}}

pub fn do_post_form(host: Str, url: Str, fields: List[NetField],
                    headers: List[Header])
    -> Result[NetResponse, NetError] {{
  return post_form(host, url, fields, headers, options())
}}

fn json_post_ok(host: Str, url: Str) -> Bool {{
  return match do_post_json(host, url, "123",
                            [{{ name: "X-Test", value: "one" }}]) {{
    Ok(r) => r.status == 201,
    Err(_) => false,
  }}
}}

test "a json post reaches the loopback server" {{
  assert json_post_ok("127.0.0.1", "{base}/json")
}}
'''


def _generic_audit_consumer() -> str:
    return '''\
use "stdlib/http.rvl" { Header }
use "stdlib/net.rvl" { NetError, NetOptions, NetResponse, get }

fn options() -> NetOptions {
  return { timeout_ms: 1000, max_bytes: 1000, ca_file: None }
}

// The application-level shape: the service method declares the same
// argument-bound token, with its own parameter spelled `host`.
service Ping {
  emission[net(host=host)] fn ping(host: Str, url: Str) -> Int
}

component PingClient provides ping: Ping {
  provide ping {
    fn ping(host, url) {
      let answer = emit get(host, url, [], options())
      return match answer {
        Ok(r) => r.status,
        Err(_) => 0,
      }
    }
  }
}
'''


def _compile_app(directory: Path, source: str):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "app.rvl"
    path.write_text(source, encoding="utf-8")
    return path, compile_files([str(path)])


def _exec_python(ir: dict) -> dict:
    emit = backend_emitter("python")
    namespace: dict = {}
    exec(compile(emit.emit(ir), "net_emitted.py", "exec"), namespace)
    return namespace


@pytest.fixture(scope="module")
def live(loopback, tmp_path_factory):
    directory = tmp_path_factory.mktemp("net_live")
    path, ir = _compile_app(directory, _live_consumer(loopback.url(""), loopback.ca))
    return loopback, path, ir, _exec_python(ir)


def _ok(namespace: dict, result) -> dict:
    assert isinstance(result, namespace["Ok"]), result
    return result.value


def _err(namespace: dict, result) -> dict:
    assert isinstance(result, namespace["Err"]), result
    return result.value


def _stream_consumer(base: str, ca: Path) -> str:
    """A consumer of the streamed variant (issue #3920), pointed at the same
    loopback stand-in. Its `test` blocks are the revl-level acceptance: a
    streamed reply is read as its chunks under an idle bound, and a mid-body
    close is a distinguishable error from a pre-byte close."""
    return f'''\
use "stdlib/http.rvl" {{ Header }}
use "stdlib/str.rvl" {{ str_newline }}
use "stdlib/net.rvl" {{
  NetStream, NetStreamError, NetStreamOptions,
  get_streamed, post_json_streamed,
}}

// one server-sent-events frame: the payload plus the blank line that ends it.
// (A plain "...\\n..." literal is a backslash and an n in revl, so the newline
// comes from str_newline.)
fn sse(text: Str) -> Str {{ return text + str_newline() + str_newline() }}

fn stream_opts(idle_ms: Int, whole_ms: Int, max_bytes: Int) -> NetStreamOptions {{
  return {{ idle_ms: idle_ms, whole_ms: whole_ms, max_bytes: max_bytes,
            ca_file: Some({_ca_literal(ca)}) }}
}}

pub fn stream_get(host: Str, url: Str, idle_ms: Int, whole_ms: Int,
                  max_bytes: Int) -> Result[NetStream, NetStreamError] {{
  return get_streamed(host, url, [], stream_opts(idle_ms, whole_ms, max_bytes))
}}

pub fn stream_post(host: Str, url: Str, body: Str)
    -> Result[NetStream, NetStreamError] {{
  return post_json_streamed(host, url, body, [], stream_opts(2000, 10000, 1000000))
}}

test "a streamed reply arrives as its chunks" {{
  let r = stream_get("127.0.0.1", "{base}/stream", 2000, 10000, 1000000)
  let want = [sse("data: one"), sse("data: two"), sse("data: three")]
  assert match r {{
    Ok(s) => s.chunks == want
             && s.body == sse("data: one") + sse("data: two") + sse("data: three"),
    Err(_) => false,
  }}
}}

test "the idle bound fires between chunks" {{
  let r = stream_get("127.0.0.1", "{base}/stall", 200, 10000, 1000000)
  assert match r {{
    Err(e) => e.code == "stream_idle_timeout" && e.chunks == [sse("data: first")],
    Ok(_) => false,
  }}
}}

test "a mid-body close differs from a pre-byte close" {{
  let cut = stream_get("127.0.0.1", "{base}/cut", 2000, 10000, 1000000)
  let empty = stream_get("127.0.0.1", "{base}/cut-empty", 2000, 10000, 1000000)
  assert match cut {{
    Err(e) => e.code == "body_truncated" && e.bytes == 10,
    Ok(_) => false,
  }}
  assert match empty {{
    Err(e) => e.code == "connection_closed" && e.bytes == 0,
    Ok(_) => false,
  }}
}}
'''


@pytest.fixture(scope="module")
def live_stream(loopback, tmp_path_factory):
    directory = tmp_path_factory.mktemp("net_stream")
    path, ir = _compile_app(directory, _stream_consumer(loopback.url(""), loopback.ca))
    return loopback, path, ir, _exec_python(ir)


# ---------------------------------------------------------------------------
# the loopback allowance: plain http to a LITERAL loopback host only
# ---------------------------------------------------------------------------

def _plain_consumer() -> str:
    return '''\
use "stdlib/http.rvl" { Header }
use "stdlib/net.rvl" {
  NetError, NetOptions, NetResponse,
  get, get_loopback, post_json_loopback,
}

fn options() -> NetOptions {
  return { timeout_ms: 2000, max_bytes: 1000000, ca_file: None }
}

// the allowance ON: plain http, accepted only for a literal loopback host.
pub fn local_get(host: Str, url: Str, headers: List[Header])
    -> Result[NetResponse, NetError] {
  return get_loopback(host, url, headers, options())
}

pub fn local_post_json(host: Str, url: Str, body: Str, headers: List[Header])
    -> Result[NetResponse, NetError] {
  return post_json_loopback(host, url, body, headers, options())
}

// the allowance OFF: the ordinary surface, plain http refused.
pub fn plain_get(host: Str, url: Str, headers: List[Header])
    -> Result[NetResponse, NetError] {
  return get(host, url, headers, options())
}
'''


@pytest.fixture(scope="module")
def live_plain(plain_loopback, tmp_path_factory):
    directory = tmp_path_factory.mktemp("net_plain")
    path, ir = _compile_app(directory, _plain_consumer())
    return plain_loopback, path, ir, _exec_python(ir)


def test_loopback_http_get_succeeds(live_plain):
    plain, _path, _ir, ns = live_plain
    mark = len(RECORDS)
    reply = _ok(ns, ns["local_get"]("127.0.0.1", plain.url("/status"), []))
    assert reply["status"] == 418
    assert reply["body"] == "teapot"
    assert _reply_header(reply["headers"], "X-Reply") == "teapot"
    (record,) = RECORDS[mark:]
    assert record["method"] == "GET"
    assert record["path"] == "/status"


def test_loopback_http_post_json_arrives_with_headers_and_body(live_plain):
    plain, _path, _ir, ns = live_plain
    mark = len(RECORDS)
    result = ns["local_post_json"](
        "127.0.0.1", plain.url("/json"), '{"hello":"world"}',
        [{"name": "Authorization", "value": "Bearer local-token-1"}])
    reply = _ok(ns, result)
    assert reply["status"] == 201
    assert reply["body"] == '{"received":true}'
    (record,) = RECORDS[mark:]
    assert record["method"] == "POST"
    assert record["body"] == b'{"hello":"world"}'
    assert _header(record["headers"], "content-type") == "application/json"
    assert _header(record["headers"], "authorization") == "Bearer local-token-1"


def test_loopback_http_over_ipv6_literal_succeeds(live_plain):
    plain, _path, _ir, ns = live_plain
    if plain.port6 is None:
        pytest.skip("no IPv6 loopback on this host")
    mark = len(RECORDS)
    reply = _ok(ns, ns["local_get"]("::1", plain.url6("/status"), []))
    assert reply["status"] == 418
    (record,) = RECORDS[mark:]
    assert record["path"] == "/status"


def test_plain_http_names_and_non_loopback_hosts_are_refused(live_plain):
    plain, _path, _ir, ns = live_plain
    mark = len(RECORDS)
    cases = [
        ("localhost", f"http://localhost:{plain.port}/x"),   # needs a lookup
        ("example.com", "http://example.com/x"),
        ("10.0.0.1", f"http://10.0.0.1:{plain.port}/x"),       # not loopback
    ]
    for host, url in cases:
        refusal = _err(ns, ns["local_get"](host, url, []))
        assert refusal["code"] == "insecure_scheme", (host, refusal)
    assert len(RECORDS) == mark  # every refusal happened before a socket opened


def test_plain_http_loopback_is_refused_without_the_flag(live_plain):
    plain, _path, _ir, ns = live_plain
    mark = len(RECORDS)
    refusal = _err(ns, ns["plain_get"]("127.0.0.1", plain.url("/x"), []))
    assert refusal["code"] == "insecure_scheme"
    assert len(RECORDS) == mark


def test_a_loopback_redirect_to_a_non_loopback_host_is_not_followed(live_plain):
    plain, _path, _ir, ns = live_plain
    mark = len(RECORDS)
    reply = _ok(ns, ns["local_get"]("127.0.0.1", plain.url("/redirect-external"), []))
    assert reply["status"] == 302
    assert _reply_header(reply["headers"], "Location") == "http://example.com/target"
    # the 3xx is data: exactly one request was made, the redirect was not
    # followed to the non-loopback host.
    assert len(RECORDS) == mark + 1


# ---------------------------------------------------------------------------
# the module: classification, destination and surface
# ---------------------------------------------------------------------------

def test_module_imports_and_the_extern_binds_its_destination(tmp_path):
    _, ir = _compile_app(tmp_path / "surface", '''\
use "stdlib/http.rvl" { Header }
use "stdlib/net.rvl" { NetError, NetOptions, NetResponse, get }

fn options() -> NetOptions { return { timeout_ms: 1, max_bytes: 1, ca_file: None } }
fn f(host: Str, url: Str) -> Result[NetResponse, NetError] {
  return get(host, url, [], options())
}
''')
    externs = {e["name"]: e for e in ir["externs"]}
    # empty_body is stdlib/http.rvl's pure, six-tier empty Bytes (#3540)
    assert set(externs) == {"host_request", "host_request_streamed",
                            "empty_body"}
    extern = externs["host_request"]
    # the DESIGNED classification: a request leaves the system, is not
    # revertible and does not read a local handle, so `emission` is the only
    # honest class (stdlib/crypto.rvl's random_token is the same argument).
    assert extern["class"] == "emission"
    # the destination is the caller's host argument, not a bare token and not a
    # private extern name (docs/capabilities.md; issue #1985).
    assert extern["capabilities"] == ["net(host=host)"]
    assert extern["returns"] == "NetReply"
    # py is the reference and the only tier with a body.
    assert set(extern["bodies"]) == {"py"}
    # the streamed variant (issue #3920) is the SAME crossing: same class,
    # same argument-bound destination token, same single py body.
    streamed = externs["host_request_streamed"]
    assert streamed["class"] == "emission"
    assert streamed["capabilities"] == ["net(host=host)"]
    assert streamed["returns"] == "NetStreamReply"
    assert set(streamed["bodies"]) == {"py"}
    types = ir["types"]
    for name in ("NetOptions", "NetField", "NetResponse", "NetError",
                 "NetCall", "NetReply"):
        assert name in types, name


def test_module_file_is_the_documented_surface():
    text = STDLIB.read_text(encoding="utf-8")
    # the crossing and its destination binding: this spelling is the design.
    assert "pub extern emission[net(host=host)] fn host_request(host: Str, call: NetCall)" \
        in text
    # py is the only tier body; no other tier is silently claimed.
    assert "= @py {" in text
    assert "@ts {" not in text and "@rs {" not in text
    # the two body kinds and the trusted static-host pattern the header
    # documents (a constant destination token, a separate trusted extern).
    assert "application/json" in text
    assert "application/x-www-form-urlencoded" in text
    assert 'emission[net(host="api.example.com")]' in text
    assert "expected_host" in text
    # the static-token limit is stated as a convention, not a guarantee.
    assert "CONVENTION, not a compile-time guarantee" in text
    assert "CANNOT mint" not in text
    # no em dashes (house style, docs/DOC-STATUS.md).
    assert "\u2014" not in text


def test_py_tier_emits_the_shared_engine(tmp_path):
    out = tmp_path / "net.py"
    assert main(["emit", "--backend", "python", str(STDLIB), "-o", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    # the body is the one-line bridge; the HTTP engine is shared, not copied.
    assert "from revl_net import perform" in text
    assert "expected_host=host" in text
    assert "def host_request(" in text


@pytest.mark.parametrize("backend, named", [
    ("typescript", "`host_request` has no @ts body"),
    ("rust", "`host_request` has no @rs body"),
    ("java", "`host_request` has no @java body"),
    ("go", "`host_request` has no @go body"),
    # http.rvl lowers on wasm since #3145 (its untyped empty lists are typed
    # from how they are used), so wasm now reaches the missing-body refusal.
    ("wasm", "`host_request` has no @wasm body"),
])
def test_tiers_without_a_body_refuse_by_name(tmp_path, capsys, backend, named):
    out = tmp_path / f"net.{backend}"
    rc = main(["emit", "--backend", backend, str(STDLIB), "-o", str(out)])
    assert rc != 0
    assert named in capsys.readouterr().err
    assert not out.exists()


# ---------------------------------------------------------------------------
# the py tier against the loopback server
# ---------------------------------------------------------------------------

def test_py_tier_runs_the_loopback_contract(live):
    """The canonical stdlib contract check: the CONSUMER's `test` block runs on
    the py tier through the standard runner, against the fake server."""
    _loopback, _path, ir, _ns = live
    verdict, detail = run_py(ir)
    assert verdict == "pass", detail


def test_json_post_arrives_with_method_headers_and_body(live):
    loopback, _path, _ir, ns = live
    mark = len(RECORDS)
    result = ns["do_post_json"](
        loopback.host,
        loopback.url("/json"),
        '{"hello":"world"}',
        [{"name": "X-Test", "value": "one"},
         {"name": "Authorization", "value": "Bearer abc123"}],
    )
    reply = _ok(ns, result)
    assert reply["status"] == 201
    assert reply["body"] == '{"received":true}'
    (record,) = RECORDS[mark:]
    assert record["method"] == "POST"
    assert record["path"] == "/json"
    assert record["body"] == b'{"hello":"world"}'
    assert _header(record["headers"], "content-type") == "application/json"
    assert _header(record["headers"], "x-test") == "one"
    assert _header(record["headers"], "authorization") == "Bearer abc123"


def test_form_post_arrives_urlencoded(live):
    loopback, _path, _ir, ns = live
    mark = len(RECORDS)
    result = ns["do_post_form"](
        loopback.host,
        loopback.url("/form"),
        [{"name": "a b", "value": "x&y"}, {"name": "only", "value": "1"}],
        [],
    )
    reply = _ok(ns, result)
    assert reply["status"] == 200
    (record,) = RECORDS[mark:]
    assert record["method"] == "POST"
    assert _header(record["headers"], "content-type") == \
        "application/x-www-form-urlencoded"
    # the stdlib urlencode form: space is `+`, `&` is escaped in a value.
    assert record["body"] == b"a+b=x%26y&only=1"
    assert parse_qs(record["body"].decode("utf-8")) == {"a b": ["x&y"], "only": ["1"]}


def test_status_and_response_headers_are_returned_as_data(live):
    loopback, _path, _ir, ns = live
    reply = _ok(ns, ns["do_get"](loopback.host, loopback.url("/status"), []))
    assert reply["status"] == 418
    assert reply["body"] == "teapot"
    assert _reply_header(reply["headers"], "X-Reply") == "teapot"


def test_plain_http_is_refused_before_a_socket_opens(live):
    loopback, _path, _ir, ns = live
    mark = len(RECORDS)
    refusal = _err(ns, ns["do_get"](
        loopback.host, f"http://127.0.0.1:{loopback.port}/x", []))
    assert refusal["code"] == "insecure_scheme"
    assert len(RECORDS) == mark  # nothing was sent


def test_a_url_that_does_not_match_the_declared_host_is_refused(live):
    loopback, _path, _ir, ns = live
    mark = len(RECORDS)
    refusal = _err(ns, ns["do_get"](
        "api.example.com", loopback.url("/json"), []))
    assert refusal["code"] == "host_mismatch"
    assert len(RECORDS) == mark  # nothing was sent


def test_userinfo_in_url_is_refused(live):
    loopback, _path, _ir, ns = live
    mark = len(RECORDS)
    refusal = _err(ns, ns["do_get"](
        loopback.host, f"https://user:pass@127.0.0.1:{loopback.port}/x", []))
    assert refusal["code"] == "credentials_in_url"
    assert "pass" not in refusal["message"]
    assert len(RECORDS) == mark


def test_header_injection_and_reserved_headers_are_refused(live):
    loopback, _path, _ir, ns = live
    mark = len(RECORDS)
    injected = _err(ns, ns["do_get"](loopback.host, loopback.url("/json"),
                                     [{"name": "X-Test",
                                       "value": "a\r\nInjected: 1"}]))
    assert injected["code"] == "invalid_header"
    reserved = _err(ns, ns["do_get"](loopback.host, loopback.url("/json"),
                                     [{"name": "Content-Type",
                                       "value": "text/plain"}]))
    assert reserved["code"] == "invalid_header"
    assert len(RECORDS) == mark  # neither was sent


def test_timeout_is_a_typed_error(live):
    loopback, _path, _ir, ns = live
    secret = "Bearer timeout-secret-91ba"
    refusal = _err(ns, ns["do_get_with"](
        loopback.host, loopback.url("/slow"),
        [{"name": "Authorization", "value": secret}], ns["tight_timeout"]()))
    assert refusal["code"] == "timeout"
    assert str(loopback.port) not in refusal["message"]
    assert "timeout-secret" not in json.dumps(refusal)


def test_oversized_response_is_refused(live):
    loopback, _path, _ir, ns = live
    refusal = _err(ns, ns["do_get_with"](
        loopback.host, loopback.url("/big"), [], ns["tiny_bound"]()))
    assert refusal["code"] == "response_too_large"


@pytest.mark.parametrize("path", [
    "/cut", "/cut-empty", "/cut-char",
    "/chunked-cut-inside", "/chunked-cut-between"])
def test_a_body_cut_short_is_a_protocol_error(live, path):
    """Issue #4197: a body that ends before its declared end is a refusal, not
    an `Ok` carrying the part that arrived."""
    loopback, _path, _ir, ns = live
    url = loopback.url(path + "?token=DO-NOT-LEAK")
    refusal = _err(ns, ns["do_get"](loopback.host, url, []))
    assert refusal["code"] == "protocol_error"
    assert loopback.host in refusal["message"]
    for hidden in ("DO-NOT-LEAK", path, "012", "hello", str(loopback.port)):
        assert hidden not in refusal["message"]


@pytest.mark.parametrize("name", BAD_LENGTHS)
def test_a_malformed_length_is_a_protocol_error(live, name):
    loopback, _path, _ir, ns = live
    refusal = _err(ns, ns["do_get"](
        loopback.host, loopback.url("/bad-length-" + name), []))
    assert refusal["code"] == "protocol_error"


def test_a_complete_body_with_a_cut_character_is_not_utf8(live):
    loopback, _path, _ir, ns = live
    refusal = _err(ns, ns["do_get"](loopback.host, loopback.url("/bad-tail"), []))
    assert refusal["code"] == "response_not_utf8"


def test_a_post_reply_cut_short_is_a_protocol_error(live):
    loopback, _path, _ir, ns = live
    refusal = _err(ns, ns["do_post_json"](
        loopback.host, loopback.url("/cut"), "{}", []))
    assert refusal["code"] == "protocol_error"
    refusal = _err(ns, ns["do_post_form"](
        loopback.host, loopback.url("/cut"), [], []))
    assert refusal["code"] == "protocol_error"


@pytest.mark.parametrize("path, status, body", [
    ("/", 200, "hello"),
    ("/empty", 200, ""),
    ("/no-content", 204, ""),
    ("/not-modified", 304, ""),
    ("/no-length", 200, "until close"),
    ("/chunked", 200, "hello"),
    ("/length-twice-equal", 200, "hello"),
    ("/chunked-bad-length", 200, "hello"),
])
def test_a_complete_body_stays_ok(live, path, status, body):
    loopback, _path, _ir, ns = live
    reply = _ok(ns, ns["do_get"](loopback.host, loopback.url(path), []))
    assert (reply["status"], reply["body"]) == (status, body)


@pytest.mark.parametrize("path", ["/cut-big", "/chunked-cut-big"])
def test_an_oversized_body_cut_short_is_still_too_large(live, path):
    loopback, _path, _ir, ns = live
    refusal = _err(ns, ns["do_get_with"](
        loopback.host, loopback.url(path), [], ns["tiny_bound"]()))
    assert refusal["code"] == "response_too_large"


def test_redirect_is_returned_not_followed(live):
    loopback, _path, _ir, ns = live
    mark = len(RECORDS)
    reply = _ok(ns, ns["do_get"](loopback.host, loopback.url("/redirect"), []))
    assert reply["status"] == 302
    assert _reply_header(reply["headers"], "Location") == "/target"
    # no second request: the /target path was never hit.
    assert [record["path"] for record in RECORDS[mark:]] == ["/redirect"]


def test_error_text_never_carries_the_authorization_value(live):
    loopback, _path, _ir, ns = live
    # a port that was bound and released, so the connection is refused.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()

    secret = "Bearer DO-NOT-LEAK-7f3a"
    url = f"https://127.0.0.1:{closed_port}/private?token=DO-NOT-LEAK-7f3a"
    refusal = _err(ns, ns["do_get"](
        "127.0.0.1", url, [{"name": "Authorization", "value": secret}]))
    assert refusal["code"] in ("network_error", "protocol_error")
    # neither the header value nor the URL query is echoed into the error.
    assert "DO-NOT-LEAK" not in json.dumps(refusal)


# ---------------------------------------------------------------------------
# the STREAMED variant (issue #3920): chunks as they arrive, idle bound, whole
# bound, and a mid-body close distinguishable from a pre-byte close
# ---------------------------------------------------------------------------

STREAM_CHUNKS = ["data: one\n\n", "data: two\n\n", "data: three\n\n"]


def test_py_tier_runs_the_streamed_loopback_contract(live_stream):
    """The revl `test` blocks of the streamed consumer, run through the
    standard runner against the streaming stand-in."""
    _loopback, _path, ir, _ns = live_stream
    verdict, detail = run_py(ir)
    assert verdict == "pass", detail


def test_stream_reads_chunks_as_they_arrive(live_stream):
    loopback, _path, _ir, ns = live_stream
    reply = _ok(ns, ns["stream_get"](
        loopback.host, loopback.url("/stream"), 2000, 10000, 1000000))
    assert reply["status"] == 200
    # one chunk per server flush: the read boundaries are the arrival ones,
    # not one buffered whole body.
    assert reply["chunks"] == STREAM_CHUNKS
    assert reply["body"] == "".join(STREAM_CHUNKS)


def test_streamed_post_arrives_and_reads_chunks(live_stream):
    loopback, _path, _ir, ns = live_stream
    mark = len(RECORDS)
    reply = _ok(ns, ns["stream_post"](
        loopback.host, loopback.url("/stream"), '{"stream":true}'))
    assert reply["chunks"] == STREAM_CHUNKS
    (record,) = RECORDS[mark:]
    assert record["method"] == "POST"
    assert record["body"] == b'{"stream":true}'
    assert _header(record["headers"], "content-type") == "application/json"


def test_stream_idle_bound_fires_between_chunks(live_stream):
    loopback, _path, _ir, ns = live_stream
    refusal = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/stall"), 200, 10000, 1000000))
    assert refusal["code"] == "stream_idle_timeout"
    # the chunk that arrived BEFORE the silence is still delivered on the error.
    assert refusal["chunks"] == ["data: first\n\n"]
    assert refusal["bytes"] == len(b"data: first\n\n")


def test_stream_whole_bound_fires_mid_stream(live_stream):
    loopback, _path, _ir, ns = live_stream
    # each tick is inside the idle bound, but the whole exchange passes 400 ms.
    refusal = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/slowstream"), 5000, 400, 1000000))
    assert refusal["code"] == "stream_deadline"
    assert refusal["bytes"] > 0  # the ticks that arrived before the deadline


def test_stream_body_bound_is_refused(live_stream):
    loopback, _path, _ir, ns = live_stream
    refusal = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/stream"), 2000, 10000, 5))
    assert refusal["code"] == "response_too_large"


def test_mid_body_close_is_a_distinguishable_error(live_stream):
    loopback, _path, _ir, ns = live_stream
    # the server promised 40 bytes, sent 10, and closed: bytes arrived, so the
    # error is body_truncated, not the pre-byte close.
    cut = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/cut"), 2000, 10000, 1000000))
    assert cut["code"] == "body_truncated"
    assert cut["bytes"] == 10
    assert cut["chunks"] == ["0123456789"]
    # the server promised 40 bytes, sent none, and closed: no byte arrived.
    empty = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/cut-empty"), 2000, 10000, 1000000))
    assert empty["code"] == "connection_closed"
    assert empty["bytes"] == 0
    assert empty["chunks"] == []
    assert cut["code"] != empty["code"]


@pytest.mark.parametrize("path", ["/chunked-cut-inside", "/chunked-cut-between"])
def test_a_streamed_chunked_body_cut_short_is_truncated(live_stream, path):
    loopback, _path, _ir, ns = live_stream
    cut = _err(ns, ns["stream_get"](
        loopback.host, loopback.url(path), 2000, 10000, 1000000))
    assert cut["code"] == "body_truncated"
    assert cut["chunks"] == ["hello"]


@pytest.mark.parametrize("name", BAD_LENGTHS)
def test_a_streamed_malformed_length_is_a_protocol_error(live_stream, name):
    loopback, _path, _ir, ns = live_stream
    refusal = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/bad-length-" + name), 2000, 10000, 1000000))
    assert refusal["code"] == "protocol_error"
    assert (refusal["bytes"], refusal["chunks"]) == (0, [])


def test_a_stream_cut_inside_a_character_is_truncated(live_stream):
    loopback, _path, _ir, ns = live_stream
    cut = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/cut-char"), 2000, 10000, 1000000))
    assert (cut["code"], cut["bytes"], cut["chunks"]) == ("body_truncated", 4, ["012"])
    # the whole declared body arrived, so the fault is its text
    whole = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/bad-tail"), 2000, 10000, 1000000))
    assert whole["code"] == "response_not_utf8"


@pytest.mark.parametrize("path, body", [
    ("/empty", ""), ("/no-content", ""), ("/not-modified", ""),
    ("/no-length", "until close"), ("/chunked", "hello"),
    ("/length-twice-equal", "hello"), ("/chunked-bad-length", "hello")])
def test_a_streamed_complete_body_stays_ok(live_stream, path, body):
    loopback, _path, _ir, ns = live_stream
    reply = _ok(ns, ns["stream_get"](
        loopback.host, loopback.url(path), 2000, 10000, 1000000))
    assert reply["body"] == body


def test_streamed_call_shares_the_preflight_rules(live_stream):
    loopback, _path, _ir, ns = live_stream
    mark = len(RECORDS)
    bad_scheme = _err(ns, ns["stream_get"](
        loopback.host, f"http://127.0.0.1:{loopback.port}/stream",
        2000, 10000, 1000000))
    assert bad_scheme["code"] == "insecure_scheme"
    mismatch = _err(ns, ns["stream_get"](
        "api.example.com", loopback.url("/stream"), 2000, 10000, 1000000))
    assert mismatch["code"] == "host_mismatch"
    bad_idle = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/stream"), 0, 10000, 1000000))
    assert bad_idle["code"] == "invalid_idle_bound"
    bad_whole = _err(ns, ns["stream_get"](
        loopback.host, loopback.url("/stream"), 2000, 0, 1000000))
    assert bad_whole["code"] == "invalid_whole_bound"
    assert len(RECORDS) == mark  # every refusal happened before a socket opened


# ---------------------------------------------------------------------------
# the STATIC named reach: a trusted-module wrapper, named on the audit surface
# ---------------------------------------------------------------------------

#: The runtime destination a static named wrapper declares. A constant
#: capability value may be any host string, including a loopback literal, which
#: lets the positive path run against the fake server.
NAMED_HOST = "127.0.0.1"

NAMED_WRAPPER = f'''\
use "stdlib/net.rvl" {{ NetCall, NetReply }}

// The documented static-per-host shape: a trusted module next to net.rvl, a
// CONSTANT destination token, and the one-line host body that enforces it with
// the shared engine.
pub extern emission[net(host="{NAMED_HOST}")] fn example_http(call: NetCall) -> NetReply
  = @py {{
    from revl_net import perform
    return perform(call, expected_host="{NAMED_HOST}")
  }}
'''


def _named_consumer(ca: Path) -> str:
    return f'''\
use "stdlib/http.rvl" {{ Header }}
use "stdlib/net.rvl" {{
  NetError, NetOptions, NetResponse, call_get, reply_to_result,
}}
use "stdlib/example_http.rvl" {{ example_http }}

{_options("options", ca, 2000, 1000000)}

pub fn example_get(url: Str, headers: List[Header])
    -> Result[NetResponse, NetError] {{
  return reply_to_result(example_http(call_get(url, headers, options())))
}}

service LocalPing {{
  emission[net(host="{NAMED_HOST}")] fn ping(url: Str) -> Int
}}

component LocalClient provides local: LocalPing {{
  provide local {{
    fn ping(url) {{
      let answer = emit example_get(url, [])
      return match answer {{
        Ok(r) => r.status,
        Err(_) => 0,
      }}
    }}
  }}
}}
'''


def _standin_install(tmp_path: Path, monkeypatch) -> Path:
    """A stand-in revl install tree whose stdlib is TRUSTED.

    A static named reach may only be declared in the trusted stdlib tree (the
    limitation the module header states), so the test builds one: net.rvl,
    http.rvl and the per-host wrapper module, with `stdlib_root()` patched at
    the compiler, the same stand-in pattern tests/test_multi_root_stdlib_ref_410
    uses. The application file stays user-origin, as a real app is."""
    install = tmp_path / "install"
    stdlib_dir = install / "stdlib"
    stdlib_dir.mkdir(parents=True)
    shutil.copy(STDLIB, stdlib_dir / "net.rvl")
    shutil.copy(HTTP_STDLIB, stdlib_dir / "http.rvl")
    (stdlib_dir / "example_http.rvl").write_text(NAMED_WRAPPER, encoding="utf-8")

    def _stdlib_root():
        return stdlib_dir

    monkeypatch.setattr(_compiler, "stdlib_root", _stdlib_root)
    return install


@pytest.fixture()
def named(loopback, tmp_path, monkeypatch):
    install = _standin_install(tmp_path, monkeypatch)
    assert install.is_dir()
    path, ir = _compile_app(tmp_path / "app", _named_consumer(loopback.ca))
    return loopback, path, ir, _exec_python(ir)


def test_static_named_wrapper_runs_and_refuses_another_host(named):
    loopback, _path, _ir, ns = named
    mark = len(RECORDS)
    reply = _ok(ns, ns["example_get"](loopback.url("/json"), []))
    assert reply["status"] == 201

    # the same server, reached through a host the constant token does not name:
    # refused BEFORE a socket opens.
    other_host_url = f"https://localhost:{loopback.port}/json"
    refusal = _err(ns, ns["example_get"](other_host_url, []))
    assert refusal["code"] == "host_mismatch"
    assert len(RECORDS) == mark + 1  # only the allowed request reached it


def test_audit_names_the_generic_argument_bound_reach(tmp_path, capsys):
    path, _ir = _compile_app(tmp_path / "generic_audit", _generic_audit_consumer())

    assert main(["audit", str(path), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    boundary = document["boundary"]["PingClient"]
    externs = {row["name"]: row for row in boundary["externs"]}
    assert externs["host_request"]["capabilities"] == ["net(host=host)"]
    assert externs["host_request"]["class"] == "emission"
    assert externs["host_request"]["backends"] == ["py"]

    assert main(["audit", str(path)]) == 0
    assert "host_request [net(host=host)]" in capsys.readouterr().out


def test_audit_names_the_host_for_the_static_wrapper(named, capsys):
    _loopback, path, _ir, _ns = named
    assert main(["audit", str(path), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    boundary = document["boundary"]["LocalClient"]
    externs = {row["name"]: row for row in boundary["externs"]}
    # the host is IN the token: an operator can bound an approval to it.
    assert externs["example_http"]["capabilities"] == \
        [f'net(host="{NAMED_HOST}")']
    assert externs["example_http"]["class"] == "emission"
    assert externs["example_http"]["backends"] == ["py"]
    # the argument-bound generic crossing is NOT in this component's reach.
    assert "host_request" not in externs

    assert main(["audit", str(path)]) == 0
    text = capsys.readouterr().out
    assert f'example_http [net(host="{NAMED_HOST}")]' in text
    assert "host_request [net" not in text


# ---------------------------------------------------------------------------
# the production path: `revl run` withdraws the backend loader path
# ---------------------------------------------------------------------------

#: A child process reproducing `revl run`'s ordering (src/revl/run.py): import
#: `runtime` and the emitter while `backends/python` is on sys.path, optionally
#: preload the trusted stdlib support modules, withdraw the path, then exec the
#: generated module and call the net surface. In "no-preload" mode this is the
#: pre-fix ordering: the call-time `from revl_net import perform` has no path to
#: resolve from, and the call raises ModuleNotFoundError.
_RUN_PATH_PROBE = r'''
import json
import sys
from pathlib import Path

root, app, base, mode = sys.argv[1:5]
sys.path.insert(0, str(Path(root) / "src"))

from revl._paths import backends_root, python_backend_emitter

backend = str(backends_root() / "python")
sys.path.insert(0, backend)
import runtime  # noqa: F401  (run.py imports it before the withdrawal)
emit = python_backend_emitter()
if mode == "preload":
    from revl.stdlib_hosts import preload_stdlib_host_modules
    preload_stdlib_host_modules()
sys.path.remove(backend)

from revl import compile_files

ir = compile_files([app])
namespace = {}
exec(compile(emit.emit(ir), "net_run.py", "exec"), namespace)
result = namespace["do_get"]("127.0.0.1", base + "/json", [])
print(json.dumps({"kind": type(result).__name__,
                  "status": result.value.get("status")}))
'''


def test_py_body_works_after_run_withdraws_the_backend_path(tmp_path, loopback):
    """The documented application path, not the test harness.

    `revl run` imports the runtime and the emitter, then removes
    `backends/python` from sys.path before a generated module executes; a body
    that does `from revl_net import perform` at call time therefore has to find
    the support module in sys.modules. The child runs the SAME ordering in both
    directions: without the preload the call fails with ModuleNotFoundError for
    `revl_net` (the defect this test exists for), and with
    `revl.stdlib_hosts.preload_stdlib_host_modules()` it reaches the loopback
    server. Running it in a child keeps this repository's own test process from
    pre-importing revl_net and hiding the difference.
    """
    app = tmp_path / "app.rvl"
    app.write_text(_live_consumer(loopback.url(""), loopback.ca), encoding="utf-8")
    probe = tmp_path / "run_probe.py"
    probe.write_text(_RUN_PATH_PROBE, encoding="utf-8")

    def run(mode: str):
        return subprocess.run(
            [sys.executable, str(probe), str(ROOT), str(app),
             loopback.url(""), mode],
            capture_output=True, text=True, cwd=str(ROOT), timeout=180)

    broken = run("no-preload")
    assert broken.returncode != 0, broken.stdout
    assert "revl_net" in broken.stderr

    fixed = run("preload")
    assert fixed.returncode == 0, fixed.stderr
    payload = json.loads(fixed.stdout.strip().splitlines()[-1])
    assert payload == {"kind": "Ok", "status": 201}


def test_both_runtime_paths_call_the_preload():
    """The preload is wired at the two places that withdraw the loader path."""
    for path in (ROOT / "src" / "revl" / "run.py",
                 ROOT / "src" / "revl" / "_process_runner.py"):
        text = path.read_text(encoding="utf-8")
        assert "preload_stdlib_host_modules()" in text, path
    from revl.stdlib_hosts import STDLIB_HOST_MODULES
    assert "revl_net" in STDLIB_HOST_MODULES


# ---------------------------------------------------------------------------
# the compiler limit behind the static-token claim, pinned honestly
# ---------------------------------------------------------------------------

def test_a_static_import_of_the_engine_is_refused_and_hint_names_the_door(tmp_path):
    """The refused shape: a user-origin body importing the backend module
    directly is refused, and the issue #460 door names the stdlib surface it
    should use instead."""
    source = '''\
use "stdlib/net.rvl" { NetCall, NetReply }

extern emission[net(host="api.example.com")] fn app_http(call: NetCall) -> NetReply
  = @py {
    from revl_net import perform
    return perform(call, expected_host="api.example.com")
  }
'''
    path = tmp_path / "app_static.rvl"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(RevlError) as excinfo:
        compile_files([str(path)])
    message = str(excinfo.value)
    assert "user-origin @py body" in message
    assert "revl_net" in message
    hint = excinfo.value.hint or ""
    assert 'use "stdlib/net.rvl"' in hint, hint


def test_a_user_body_can_declare_a_static_token_with_an_unchecked_body(tmp_path):
    """What the compiler does NOT guarantee, pinned so the audit claim is not
    over-read.

    The user @py import rule refuses a static `import`/`from ... import` of a
    backend module. It is not a seal on the body: a user-origin body that never
    names the backend module (here a raw `http.client` body) compiles, and the
    compiler admits the declared constant token. Such a token is a declaration,
    not an enforced destination; only a wrapper that calls the shared engine's
    `perform(..., expected_host=...)` check makes it true at run time. That is
    why a static named reach is documented as a trusted-module convention and
    the supported application shape is the argument-bound `net(host=host)`."""
    source = '''\
use "stdlib/net.rvl" { NetCall, NetReply }

extern emission[net(host="api.example.com")] fn app_http(call: NetCall) -> NetReply
  = @py {
    import http.client
    return {"ok": True, "status": 200, "headers": [], "body": "",
            "code": "", "message": ""}
  }
'''
    path = tmp_path / "app_unchecked.rvl"
    path.write_text(source, encoding="utf-8")
    ir = compile_files([str(path)])
    externs = {e["name"]: e for e in ir["externs"]}
    assert externs["app_http"]["class"] == "emission"
    assert externs["app_http"]["capabilities"] == ['net(host="api.example.com")']


def test_seam_certs_verify_under_strict_x509(tmp_path):
    """The minted loopback material must verify with VERIFY_X509_STRICT set, the
    flag Python 3.13's `ssl.create_default_context` turns on. Set explicitly so
    the check holds on every Python the suite runs on, and so a regression in
    the minted extensions (CA keyUsage, leaf key identifiers) is caught on the
    older ones too."""
    from revl.placement import generate_seam_certs

    if shutil.which("openssl") is None:
        pytest.skip("needs the openssl CLI")
    material = generate_seam_certs(tmp_path, ["server"])["server"]
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(material["cert"], material["key"])
    client_ctx = ssl.create_default_context(cafile=material["ca"])
    client_ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        try:
            conn, _ = listener.accept()
            server_ctx.wrap_socket(conn, server_side=True).close()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        raw = socket.create_connection(listener.getsockname(), timeout=10)
        with client_ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
            assert tls.version()
    finally:
        listener.close()
        thread.join(timeout=10)
