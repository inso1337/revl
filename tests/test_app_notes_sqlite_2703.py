"""The example web app on a second persistence driver (issue #2703, slice 2).

examples/app/notes.rvl and examples/app/private_notes.rvl serve their routes
from in-memory stores. examples/app/notes_sqlite.rvl and
examples/app/private_notes_sqlite.rvl serve the same routes from an embedded
sqlite database. The checks here:

* the model, the store services, the routes and the handlers are the same text
  in the memory and sqlite files, and compile to the same service IR, so the
  swap changes the driver component and nothing else;
* each sqlite file has exactly one provider of `store`, and it is the sqlite
  driver, never a memory one;
* the runtime-free HTTP routing assertions run against both compositions with
  the same expectations;
* on the real runtime, the public routes create, read, list and miss with the
  same answers on both drivers, and unload residue-free; the authorized routes
  serve an owner their own notes, answer another owner's note exactly as an
  absent one, and answer a missing credential 401, on both drivers; and
* the sqlite files' own lifecycle tests pass under `revl test`.
"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.mcp.http_face import HttpComposedServer  # noqa: E402

APP_DIR = ROOT / "examples" / "app"
NOTES = APP_DIR / "notes.rvl"
NOTES_SQLITE = APP_DIR / "notes_sqlite.rvl"
PRIVATE = APP_DIR / "private_notes.rvl"
PRIVATE_SQLITE = APP_DIR / "private_notes_sqlite.rvl"
AUTH = ROOT / "stdlib" / "auth.rvl"

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="standing a live composition up needs the cordis-py runtime; install "
           "it with `sh backends/python/setup.sh`")

#: (file, the component that provides `store` in it)
PUBLIC_DRIVERS = [(NOTES, "MemoryStore"), (NOTES_SQLITE, "SqliteStore")]
PRIVATE_DRIVERS = [(PRIVATE, "OwnedMemoryStore"), (PRIVATE_SQLITE, "OwnedSqliteStore")]

PUBLIC_SHARED = ("type Note    =", "type NewNote =", "service NoteStore {",
                 "fn take(", "service NotesApi {", "component NotesHttp ")
PRIVATE_SHARED = ("type OwnedNote =", "extern pure fn subject_of(",
                  "service OwnedNoteStore {", "fn visible(", "fn owned_by(",
                  "service PrivateNotesApi {", "component PrivateNotesHttp ")


def _decl(text: str, head: str) -> str:
    """The declaration starting at `head`: one line for a type alias, else
    everything up to the first column-0 closing brace."""
    assert text.count("\n" + head) == 1, head
    start = text.index("\n" + head) + 1
    if head.startswith("type "):
        return text[start:text.index("\n", start)]
    return text[start:text.index("\n}\n", start) + 2]


def _roots(app: Path) -> list[str]:
    return [str(app)] if app in (NOTES, NOTES_SQLITE) else [str(app), str(AUTH)]


def _store_providers(ir: dict) -> list[str]:
    return [c["name"] for c in ir["components"]
            if "store" in (c.get("provides") or {})]


# ---------------------------------------------------------------- the swap


@pytest.mark.parametrize("memory, sqlite, heads", [
    (NOTES, NOTES_SQLITE, PUBLIC_SHARED),
    (PRIVATE, PRIVATE_SQLITE, PRIVATE_SHARED),
], ids=["public", "private"])
def test_model_routes_and_handlers_are_byte_identical_across_drivers(memory, sqlite, heads):
    mem = memory.read_text(encoding="utf-8")
    sql = sqlite.read_text(encoding="utf-8")
    for head in heads:
        assert _decl(mem, head) == _decl(sql, head), head


@pytest.mark.parametrize("memory, sqlite, services", [
    (NOTES, NOTES_SQLITE, ("NoteStore", "NotesApi")),
    (PRIVATE, PRIVATE_SQLITE, ("OwnedNoteStore", "PrivateNotesApi")),
], ids=["public", "private"])
def test_both_drivers_compile_to_the_same_services(memory, sqlite, services):
    mem_ir = compile_files(_roots(memory))
    sql_ir = compile_files(_roots(sqlite))
    for name in services:
        assert mem_ir["services"][name] == sql_ir["services"][name], name


@pytest.mark.parametrize("app, driver", PUBLIC_DRIVERS + PRIVATE_DRIVERS,
                         ids=lambda v: v.name if isinstance(v, Path) else v)
def test_each_composition_has_one_store_provider_and_it_is_its_driver(app, driver):
    assert _store_providers(compile_files(_roots(app))) == [driver]


def test_the_sqlite_files_keep_sql_inside_extern_bodies():
    """SQL appears only inside the driver's `@py` bodies, never in revl code."""
    for app in (NOTES_SQLITE, PRIVATE_SQLITE):
        in_py = False
        for line in app.read_text(encoding="utf-8").splitlines():
            if line.startswith("extern ") and line.rstrip().endswith("@py {"):
                in_py = True
                continue
            if in_py and line == "}":
                in_py = False
                continue
            if not in_py and not line.lstrip().startswith("//"):
                for word in ("SELECT ", "INSERT ", "DELETE ", "CREATE TABLE"):
                    assert word not in line, (app.name, line)


