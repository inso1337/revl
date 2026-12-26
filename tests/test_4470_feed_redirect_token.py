"""P4-UPD-006 (#4470): a same-host https->http redirect kept the bearer token.

`_NoCrossHostAuth.redirect_request` dropped the Authorization header only
when the redirect changed the HOST. A downgrade redirect —
`https://feed.example.com/a` answering `302 Location: http://feed.example.com/b`
— kept the header, so the token travelled in cleartext to a network attacker
who could downgrade the connection, on a host whose cleartext policy
(`token_host_allowed`) explicitly forbids it.

The handler now re-checks the full token policy for the redirect target:
the header is dropped when the host changed OR `token_host_allowed` refuses
the new URL. The host rule is kept alongside, so the change only ever drops
more headers than before — a cross-host redirect to another allowlisted
https host is still dropped, where the finding's literal fix ("drop unless
token_host_allowed") would have kept it.
"""

import urllib.request

import pytest

from revl.update import feed as feed_module


class _FP:
    """Dummy fp: redirect_request only reads the request and the new URL."""


def _redirect(req_url: str, newurl: str, monkeypatch) -> str:
    """Run one redirect through the handler; answer kept/dropped/None."""
    monkeypatch.setattr(feed_module, "_ACTIVE_API_HOST", "feed.example.com")
    handler = feed_module._NoCrossHostAuth()
    req = urllib.request.Request(
        req_url, headers={"Authorization": "Bearer s3cret"})
    new = handler.redirect_request(req, _FP(), 302, "Found", {}, newurl)
    if new is None:
        return "no-redirect"
    return "kept" if new.get_header("Authorization") else "dropped"


def test_a_same_host_downgrade_redirect_drops_the_authorization_header(
        monkeypatch):
    """The finding's reproducer: https->http on the same token-allowed host
    must not carry the bearer token into cleartext."""
    assert _redirect("https://feed.example.com/a",
                     "http://feed.example.com/b", monkeypatch) == "dropped"


def test_a_same_host_https_redirect_keeps_the_authorization_header(
        monkeypatch):
    """Control: an ordinary same-host https redirect is unaffected."""
    assert _redirect("https://feed.example.com/a",
                     "https://feed.example.com/b", monkeypatch) == "kept"


def test_a_cross_host_redirect_still_drops_the_authorization_header(
        monkeypatch):
    """Control: the pre-existing cross-host rule is unchanged."""
    assert _redirect("https://feed.example.com/a",
                     "https://other.example.com/b", monkeypatch) == "dropped"


def test_a_cross_host_redirect_to_an_allowlisted_host_still_drops(
        monkeypatch):
    """Pins the deliberate deviation from the finding's literal fix: the
    host rule stays, so even an allowlisted target never receives the token
    on a cross-host redirect."""
    monkeypatch.setattr(feed_module, "_TOKEN_HOSTS",
                        frozenset({"feed.example.com", "other.example.com"}))
    assert _redirect("https://feed.example.com/a",
                     "https://other.example.com/b", monkeypatch) == "dropped"


def test_a_loopback_cleartext_redirect_keeps_the_authorization_header(
        monkeypatch):
    """Control: loopback cleartext is allowed policy (local mirror / test
    fixture), so an http->http loopback redirect is unaffected."""
    monkeypatch.setattr(feed_module, "_ACTIVE_API_HOST", "127.0.0.1")
    handler = feed_module._NoCrossHostAuth()
    req = urllib.request.Request(
        "http://127.0.0.1:8000/a", headers={"Authorization": "Bearer s3cret"})
    new = handler.redirect_request(req, _FP(), 302, "Found", {},
                                   "http://127.0.0.1:9000/b")
    assert new is not None
    assert new.get_header("Authorization") == "Bearer s3cret"
