"""issue #3842: the sqlite example's connection answers calls from a second
thread.

examples/model_store_sqlite.rvl opened its connection with the default
`check_same_thread=True`, so any call from a thread other than the opener —
exactly what a ThreadingHTTPServer does per request — failed with
`sqlite3.ProgrammingError`. The driver now opens with
`check_same_thread=False` and runs every execute/commit/close under one lock
(the shape examples/app/notes_sqlite.rvl already used).

The test emits the example to Python, execs the module, and calls the store's
externs (`sq_insert`/`sq_get`/`sq_list`/`sq_next_id`) from a real second
`threading.Thread`. On the base driver the second-thread call raises
ProgrammingError; with the lock it returns the row.
"""

import importlib.util
import sys
import threading
from pathlib import Path

import pytest

from revl import compile_files

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "model_store_sqlite.rvl"

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="cordis-py runtime not installed (run `sh backends/python/setup.sh`)")


def _emit_module_namespace():
    """Compile the example, emit Python, exec it with the real runtime module
    (the emitted module does `from runtime import ...`)."""
    sys.path.insert(0, str(ROOT / "backends" / "python"))
    import runtime as real_runtime  # the cordis-py runtime
    sys.modules["runtime"] = real_runtime
    spec = importlib.util.spec_from_file_location(
        "pyemit_3842", ROOT / "backends" / "python" / "emit.py")
    emit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emit)
    ir = compile_files([str(EXAMPLE)])
    ns: dict = {}
    exec(compile(emit.emit(ir), "model_store_sqlite.py", "exec"), ns)
    return ns


@needs_runtime
def test_the_store_answers_calls_from_a_second_thread():
    ns = _emit_module_namespace()
    conn = ns["sq_open"]()
    try:
        ns["sq_insert"](conn, "note-0", "hello")
        assert ns["sq_get"](conn, "note-0") == {"id": "note-0", "body": "hello"}

        out: list = []
        errors: list = []

        def work():
            try:
                out.append(ns["sq_get"](conn, "note-0"))
                out.append(len(ns["sq_list"](conn)))
                out.append(ns["sq_next_id"](conn))
                ns["sq_insert"](conn, "note-1", "from a thread")
            except Exception as exc:  # noqa: BLE001 - the assertion below names it
                errors.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(timeout=60)
        assert not thread.is_alive(), "the second-thread call hung"
        assert errors == [], f"second-thread call failed: {errors!r}"
        # the read saw the main thread's row, the list has one row, the
        # sequence minted a key, and the thread's own insert landed
        assert out == [{"id": "note-0", "body": "hello"}, 1, "note-0"], out
        assert ns["sq_get"](conn, "note-1") == {"id": "note-1", "body": "from a thread"}
    finally:
        ns["sq_close"](conn)


@needs_runtime
def test_the_driver_opens_with_check_same_thread_false_under_one_lock():
    """The source-level guard: the connection is opened with
    `check_same_thread=False` and the lock actually serializes the
    statement path (execute/commit/close all take it)."""
    source = EXAMPLE.read_text(encoding="utf-8")
    assert "check_same_thread=False" in source
    assert "threading.Lock()" in source
    for method in ("def execute(self", "def commit(self", "def close(self"):
        assert method in source, method
        # each override body takes the lock
        body_start = source.index(method)
        next_def = source.find("\n    def ", body_start + 1)
        body = source[body_start:next_def if next_def != -1 else len(source)]
        assert "with lock:" in body, method