# ---------------------------------------------------- routing, runtime-free


class Ok:
    def __init__(self, value=None):
        self.value = value


class Err:
    def __init__(self, value=None):
        self.value = value


class _Stub:
    """A runtime-free session over the compiled IR that answers every call with
    a canned result and records the calls (the shape tests/test_app_notes_725.py
    uses)."""

    def __init__(self, ir, result):
        self.ir = ir
        self._result = result
        self.calls = []

    def call(self, key, method, args, *, raw=False):
        self.calls.append((key, method, args))
        return {"result": self._result, "trace": []}

    def state(self, drain=False):
        return {}


def _stub_face(app, result):
    return HttpComposedServer(_Stub(compile_files([str(app)]), result),
                              composition="revl")


def _body(reply):
    return json.loads(reply.body) if reply.body else None


@pytest.mark.parametrize("app, driver", PUBLIC_DRIVERS, ids=["memory", "sqlite"])
def test_routing_contract_is_the_same_on_both_drivers(app, driver):
    face = _stub_face(app, Ok({"id": "note-0", "title": "t", "body": "b"}))
    reply = face.dispatch_http("GET", "/notes/note-0", b"", {})
    assert reply.status == 200
    assert face.session.calls[-1] == ("notes_api", "get_note", ["note-0"])

    face = _stub_face(app, Ok([]))
    assert face.dispatch_http("GET", "/notes?limit=x", b"", {}).status == 400
    assert face.session.calls == []
    assert face.dispatch_http("GET", "/notes", b"", {}).status == 200
    assert face.session.calls[-1] == ("notes_api", "list_notes", [None])

    face = _stub_face(app, Ok({"id": "note-0"}))
    reply = face.dispatch_http("POST", "/notes", b'{"body":"b"}', {})
    assert reply.status == 400 and "title" in json.dumps(_body(reply))
    assert face.session.calls == []
    assert face.dispatch_http("PUT", "/notes", b"{}", {}).status == 405
    assert face.dispatch_http("GET", "/nothing", b"", {}).status == 404

    face = _stub_face(
        app, Err({"status": 404, "code": "not_found", "message": "no note with that id"}))
    reply = face.dispatch_http("GET", "/notes/x", b"", {})
    assert reply.status == 404
    assert _body(reply) == {"code": "not_found", "message": "no note with that id"}


# ---------------------------------------------------------------- live


def _live(app):
    from revl.mcp.session import Session
    from revl.mcp.surface import declared_param_types

    roots = _roots(app)
    session = Session()
    session.load(compile_files(roots), {}, record=True, origin=None)
    return session, HttpComposedServer(session, declared=declared_param_types(roots))


