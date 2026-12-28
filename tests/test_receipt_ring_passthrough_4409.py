"""Issue #4409 (PERF-60), ring half: chain verification normalizes the key
ring once, not per receipt.

`_check_chain_receipts` verified each receipt through `verify_receipt`, whose
`_verify_receipt` re-ran `_keyring` on the already-normalized ring —
re-fingerprinting every key (a SHA-256 each) inside every per-receipt verify,
O(receipts x keys) per chain. The chain now passes the ring `_check_chain_key`
already validated straight through, so the ring is normalized once per chain.

The issue's other half (each receipt's body canonically serialized twice, for
the MAC and for the digest re-check) covers two different member sets and is
not touched here; that remainder stays with #4409.

These tests count the normalizations and fingerprints around a real
three-receipt chain and pin that verification answers are unchanged.
"""

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import action_receipt as R  # noqa: E402

KEY = b"an-action-receipt-test-key"
KEY2 = b"a-rotated-action-receipt-test-key"
SALT = "ab" * 32
NOW = "2026-01-01T00:00:00+00:00"


def _action(**overrides) -> dict:
    action = {
        "receipt_kind": "effect-crossing",
        "task": "task-1",
        "component": "ledger",
        "bundle": "1" * 64,
        "policy": "2" * 64,
        "capability": "db.insert",
        "approval": None,
        "worker": "worker-1",
        "input": {"row": {"amount": 10}},
        "input_origins": ["input"],
        "result": {"inserted": 1},
        "result_origins": [],
    }
    action.update(overrides)
    return action


def _actions() -> list[dict]:
    return [
        _action(task="task-1", capability="db.insert"),
        _action(task="task-2", capability="db.insert",
                approval={"request_id": "req-1", "use": "confirm"}),
        _action(receipt_kind="approval-use", task="task-2",
                capability="db.insert",
                approval={"request_id": "req-1", "use": "confirm"}),
    ]


def _chain() -> dict:
    return R.export_chain(KEY, session="session-1", actions=_actions(),
                          session_verdict="committed", salt=SALT, now=NOW)


def test_chain_verification_normalizes_the_ring_once(monkeypatch):
    """PERF-60: a three-receipt chain verified against a two-key ring
    normalized the ring 4 times and fingerprinted every key 8 times on base;
    it now normalizes once and fingerprints each key once."""
    ring_calls = []
    fingerprint_calls = []
    real_keyring = R._keyring
    real_key_id = R.key_id

    def counting_keyring(keys):
        ring_calls.append(1)
        return real_keyring(keys)

    def counting_key_id(key):
        fingerprint_calls.append(1)
        return real_key_id(key)

    chain = _chain()  # built before patching: writer-side fingerprints uncounted
    monkeypatch.setattr(R, "_keyring", counting_keyring)
    monkeypatch.setattr(R, "key_id", counting_key_id)
    verdict = R.verify_chain(chain, [KEY, KEY2])
    assert verdict.ok, verdict.reason
    assert len(ring_calls) == 1, f"ring normalized {len(ring_calls)} times"
    assert len(fingerprint_calls) == 2, \
        f"fingerprinted keys {len(fingerprint_calls)} times for a 2-key ring"


def test_single_receipt_still_normalizes_raw_keys(monkeypatch):
    """Anchor: the public single-receipt path still normalizes hostile raw
    keys itself — the pass-through is only for the chain's pre-validated ring."""
    ring_calls = []
    real_keyring = R._keyring

    def counting_keyring(keys):
        ring_calls.append(1)
        return real_keyring(keys)

    monkeypatch.setattr(R, "_keyring", counting_keyring)
    receipt = _chain()["receipts"][0]
    verdict = R.verify_receipt(receipt, KEY)
    assert verdict.ok, verdict.reason
    assert len(ring_calls) == 1
    # and a raw key SET still normalizes per call, failing closed on a
    # duplicate fingerprint with different bytes
    verdict = R.verify_receipt(receipt, [KEY, KEY2])
    assert verdict.ok, verdict.reason
    assert len(ring_calls) == 2


def test_tamper_detection_is_unchanged():
    """Anchor: altering one receipt member still refuses, with the same link."""
    chain = _chain()
    assert R.verify_chain(chain, KEY).ok
    tampered = copy.deepcopy(chain)
    tampered["receipts"][1]["task"] = "task-evil"
    verdict = R.verify_chain(tampered, KEY)
    assert not verdict.ok
    assert "receipt 1" in verdict.reason
    dropped = copy.deepcopy(chain)
    del dropped["receipts"][1]
    verdict = R.verify_chain(dropped, KEY)
    assert not verdict.ok
