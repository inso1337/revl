"""Issue #3991 — a composition-supplied validator that mints a `Principal`.

`stdlib/auth.rvl` minted a `Principal` only through the shipped `host_validate`
(HS256 bearer check, issue #1554), so a composition signing people in with its
own session store (an opaque session id in a cookie, looked up in the
composition's own state) had no way to mint a `Principal` from that id.

The ticket owner chose the wiring-based sanction, pinned here:

  * an application `fn`/`extern` whose result carries `Principal` is ADMITTED
    when it has at least one use and every use is a direct call inside the
    provide body of a component providing the shipped stdlib `Auth` service
    (resolved by provenance — never an app namesake);
  * everything else stays refused, naming the offending site: a handler calling
    the minter directly, a plain-fn wrapper, a value reference, a zero-use
    producer, a use from a test block, an aliased/namespace call from a
    handler, and any application service-method signature carrying `Principal`.

The live half stands the wanted shape up over the HTTP face on py: the
composition provides its own `auth: Auth` whose `validate` calls its own
session-id minter, and a request carrying a session id the minter rejects is
refused (401) BEFORE the operation runs — the operation extern records every
call it receives, and the rejected request adds none.

The ts half: the RUN path already admits this shape — `ts_safe_ir` (roadmap
item 144) drops the use-imported `host_validate` (no `@ts` body, issue #1554)
from the IR before the ts emitter sees it, and no composed component reaches
it, so the narrowed IR emits cleanly. Plain `revl emit --backend typescript`
still refuses naming `host_validate`, matching the pinned posture for an
unreached bodyless extern (evolve_loop.rvl's `host_propose`). The live ts
refusal proof — the emitted module booted on node, a rejected session id
refused before the operation runs — is
backends/typescript/test_auth_composition_validator_3991_ts.py, which lives
under backends/typescript/ because that is the tree the CI job that
provisions cordis-ts runs.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.errors import RevlError, RevlErrors  # noqa: E402

AUTH = str(ROOT / "stdlib" / "auth.rvl")

HEAD = '''\
use "stdlib/http.rvl" { ApiError }
use "stdlib/auth.rvl" { Auth, Bearer }

type Note = { id: Str, owner: Str }

extern pure fn session_subject(who: Principal) -> Str = @py {
    subject = who.get("subject") if isinstance(who, dict) else None
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("Auth.subject: not a principal with a subject")
    return subject
}

service NoteStore {
  fn get(who: Principal, id: Str) -> Result[Note, ApiError]
}

service NotesApi {
  route get "/notes/{id}"
  fn get_note(bearer: Bearer, id: Str) -> Result[Note, ApiError]
}
'''

MINTER = '''
extern pure fn session_validate(b: Bearer) -> Result[Principal, ApiError] = @py {
    tok = b.get("token") if isinstance(b, dict) else None
    if tok == "sess-alice":
        return Ok({"subject": "alice"})
    return Err({"status": 401, "code": "unauthorized",
                "message": "unknown session id"})
}
'''

PROVIDER = '''
component SessionAuth provides auth: Auth {
  provide auth {
    fn validate(b) = session_validate(b)
    fn subject(who) = session_subject(who)
  }
}
'''

HANDLER = '''
component NotesHttp requires auth: Auth, store: NoteStore
                    provides notes_api: NotesApi {
  provide notes_api {
    fn get_note(bearer, id) {
      return match auth.validate(bearer) {
        Err(e) => Err(e),
        Ok(who) => store.get(who, id),
      }
    }
  }
}
'''

STORE = '''
extern pure fn owned_note(who: Principal, id: Str) -> Result[Note, ApiError] = @py {
    import os
    os.environ["REVL_3991_OPERATION_RAN"] = "1"
    subject = who.get("subject") if isinstance(who, dict) else None
    notes = {"n1": {"id": "n1", "owner": "alice"}}
    n = notes.get(id)
    if n is None or n["owner"] != subject:
        return Err({"status": 404, "code": "not_found", "message": "no such note"})
    return Ok(n)
}

component Store provides store: NoteStore {
  provide store {
    fn get(who, id) = owned_note(who, id)
  }
}
'''

MOD = ('use "stdlib/http.rvl" { ApiError }\n'
       'use "stdlib/auth.rvl" { Bearer }\n'
       'pub extern pure fn session_validate(b: Bearer) -> Result[Principal, ApiError] = @py {\n'
       '    return Err({"status": 401, "code": "unauthorized", "message": "no session"})\n'
       '}\n')


def _compile(tmp_path, files):
    paths = []
    for name, text in files.items():
        p = tmp_path / name
        p.write_text(text, encoding="utf-8")
        paths.append(str(p))
    return compile_files(paths)


def _refusal(tmp_path, files):
    try:
        _compile(tmp_path, files)
    except (RevlError, RevlErrors) as e:
        msg = str(e) if not isinstance(e, RevlErrors) else " | ".join(
            str(x) for x in e.errors)
        return msg
    raise AssertionError("expected a refusal, the program compiled")


# ---------------------------------------------------------------- admitted

def test_the_wanted_shape_compiles(tmp_path):
    _compile(tmp_path, {"app.rvl": HEAD + MINTER + PROVIDER + STORE + HANDLER})


def test_a_cross_file_minter_called_from_the_provide_body_compiles(tmp_path):
    _compile(tmp_path, {
        "mod.rvl": MOD,
        "app.rvl": (HEAD + 'use "./mod.rvl" { session_validate }\n'
                    + PROVIDER + STORE + HANDLER),
    })


def test_an_aliased_minter_called_from_the_provide_body_compiles(tmp_path):
    _compile(tmp_path, {
        "mod.rvl": MOD,
        "app.rvl": (HEAD + 'use "./mod.rvl" { session_validate as sv }\n'
                    + '''
component SessionAuth provides auth: Auth {
  provide auth {
    fn validate(b) = sv(b)
    fn subject(who) = session_subject(who)
  }
}
''' + STORE + HANDLER),
    })


# ---------------------------------------------------------------- refused

def test_a_handler_calling_the_minter_directly_is_refused(tmp_path):
    msg = _refusal(tmp_path, {"app.rvl": HEAD + MINTER + PROVIDER + STORE + '''
component NotesHttp requires auth: Auth, store: NoteStore
                    provides notes_api: NotesApi {
  provide notes_api {
    fn get_note(bearer, id) {
      return match session_validate(bearer) {
        Err(e) => Err(e),
        Ok(who) => store.get(who, id),
      }
    }
  }
}
'''})
    assert "Principal" in msg and "session_validate" in msg


def test_a_plain_fn_wrapper_is_refused(tmp_path):
    msg = _refusal(tmp_path, {"app.rvl": HEAD + MINTER + '''
fn helper(b: Bearer) -> Result[Principal, ApiError] { return session_validate(b) }

component SessionAuth provides auth: Auth {
  provide auth {
    fn validate(b) = helper(b)
    fn subject(who) = session_subject(who)
  }
}
''' + STORE + HANDLER})
    assert "Principal" in msg


def test_a_value_reference_is_refused(tmp_path):
    msg = _refusal(tmp_path, {"app.rvl": HEAD + MINTER + '''
component SessionAuth provides auth: Auth {
  provide auth {
    fn validate(b) {
      let f = session_validate
      return f(b)
    }
    fn subject(who) = session_subject(who)
  }
}
''' + STORE + HANDLER})
    assert "Principal" in msg


def test_a_zero_use_minter_is_refused(tmp_path):
    msg = _refusal(tmp_path, {"app.rvl": HEAD + MINTER + STORE + HANDLER})
    assert "Principal" in msg


def test_a_test_block_calling_the_minter_is_refused(tmp_path):
    msg = _refusal(tmp_path, {"app.rvl": HEAD + MINTER + PROVIDER + STORE + HANDLER + '''
test "launder through a test block" {
  let r = session_validate({ token: "sess-alice" })
  assert true
}
'''})
    assert "Principal" in msg


def test_an_aliased_call_from_a_handler_is_refused(tmp_path):
    msg = _refusal(tmp_path, {
        "mod.rvl": MOD,
        "app.rvl": (HEAD + 'use "./mod.rvl" { session_validate as sv }\n'
                    + PROVIDER + STORE + '''
component NotesHttp requires auth: Auth, store: NoteStore
                    provides notes_api: NotesApi {
  provide notes_api {
    fn get_note(bearer, id) {
      return match sv(bearer) {
        Err(e) => Err(e),
        Ok(who) => store.get(who, id),
      }
    }
  }
}
''')})
    assert "Principal" in msg


def test_a_service_method_signature_carrying_principal_is_refused(tmp_path):
    msg = _refusal(tmp_path, {"app.rvl": '''
use "stdlib/http.rvl" { ApiError }
use "stdlib/auth.rvl" { Auth, Bearer }

service SessionAuth {
  fn validate(b: Bearer) -> Result[Principal, ApiError]
}
''' + HANDLER})
    assert "Principal" in msg


# ---------------------------------------------------------------- live (py)

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="standing a live composition up needs the cordis-py runtime; install "
           "it with `sh backends/python/setup.sh`")

LIVE_APP = (HEAD + MINTER + PROVIDER + STORE + HANDLER)


@needs_runtime
def test_a_rejected_session_id_is_refused_before_the_operation_runs(
        tmp_path, monkeypatch):
    from revl.mcp.http_face import HttpComposedServer
    from revl.mcp.session import Session
    from revl.mcp.surface import declared_param_types

    app = tmp_path / "app.rvl"
    app.write_text(LIVE_APP, encoding="utf-8")
    monkeypatch.delenv("REVL_3991_OPERATION_RAN", raising=False)

    ir = compile_files([str(app)])
    session = Session()
    session.load(ir, {}, record=True, origin=None)
    face = HttpComposedServer(
        session, declared=declared_param_types([str(app)]))
    try:
        def get(token):
            headers = {} if token is None else {
                "Authorization": f"Bearer {token}"}
            return face.dispatch_http("GET", "/notes/n1", b"", headers)

        # the accepted session id reaches the operation exactly once
        ok = get("sess-alice")
        assert ok.status == 200
        assert json.loads(ok.body)["owner"] == "alice"
        assert os.environ.get("REVL_3991_OPERATION_RAN") == "1"

        # a session id the composition's validator rejects is refused BEFORE
        # the operation runs: 401 from the validator, and the operation
        # extern records no new call
        monkeypatch.delenv("REVL_3991_OPERATION_RAN", raising=False)
        rejected = get("sess-mallory")
        assert rejected.status == 401
        assert b"unknown session id" in rejected.body
        assert "REVL_3991_OPERATION_RAN" not in os.environ

        # no credential at all is refused the same way, still before the op
        missing = get(None)
        assert missing.status == 401
        assert "REVL_3991_OPERATION_RAN" not in os.environ
    finally:
        session.unload()
