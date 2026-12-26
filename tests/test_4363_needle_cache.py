"""PERF-13 (issue #4363): the registered-secret needle cache.

`redact_text` used to re-derive the needle set from every registered secret on
EVERY call — `_needles` walks each secret and renders every escaped face, then
`_replace_all` re-sorted — and the funnel runs on every trace event and every
recorded error message (~285 µs a call with 51 secrets registered, measured).
The derived list changes only when a secret is registered or forgotten, so it
is now cached under a generation counter bumped at those two points.

These tests pin both halves of that deal:

  * the perf pin counts `_needles` calls and demands that repeat redactions of
    an unchanged registry derive the needles ONCE;
  * the guard pins demand that redaction never lags a registration and never
    outlives a forget — the cache is invalidated in both directions — and that
    the cached answers are byte-identical to a fresh derivation, longest-first
    order included.
"""

import pytest

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import confidential as cf  # noqa: E402


@pytest.fixture(autouse=True)
def _no_secrets():
    cf.forget_secret_values()
    yield
    cf.forget_secret_values()


def test_repeat_redaction_derives_needles_once(monkeypatch):
    """The perf pin: 10 redactions over 20 secrets cost ONE derivation."""
    real = cf._needles
    calls = {"n": 0}

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(cf, "_needles", counting)
    for i in range(20):
        cf.register_secret_value(f"secret-token-{i:03d}-abcdefghijklmnop")
    text = "host trace line with no secrets in it at all"
    for _ in range(10):
        assert cf.redact_text(text) == text
    assert calls["n"] == 20, (
        f"PERF-13: {calls['n']} _needles calls for 10 redactions over 20 "
        "secrets — the needle cache is not engaging (one derivation = 20)")


def test_registration_invalidates_on_the_next_call():
    cf.register_secret_value("first-secret-value")
    assert cf.redact_text("leak first-secret-value") != "leak first-secret-value"
    # warm the cache, then register a NEW secret: it must scrub immediately
    cf.redact_text("warm the cache")
    cf.register_secret_value("second-secret-value")
    out = cf.redact_text("leak second-secret-value")
    assert "second-secret-value" not in out, (
        "a secret registered after the cache warmed was not scrubbed")


def test_forget_invalidates_on_the_next_call():
    cf.register_secret_value("forgettable-secret")
    assert cf.redact_text("leak forgettable-secret") != "leak forgettable-secret"
    cf.forget_secret_values()
    text = "leak forgettable-secret"
    assert cf.redact_text(text) == text, (
        "a forgotten secret is still being scrubbed")


def test_reregistration_after_forget_scrubs_again():
    cf.register_secret_value("cycle-secret")
    cf.forget_secret_values()
    cf.register_secret_value("cycle-secret")
    out = cf.redact_text("leak cycle-secret")
    assert "cycle-secret" not in out


def test_reregistering_the_same_value_keeps_scrubbing():
    cf.register_secret_value("same-secret")
    cf.register_secret_value("same-secret")  # idempotent add
    out = cf.redact_text("leak same-secret")
    assert "same-secret" not in out


def test_cached_answer_matches_a_fresh_derivation():
    """The memoed list must be byte-identical to deriving it by hand."""
    secrets = ["quote\"inside", "back\\slash", "non-ascii-héllo", b"bytes-\xff\xfe"]
    for s in secrets:
        cf.register_secret_value(s)
    texts = [
        "plain line without secrets",
        "leak quote\"inside here",
        "json face: \"quote\\\"inside\"",
        "repr face: 'back\\\\slash'",
        "bytes face: bytes-secret-\xff\xfe".encode("utf-8", "replace").decode("utf-8"),
    ]
    for text in texts:
        needles: set = set()
        for secret in cf._secret_values:
            cf._needles(secret, needles, cf._MIN_MARKABLE)
        expected = cf._replace_all(text, needles, cf.REDACTED)
        assert cf.redact_text(text) == expected, f"memo diverged on {text!r}"


def test_longest_first_order_is_preserved():
    """A needle containing another must render as ONE placeholder."""
    cf.register_secret_value("abcdef")
    cf.register_secret_value("abcdefgh")
    out = cf.redact_text(f"leak abcdefgh here")
    assert out == f"leak {cf.REDACTED} here", out


def test_no_secrets_returns_the_text_untouched():
    text = "anything at all"
    assert cf.redact_text(text) == text
    assert cf.redact_text("") == ""
    assert cf.redact_text(12345) == 12345


def test_call_text_still_scrubs_args_and_registered():
    cf.register_secret_value("registered-secret")
    out = cf.redact_call_text("failed with arg-value and registered-secret",
                              args=["arg-value"])
    assert "arg-value" not in out and "registered-secret" not in out
