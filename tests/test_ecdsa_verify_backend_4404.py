"""Verification routing and Jacobian arithmetic for issue #4404 (PERF-55).

`ecdsa_verify` used to run in affine coordinates, paying one modular inversion
per point addition (hundreds per verification) on the per-candidate-offer path,
and it never consulted the optional `cryptography` backend that signing uses.
Issue #4404 prescribes three changes, and this file pins each of them:

  * the pure path now runs in Jacobian coordinates, so a whole verification
    pays ONE inversion (the conversion back to affine) instead of one per
    point addition;
* the decoded public point is memoized in a bounded cache, so an
    operator-pinned key already validated once is not re-validated per offer;
  * verification routes through `_ecdsa_backend` when it is installed, and
    treats a backend that raises as absent rather than failing.

`cryptography` is a HARD import here for the same reason it is in
`tests/test_ecdsa_differential.py`: a check that vanishes when the library is
absent would vanish precisely on the machines least likely to have it, and
silently report SKIPPED forever (item 430, item 433). The backend-agreement
tests below assert the probe is available rather than skipping.

Deterministic inputs: every random draw comes from a seeded `random.Random`.
No test here measures wall-clock time; the performance claim is pinned
structurally (which helpers run, how many inversions), because timing assertions
are flaky in CI.
"""

from __future__ import annotations

import random

import pytest

# Hard, deliberately. See the module docstring.
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: F401

from revl import _ecdsa_backend
from revl import tee_quote as tq
from revl.tee_quote import (
    CURVE_P256,
    CURVE_P384,
    Curve,
    QuoteFormatError,
    _on_curve,
    ecdsa_sign_pure,
    ecdsa_verify,
    ecdsa_verify_pure,
)

CURVES = [CURVE_P256, CURVE_P384]


@pytest.fixture(autouse=True)
def _empty_decode_cache():
    """The decode cache is module-level and survives between tests; each test
    here starts from an empty one so call counts are exact."""
    tq._DECODE_CACHE.clear()
    yield
    tq._DECODE_CACHE.clear()


def _keypair(curve: Curve, draw: random.Random) -> tuple[int, bytes]:
    """A private scalar and its raw `X || Y` public key, derived with the
    affine helper so this file does not depend on signing routing."""
    scalar = draw.randrange(1, curve.n)
    point = tq._mul(curve, scalar, (curve.gx, curve.gy))
    assert point is not None
    width = curve.coord_len
    public = point[0].to_bytes(width, "big") + point[1].to_bytes(width, "big")
    return scalar, public


# ---------------------------------------------------------------------------
# Jacobian arithmetic agrees with the affine arithmetic it replaces
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("curve", CURVES, ids=lambda c: c.name)
def test_jacobian_scalar_multiplication_matches_the_affine_one(curve):
    """The refactor's core property: the same group, the same results, so every
    committed vector and fixture keeps its meaning."""
    draw = random.Random(0x4404 + curve.order_len)
    generator = (curve.gx, curve.gy)
    for _ in range(20):
        scalar = draw.randrange(1, curve.n)
        point = tq._mul(curve, draw.randrange(1, curve.n), generator)
        assert point is not None
        affine = tq._mul(curve, scalar, point)
        jacobian = tq._jacobian_to_affine(
            curve, tq._mul_jacobian(curve, scalar, point))
        assert jacobian == affine, (curve.name, scalar)


def test_the_jacobian_identity_and_inverse_behave_as_in_affine():
    curve = CURVE_P256
    generator = (curve.gx, curve.gy)
    assert tq._mul_jacobian(curve, 0, generator) is None
    assert tq._jacobian_to_affine(curve, None) is None
    assert tq._jacobian_add(curve, None, (*generator, 1)) == (*generator, 1)
    assert tq._jacobian_add(curve, (*generator, 1), None) == (*generator, 1)
    negated = (generator[0], (-generator[1]) % curve.p)
    assert tq._jacobian_to_affine(
        curve, tq._jacobian_add(curve, (*generator, 1), (*negated, 1))) is None
    # the Y == 0 guard: doubling must not divide by zero even off-curve
    assert tq._jacobian_double(curve, (5, 0, 1)) is None


