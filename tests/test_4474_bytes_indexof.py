"""P5-TC-003 (issue #4474): `indexOf` on a Bytes receiver was admitted.

The builtin signature row for `indexOf` uses the "sized" receiver family
(`Str`/`Bytes`/`List`), and the `@member` needle placeholder resolves to
None for a Bytes receiver — so `b.indexOf(x)` on `b: Bytes` compiled with
ANY needle type (Str, Int, List[Int], Bytes) and then diverged at runtime:
the py helper raises TypeError, ts silently returns -1. No tier implements
a Bytes receiver: docs/stdlib-2.0.md lists Str and List receivers, and the
py helper's own docstring answers "a Str receiver or a List one".

`builtin_check` (shared by all four call sites, so both strata) now refuses
a Bytes receiver in check position with a T1 mismatch and a hint pointing at
the portable byte surface (`byte_at` over `bytes_to_list`, or `b.text()`).
This deliberately deviates from the finding's suggested fix (resolve
`@member` for Bytes): no tier implements Bytes `indexOf`, so widening the
checker would admit what the tiers cannot run — the repo's rule for
non-portable operations is a compile refusal (the `Str` index-operator
precedent). If Bytes `indexOf` is wanted, it is a feature to implement on
every tier plus a docs entry, not a checker patch.

Scoped to P5-TC-003 only; the other findings in #4474 stay open.
"""

import pytest

from revl import RevlError, compile_source


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        compile_source(src, "t.rvl")
    return info.value


@pytest.mark.parametrize("needle", ['"a"', "1", "[1]", "n"])
def test_bytes_receiver_refused_whatever_the_needle(needle):
    src = f"fn f(b: Bytes, n: Bytes) -> Int {{ return b.indexOf({needle}) }}\n"
    err = _refusal(src)
    assert err.code == "T1"
    assert "builtin `indexOf` has no Bytes receiver" in err.message


def test_bytes_receiver_two_arg_form_keeps_its_pinned_message():
    """The pre-existing two-argument refusal message is pinned by
    test_selfhost_lower.py::test_index_of_takes_an_optional_start_index
    (reference/selfhost agreement) and must not drift."""
    err = _refusal("fn f(b: Bytes) -> Int { return b.indexOf(1, 0) }\n")
    assert err.message == ("builtin `indexOf` takes a start index only on a "
                           "Str or List receiver, got `Bytes`")


def test_str_and_list_receivers_unchanged():
    compile_source('fn f(s: Str) -> Int { return s.indexOf("a") }\n', "t.rvl")
    compile_source('fn f(s: Str) -> Int { return s.indexOf("a", 2) }\n', "t.rvl")
    compile_source("fn f(xs: List[Int]) -> Int { return xs.indexOf(1) }\n", "t.rvl")
    compile_source('fn f(xs: List[Str]) -> Int { return xs.indexOf("a") }\n', "t.rvl")


def test_list_receiver_still_checks_its_needle():
    err = _refusal('fn f(xs: List[Int]) -> Int { return xs.indexOf("a") }\n')
    assert "builtin `indexOf` argument" in err.message


def test_bytes_portable_surface_unchanged():
    compile_source("fn f(b: Bytes) -> Str { return b.text() }\n", "t.rvl")
    compile_source("fn f(b: Bytes) -> Int { return b.length() }\n", "t.rvl")


def test_other_receiver_families_unchanged():
    """The pre-existing family refusal still fires with its own message."""
    err = _refusal("fn f(o: Opt[Int]) -> Int { return o.indexOf(1) }\n")
    assert "needs a Str/Bytes/List receiver" in err.message
