"""`revl serve --http`: what a raised handler tells the client, the second
opt-in the any-token auth stub needs, and a liveness route that does not wait.

1. A handler that raised was answered `500` with ``f"{type(exc).__name__}:
   {exc}"`` in the body, on the canonical path and on a routed one alike. An
   exception message is whatever the program put in it (a file path, a
   connection string, a fragment of a credential), so the client now gets a
   generic message and a correlation id, and the detail goes to the server log
   under the same id.

2. `REVL_AUTH_INSECURE_DEV_STUB` makes `stdlib/auth.rvl` accept any non-blank
   bearer token as that user, and `revl serve --http` refused it only on a
   non-loopback bind. A service bound to loopback behind a reverse proxy is
   reachable from the network all the same, so a stray value in the
   environment turned authentication off with no sign of it. The stub now
   also needs `--insecure-dev-auth` on the command line, which nothing reads
   from the environment; without it the server refuses to start.

3. The face serves one request at a time (`http_guard.DispatchLock`), so a
   health check that is a declared route waited behind any slow handler.
   `--health-path` adds a liveness route the listener answers itself, before
   the lock and without the session: it proves the process is up, not that
   the session can serve.

Runtime-free: a stub session stands in for the booted composition (the harness
`tests/test_serve_http.py` and `tests/test_auth_validator_1554.py` use).
"""

import contextlib
import http.client
import json
import logging
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl.mcp.http_face import (  # noqa: E402
    AUTH_DEV_STUB_FLAG, HttpComposedServer, build_http_server,
    dev_stub_bind_refusal,
)
from revl.mcp import http_face  # noqa: E402

SECRET = "postgres://svc:hunter2@db.internal/prod"

APP = """\
use "stdlib/http.rvl" { ApiError }

service Notes {
  route get "/note/{id}"
  fn note(id: Str) -> Result[Str, ApiError]

  fn size() -> Int
}

component N provides notes: Notes {
  provide notes {
    fn note(id) = Ok(id)
    fn size() = 0
  }
}
"""


class _Raising:
    """A session whose every call raises an exception carrying `SECRET`."""

    def __init__(self, ir):
        self.ir = ir

    def call(self, key, method, args, *, raw=False):
        raise RuntimeError(f"could not reach {SECRET}")

    def state(self, drain: bool = False):
        return {"loaded": True}


@pytest.fixture
def face(tmp_path):
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    ir = compile_files([str(app)])
    return HttpComposedServer(_Raising(ir), composition="app",
                              public={("notes", "size")})


def _logged(caplog) -> str:
    return "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)


# ------------------------------------------------- 1. a raised handler's 500

def test_a_routed_handler_that_raised_leaks_nothing(face, caplog):
    caplog.set_level(logging.ERROR, logger="revl.serve.http")
    reply = face.dispatch_http("GET", "/note/n1", b"", {})
    assert reply.status == 500
    text = reply.body.decode("utf-8")
    assert SECRET not in text and "RuntimeError" not in text
    body = json.loads(text)
    assert body["code"] == "internal_error"
    ref = body["ref"]
    assert ref and ref in body["message"]
    # the detail is on the server, under the id the client was given
    logged = _logged(caplog)
    assert ref in logged and SECRET in logged and "RuntimeError" in logged


def test_a_canonical_operation_that_raised_leaks_nothing(face, caplog):
    caplog.set_level(logging.ERROR, logger="revl.serve.http")
    status, body = face.dispatch("POST", "/app/notes/size", b"[]")
    assert status == 500
    text = json.dumps(body)
    assert SECRET not in text and "RuntimeError" not in text
    assert body["ok"] is False and body["raised"] is True
    diagnostic = body["diagnostics"][0]
    ref = diagnostic["ref"]
    assert ref and ref in diagnostic["message"]
    logged = _logged(caplog)
    assert ref in logged and SECRET in logged


class _DeniedWrite(_Raising):
    """A handler that fails to append to a server-side log file: the
    exception names the file's path."""

    def call(self, key, method, args, *, raw=False):
        raise PermissionError(13, "Permission denied",
                              "/var/lib/svc/logs/requests.jsonl")


def test_a_permission_error_naming_a_path_is_not_echoed(tmp_path, caplog):
    caplog.set_level(logging.ERROR, logger="revl.serve.http")
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    face = HttpComposedServer(_DeniedWrite(compile_files([str(app)])),
                              composition="app", public={("notes", "size")})
    routed = face.dispatch_http("GET", "/note/n1", b"", {})
    status, canonical = face.dispatch("POST", "/app/notes/size", b"[]")
    for code, text in ((routed.status, routed.body.decode("utf-8")),
                       (status, json.dumps(canonical))):
        assert code == 500
        for leaked in ("/var/lib/svc", "requests.jsonl", "PermissionError",
                       "Errno", "Permission denied"):
            assert leaked not in text, (leaked, text)
    assert json.loads(routed.body)["code"] == "internal_error"
    # the server log keeps the whole exception, under the client's ref
    logged = _logged(caplog)
    assert json.loads(routed.body)["ref"] in logged
    assert "/var/lib/svc/logs/requests.jsonl" in logged
    assert "PermissionError" in logged


