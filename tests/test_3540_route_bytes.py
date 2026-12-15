"""A routed operation takes and answers bytes (issue #3540, slice 1).

`Request.body` is the `Bytes` the client sent, untouched, and `.text()` reads
it as UTF-8 with each ill-formed sequence one U+FFFD. Before, the face decoded
the body with replacement before the handler ran, so a binary upload (a WAV
inside a multipart body) reached the operation with every non-UTF-8 byte gone.

A routed operation answering `RawResponse` (stdlib/http.rvl) has its `Bytes`
body written byte for byte under the content type the handler names, which a
`Response` cannot do: its body kind picks the content type.

The face tests drive a real cordis-py session and skip without the pinned fork;
a skip is not a pass. The tier tests run the same program's test blocks on py
and ts.
"""

import contextlib
import http.client
import importlib.util
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
_BACKEND = ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:  # `runtime`, imported only by cordis tests
    sys.path.insert(0, str(_BACKEND))

from revl import RevlError, compile_files, compile_source  # noqa: E402
from revl.mcp.http_face import (  # noqa: E402
    HttpComposedServer, HttpReply, _live_decoder, _response_refusal,
    build_http_server)
from revl.test import run_py, run_ts  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="booting a composition needs the cordis-py runtime; install it with "
           "`sh backends/python/setup.sh` and run under its venv",
)

# Not UTF-8 anywhere it matters: a RIFF head, then 0xff, 0x00, 0xfe, 0x80.
WAV = bytes([82, 73, 70, 70, 255, 0, 254, 128])

APP = """\
use "stdlib/http.rvl" { Request, RawResponse, Method, ok_bytes, request, header }
use "stdlib/bytes.rvl" { bytes_from_list, bytes_to_list }

service Upload {
  route post "/upload"
  fn upload(req: Request) -> RawResponse

  route post "/note"
  fn note(req: Request) -> Str

  route post "/plain"
  fn plain(req: Request) -> RawResponse

  route post "/forged"
  fn forged(req: Request) -> RawResponse

  route post "/twotypes"
  fn twotypes(req: Request) -> RawResponse
}

component UploadHttp provides upload: Upload {
  provide upload {
    fn upload(req) = ok_bytes("audio/wav", req.body)
    fn note(req) = req.body.text()
    fn plain(req) = { status: 201, status_text: "Created", headers: [],
                      body: req.body }
    fn forged(req) = ok_bytes(req.body.text(), "x".bytes())
    fn twotypes(req) = { status: 200, status_text: "OK",
                         headers: [header("content-type", "text/plain"),
                                   header("Content-Type", "text/html")],
                         body: req.body }
  }
}

// revl plain strings carry no escapes: "h" then U+00E9, from its code point.
fn e_acute() -> Str { return "h".concat(233.to_char()) }

fn wav() -> Bytes { return bytes_from_list([82, 73, 70, 70, 255, 0, 254, 128]) }

fn with_body(b: Bytes) -> Request {
  let r = request(Post, "/upload")
  return { method: r.method, path: r.path, headers: r.headers, body: b }
}

lifecycle test "a binary body reaches the operation intact" {
  load UploadHttp
  let answer = call upload.upload(with_body(wav()))
  assert bytes_to_list(answer.body) == [82, 73, 70, 70, 255, 0, 254, 128]
  assert answer.headers[0].name == "content-type"
  assert answer.headers[0].value == "audio/wav"
  unload UploadHttp
}

lifecycle test "text decodes the body" {
  load UploadHttp
  let t = call upload.note(with_body(bytes_from_list([104, 195, 169, 255])))
  assert t.length() == 3
  assert t.slice(0, 2) == e_acute()
  assert t.charCodeAt(2) == 65533
  assert request(Get, "/").body.length() == 0
  unload UploadHttp
}

test "text and bytes are inverse on UTF-8" {
  let word = e_acute().concat("llo")
  assert word.bytes().text() == word
  assert bytes_to_list(e_acute().bytes()) == [104, 195, 169]
  assert "".bytes().length() == 0
}

test "a leading byte order mark stays in the text" {
  let t = bytes_from_list([239, 187, 191, 97]).text()
  assert t.length() == 2
  assert t.charCodeAt(0) == 65279
  assert t.charCodeAt(1) == 97
}

test "each ill-formed sequence is one replacement character" {
  let t = bytes_from_list([226, 130, 65, 237, 160, 128]).text()
  assert t.length() == 5
  assert t.charCodeAt(0) == 65533
  assert t.charCodeAt(1) == 65
  assert t.charCodeAt(2) == 65533
  assert t.charCodeAt(4) == 65533
}
"""


