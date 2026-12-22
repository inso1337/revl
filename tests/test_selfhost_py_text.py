"""selfhost/py_text.rvl against the Python it spells: `repr` and
`json.dumps` (ensure_ascii) over every code point, and the committed table of
non-printable code points against the running Python's `str.isprintable`.

A Python whose Unicode database moved fails `test_the_table_is_this_pythons`;
regenerate `py_unprintable_ranges` from the ranges that test prints."""

from __future__ import annotations

import json
import sys
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from test_selfhost_sourcemap import _exec_emitted  # noqa: E402

_CHUNK = 4096

#: The Unicode version py_unprintable_ranges was generated from (Python 3.12).
#: The table only shapes message text, so on a Python with another Unicode
#: database the regenerate check and the full sweep skip; the fixed cases below
#: use code points stable across versions and run everywhere.
UNICODE_TABLES_VERSION = "15.0.0"

_same_unicode = pytest.mark.skipif(
    unicodedata.unidata_version != UNICODE_TABLES_VERSION,
    reason=f"py_unprintable_ranges is Unicode {UNICODE_TABLES_VERSION}; this "
           f"Python has Unicode {unicodedata.unidata_version}")


@pytest.fixture(scope="module")
def ns():
    return _exec_emitted(ROOT / "selfhost" / "py_text.rvl", "py_text")


def _python_ranges() -> list[int]:
    ranges: list[list[int]] = []
    for c in range(0x80, 0x110000):
        if not chr(c).isprintable():
            if ranges and ranges[-1][1] == c - 1:
                ranges[-1][1] = c
            else:
                ranges.append([c, c])
    return [x for pair in ranges for x in pair]


@_same_unicode
def test_the_table_is_this_pythons(ns):
    want = _python_ranges()
    assert list(ns["py_unprintable_ranges"]()) == want, (
        f"Python {sys.version.split()[0]} has a different non-printable set; "
        f"regenerate py_unprintable_ranges in selfhost/py_text.rvl: {want}")


@_same_unicode
def test_repr_and_json_agree_on_every_code_point(ns):
    checked = 0
    for start in range(0, 0x110000, _CHUNK):
        text = "".join(chr(c) for c in range(start, min(start + _CHUNK, 0x110000)))
        assert ns["py_repr_str"](text) == repr(text), hex(start)
        assert ns["json_quote"](text) == json.dumps(text), hex(start)
        checked += len(text)
    assert checked == 0x110000


@pytest.mark.parametrize("text", ["it's", 'say "hi"', "both ' and \"", "\x7f",
                                  "a\u200db", "\ufeff", "\u3000", "\u2000", "\U0001f600\U000e0001",
                                  "\\", "", "\ud800x"])
def test_quote_choice_and_single_escapes(ns, text):
    assert ns["py_repr_str"](text) == repr(text)
    assert ns["json_quote"](text) == json.dumps(text)


@pytest.mark.parametrize("value", [None, True, False, 0, -5, 2.5, 1e-07, 1e16,
                                   [1, "a", [None]], {"k": 2, "'": "\"\x7f"},
                                   "x\U0001f468\u200d\U0001f469"])
def test_values_agree(ns, value):
    assert ns["py_repr"](value) == repr(value)
    assert ns["json_dump"](value) == json.dumps(value, separators=(",", ":"))