def test_each_failure_gets_its_own_reference(face):
    first = json.loads(face.dispatch_http("GET", "/note/a", b"", {}).body)
    second = json.loads(face.dispatch_http("GET", "/note/b", b"", {}).body)
    assert first["ref"] != second["ref"]


# ------------------------------------------- 2. the dev stub's second opt-in

class _FakeSession:
    loads: list = []

    def __init__(self):
        self.ir = None

    def load(self, ir, config, origin=None, **kwargs):
        self.ir = ir
        _FakeSession.loads.append(ir)


class _FakeHttpd:
    tls_context = None

    def __init__(self, host, port):
        self.server_address = (host, port)

    def serve_forever(self):
        return None

    def server_close(self):
        return None


@pytest.fixture
def no_network(monkeypatch, tmp_path):
    binds: list = []
    _FakeSession.loads = []

    def fake_bind(face, host, port, **_listener):
        binds.append(host)
        return _FakeHttpd(host, port)

    for name in ("REVL_AUTH_HS256_SECRET", "REVL_AUTH_HS256_SECRET_FILE",
                 "REVL_AUTH_ISSUER", "REVL_AUTH_AUDIENCE", AUTH_DEV_STUB_FLAG):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("revl.mcp.session.Session", _FakeSession)
    monkeypatch.setattr("revl.mcp.http_face.build_http_server", fake_bind)
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    return binds, str(app)


def _serve(app: str, host: str, *extra: str) -> int:
    return main(["serve", "--http", "--host", host, "--port", "0", *extra, app])


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_the_stub_alone_refuses_to_start_even_on_loopback(no_network, monkeypatch,
                                                          capsys, host):
    binds, app = no_network
    monkeypatch.setenv(AUTH_DEV_STUB_FLAG, "1")
    assert _serve(app, host) == 2
    err = capsys.readouterr().err
    assert AUTH_DEV_STUB_FLAG in err and "--insecure-dev-auth" in err
    # refused before the composition was loaded or anything was bound
    assert binds == [] and _FakeSession.loads == []


def test_the_stub_starts_on_loopback_with_the_explicit_flag(no_network,
                                                            monkeypatch, capsys):
    binds, app = no_network
    monkeypatch.setenv(AUTH_DEV_STUB_FLAG, "1")
    assert _serve(app, "127.0.0.1", "--insecure-dev-auth") == 0
    assert binds == ["127.0.0.1"] and len(_FakeSession.loads) == 1
    # and says so where the operator will see it
    err = capsys.readouterr().err
    assert "warning" in err and AUTH_DEV_STUB_FLAG in err


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.10"])
def test_the_explicit_flag_does_not_lift_the_loopback_rule(no_network,
                                                           monkeypatch, host):
    binds, app = no_network
    monkeypatch.setenv(AUTH_DEV_STUB_FLAG, "1")
    assert _serve(app, host, "--insecure-dev-auth") == 2
    assert binds == []


def test_the_explicit_flag_alone_changes_nothing(no_network):
    # with no stub in the environment the flag has nothing to allow
    binds, app = no_network
    assert _serve(app, "127.0.0.1", "--insecure-dev-auth") == 0
    assert binds == ["127.0.0.1"]


def test_the_explicit_flag_is_an_http_option(no_network, monkeypatch, capsys):
    _, app = no_network
    assert main(["serve", "--mcp", "--insecure-dev-auth", app]) == 2
    assert "--insecure-dev-auth" in capsys.readouterr().err


def test_the_refusal_needs_the_command_line_not_the_environment():
    env = {AUTH_DEV_STUB_FLAG: "1", "REVL_INSECURE_DEV_AUTH": "1"}
    assert dev_stub_bind_refusal("127.0.0.1", env) is not None
    assert dev_stub_bind_refusal("127.0.0.1", env, opted_in=True) is None
    assert dev_stub_bind_refusal("0.0.0.0", env, opted_in=True) is not None
    assert dev_stub_bind_refusal("0.0.0.0", {}) is None


# --------------------------------------- 3. a liveness route that never waits

class _Blocking:
    """A session whose call holds the dispatch lock until `release` is set,
    the way a handler making a slow outbound call does."""

    def __init__(self, ir):
        self.ir = ir
        self.entered = threading.Event()
        self.release = threading.Event()
        self.halted = False

    def call(self, key, method, args, *, raw=False):
        self.entered.set()
        assert self.release.wait(10), "the test never released the handler"
        return {"result": _Ok(args[0]), "trace": []}

    def state(self, drain: bool = False):
        return {"loaded": True}


