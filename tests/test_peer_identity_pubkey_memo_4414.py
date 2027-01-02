"""Issue #4414 (PERF-65): `PeerIdentity.public_key` derives once per identity,
not per access.

The derived key is invariant for the life of the frozen identity, but
`sign_record` reads `key_id` and `public_key` both, and `key_id` reads
`public_key` again, so before the fix every signature on the pool paths paid
two full scalar multiplications, and every extra read paid another. The
property now caches the derivation on first access in the instance dict
(`object.__setattr__` bypasses the frozen guard; the value is a deterministic
function of the fields). These tests count the derivations around the exact
pool-path shape and pin that the memoized bytes are the real derived key.
"""

import dataclasses
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import peer_identity as pi  # noqa: E402
from revl.peer_identity import identity_from_seed, sign_record  # noqa: E402
from revl.tee_quote import CURVE_P256, derive_public_key, public_key_id  # noqa: E402


def _identity(peer_id: str = "peer-a", seed: bytes = b"seed-for-4414"):
    return identity_from_seed(peer_id, seed)


def _counting_derivation(monkeypatch):
    """Replace the module-global derive_public_key with a counting wrapper."""
    calls = []
    real = pi.derive_public_key

    def counting(curve, private_key):
        calls.append(private_key)
        return real(curve, private_key)

    monkeypatch.setattr(pi, "derive_public_key", counting)
    return calls


def test_signing_derives_the_key_once_per_identity(monkeypatch):
    """The PERF-65 fix: the pool-path shape, where sign_record reads key_id and
    public_key per signature, derives once for the identity's whole life,
    not twice per signature."""
    calls = _counting_derivation(monkeypatch)
    identity = _identity()
    first = sign_record(b"domain", {"task": "t1"}, identity)
    second = sign_record(b"domain", {"task": "t2"}, identity)
    assert first["public_key"] == second["public_key"]
    assert identity.public_key == identity.public_key
    assert identity.key_id == identity.key_id
    assert len(calls) == 1, f"derived {len(calls)} times for one identity"


def test_distinct_identities_derive_independently(monkeypatch):
    """The cache is per identity: two identities derive once each, however
    often each is read."""
    calls = _counting_derivation(monkeypatch)
    a = _identity("peer-a", b"seed-a")
    b = _identity("peer-b", b"seed-b")
    assert a.public_key != b.public_key
    assert a.public_key == a.public_key
    assert b.public_key == b.public_key
    assert a.key_id != b.key_id
    assert len(calls) == 2, f"derived {len(calls)} times for two identities"


def test_memoized_key_is_the_real_derived_key():
    """Correctness anchor: the cached bytes are exactly what a fresh
    derivation gives, in every shape that reads them."""
    identity = _identity()
    expected = derive_public_key(CURVE_P256, identity.private_key)
    assert identity.public_key == expected
    assert identity.public_key == expected
    assert identity.key_id == public_key_id(expected)
    assert identity.public().public_key == expected
    record = sign_record(b"domain", {"task": "t"}, identity)
    assert record["public_key"] == expected.hex()
    assert record["key_id"] == public_key_id(expected)


def test_cache_does_not_leak_into_equality_or_hash():
    """The cache lives outside the dataclass fields: two identities with the
    same fields stay equal and hash equal whether or not either has derived."""
    a = _identity()
    b = _identity()
    _ = a.public_key  # populate only a's cache
    assert a == b
    assert hash(a) == hash(b)
    assert dataclasses.asdict(a) == dataclasses.asdict(b)


def test_identity_stays_frozen():
    """Memoization must not make the identity mutable."""
    identity = _identity()
    _ = identity.public_key
    with pytest.raises(dataclasses.FrozenInstanceError):
        identity.peer_id = "someone-else"
    with pytest.raises(AttributeError):
        identity.public_key = b"\x00"
