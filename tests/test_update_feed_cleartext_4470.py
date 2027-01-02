"""Issue #4470, finding P4-UPD-002 (cleartext-http half): the update API base
accepted a cleartext `http://` URL to any remote host.

`api_base` validated only that the base is an http(s) URL with a host, so
`http://evil.example.com` was accepted — sending the feed token and release
metadata in the clear to a remote host. The fix refuses cleartext http to a
non-loopback host (loopback http remains allowed for a local mirror / test
fixture), matching the policy `token_host_allowed` already enforces for the
Authorization header.

These tests drive the public `api_base`. On the base commit a non-loopback
cleartext base is accepted (no `UpdateError`), so the refusal tests fail (RED);
with the fix they pass (GREEN). Loopback-http, https, and non-http(s) controls
pass on both.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.update.errors import UpdateError  # noqa: E402
from revl.update.feed import api_base  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("REVL_UPDATE_API_BASE", raising=False)


@pytest.mark.parametrize("base", ["http://evil.example.com",
                                  "http://github.com",
                                  "http://192.168.1.5/api",
                                  "http://example.com:8080/x"])
def test_a_cleartext_http_base_to_a_remote_host_is_refused(base):
    with pytest.raises(UpdateError) as raised:
        api_base(base)
    assert raised.value.code == "FEED_API_BASE"


@pytest.mark.parametrize("base", ["http://127.0.0.1:8000",
                                  "http://localhost:8000/base",
                                  "http://[::1]:9000"])
def test_a_loopback_cleartext_http_base_is_still_allowed(base):
    assert api_base(base) == base.rstrip("/")


@pytest.mark.parametrize("base", ["https://api.github.com",
                                  "https://evil.example.com/x"])
def test_an_https_base_to_any_host_is_still_allowed(base):
    assert api_base(base) == base.rstrip("/")


def test_a_non_http_scheme_is_still_refused():
    with pytest.raises(UpdateError) as raised:
        api_base("ftp://example.invalid")
    assert raised.value.code == "FEED_API_BASE"


def test_the_default_base_is_https_and_allowed():
    assert api_base(None).startswith("https://")