class _Ok:
    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value


def _compiled(tmp_path):
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    return compile_files([str(app)])


@contextlib.contextmanager
def _listening(face):
    httpd = build_http_server(face, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def _request(port, path, method="GET", timeout=2.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path)
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


def test_the_health_route_answers_while_a_handler_holds_the_lock(tmp_path):
    session = _Blocking(_compiled(tmp_path))
    face = HttpComposedServer(session, health_path="/healthz")
    with _listening(face) as port:
        slow = threading.Thread(target=_request, args=(port, "/note/n1"),
                                kwargs={"timeout": 10}, daemon=True)
        slow.start()
        try:
            assert session.entered.wait(5)
            assert face.dispatch_lock.locked()
            # before: this waited behind the handler and timed out
            status, body = _request(port, "/healthz")
            assert status == 200
            assert json.loads(body) == {"ok": True, "live": True,
                                        "halted": False}
            assert _request(port, "/healthz", "HEAD") == (200, b"")
        finally:
            session.release.set()
            slow.join(timeout=5)


def test_the_health_route_only_takes_get_and_head(tmp_path):
    face = HttpComposedServer(_Blocking(_compiled(tmp_path)),
                              health_path="/healthz")
    with _listening(face) as port:
        assert _request(port, "/healthz", "POST")[0] == 405


def test_a_halted_process_is_still_live(tmp_path):
    # a liveness probe that restarts on failure must not un-halt the process
    session = _Blocking(_compiled(tmp_path))
    face = HttpComposedServer(session, health_path="/healthz")
    session.halted = True
    with _listening(face) as port:
        status, body = _request(port, "/healthz")
        assert status == 200 and json.loads(body)["halted"] is True
        # every other route still refuses
        assert _request(port, "/note/n1")[0] == 503


class _Binding:
    """The operator listener's binding, as far as the health route uses it:
    a lock that is never taken here."""

    def __init__(self):
        self.lock = threading.Lock()


def test_the_operator_latch_halt_shows_without_the_lock(tmp_path):
    face = HttpComposedServer(_Blocking(_compiled(tmp_path)),
                              health_path="/healthz")
    binding = _Binding()
    face.attach_operator(binding, caller=object(), halted=lambda: True)
    with binding.lock:   # held, as by a request in flight
        reply = face.health_reply("GET")
    assert reply.status == 200 and json.loads(reply.body)["halted"] is True


def test_without_the_option_there_is_no_health_route(tmp_path):
    face = HttpComposedServer(_Blocking(_compiled(tmp_path)))
    assert face.dispatch_http("GET", "/healthz", b"", {}).status == 404
    assert "health" not in face._manifest()


def test_the_manifest_names_the_health_route(tmp_path):
    face = HttpComposedServer(_Blocking(_compiled(tmp_path)),
                              health_path="/healthz/")
    assert face.health_path == "/healthz"
    assert face._manifest()["health"] == "/healthz"
    assert face.dispatch_http("GET", "/healthz?x=1", b"", {}).status == 200


@pytest.mark.parametrize("path", ["healthz", "/", "/note/abc", "/note/{id}",
                                  "/app/notes/size", "/a b", "/h?x",
                                  "/sant\u00e9"])
def test_a_health_path_that_is_malformed_or_taken_is_refused(tmp_path, path):
    ir = _compiled(tmp_path)
    assert http_face.health_path_refusal(ir, path, "app") is not None
    with pytest.raises(ValueError):
        HttpComposedServer(_Blocking(ir), composition="app", health_path=path)


def test_a_free_health_path_is_accepted(tmp_path):
    assert http_face.health_path_refusal(_compiled(tmp_path), "/healthz", "app") is None


def test_serve_refuses_a_taken_health_path_before_loading(no_network, capsys):
    binds, app = no_network
    assert _serve(app, "127.0.0.1", "--health-path", "/note/x") == 2
    assert "--health-path" in capsys.readouterr().err
    assert binds == [] and _FakeSession.loads == []


def test_serve_wires_the_health_path(no_network, monkeypatch, capsys):
    binds, app = no_network
    seen = []
    real = HttpComposedServer.__init__

    def spy(self, *args, **kwargs):
        seen.append(kwargs.get("health_path"))
        real(self, *args, **kwargs)

    monkeypatch.setattr(HttpComposedServer, "__init__", spy)
    assert _serve(app, "127.0.0.1", "--health-path", "/healthz") == 0
    assert seen == ["/healthz"] and binds == ["127.0.0.1"]
    assert "not that the session can serve" in capsys.readouterr().err


def test_the_health_path_is_an_http_option(no_network, capsys):
    _, app = no_network
    assert main(["serve", "--mcp", "--health-path", "/healthz", app]) == 2
    assert "--health-path" in capsys.readouterr().err
