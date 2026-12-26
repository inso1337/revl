"""_window_share refuses non-ASCII digit strings without crashing (issue #4473, F5).

WHAT WAS WRONG. `_window_share` checked `head.isdigit()` and `tail.isdigit()`
before calling `int()`. `str.isdigit()` returns True for many Unicode digit
characters that `int()` cannot parse — superscripts (`'²'`), circled digits,
Arabic-Indic digits (`'٤'`), and others. A window document with
`"share": "²/5"` passed the `isdigit()` guard and then `int('²')` raised an
uncaught `ValueError`, crashing whatever was parsing the document. Arabic-Indic
digits (`'٤/٥'`) parsed successfully as `4/5`, silently accepting a share the
document author did not write in ASCII.

WHAT IT DOES NOW. Both the head and the tail must be ASCII (`isascii()`) and
digits (`isdigit()`) before `int()` is called. `int()` is additionally wrapped
in `try/except ValueError` as defense in depth. Non-ASCII digit strings return
`None` (refused) instead of crashing or being silently reinterpreted.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.shadow_routing import _window_share  # noqa: E402


def test_ascii_share_parses():
    share = _window_share("1/20")
    assert share is not None
    assert share.numerator == 1
    assert share.denominator == 20


def test_zero_numerator_parses():
    share = _window_share("0/5")
    assert share is not None
    assert share.numerator == 0


def test_full_share_parses():
    share = _window_share("5/5")
    assert share is not None
    assert share.numerator == 5
    assert share.denominator == 5


def test_superscript_digit_is_refused_not_crash():
    """'²' (U+00B2) is isdigit() but int() cannot parse it."""
    assert _window_share("²/5") is None


def test_superscript_in_tail_is_refused():
    assert _window_share("1/⁵") is None


def test_arabic_indic_digits_are_refused():
    """'٤' (U+0664) and '٥' (U+0665) are isdigit() and int() parses them —
    but they are not ASCII and must not be silently accepted."""
    assert _window_share("٤/٥") is None


def test_circled_digit_is_refused():
    """'⑤' (U+2574) is isdigit() but int() cannot parse it."""
    assert _window_share("⑤/5") is None


def test_fullwidth_digits_are_refused():
    """'１' (U+FF11) is isdigit() and int() parses it — but not ASCII."""
    assert _window_share("１/５") is None


def test_mixed_ascii_and_unicode_is_refused():
    assert _window_share("1/٥") is None
    assert _window_share("٤/5") is None


def test_non_string_returns_none():
    assert _window_share(42) is None
    assert _window_share(None) is None
    assert _window_share(["1", "5"]) is None


def test_missing_separator_returns_none():
    assert _window_share("15") is None
    assert _window_share("") is None


def test_non_digit_returns_none():
    assert _window_share("a/5") is None
    assert _window_share("1/b") is None
    assert _window_share("1.5/5") is None


def test_invalid_share_returns_none():
    """ numerator > denominator is not a valid share."""
    assert _window_share("6/5") is None


def test_zero_denominator_returns_none():
    assert _window_share("1/0") is None


def test_negative_returns_none():
    assert _window_share("-1/5") is None
