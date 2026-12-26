"""Issue #4423: the self-hosted gate types an optional chain's result.

`selfhost/lower.rvl`'s `tk_optchain` used to return an empty type, and
`tk_check_flat` skips the return-type compatibility check on an empty type, so
the gate ADMITTED what the reference REFUSES:

    fn f(o: Opt[Str]) -> Int { return o?.length() }

The reference refuses ("this function's return expects `Int`, got `Opt[Int]`");
the gate admitted it and emitted a `None` return from an `-> Int` function. The
fix computes the member's type on the unwrapped receiver and wraps the result in
`Opt[...]`, so the chain's type reaches the return check.

These rows live in their own file rather than in `tests/test_selfhost_lower.py`'s
ACCEPTED_PROGRAMS/REJECTED_PROGRAMS on purpose: those two lists are the scored
census/selfhost_oracle corpora, and `tests/fixtures/corpus_provenance.json`'s
selfhost_oracle floor (82% independent of generation 1 and up) has no headroom
for new loop-authored programs — every row added there is measured against that
floor. This file runs the same differential oracle (the reference's verdict and
message against the gate's) over the optchain surface without feeding the scored
lists. `tools/selfhost_oracle_tests.json` maps it to `lower.rvl` so the
affected-test selector still runs it on a selfhost/lower.rvl change.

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
    ("the issue's reproducer: the chain result reaches the return check",
     "fn f(o: Opt[Str]) -> Int { return o?.length() }\n", True),
    ("the field form of the same chain",
     "fn f(o: Opt[Str]) -> Int { return o?.length }\n", True),
    ("the accepting twin: the return position holds the Opt[Int]",
     "fn f(o: Opt[Str]) -> Opt[Int] { return o?.length() }\n", False),
    ("the field form accepting twin",
     "fn f(o: Opt[Str]) -> Opt[Int] { return o?.length }\n", False),
    ("a call whose wrapped result the return cannot hold",
     "fn f(o: Opt[Str]) -> Str { return o?.charAt(0) }\n", True),
    ("a call whose wrapped result the return holds",
     "fn f(o: Opt[Str]) -> Opt[Str] { return o?.charAt(0) }\n", False),
    ("a wrong wrapped result refuses",
     "fn f(o: Opt[Int]) -> Opt[Int] { return o?.to_str() }\n", True),
    ("a nested optional call refuses on the inner receiver",
     "fn f(o: Opt[Opt[Str]]) -> Opt[Int] { return o?.length() }\n", True),
    ("a nested optional field read stays unknown and admits",
     "fn f(o: Opt[Opt[Str]]) -> Opt[Int] { return o?.length }\n", False),
    ("an unknown member method stays unknown and admits",
     "fn f(o: Opt[Str]) -> Opt[Int] { return o?.nosuchmethod() }\n", False),
    ("a non-optional left still refuses",
     "fn f(s: Str) -> Int { return s?.length() }\n", True),
    ("a chain consumed by ?? admits",
     "fn f(o: Opt[Str]) -> Int { return o?.length() ?? 0 }\n", False),
    ("a map get through the chain admits",
     "fn f(m: Opt[Map[Str, Int]]) -> Opt[Int] { return m?.get(\"a\") }\n", False),
    ("a list length through the chain refuses the bare Int return",
     "fn f(o: Opt[List[Int]]) -> Int { return o?.length() }\n", True),
]


@pytest.mark.parametrize("name,src,ref_refuses", CASES, ids=[c[0] for c in CASES])
def test_optchain_verdicts_agree_with_the_reference(admit, name, src, ref_refuses):
    import test_selfhost_lower as lower_oracle

    ref_tag, _ = lower_oracle._ref(src)
    assert (ref_tag != "") == ref_refuses, (
        f"corpus bug: the reference's verdict for {name!r} is {ref_tag!r}, "
        f"expected refuses={ref_refuses}")
    lower_oracle._agree(admit, src)
