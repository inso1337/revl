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


# ------------------------------------------------- through the entry points
# A trailing line feed in a triple-quoted host or pin literal is refused.

import json  # noqa: E402
from pathlib import Path  # noqa: E402

from revl.composition import resolve_file  # noqa: E402
from revl.import_a2a import import_a2a  # noqa: E402
from revl.update.errors import UpdateError  # noqa: E402

SERVICES = """
service Probe {
  emission fn ping(note: Str) -> Str
}
"""

LF = "\n"


def _resolve(tmp_path: Path, host: str, pin: str | None):
    clause = f"\n    pinned {pin}" if pin is not None else ""
    (tmp_path / "services.rvl").write_text(SERVICES)
    (tmp_path / "base.rvl").write_text(f"""
composition Shop {{
  use "services.rvl"
  remote @probe provides probe: Probe
    at host({host}){clause}
}}
""")
    return resolve_file(str(tmp_path / "base.rvl"), str(tmp_path))


def test_plain_host_and_pin_literals_are_admitted(tmp_path):
    table = _resolve(tmp_path, '"127.0.0.1:8443"', f'"{PIN}"')
    assert table.rows[0].remote["pin"] == PIN


def test_triple_quoted_host_with_trailing_line_feed_is_refused(tmp_path):
    with pytest.raises(RevlError):
        _resolve(tmp_path, f'"""127.0.0.1:8443{LF}"""', None)


def test_triple_quoted_pin_with_trailing_line_feed_is_refused(tmp_path):
    with pytest.raises(RevlError):
        _resolve(tmp_path, '"127.0.0.1:8443"', f'"""{PIN}{LF}"""')


def _manifest(**overrides):
    document = {
        "schema": "revl.release/1", "project": "revl", "version": "2.1.0",
        "tag": "v2.1.0", "commit": "a" * 40, "channel": "stable",
        "artifacts": [{
            "name": "revl-2.1.0.tar.gz", "kind": "sdist",
            "url": "https://example.invalid/revl-2.1.0.tar.gz",
            "sha256": "b" * 64, "size": 10,
        }],
        "compat": {"language": "2.1.0", "gateApi": "1.0.0", "irVersion": 1,
                   "minPython": "3.11"},
        "live": False, "hostChanges": True,
        "pins": {"revl": "a" * 40, "cordis": None},
    }
    document.update(overrides)
    return document


def test_manifest_with_plain_values_parses():
    manifest.parse_manifest(_manifest())


@pytest.mark.parametrize("field", ["project", "commit"])
def test_manifest_value_with_trailing_line_feed_is_refused(field):
    value = _manifest()[field] + LF
    with pytest.raises(UpdateError):
        manifest.parse_manifest(_manifest(**{field: value}))


A2A_CARD = (Path(__file__).resolve().parent / "fixtures" / "a2a"
            / "billing.json")


def test_a2a_card_url_with_trailing_line_feed_is_refused():
    card = json.loads(A2A_CARD.read_text(encoding="utf-8"))
    import_a2a(dict(card), filename="card.json")
    card["url"] = card["url"] + LF
    with pytest.raises(RevlError):
        import_a2a(card, filename="card.json")
