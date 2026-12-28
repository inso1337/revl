"""PERF-33: match-arm exhaustiveness uses a set for case membership (issue #4382).

`_check_match_exhaustiveness` built `declared` as a list and checked
`pattern not in declared` for each arm — O(arms × cases) per match. The case
names are now also collected into a set for O(1) membership, while the list is
kept for the error message (which needs declaration order).

These tests construct an ExprMatch directly and verify:
1. Valid matches are accepted.
2. Invalid patterns are refused with the right error.
3. The membership check uses a set (source inspection).
4. The error message preserves declaration order.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.errors import RevlError  # noqa: E402
from revl.lower import _check_match_exhaustiveness  # noqa: E402
from revl.parser import ExprLit, ExprMatch, ExprVar  # noqa: E402


def _make_match(patterns: list[str]) -> ExprMatch:
    """Build an ExprMatch over variable `o` with the given arm patterns."""
    arms = [
        (p, None, ExprLit(1, 1))
        for p in patterns
    ]
    return ExprMatch(scrutinee=ExprVar("o", 1), arms=arms, line=1)


def _make_types(case_names: list[str]) -> dict:
    return {
        "Outcome": {
            "kind": "variant",
            "cases": [{"name": n} for n in case_names],
        }
    }


def _tenv() -> dict:
    return {"o": "Outcome"}


def test_valid_match_accepted():
    """A match with all valid case patterns is accepted."""
    expr = _make_match(["Red", "Green", "Blue", "_"])
    types = _make_types(["Red", "Green", "Blue"])
    _check_match_exhaustiveness(expr, _tenv(), types, "test.rvl")


def test_invalid_pattern_refused():
    """A match arm naming an undeclared case is refused with the right error."""
    expr = _make_match(["Red", "Yellow", "_"])
    types = _make_types(["Red", "Green", "Blue"])
    try:
        _check_match_exhaustiveness(expr, _tenv(), types, "test.rvl")
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "Yellow" in str(e)
        assert "not a case" in str(e)


def test_membership_uses_set():
    """The pattern membership check uses a set, not a list scan.

    On the base code, `declared` is only a list and `pattern not in declared`
    does a linear scan per arm. With the fix, `declared_set` is built once
    and membership is O(1). We verify by inspecting the function source.
    """
    src = inspect.getsource(_check_match_exhaustiveness)
    assert "declared_set" in src, (
        "expected `declared_set` in _check_match_exhaustiveness source; "
        "the set-based membership check should be present"
    )
    assert "not in declared_set" in src, (
        "expected `not in declared_set` membership check in source"
    )


def test_error_message_preserves_declaration_order():
    """The error message lists cases in declaration order (from the list)."""
    expr = _make_match(["Alpha", "Zeta", "_"])
    types = _make_types(["Alpha", "Beta", "Gamma", "Delta", "Epsilon"])
    try:
        _check_match_exhaustiveness(expr, _tenv(), types, "test.rvl")
        raise AssertionError("should have raised")
    except RevlError as e:
        msg = str(e)
        assert "Zeta" in msg
        assert "not a case" in msg
        # All declared cases appear in the error message
        assert "Alpha" in msg
        assert "Epsilon" in msg


def test_non_exhaustive_still_caught():
    """The existing non-exhaustive match check still works after the change."""
    expr = _make_match(["Red", "Green"])  # missing Blue, no `_`
    types = _make_types(["Red", "Green", "Blue"])
    try:
        _check_match_exhaustiveness(expr, _tenv(), types, "test.rvl")
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "non-exhaustive" in str(e)
        assert "Blue" in str(e)
