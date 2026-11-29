"""`revl serve --http`: what a raised handler tells the client, and the second
opt-in the any-token auth stub needs.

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

Runtime-free: a stub session stands in for the booted composition (the harness
`tests/test_serve_http.py` and `tests/test_auth_validator_1554.py` use).
"""

import json
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl.mcp.http_face import (  # noqa: E402
    AUTH_DEV_STUB_FLAG, HttpComposedServer, dev_stub_bind_refusal,
)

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
