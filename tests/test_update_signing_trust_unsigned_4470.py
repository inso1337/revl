"""Issue #4470, finding P4-UPD-003: `require_signed(trust_unsigned=True)`
accepted a signed-but-INVALID release manifest.

`require_signed` returned ``None`` the moment ``trust_unsigned=True``, before
consulting the document, so a manifest that CARRIES a signature but whose
signature is invalid (a forgery) was accepted under the operator opt-out. The
opt-out is meant to accept a genuinely UNSIGNED release, not a bad signature.
The fix verifies whenever a signature is present (refusing an invalid one)
and still returns ``None`` for the opt-out.

These tests drive the public `require_signed`. On the base commit a tampered
(invalid) signature under ``trust_unsigned=True`` is accepted (returns
``None``), so the refusal test fails (RED); with the fix it raises (GREEN).
The valid-signature, unsigned, and ``trust_unsigned=False`` controls pass on
both.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.peer_identity import identity_from_seed, sign_record  # noqa: E402
from revl.update.errors import UpdateError  # noqa: E402
from revl.update.signing import (RELEASE_DOMAIN, require_signed,  # noqa: E402
                                 verify_manifest)

SEED = b"revl release signing fixture, not a production key"
IDENTITY = identity_from_seed("revl-release", SEED)
NOT_BEFORE = "2026-01-01T00:00:00Z"
NOT_AFTER = "2027-01-01T00:00:00Z"
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def _document() -> dict:
    return {
        "schema": "revl.release/1",
        "project": "revl",
        "version": "2.1.0",
        "tag": "v2.1.0",
        "commit": "a" * 40,
        "channel": "stable",
        "artifacts": [{
            "name": "revl-2.1.0.tar.gz",
            "kind": "sdist",
            "url": "https://example.invalid/revl-2.1.0.tar.gz",
            "sha256": "b" * 64,
            "size": 10,
        }],
        "live": False,
        "hostChanges": True,
        "pins": {"revl": "a" * 40, "cordis": None},
    }


def _keys() -> tuple[dict, ...]:
    return ({
        "keyId": IDENTITY.key_id,
        "publicKey": IDENTITY.public_key.hex(),
        "notBefore": NOT_BEFORE,
        "notAfter": NOT_AFTER,
    },)


def _signed() -> dict:
    return sign_record(RELEASE_DOMAIN, _document(), IDENTITY)


def _tampered() -> dict:
    document = _signed()
    document["version"] = "9.9.9"   # invalidates the signature
    return document


def test_trust_unsigned_still_refuses_a_forged_signature():
    forged = _tampered()
    assert "signature" in forged
    assert verify_manifest(forged, keys=_keys(), now=NOW)[0] is False
    with pytest.raises(UpdateError) as raised:
        require_signed(forged, trust_unsigned=True, keys=_keys(), now=NOW)
    assert raised.value.code == "UPDATE_UNSIGNED"


def test_trust_unsigned_still_accepts_a_validly_signed_release():
    # the opt-out contract (returns None) is preserved for a valid signature
    assert require_signed(_signed(), trust_unsigned=True, keys=_keys(),
                          now=NOW) is None


def test_trust_unsigned_still_accepts_a_genuinely_unsigned_release():
    assert require_signed(_document(), trust_unsigned=True, keys=_keys(),
                          now=NOW) is None


def test_trust_unsigned_false_still_returns_the_pin_for_a_valid_signature():
    assert require_signed(_signed(), trust_unsigned=False, keys=_keys(),
                          now=NOW) == {"keyId": IDENTITY.key_id,
                                       "notAfter": NOT_AFTER}


def test_trust_unsigned_false_still_refuses_a_forged_signature():
    with pytest.raises(UpdateError) as raised:
        require_signed(_tampered(), trust_unsigned=False, keys=_keys(),
                       now=NOW)
    assert raised.value.code == "UPDATE_UNSIGNED"
