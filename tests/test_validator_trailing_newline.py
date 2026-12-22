"""Input validators match the whole value: a trailing line feed is refused.

Python's `$` also matches just before one final "\\n", so a pattern anchored
with `$` and applied with `.match` accepts "valid\\n". Each validator below
must accept the plain value and refuse the same value with a trailing "\\n".
"""

import pytest

from revl import import_a2a, retention, scaffold, synthesize, tls_pin
from revl.errors import RevlError
from revl.mcp import http_face
from revl.mcp import schema as mcp_schema
from revl.update import manifest, semver

PIN = "ab" * 32

CASES = [
    ("tls_pin._PIN_RE", tls_pin._PIN_RE, PIN),
    ("synthesize._AUTHORITY_RE", synthesize._AUTHORITY_RE, "api.example.com:443"),
    ("synthesize._IDENT_RE", synthesize._IDENT_RE, "peer_one"),
    ("import_a2a._URL_RE", import_a2a._URL_RE, "https://agent.example.com/a2a"),
    ("import_a2a._IDENT_RE", import_a2a._IDENT_RE, "send_message"),
    ("manifest._HEX40", manifest._HEX40, "a" * 40),
    ("manifest._HEX64", manifest._HEX64, "b" * 64),
    ("manifest._PROJECT", manifest._PROJECT, "inso/revl"),
    ("manifest._URL", manifest._URL, "https://example.com/revl.tar.gz"),
    ("semver._VERSION", semver._VERSION, "1.2.3"),
    ("mcp.schema._IDENT", mcp_schema._IDENT, "Notes"),
    ("scaffold._IDENT", scaffold._IDENT, "Notes"),
    ("retention._RESIDENCE_RE", retention._RESIDENCE_RE, "eu-west"),
    ("http_face._template_regex", http_face._template_regex("/notes"),
     "/notes"),
]


@pytest.mark.parametrize("name,pattern,value", CASES, ids=[c[0] for c in CASES])
def test_validator_refuses_trailing_line_feed(name, pattern, value):
    assert pattern.match(value), f"{name} must accept {value!r}"
    assert pattern.match(value + "\n") is None, \
        f"{name} must refuse {value + chr(10)!r}"


def test_normalize_pin_refuses_trailing_line_feed():
    assert tls_pin.normalize_pin(PIN.upper()) == PIN
    with pytest.raises(ValueError):
        tls_pin.normalize_pin(PIN + "\n")


def test_check_address_refuses_trailing_line_feed():
    synthesize.check_address("api.example.com", doc="d", line=1, label="x")
    with pytest.raises(RevlError):
        synthesize.check_address("api.example.com\n", doc="d", line=1,
                                 label="x")


def test_scaffold_ident_refuses_trailing_line_feed():
    assert scaffold._ident("Notes", "name") == "Notes"
    with pytest.raises(scaffold.ScaffoldError):
        scaffold._ident("Notes\n", "name")
