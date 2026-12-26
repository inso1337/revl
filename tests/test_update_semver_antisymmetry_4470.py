"""Issue #4470, finding P4-UPD-001: `Version` ordering violated antisymmetry.

`Version.__lt__` compared precedence (triple, then prerelease) while the
dataclass-default `__eq__` compared every field, including build metadata and
the spelling of a numeric prerelease identifier. For two versions of equal
precedence that differed only in those, `__eq__` was False and `__lt__` was
False in both directions, so `__gt__` (``not self <= other``) was True in both
directions: ``a > b`` and ``b > a`` were both true. The update gate
(`identity._availability`: ``latest > current``) could therefore be driven
either way by build-metadata spelling.

The fix makes `__eq__`/`__hash__` precedence-based, consistent with `__lt__`.
These tests drive the public `Version` API. On the base commit the dataclass
default `__eq__` is field-based, so the equivalence and antisymmetry tests
fail (RED); with the fix they pass (GREEN).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.update.semver import Version, bump_kind  # noqa: E402

# Equal-precedence pairs that differ only in build metadata or in the spelling
# of a numeric prerelease identifier. The semver spec ignores build metadata
# and compares numeric identifiers numerically, so each pair is equivalent.
EQUIVALENT = [
    ("1.0.0+build1", "1.0.0+build2"),
    ("1.0.0-01", "1.0.0-1"),
    ("1.0.0-alpha", "1.0.0-alpha+build"),
    ("1.0.0-1+build.7", "1.0.0-1+build.9"),
]


def test_equal_precedence_differs_only_in_build_or_spelling_are_equal():
    for a_s, b_s in EQUIVALENT:
        a, b = Version.parse(a_s), Version.parse(b_s)
        assert a == b, f"{a_s} and {b_s} have equal precedence and must be equal"
        assert not (a != b)


def test_ordering_is_antisymmetric_for_equivalent_versions():
    for a_s, b_s in EQUIVALENT:
        a, b = Version.parse(a_s), Version.parse(b_s)
        assert not (a > b and b > a), f"antisymmetry violated for {a_s} / {b_s}"
        assert not (a < b) and not (b < a)
        assert not (a > b) and not (b > a)


def test_equivalent_versions_are_mutually_accessible_not_strictly_ordered():
    for a_s, b_s in EQUIVALENT:
        a, b = Version.parse(a_s), Version.parse(b_s)
        assert a <= b and b <= a
        assert a >= b and b >= a


def test_equal_versions_hash_eq_and_collapse_in_sets_and_dicts():
    for a_s, b_s in EQUIVALENT:
        a, b = Version.parse(a_s), Version.parse(b_s)
        assert hash(a) == hash(b), f"equal versions must hash equally: {a_s}/{b_s}"
        assert len({a, b}) == 1
        d = {a: "first"}
        d[b] = "second"
        assert len(d) == 1 and d[a] == "second"


def test_distinct_versions_keep_their_strict_ordering():
    cases = [
        ("1.0.0", "2.0.0"),
        ("1.0.0-alpha", "1.0.0"),
        ("1.0.0-alpha", "1.0.0-beta"),
        ("1.0.0-2", "1.0.0-10"),
        ("1.2.3", "1.2.4"),
        ("1.3.0", "1.2.4"),
    ]
    for a_s, b_s in cases:
        a, b = Version.parse(a_s), Version.parse(b_s)
        assert a != b
        # exactly one direction is strictly less; antisymmetry holds
        assert (a < b) != (b < a)
        assert (a < b) == (b > a)
        assert (a > b) == (b < a)


def test_numeric_prerelease_identifiers_still_compare_numerically():
    assert Version.parse("1.0.0-2") < Version.parse("1.0.0-10")
    assert Version.parse("1.0.0-1") < Version.parse("1.0.0-alpha")


def test_str_still_preserves_the_original_spelling():
    assert str(Version.parse("v2.1.0+build.7")) == "2.1.0+build.7"
    assert str(Version.parse("1.0.0-01")) == "1.0.0-01"


def test_bump_kind_is_unchanged():
    assert bump_kind(Version.parse("1.2.3"), Version.parse("2.0.0")) == "major"
    assert bump_kind(Version.parse("1.2.3"), Version.parse("1.3.0")) == "minor"
    assert bump_kind(Version.parse("1.2.3"), Version.parse("1.2.4")) == "patch"
    assert bump_kind(Version.parse("1.2.3"), Version.parse("1.2.3")) == "none"


def test_comparison_with_a_non_version_is_not_implemented():
    a = Version.parse("1.0.0")
    assert a.__eq__("1.0.0") is NotImplemented
    assert a != "1.0.0"