@pytest.fixture(scope="module")
def ir(tmp_path_factory):
    app = tmp_path_factory.mktemp("app3540") / "upload_3540.rvl"
    app.write_text(APP, encoding="utf-8")
    return compile_files([str(app)])


# ------------------------------------------------------------ the language

def test_text_needs_a_bytes_receiver():
    with pytest.raises(RevlError, match="needs a Bytes receiver"):
        compile_source("fn bad(s: Str) -> Str { return s.text() }\n")


def test_bytes_needs_a_str_receiver():
    with pytest.raises(RevlError, match="needs a Str receiver"):
        compile_source("fn bad(n: Int) -> Bytes { return n.bytes() }\n")


def test_text_is_str_and_bytes_is_bytes():
    compile_source("fn f(b: Bytes) -> Int { return b.text().length() }\n"
                   "fn g(s: Str) -> Bytes { return s.bytes() }\n")
    with pytest.raises(RevlError):
        compile_source("fn f(b: Bytes) -> Bytes { return b.text() }\n")


def test_a_raw_response_return_is_its_own_response_kind(ir):
    routes = {name: op["route"]["response"]
              for name, op in ir["services"]["Upload"]["methods"].items()}
    assert routes["upload"] == {"kind": "raw_response"}
    assert routes["note"] == {"kind": "plain", "type": "Str"}


def test_the_exports_name_a_bytes_answer(ir):
    from revl.export_client import export_client
    from revl.export_openapi import export_openapi

    doc = json.loads(export_openapi(ir, service="Upload"))
    ok = doc["paths"]["/upload"]["post"]["responses"]["200"]
    assert ok == {"description": "handler-owned bytes response"}
    client = export_client(ir, service="Upload")
    assert "body: Uint8Array }>" in client
    assert "new Uint8Array(await __res.arrayBuffer())" in client


TIERS = ("py", "ts", "rust", "go", "java", "wasm")

HTTP_USER = """\
use "stdlib/http.rvl" { Response, ok_text }

fn hello() -> Response { return ok_text("hi") }
"""


@pytest.mark.parametrize("tier", TIERS)
def test_a_program_importing_the_http_module_emits_on_every_tier(tmp_path, tier):
    """`stdlib/http.rvl` is emitted whole into any program that imports from
    it, so a builtin one of its functions uses must lower on every tier, or
    `use ... { Response }` alone stops the program from emitting there."""
    from revl.gate import _emit_for_tier

    app = tmp_path / "hello_3540.rvl"
    app.write_text(HTTP_USER, encoding="utf-8")
    assert _emit_for_tier(compile_files([str(app)]), tier)


@pytest.mark.parametrize("tier", ["rust", "go", "java", "wasm"])
@pytest.mark.parametrize("src, named", [
    ("fn f(b: Bytes) -> Str { return b.text() }\n", "`Bytes.text()`"),
    ("fn f(s: Str) -> Bytes { return s.bytes() }\n", "`Str.bytes()`"),
], ids=["text", "bytes"])
def test_the_tiers_without_the_utf8_pair_refuse_it_by_name(tier, src, named):
    from revl.gate import TIER_REFUSED, compile_to

    verdict = compile_to(src, tier).verdict
    assert not verdict.admitted
    assert verdict.code == TIER_REFUSED
    assert named in verdict.message
    assert f"does not lower on the {tier} tier" in verdict.message
    assert "lowers on py and ts only" in verdict.message


