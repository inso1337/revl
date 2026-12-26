"""Issue #4395 (PERF-46): provider calls pool connections and share one
deadline scheduler.

`providers/transport.py` built a new urllib opener, a new HTTP connection and
a new `_Deadline` (a `threading.Timer`, so a new thread) inside `request_json`
on every call, and closed the connection after one request, so a role that
makes many calls paid a TCP/TLS handshake and a thread spawn per call. The fix
pools keep-alive connections per origin and fires every deadline on one
shared scheduler thread.

What is pinned here, against a raw-socket loopback server that honours
HTTP/1.1 keep-alive and counts what it sees:

* two calls to one origin ride one TCP connection, and a pooled connection
  survives its own caller's cancelled deadline (a late fire must never shut
  a socket a later call has borrowed);
* in-flight calls spawn no per-call timer threads;
* a connection whose deadline fired is closed rather than pooled, and the
  next call still succeeds;
* concurrent calls never share one connection.
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.providers import ProviderError, request_json  # noqa: E402
from revl.providers import transport  # noqa: E402


@pytest.fixture(autouse=True)
def _drain_transport_pools():
    # the pool keeps connections open on purpose between calls; hand the
    # descriptors back so this file leaves none behind (issue #1720)
    yield
    drain = getattr(transport, "_drain_pools", None)
    if drain is not None:
        drain()


class KeepAliveServer:
    """A loopback HTTP/1.1 server that honours keep-alive.

    Every accepted connection is served on its own thread and answers as many
    requests as arrive on it, so a test can count how many TCP connections the
    client really opened. `delay` holds every reply back that many seconds;
    `trickle` makes the reply drip a byte at a time instead, which only the
    whole-call deadline stops.
    """

    def __init__(self, payload: bytes = b'{"ok": true}', *,
                 delay: float = 0.0, trickle: bool = False):
        self.payload = payload
        self.delay = delay
        self.trickle = trickle
        self.connections = 0
        self.requests = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._accepted: list = []
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._thread = threading.Thread(target=self._serve, daemon=True,
                                        name="test-keepalive-accept")
        self._thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._sock.getsockname()[1]}"

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
                self._accepted.append(conn)
            threading.Thread(target=self._one, args=(conn,), daemon=True,
                             name="test-keepalive-conn").start()

    def _one(self, conn):
        try:
            buf = b""
            while not self._stop.is_set():
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                head, _, rest = buf.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1].strip())
                while len(rest) < length:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    rest += chunk
                buf = rest[length:]
                with self._lock:
                    self.requests += 1
                    trickle = self.trickle
                if trickle:
                    self._trickle(conn)
                    return
                if self.delay:
                    time.sleep(self.delay)
                conn.sendall(self._head() + self.payload)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _head(self) -> bytes:
        # no `Connection: close`: HTTP/1.1 keeps the connection open
        return (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: " + str(len(self.payload)).encode()
                + b"\r\n\r\n")

    def _trickle(self, conn):
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                     b"Content-Length: 100\r\n\r\n")
        for _ in range(100):
            if self._stop.is_set():
                return
            conn.sendall(b"x")
            time.sleep(0.1)

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            accepted = list(self._accepted)
        for conn in accepted:
            try:
                conn.close()
            except OSError:
                pass


def _live_timers() -> int:
    return sum(1 for t in threading.enumerate()
               if isinstance(t, threading.Timer))


def test_two_calls_to_one_origin_ride_one_keep_alive_connection():
    server = KeepAliveServer()
    try:
        first = request_json(server.base + "/x", body={"n": 1}, timeout=10)
        second = request_json(server.base + "/x", body={"n": 2}, timeout=10)
    finally:
        server.close()
    assert first == {"ok": True}
    assert second == {"ok": True}
    assert server.requests == 2
    assert server.connections == 1, (
        f"two calls opened {server.connections} TCP connections; the "
        "keep-alive pool did not reuse the first")


def test_a_pooled_connection_survives_its_own_cancelled_deadline():
    server = KeepAliveServer(delay=0.1)
    try:
        first = request_json(server.base + "/x", body={"n": 1}, timeout=0.6)
        time.sleep(1.0)  # past the first call's deadline, which was cancelled
        second = request_json(server.base + "/x", body={"n": 2}, timeout=10)
    finally:
        server.close()
    assert first == {"ok": True}
    assert second == {"ok": True}
    assert server.connections == 1, (
        "the pooled connection did not survive its caller's cancelled "
        "deadline; a late fire must never shut a pooled socket")


def test_in_flight_calls_spawn_no_per_call_timer_threads():
    server = KeepAliveServer(delay=1.5)
    errors: list = []

    def call(i):
        try:
            request_json(server.base + "/x", body={"i": i}, timeout=15)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    callers = [threading.Thread(target=call, args=(i,), daemon=True,
                                name=f"test-caller-{i}") for i in range(3)]
    try:
        before = _live_timers()
        for t in callers:
            t.start()
        time.sleep(0.75)  # all three are in flight, waiting on the reply
        during = _live_timers()
        for t in callers:
            t.join(30)
    finally:
        server.close()
    assert errors == []
    assert during - before == 0, (
        f"{during - before} per-call timer thread(s) alive while 3 calls "
        "were in flight; deadlines must share one scheduler")


def test_a_call_after_a_timeout_succeeds_on_a_fresh_connection():
    server = KeepAliveServer(trickle=True)
    try:
        with pytest.raises(ProviderError, match="timed out"):
            request_json(server.base + "/x", body={"n": 1}, timeout=0.5)
        server.trickle = False
        second = request_json(server.base + "/x", body={"n": 2}, timeout=10)
    finally:
        server.close()
    assert second == {"ok": True}
    assert server.connections == 2, (
        "the connection whose deadline fired was handed out again instead "
        "of being closed")


def test_concurrent_calls_never_share_one_connection():
    server = KeepAliveServer(delay=1.0)
    errors: list = []
    results: list = []
    barrier = threading.Barrier(3)

    def call(i):
        barrier.wait()
        try:
            results.append(request_json(server.base + "/x", body={"i": i},
                                        timeout=15))
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    callers = [threading.Thread(target=call, args=(i,), daemon=True,
                                name=f"test-caller-{i}") for i in range(2)]
    try:
        for t in callers:
            t.start()
        barrier.wait()
        for t in callers:
            t.join(30)
    finally:
        server.close()
    assert errors == []
    assert len(results) == 2
    assert server.connections == 2, (
        "two in-flight calls shared one connection; a pooled connection "
        "must have exactly one borrower at a time")