@needs_runtime
@pytest.mark.parametrize("app, driver", PUBLIC_DRIVERS, ids=["memory", "sqlite"])
def test_live_public_routes_answer_the_same_on_both_drivers(app, driver):
    session, face = _live(app)
    try:
        made = face.dispatch_http("POST", "/notes", b'{"title":"a","body":"1"}', {})
        assert made.status == 200
        assert _body(made) == {"id": "note-0", "title": "a", "body": "1"}
        face.dispatch_http("POST", "/notes", b'{"title":"b","body":"2"}', {})

        got = face.dispatch_http("GET", "/notes/note-1", b"", {})
        assert got.status == 200
        assert _body(got) == {"id": "note-1", "title": "b", "body": "2"}

        listed = face.dispatch_http("GET", "/notes", b"", {})
        assert [n["id"] for n in _body(listed)] == ["note-0", "note-1"]
        limited = face.dispatch_http("GET", "/notes?limit=1", b"", {})
        assert [n["id"] for n in _body(limited)] == ["note-0"]

        miss = face.dispatch_http("GET", "/notes/nope", b"", {})
        assert miss.status == 404
        assert _body(miss) == {"code": "not_found", "message": "no note with that id"}
    finally:
        report = session.unload()
    assert report["noResidue"] is True
    disposed = [t["subject"] for t in report["trace"] if t["channel"] == "swap"]
    assert driver in disposed


@pytest.fixture
def dev_stub(monkeypatch):
    """The documented any-token dev validator: a non-blank token is that
    subject. It stands in for the HS256 validator so the test needs no key."""
    for name in ("REVL_AUTH_HS256_SECRET", "REVL_AUTH_HS256_SECRET_FILE",
                 "REVL_AUTH_ISSUER", "REVL_AUTH_AUDIENCE", "REVL_AUTH_LEEWAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REVL_AUTH_INSECURE_DEV_STUB", "1")


def _get(face, path, token=None):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return face.dispatch_http("GET", path, b"", headers)


@needs_runtime
@pytest.mark.parametrize("app, driver", PRIVATE_DRIVERS, ids=["memory", "sqlite"])
def test_live_private_routes_scope_notes_the_same_on_both_drivers(dev_stub, app, driver):
    session, face = _live(app)
    try:
        own = _get(face, "/private/notes/pn-0", "alice")
        assert own.status == 200
        assert _body(own) == {"id": "pn-0", "owner": "alice", "title": "plan",
                              "body": "alice only"}

        other = _get(face, "/private/notes/pn-0", "bob")
        absent = _get(face, "/private/notes/pn-99", "bob")
        assert other.status == absent.status == 404
        assert other.body == absent.body

        assert [n["id"] for n in _body(_get(face, "/private/notes", "bob"))] == ["pn-1"]
        assert _body(_get(face, "/private/notes", "carol")) == []

        assert _get(face, "/private/notes/pn-0").status == 401
        assert _get(face, "/private/notes").status == 401
    finally:
        report = session.unload()
    assert report["noResidue"] is True
    disposed = [t["subject"] for t in report["trace"] if t["channel"] == "swap"]
    assert driver in disposed


@needs_runtime
@pytest.mark.parametrize("app, passes", [
    (NOTES_SQLITE, [
        "create then get returns the stored note",
        "get of an absent id is a typed 404 ApiError",
        "list returns created rows and a reloaded store is empty",
        "an aborted create reverts residue-free on the sqlite driver"]),
    (PRIVATE_SQLITE, ["the seeded sqlite store reverts residue-free"]),
], ids=["public", "private"])
def test_the_sqlite_lifecycle_tests_pass(app, passes):
    result = subprocess.run(
        [sys.executable, "-m", "revl", "test", *_roots(app)],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for title in passes:
        assert f"PASS {title}" in result.stdout
    assert f"[py] pass: {len(passes)} test(s) passed" in result.stdout
