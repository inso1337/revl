"""Issue #4367 (PERF-17): `src/revl/symbols.py` parsed the same buffer at
every reader — `resolve`/`_requires_of`/`_named`/`dependencies`/
`_service_params`/`_shapes` each called `Parser(text, name).parse()`
directly, re-parsing one buffer 3-5x per operation and bypassing the shared
parse memo `shared_parse.py` exists for (issue #2194).

The fix routes the four direct parse sites (`_parse`, `_requires_of`,
`_service_params`, `_shapes`) through `shared_parse.program`. Every symbols
reader only LOOKS at the tree (declarations/_starts, isolate, the requires
and service reads, shape/_changed), which is what the share requires; with
no scope open `shared_parse.program` is exactly `Parser(text,
name).parse()`, so CLI readers see no difference.

These tests count `Parser.parse` calls: inside one shared-parse scope the
symbol readers now parse a given `(text, name)` once where they parsed it
once per reader before; outside a scope nothing changes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import shared_parse, symbols  # noqa: E402
from revl.parser import Parser  # noqa: E402

TEXT = """
service Tickets {
  emission fn file(t: Str)
  emission fn withdraw(t: Str)
}
component Desk provides tickets: Tickets {
  provide tickets {
    fn file(t) { }
    fn withdraw(t) { }
  }
}
component Agent requires tickets: Tickets {
}
"""

OTHER = """
service Other {
  emission fn ping(t: Str)
}
"""


@pytest.fixture
def parse_calls(monkeypatch):
    """Count `Parser.parse` invocations, keyed by the parser's text."""
    calls: list[str] = []
    real = Parser.parse

    def counting(self):
        calls.append(getattr(self, "_source", "<unknown>"))
        return real(self)

    monkeypatch.setattr(Parser, "parse", counting)
    return calls


def test_symbol_readers_share_one_parse_within_a_tool_call_scope(parse_calls):
    """Inside the scope an MCP tool call opens (server.py `_call_tool`), the
    symbol readers parse a given `(text, name)` ONCE, where each reader
    parsed it before."""
    with shared_parse.scope():
        first = symbols.declarations(TEXT, "b.rvl")
        second = symbols.declarations(TEXT, "b.rvl")
        third = symbols.declarations(TEXT, "b.rvl")
    assert first == second == third
    assert [d.name for d in first] == ["Tickets", "Desk", "Agent"]
    assert parse_calls == [TEXT]          # one parse, not one per reader


def test_the_share_is_keyed_on_text_and_name(parse_calls):
    """A different text is a different parse; the same text under a different
    name is too — the memo never keys on a path (shared_parse.py's rules)."""
    with shared_parse.scope():
        symbols.declarations(TEXT, "b.rvl")
        symbols.declarations(OTHER, "b.rvl")
        symbols.declarations(TEXT, "c.rvl")
    assert parse_calls == [TEXT, OTHER, TEXT]


def test_outside_a_scope_nothing_changes(parse_calls):
    """With no scope open, `shared_parse.program` is exactly
    `Parser(text, name).parse()`: every reader parses, as before."""
    symbols.declarations(TEXT, "b.rvl")
    symbols.declarations(TEXT, "b.rvl")
    assert parse_calls == [TEXT, TEXT]


def test_a_parse_failure_is_shared_and_raises_the_same_error(parse_calls):
    """The memo shares a failure as well: the second reader raises the same
    error without re-parsing (shared_parse.py's rules)."""
    broken = "component Desk {\n  provide\n"
    with shared_parse.scope():
        with pytest.raises(symbols.SymbolError):
            symbols.declarations(broken, "b.rvl")
        with pytest.raises(symbols.SymbolError):
            symbols.declarations(broken, "b.rvl")
    assert parse_calls == [broken]
