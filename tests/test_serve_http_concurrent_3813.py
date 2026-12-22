"""`revl serve --http` dispatches concurrent requests into a served session
(issue #3813).

On base, the face held `http_guard.DispatchLock` around every dispatch
(`HttpComposedServer.dispatching`), so a second request queued behind the one
in flight for as long as its handler ran. Now, when the served session runs
its loop on its owner thread (#3444) and opted in (`Session.serve_concurrently`,
which `serve_http` calls when no operator listener shares the lock), the face
dispatches without the lock and the session turn no longer serializes the same
session: two requests in flight are both dispatched.

Driven runtime-free over a real socket with a stub session, exactly as the
item-457 route tests drive the face: the stub's `call` waits on a two-party
barrier, so it returns only when BOTH requests are inside the dispatch at
once. On base the second request waits on the lock, the barrier breaks, and
the overlap assertions fail.
"""

import http.client
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.mcp.http_face import HttpComposedServer, build_http_server  # noqa: E402

APP = """\
type SlowIn = { tag: Str }

service Api {
  route post "/slow"
  fn slow(input: SlowIn) -> Str
}

component Slow provides api: Api {
  provide api {
    fn slow(input) = input.tag
  }
}
"""

BARRIER_TIMEOUT = 8   # on base the second request is queued, so this expires


class _Stub:
    """A runtime-free session whose handler blocks until a second request is
    also inside the dispatch (or the barrier breaks when the wait expires)."""

    def __init__(self, ir, barrier, *, concurrent):
        self.ir = ir
        self.calls = []
        self.overlapped = []
        self._barrier = barrier
        if concurrent:
            self.concurrent_dispatch = True

    def call(self, key, method, args, *, raw=False):
        self.calls.append((key, method, list(args or [])))
        try:
            self._barrier.wait(timeout=BARRIER_TIMEOUT)
            self.overlapped.append(True)
        except threading.BrokenBarrierError:
            self.overlapped.append(False)
        return {"result": (args or [{}])[0].get("tag", "?"), "trace": []}

    def state(self, drain=False):
        return {}


def _stack(tmp_path, *, concurrent):
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    ir = compile_files([str(app)])
    barrier = threading.Barrier(2)
    stub = _Stub(ir, barrier, concurrent=concurrent)
    face = HttpComposedServer(stub, composition="revl")
    httpd = build_http_server(face, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return stub, httpd, thread


def _ask(port, tag, replies, name):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        conn.request("POST", "/slow", json.dumps({"tag": tag}).encode(),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = response.read()
        replies[name] = (response.status,
                         json.loads(payload) if payload else None)
    finally:
        conn.close()


def _two_requests(stub, httpd):
    port = httpd.server_address[1]
    replies = {}
    threads = [threading.Thread(target=_ask, args=(port, "A", replies, "a")),
               threading.Thread(target=_ask, args=(port, "B", replies, "b"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=90)
    assert not any(thread.is_alive() for thread in threads), "a request hung"
    return replies


def test_two_concurrent_requests_are_both_dispatched(tmp_path):
    """The acceptance test for #3813: two requests issued together to a served
    session are both dispatched — neither queued behind the other."""
    stub, httpd, thread = _stack(tmp_path, concurrent=True)
    try:
        replies = _two_requests(stub, httpd)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert replies["a"][0] == 200 and replies["b"][0] == 200, replies
    assert replies["a"][1] == "A" and replies["b"][1] == "B"
    assert sorted(call[2][0]["tag"] for call in stub.calls) == ["A", "B"]
    assert stub.overlapped == [True, True], (
        "the two dispatches did not overlap: one request was queued behind "
        "the other (issue #3813)")


def test_a_session_without_concurrent_dispatch_still_serializes(tmp_path):
    """The lock is only lifted for a session that opted in: a plain served
    session (no `concurrent_dispatch`) still serves one request at a time."""
    stub, httpd, thread = _stack(tmp_path, concurrent=False)
    try:
        replies = _two_requests(stub, httpd)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert replies["a"][0] == 200 and replies["b"][0] == 200, replies
    assert len(stub.calls) == 2
    assert not all(stub.overlapped), "the dispatches overlapped without opt-in"
