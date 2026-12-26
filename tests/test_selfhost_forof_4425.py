"""Issue #4425 (part): the self-hosted gate checks a `for ... of` iterable.

`selfhost/lower.rvl`'s statement type walk (`fb_walk`) inferred a `for` loop's
iterable but never checked its head, so the gate ADMITTED what the reference
REFUSES:

    fn f() -> Int { for (x of 42) { return x } return 0 }

The reference refuses ("`for ... of` iterates a `List[...]`, got `Int`"); the
gate admitted it and emitted `for x in 42:`, which raises `TypeError` at
runtime. The fix ports the reference's check (`lower.py`'s `_lower_pure_stmt`)
into `fb_walk`'s `for` arm: a known non-`List` iterable head refuses with the
reference's sentence, carrying the TYPE tag the type layer uses for the
code-less refusals it spells; an unknown (empty) iterable type stays silent,
as the reference's `iter_diag is None` does.

These rows live in their own file rather than in `tests/test_selfhost_lower.py`'s
ACCEPTED_PROGRAMS/REJECTED_PROGRAMS on purpose: those two lists are the scored
census/selfhost_oracle corpora, and `tests/fixtures/corpus_provenance.json`'s
selfhost_oracle floor (82% independent of generation 1 and up) has no headroom
for new loop-authored programs. `tools/selfhost_oracle_tests.json` maps this
file to `lower.rvl` so the affected-test selector still runs it on a
selfhost/lower.rvl change, and `tools/host_floor.json` lists it by exact path
under `oracle`.

Scope, stated rather than implied: provide-method bodies flatten their loop
heads into plain `expr` statements (`p_block_stmt` reads arms inline), and the
provide-method type walk (`mth_type_verdict`) checks neither `for` iterables
nor `while` conditions there — a broader pre-existing gap this row set does not
close. The rows below cover the statement walk the issue's reproducer lives in:
module `fn` bodies and `test` bodies, both walked by `fb_walk`.

The harness is the one every `tests/test_selfhost_*.py` builds: import
`test_selfhost_lower` and take its `_exec_emitted()` namespace (pytest's default
import mode already puts `tests/` on the path for this file).
"""

from __future__ import annotations

import pytest


def _admit():
    """`admit_src` off `selfhost/lower.rvl`, the shape every
    `tests/test_selfhost_*.py` builds it in."""
    import test_selfhost_lower as lower_oracle

    return lower_oracle._exec_emitted()["admit_src"]


@pytest.fixture(scope="module")
def admit():
    return _admit()


# (name, source, the reference refuses). The reference is the ground truth: a
# row whose expected verdict the reference contradicts is a corpus bug, and
# _agree then compares the gate's verdict, tag and message against it.
CASES = [
    ("the issue's reproducer: an Int iterable",
     "fn f() -> Int { for (x of 42) { return x } return 0 }\n", True),
    ("a Str iterable",
     "fn f() -> Int { for (c of \"hello\") { return 0 } return 0 }\n", True),
    ("a Map iterable",
     "fn f(m: Map[Str, Int]) -> Int { for (v of m) { return 0 } return 0 }\n", True),
    ("an Any iterable (known, not List)",
     "fn f(xs: Any) -> Int { for (x of xs) { return 0 } return 0 }\n", True),
    ("an Opt iterable",
     "fn f(o: Opt[List[Int]]) -> Int { for (x of o) { return 0 } return 0 }\n", True),
    ("a call result that is not a List",
     "fn g() -> Int { return 1 }\nfn f() -> Int { for (x of g()) { return 0 } return 0 }\n",
     True),
    ("a List iterable admits (control)",
     "fn f(xs: List[Int]) -> Int { for (x of xs) { return x } return 0 }\n", False),
    ("a call result that is a List admits (control)",
     "fn g() -> List[Int] { return [1] }\nfn f() -> Int { for (x of g()) { return x } return 0 }\n",
     False),
    ("a ?? yielding a List admits (control)",
     "fn f(o: Opt[List[Int]]) -> Int { for (x of o ?? []) { return 0 } return 0 }\n",
     False),
    ("the element type still binds in the body (control)",
     "fn f(xs: List[Int]) -> Int { for (x of xs) { let y: Str = x return 0 } return 0 }\n",
     True),
    ("a test body iterable is checked too",
     "fn f() -> Int { return 0 }\ntest \"t\" { for (x of 42) { } assert f() == 0 }\n", True),
    ("a test body List iterable admits (control)",
     "fn f() -> Int { return 0 }\ntest \"t\" { for (x of [1]) { } assert f() == 0 }\n", False),
]


@pytest.mark.parametrize("name,src,ref_refuses", CASES, ids=[c[0] for c in CASES])
def test_forof_verdicts_agree_with_the_reference(admit, name, src, ref_refuses):
    import test_selfhost_lower as lower_oracle

    ref_tag, _ = lower_oracle._ref(src)
    assert (ref_tag != "") == ref_refuses, (
        f"corpus bug: the reference's verdict for {name!r} is {ref_tag!r}, "
        f"expected refuses={ref_refuses}")
    lower_oracle._agree(admit, src)
