"""The accept loop's two holds, fixed (issue #3384, follow-up to #3249/#3153).

1. The pending-frame cap is a whole-pool cap, so `MAX_PENDING_FRAMES`
   unauthenticated sockets that each say nothing hold every permit, and an
   honest probe that arrives meanwhile is closed unanswered. The fix evicts
   the oldest pending read when the cap is reached, so a silent holder can
   never starve a peer that actually speaks.

2. The `on_event` error list was checked only at the top of the accept loop,
   so after a callback failed the loop still blocked in `accept()` and served
   one more connection before raising. The fix waits on `accept` with a
   timeout and re-checks the error list between waits, so a failed `on_event`
   stops the loop on the same accept.

Both tests fail on the tree before the fix: the probe is closed unanswered
while the cap is full of silent holders, and the connection that arrives after
the callback fails is still served.
"""

import json
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import peer_identity as pi  # noqa: E402
from revl import peer_pool as pp  # noqa: E402
from revl import pool_dispatch as pd  # noqa: E402
from revl import pool_health as ph  # noqa: E402

#: Deterministic fixtures only. A seed committed to a repository is a published
#: private key, and these keys never leave the test.
OPERATOR = pi.identity_from_seed("operator", b"seed/operator/3384")
PEER = pi.identity_from_seed("peer", b"seed/peer/3384")
CHARTER = {"pool_id": "pool-3384", "tier": pp.ENTRY_TIER}


def peer_runner(tmp_path, *, timeout=4.0):
    return pd.PeerRunner(charter_record=CHARTER, identity=PEER,
                         operator_public=OPERATOR.public(),
                         workspace=tmp_path / "peer-work", timeout=timeout)


def a_signed_probe():
    body = ph.build_probe(pool_id=CHARTER["pool_id"],
                          charter_digest=pp.canonical_digest(CHARTER),
                          peer_id=PEER.peer_id)
    return ph.sign_probe(body, OPERATOR)


def start_peer(tmp_path, monkeypatch, *, frame_deadline, on_event=None):
    """Serve on a free loopback port until the process exits. Returns the
    port, the serve thread and a box for the exception the loop raised."""
    monkeypatch.setattr(pd, "FRAME_READ_DEADLINE", frame_deadline,
                        raising=False)
    bound, ready = {}, threading.Event()
    error_box: dict = {}

    def announce(_host, port):
        bound["port"] = port
        ready.set()

    def run():
        try:
            pd.serve(peer_runner(tmp_path), host="127.0.0.1", port=0,
                     on_listen=announce, on_event=on_event)
        except Exception as error:  # noqa: BLE001 - the loop's own raise
            error_box["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(30), "the peer never bound a port"
    return bound["port"], thread, error_box


def read_answer(conn):
    """One newline-terminated answer, however the far side segments it."""
    chunks: list[bytes] = []
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    return b"".join(chunks).split(b"\n", 1)[0]


def ask_probe(port, *, timeout=3.0):
    """Send one signed probe and return the parsed answer, or None when the
    peer closed the connection without answering."""
    probe = a_signed_probe()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as waiter:
        waiter.sendall(json.dumps(probe, sort_keys=True).encode() + b"\n")
        waiter.settimeout(timeout)
        try:
            raw = read_answer(waiter)
        except OSError:
            return None
    if not raw:
        return None
    answer = json.loads(raw)
    assert answer["heartbeat"]["nonce"] == probe["nonce"], answer
    return answer


def test_silent_holders_cannot_fill_the_cap_and_starve_a_probe(
        tmp_path, monkeypatch):
    """`MAX_PENDING_FRAMES` silent connections hold every pending-frame
    permit; a signed probe on one more connection must still be answered
    inside the frame deadline. On the tree before the fix the probe is the
    over-cap connection and is closed unanswered."""
    # Longer than the test: the holders must still be mid-frame when the
    # probe arrives.
    port, thread, _box = start_peer(tmp_path, monkeypatch, frame_deadline=5.0)
    holders = []
    try:
        for _ in range(pd.MAX_PENDING_FRAMES):
            holders.append(socket.create_connection(("127.0.0.1", port),
                                                    timeout=5))
        time.sleep(0.5)     # let the peer accept every holder and start its read
        answer = ask_probe(port, timeout=3.0)
    finally:
        for conn in holders:
            conn.close()
        thread.join(10)

    assert answer is not None, ("the probe was closed unanswered while "
                                "silent holders filled the pending-frame cap")
    assert answer["ok"], answer


def test_a_failed_on_event_stops_the_loop_before_the_next_connection(
        tmp_path, monkeypatch):
    """When `on_event` raises, the loop must notice between accept waits: the
    next connection is not served and the error surfaces on the accept
    thread. On the tree before the fix the loop blocks in `accept()` and
    answers one more connection before it raises."""
    failed = threading.Event()

    def on_event(_response):
        failed.set()
        raise RuntimeError("reporting broke")

    port, thread, error_box = start_peer(tmp_path, monkeypatch,
                                         frame_deadline=5.0, on_event=on_event)
    answer = ask_probe(port, timeout=3.0)
    assert answer is not None and answer["ok"], answer
    assert failed.wait(5), "on_event never ran for the first probe"
    # Give the accept loop more than one poll window to notice the failure.
    time.sleep(1.5)
    thread.join(5)
    assert not thread.is_alive(), "the accept loop did not stop after on_event failed"
    assert isinstance(error_box.get("error"), RuntimeError), error_box

    # No further connection is served: the listener is gone, so either the
    # connect is refused outright or the connection is reset without an
    # answer. Before the fix this connection was accepted and answered.
    try:
        late = ask_probe(port, timeout=2.0)
    except OSError:
        late = None
    assert late is None, f"a connection was served after on_event failed: {late}"