# ---------------------------------------------------------------------------
# the pure verifier runs in Jacobian coordinates, one inversion per verify
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("curve", CURVES, ids=lambda c: c.name)
def test_the_pure_verifier_never_touches_the_affine_arithmetic(curve,
                                                               monkeypatch):
    """Structural pin for PERF-55: with the affine helpers made unusable, the
    pure verifier still answers, and it converts back to affine exactly once
    per verification (one inversion), not once per point addition."""
    draw = random.Random(0x4405 + curve.order_len)
    scalar, public = _keypair(curve, draw)
    message = b"jacobian routing"
    signature = ecdsa_sign_pure(curve, scalar, message)

    def refuse(*_args, **_kwargs):
        raise AssertionError("the affine arithmetic was reached")

    conversions = []
    real_to_affine = tq._jacobian_to_affine

    def counting_to_affine(c, point):
        conversions.append(point)
        return real_to_affine(c, point)

    monkeypatch.setattr(tq, "_mul", refuse)
    monkeypatch.setattr(tq, "_add", refuse)
    monkeypatch.setattr(tq, "_jacobian_to_affine", counting_to_affine)
    assert ecdsa_verify_pure(curve, public, message, signature) is True
    assert ecdsa_verify_pure(curve, public, b"other message", signature) is False
    assert len(conversions) == 2, conversions


# ---------------------------------------------------------------------------
# the backend and the pure verifier agree, in both directions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("curve", CURVES, ids=lambda c: c.name)
def test_the_backend_and_the_pure_verifier_agree(curve):
    """Valid signatures, wrong messages, and mutated signatures: both paths
    must give the same verdict on every input, which is what lets production
    route through either one. The probe is asserted, not skipped around."""
    assert _ecdsa_backend.probe().available, _ecdsa_backend.probe()
    draw = random.Random(0x4406 + curve.order_len)
    for _ in range(12):
        scalar, public = _keypair(curve, draw)
        message = draw.randbytes(draw.randrange(0, 100))
        signature = ecdsa_sign_pure(curve, scalar, message)
        assert ecdsa_verify(curve, public, message, signature) is True
        assert ecdsa_verify_pure(curve, public, message, signature) is True
        wrong = message + b"!"
        assert ecdsa_verify(curve, public, wrong, signature) is False
        assert ecdsa_verify_pure(curve, public, wrong, signature) is False
        mutated = bytearray(signature)
        mutated[draw.randrange(len(mutated))] ^= 1 << draw.randrange(8)
        assert ecdsa_verify(curve, public, message, bytes(mutated)) == \
            ecdsa_verify_pure(curve, public, message, bytes(mutated))


# ---------------------------------------------------------------------------
# routing: backend when available, pure when absent or broken
# ---------------------------------------------------------------------------


def test_verification_routes_through_the_backend_when_it_is_available(
        monkeypatch):
    assert _ecdsa_backend.probe().available, _ecdsa_backend.probe()
    calls = []
    real_verify = _ecdsa_backend.verify

    def counting_verify(*args, **kwargs):
        calls.append(args)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(_ecdsa_backend, "verify", counting_verify)
    scalar, public = _keypair(CURVE_P256, random.Random(0x4407))
    signature = ecdsa_sign_pure(CURVE_P256, scalar, b"routed")
    assert ecdsa_verify(CURVE_P256, public, b"routed", signature) is True
    assert len(calls) == 1, calls


def test_verification_stays_pure_when_the_backend_is_absent(monkeypatch):
    monkeypatch.setattr(_ecdsa_backend, "_probe",
                        _ecdsa_backend.Probe(False, "pinned absent by the test"))

    def refuse(*_args, **_kwargs):
        raise AssertionError("the backend was reached")

    monkeypatch.setattr(_ecdsa_backend, "verify", refuse)
    scalar, public = _keypair(CURVE_P256, random.Random(0x4408))
    signature = ecdsa_sign_pure(CURVE_P256, scalar, b"pure")
    assert ecdsa_verify(CURVE_P256, public, b"pure", signature) is True
    assert ecdsa_verify(CURVE_P256, public, b"other", signature) is False