@pytest.mark.parametrize("run", [run_py, run_ts], ids=["py", "ts"])
def test_bytes_body_on_tier(ir, run):
    verdict, detail = run(ir)
    if verdict == "skip":
        pytest.skip(str(detail))
    assert verdict == "pass", detail


# ------------------------------------------------------------ the HTTP face

@pytest.fixture
def face(tmp_path):
    from revl.mcp.session import Session

    app = tmp_path / "upload_3540.rvl"
    app.write_text(APP, encoding="utf-8")
    ir = compile_files([str(app)])
    session = Session()
    session._wal_path = str(tmp_path / "session.wal")
    session.load(ir, record=True, origin={"source": APP})
    built = HttpComposedServer(session, composition="app",
                               decode=_live_decoder(session),
                               decoder_for=_live_decoder)
    yield built
    import runtime as rt

    try:
        if session.loaded and not session.halted:
            session.unload()
    finally:
        rt.clear_estop()
        rt._LIVE_FRAMES.clear()


@contextlib.contextmanager
def _serving(face):
    httpd = build_http_server(face, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def _exchange(port, path, body):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", path, body=body,
                     headers={"Content-Type": "application/octet-stream"})
        resp = conn.getresponse()
        return resp, resp.read()
    finally:
        conn.close()


def _post(port, path, body):
    resp, read = _exchange(port, path, body)
    return resp.status, resp.getheader("Content-Type"), read


@needs_cordis
def test_a_binary_upload_comes_back_byte_for_byte_with_its_content_type(face):
    with _serving(face) as port:
        status, content_type, body = _post(port, "/upload", WAV)
    assert status == 200
    assert body == WAV
    assert content_type == "audio/wav"


@needs_cordis
def test_the_operation_reads_the_body_as_text(face):
    reply = face.dispatch_http("POST", "/note", "hé".encode() + b"\xff",
                               {})
    assert reply.status == 200, reply.body
    assert json.loads(reply.body) == "hé�"


@needs_cordis
def test_an_empty_body_is_zero_bytes(face):
    reply = face.dispatch_http("POST", "/upload", b"", {})
    assert reply.status == 200, reply.body
    assert reply.body == b""


@needs_cordis
def test_a_raw_response_without_a_content_type_is_octet_stream(face):
    with _serving(face) as port:
        status, content_type, body = _post(port, "/plain", WAV)
    assert (status, content_type, body) == (201, "application/octet-stream",
                                            WAV)


@needs_cordis
def test_a_content_type_that_would_split_the_head_is_refused(face):
    with _serving(face) as port:
        status, content_type, body = _post(
            port, "/forged", b"text/plain\r\nX-Injected: 1")
    assert status == 500
    assert content_type == "application/json"
    assert b"X-Injected" not in body


@needs_cordis
def test_a_raw_response_tells_the_browser_not_to_sniff(face):
    with _serving(face) as port:
        resp, _ = _exchange(port, "/upload", WAV)
        plain, _ = _exchange(port, "/plain", WAV)
    assert resp.status == 200
    assert resp.getheader("Connection") is None
    assert resp.msg.get_all("X-Content-Type-Options") == ["nosniff"]
    assert plain.msg.get_all("X-Content-Type-Options") == ["nosniff"]


@needs_cordis
def test_a_raw_response_naming_two_content_types_is_refused(face):
    with _serving(face) as port:
        resp, body = _exchange(port, "/twotypes", b"<b>hi</b>")
    assert resp.status == 500
    assert resp.getheader("Content-Type") == "application/json"
    assert resp.getheader("Connection") == "close"
    assert b"<b>hi</b>" not in body
    assert b"unsafe_response_header" in body
    assert b"more than one content-type" in body


def test_the_face_checks_a_handler_content_type_like_any_header():
    assert _response_refusal(HttpReply(200, b"x", "audio/wav")) is None
    for bad in ("audio/wav\r\nX: 1", "a\nb", ""):
        assert _response_refusal(HttpReply(200, b"x", bad)) is not None
