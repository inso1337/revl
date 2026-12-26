"""Update feed caps reply size and catches JSON parse escapes (issue #3111, P6-9 of #4489).

WHAT WAS WRONG. `update/feed.py::_request` read the whole reply with
`response.read()` and no size cap — one feed reply could allocate without
bound. `_get_json` caught only `(UnicodeDecodeError, json.JSONDecodeError)`
around `json.loads` — a huge-int `ValueError` (Python 3.11+ digit limit) or
deep-nesting `RecursionError` escaped as a raw exception instead of an
`UpdateError`.

WHAT IT DOES NOW. `_request` reads at most `MAX_FEED_BYTES + 1` bytes and
raises `UpdateError("FEED_RESPONSE", ...)` when the reply exceeds
`MAX_FEED_BYTES` (4 MiB, matching the providers transport). `_get_json`
catches `(UnicodeDecodeError, ValueError, RecursionError)` —
`JSONDecodeError` is a subclass of `ValueError`, so malformed JSON still
produces the same `FEED_RESPONSE` error.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.update import feed  # noqa: E402
from revl.update.errors import UpdateError  # noqa: E402

#: Hardcoded so the test also runs on the base (where the constant does not
#: exist yet) and fails on behavior, not on a missing attribute.
CAP = 4 * 1024 * 1024


class _FakeResponse:
    """A minimal urllib response stand-in yielding a fixed body."""

    def __init__(self, body: bytes):
        self._body = body
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._body) - self._pos
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _mock_open(body: bytes):
    return mock.patch.object(
        feed, "open_response", return_value=_FakeResponse(body))


def test_normal_size_response_is_read():
    body = json.dumps({"tag_name": "v1.0.0"}).encode()
    with _mock_open(body):
        result = feed._request("https://example.com/feed", None,
                               accept="application/json", timeout=5.0)
    assert result == body


def test_oversized_response_is_refused():
    """A reply larger than MAX_FEED_BYTES raises UpdateError, not a full read."""
    body = b"x" * (CAP + 1)
    with _mock_open(body):
        with pytest.raises(UpdateError, match="FEED_RESPONSE"):
            feed._request("https://example.com/feed", None,
                          accept="application/json", timeout=5.0)


def test_response_at_exact_cap_is_accepted():
    body = b"x" * CAP
    with _mock_open(body):
        result = feed._request("https://example.com/feed", None,
                               accept="application/json", timeout=5.0)
    assert len(result) == CAP


def test_get_json_huge_int_raises_update_error_not_value_error():
    """A 5000-digit integer in the feed JSON must become UpdateError, not an
    uncaught ValueError."""
    huge = b'{"tag_name": "v1.0.0", "n": ' + b"1" * 5000 + b"}"
    with _mock_open(huge):
        with pytest.raises(UpdateError, match="FEED_RESPONSE"):
            feed._get_json("https://example.com/feed", None, timeout=5.0)


def test_get_json_deep_nesting_raises_update_error_not_recursion_error():
    """Deeply nested JSON must become UpdateError, not an uncaught
    RecursionError."""
    deep = b"[" * 10000 + b"]" * 10000
    with _mock_open(deep):
        with pytest.raises(UpdateError, match="FEED_RESPONSE"):
            feed._get_json("https://example.com/feed", None, timeout=5.0)


def test_get_json_malformed_still_raises_update_error():
    """Ordinary malformed JSON still produces FEED_RESPONSE."""
    with _mock_open(b"{oops"):
        with pytest.raises(UpdateError, match="FEED_RESPONSE"):
            feed._get_json("https://example.com/feed", None, timeout=5.0)


def test_get_json_valid_still_parses():
    body = json.dumps({"tag_name": "v1.0.0", "assets": []}).encode()
    with _mock_open(body):
        result = feed._get_json("https://example.com/feed", None, timeout=5.0)
    assert result == {"tag_name": "v1.0.0", "assets": []}
