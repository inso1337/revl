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
* the INSERTs carry the DELETE as their undo in the IR, and a file-backed
  build of each driver shows the rows gone after teardown, while a build whose
  DELETE does nothing leaves them behind;
* one route per composition answers over a real socket through the threaded
  HTTP listener, on both drivers; and
* the sqlite files' own lifecycle tests pass under `revl test`.
"""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.mcp.http_face import HttpComposedServer, build_http_server  # noqa: E402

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
PRIVATE_SHARED = ("type OwnedNote =",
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


def _component(ir: dict, name: str) -> dict:
    return next(c for c in ir["components"] if c["name"] == name)


def _effects(steps: list) -> list:
    return [s for s in steps if s.get("step") == "effect"]


def test_the_public_create_is_an_insert_undone_by_the_delete():
    comp = _component(compile_files(_roots(NOTES_SQLITE)), "SqliteStore")
    provide = next(s for s in comp["body"]
                   if s.get("step") == "provide" and s.get("name") == "store")
    create = next(m for m in provide["methods"] if m["name"] == "create")
    effects = _effects(create["body"])
    assert len(effects) == 1
    assert effects[0]["acquire"]["name"] == "sq_insert"
    assert (effects[0].get("undo") or {}).get("name") == "sq_remove"


def test_both_seeded_rows_are_inserts_undone_by_the_delete():
    comp = _component(compile_files(_roots(PRIVATE_SQLITE)), "OwnedSqliteStore")
    seeds = [s for s in comp["body"] if s.get("step") == "let-effect"
             and s["acquire"]["name"] == "sq_insert"]
    assert [((s.get("undo") or {}).get("name"), s["acquire"]["args"][1].get("value"))
            for s in seeds] == [("sq_remove", "pn-0"), ("sq_remove", "pn-1")]


def test_the_writes_revl_admits_as_acquire_are_declared_acquire():
    """The class of every extern in both compositions. Every write is an
    `acquire` with a declared inverse, except the public INSERT, which runs
    inside a provide method where revl admits no acquire (#3838) and keeps its
    inverse at the call site. The map is complete, so a new extern, or a write
    labelled `pure`, fails here until it is listed."""
    want = {
        NOTES_SQLITE: {
            "sq_open": "acquire", "sq_close": "acquire", "settled": "pure",
            "sq_get": "pure", "sq_all": "pure", "sq_size": "pure",
            "sq_insert": "pure", "sq_remove": "acquire",
            # stdlib/http.rvl's empty Bytes, six-tier and pure (#3540)
            "empty_body": "pure"},
        PRIVATE_SQLITE: {
            "host_subject": "pure", "sq_open": "acquire", "sq_close": "acquire",
            "settled": "pure", "sq_get": "pure", "sq_owned_by": "pure",
            "sq_insert": "acquire", "sq_remove": "acquire",
            "host_validate": "pure", "empty_body": "pure"},
    }
    for app, classes in want.items():
        audit = json.loads(subprocess.run(
            [sys.executable, "-m", "revl", "audit", "--json", *_roots(app)],
            cwd=ROOT, capture_output=True, text=True, timeout=300, check=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")}).stdout)
        externs = {x["name"]: x for x in audit["externs"]}
        assert {name: x["class"] for name, x in externs.items()} == classes, app.name
        for name, cls in classes.items():
            assert externs[name]["class"] == cls, (app.name, name)
            if cls == "acquire":
                assert externs[name]["inverse"] == "declared", (app.name, name)


# ------------------------------------------------- file-backed undo teeth

# Each driver turned file-backed by mechanical rewrites of its own source (the
# connection opens a temp file, the schema statement gains IF NOT EXISTS), with
# one lifecycle test in place of the file's own. A file outlives the
# connection, so what the undo left is read after the run; a fresh `:memory:`
# database on reload could not tell a DELETE that ran from one that did not.
_LIFECYCLE_MARKER = (
    "// ---------------------------------------------------------------- lifecycle")
_DELETE_LINE = 'conn.execute("DELETE FROM " + t + " WHERE " + i + " = ?", (id,))'

_TEETH = {
    "public": (NOTES_SQLITE, "notes", '''
lifecycle test "an aborted create leaves no row in the file" {
  load SqliteStore
  load NotesHttp
  call notes_api.create_note({ title: "doomed", body: "x" })
  abort
  assert no_residue
}
'''),
    "private": (PRIVATE_SQLITE, "owned_notes", '''
lifecycle test "the seeded rows leave the file on teardown" {
  load AuthProvider
  load OwnedSqliteStore
  unload OwnedSqliteStore
  unload AuthProvider
  assert no_residue
}
'''),
}


def _swap_once(src: str, old: str, new: str) -> str:
    assert src.count(old) == 1, old
    return src.replace(old, new)


def _run_file_backed(tmp_path: Path, which: str, broken: bool) -> tuple:
    app, table, test = _TEETH[which]
    db = tmp_path / "notes.db"
    src = app.read_text(encoding="utf-8")
    src = src[:src.index(_LIFECYCLE_MARKER)]
    src = _swap_once(src, 'sqlite3.connect(":memory:",', f"sqlite3.connect({json.dumps(db.as_posix())},")
    src = _swap_once(src, '"CREATE TABLE "', '"CREATE TABLE IF NOT EXISTS "')
    if broken:
        src = _swap_once(src, _DELETE_LINE, "pass")
    path = tmp_path / app.name
    path.write_text(src + test, encoding="utf-8")
    roots = [str(path)] + ([str(AUTH)] if which == "private" else [])
    result = _revl_test(roots)
    import sqlite3

    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("SELECT id FROM " + table + " ORDER BY id").fetchall()
    finally:
        conn.close()
    return result, [r[0] for r in rows]


@needs_runtime
@pytest.mark.parametrize("which", sorted(_TEETH))
def test_the_undo_deletes_the_rows_the_driver_wrote(tmp_path, which):
    result, rows = _run_file_backed(tmp_path, which, broken=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert rows == []


@needs_runtime
@pytest.mark.parametrize("which, left", [
    ("private", ["pn-0", "pn-1"]), ("public", ["note-0"])])
def test_a_delete_that_does_nothing_leaves_the_rows_and_is_seen(tmp_path, which, left):
    _result, rows = _run_file_backed(tmp_path, which, broken=True)
    assert rows == left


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


def _http_get(port: int, path: str, token=None) -> tuple:
    auth = b"" if token is None else b"Authorization: Bearer " + token.encode() + b"\r\n"
    payload = (b"GET " + path.encode() + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               + auth + b"Connection: close\r\n\r\n")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.settimeout(5)
        sock.sendall(payload)
        blob = b""
        while chunk := sock.recv(65536):
            blob += chunk
    head, _, body = blob.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body) if body else None


@needs_runtime
@pytest.mark.parametrize("app, driver, path, token, want", [
    (NOTES, "MemoryStore", "/notes", None, []),
    (NOTES_SQLITE, "SqliteStore", "/notes", None, []),
    (PRIVATE, "OwnedMemoryStore", "/private/notes", "bob", ["pn-1"]),
    (PRIVATE_SQLITE, "OwnedSqliteStore", "/private/notes", "bob", ["pn-1"]),
], ids=["public-memory", "public-sqlite", "private-memory", "private-sqlite"])
def test_a_route_answers_over_a_socket_on_both_drivers(dev_stub, app, driver, path,
                                                        token, want):
    """The listener answers each request on its own thread, not the one that
    opened the store, so this is where a connection bound to one thread fails."""
    session, face = _live(app)
    httpd = build_http_server(face, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        for _ in range(2):
            status, body = _http_get(httpd.server_address[1], path, token)
            assert status == 200, body
            assert [n["id"] for n in body] == want
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        report = session.unload()
    assert report["noResidue"] is True


def _revl_test(roots: list) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "revl", "test", *roots],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )


@needs_runtime
@pytest.mark.parametrize("app, passes", [
    (NOTES_SQLITE, [
        "create then get returns the stored note",
        "get of an absent id is a typed 404 ApiError",
        "list returns created rows and a reloaded store is empty",
        "an aborted create reverts residue-free on the sqlite driver"]),
    # private_notes_sqlite.rvl carries no in-file lifecycle test: its store
    # requires `auth`, whose provider lives in stdlib/auth.rvl, so its seeded
    # teardown is asserted by test_the_undo_deletes_the_rows_the_driver_wrote.
], ids=["public"])
def test_the_sqlite_lifecycle_tests_pass(app, passes):
    result = _revl_test(_roots(app))
    assert result.returncode == 0, result.stdout + result.stderr
    for title in passes:
        assert f"PASS {title}" in result.stdout
    assert f"[py] pass: {len(passes)} test(s) passed" in result.stdout