def test_a_backend_that_raises_is_treated_as_absent(monkeypatch):
    """Verification is on the peer-offer path; a broken optional dependency
    must not take it down. The pure path answers instead."""
    assert _ecdsa_backend.probe().available, _ecdsa_backend.probe()

    def broken(*_args, **_kwargs):
        raise RuntimeError("the backend exploded")

    monkeypatch.setattr(_ecdsa_backend, "verify", broken)
    scalar, public = _keypair(CURVE_P256, random.Random(0x4409))
    signature = ecdsa_sign_pure(CURVE_P256, scalar, b"fallback")
    assert ecdsa_verify(CURVE_P256, public, b"fallback", signature) is True
    assert ecdsa_verify(CURVE_P256, public, b"other", signature) is False


# ---------------------------------------------------------------------------
# the decode cache: validated once, refusals never cached, bounded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("curve", CURVES, ids=lambda c: c.name)
def test_an_off_curve_key_still_raises_and_is_never_cached(curve):
    """The QuoteFormatError contract is unchanged, with the backend available
    or not, and a refused key raises on EVERY call: refusals are not memoized,
    so caching cannot turn a configuration error into a silent acceptance."""
    assert _ecdsa_backend.probe().available, _ecdsa_backend.probe()
    draw = random.Random(0x440A + curve.order_len)
    scalar, public = _keypair(curve, draw)
    width = curve.coord_len
    x = int.from_bytes(public[:width], "big")
    y = (int.from_bytes(public[width:], "big") + 1) % curve.p
    assert not _on_curve(curve, (x, y)), "the tampered point must be off-curve"
    tampered = x.to_bytes(width, "big") + y.to_bytes(width, "big")
    signature = ecdsa_sign_pure(curve, scalar, b"m")
    for verify in (ecdsa_verify, ecdsa_verify_pure):
        for _ in range(2):
            with pytest.raises(QuoteFormatError,
                               match="not a point on the curve"):
                verify(curve, tampered, b"m", signature)
    assert tq._DECODE_CACHE == {}, tq._DECODE_CACHE


@pytest.mark.parametrize("curve", CURVES, ids=lambda c: c.name)
def test_a_decoded_key_is_validated_once_and_then_memoized(curve, monkeypatch):
    draw = random.Random(0x440B + curve.order_len)
    scalar, public = _keypair(curve, draw)
    signature = ecdsa_sign_pure(curve, scalar, b"cached")
    validations = []
    real_on_curve = tq._on_curve

    def counting_on_curve(c, point):
        validations.append(point)
        return real_on_curve(c, point)

    monkeypatch.setattr(tq, "_on_curve", counting_on_curve)
    assert ecdsa_verify(curve, public, b"cached", signature) is True
    assert ecdsa_verify(curve, public, b"cached", signature) is True
    assert ecdsa_verify_pure(curve, public, b"cached", signature) is True
    assert len(validations) == 1, validations


def test_the_decode_cache_is_bounded():
    """A peer spraying distinct keys must not grow the cache without limit:
    at the limit a fresh key still decodes correctly but is not stored."""
    curve = CURVE_P256
    scalar, public = _keypair(curve, random.Random(0x440C))
    expected = tq._mul(curve, scalar, (curve.gx, curve.gy))
    for index in range(tq._DECODE_CACHE_LIMIT):
        tq._DECODE_CACHE[("filler", index, 0, index.to_bytes(4, "big"))] = (1, 2)
    assert len(tq._DECODE_CACHE) == tq._DECODE_CACHE_LIMIT
    assert tq._decode_public_key(curve, public) == expected
    assert len(tq._DECODE_CACHE) == tq._DECODE_CACHE_LIMIT, "grew past the limit"
    tq._DECODE_CACHE.popitem()
    assert tq._decode_public_key(curve, public) == expected
    assert len(tq._DECODE_CACHE) == tq._DECODE_CACHE_LIMIT, "not stored"
