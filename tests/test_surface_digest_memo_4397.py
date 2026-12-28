"""Issue #4397 (PERF-48): the surface content digests are memoized.

`state()` — and the CAS check `_surface_expected` feeds — re-serialized the
whole manifest and the whole class map per call (a full JSON dump plus SHA-256
of each) although both move only when the surface moves. `_surface_digests`
now memos the pair, keyed on the exact inputs of the computation: the
`self.ir` and `self._class_map` objects by identity, plus the
`(generation, surfaceEpoch)` pair. A repeated read over an unmoved surface
skips the serialization; a read over a moved one recomputes.

These tests hold the memo to its contract: a repeated read computes once and
answers the values a fresh computation gives; a rebind of either digested
object, a generation move, or an epoch move is a miss, never a stale hit — the
class-map rebind under held counters is the load-bearing case, the same shape
`test_admit_two_phase` proves the CAS itself must refuse on, and it is exactly
the case a counters-only key would get wrong; the answer is a copy, so a
caller that mutates it cannot poison the memo; and the reads that digest
something other than the live pair (the decision record's base hash) stay
fresh.
"""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from revl.mcp import session as _session  # noqa: E402
from revl.mcp.session import Session  # noqa: E402

# The same two compositions `test_admit_two_phase` uses: `_SRC_C` is a granted
# tool whose sole crossing is an immediate emission (class (c)); `_SRC_NOOP` is
# the SAME manifest whose provider no longer crosses, so the class-map digest
# moves while the manifest hash holds.
_SRC_C = (
    "extern emission fn announce(sink: Str, msg: Str) = @py { return }\n"
    "service Ops { emission[announce] fn shout(sink: Str, msg: Str) }\n"
    "component Agent provides ops: Ops {\n"
    "  provide ops { fn shout(sink, msg) { emit announce(sink, msg) } }\n"
    "}\n"
)

_SRC_NOOP = (
    "extern emission fn announce(sink: Str, msg: Str) = @py { return }\n"
    "service Ops { fn shout(sink: Str, msg: Str) }\n"
    "component Agent provides ops: Ops {\n"
    "  provide ops { fn shout(sink, msg) { } }\n"
    "}\n"
)


def _compile(src):
    from revl import compile_files
    p = os.path.abspath("base.rvl")
    return compile_files([p], sources={p: src})


def _surface_session(src=_SRC_C):
    """A Session with the surface fields set by hand — no runtime, so the memo
    is exercised without a live cordis composition (the same shape
    `test_admit_two_phase` uses for the CAS helper)."""
    from revl.mcp.approval import ClassMap
    s = Session()
    s.ir = _compile(src)
    s._class_map = ClassMap(s.ir)
    s._generation = 3
    s._surface_epoch = 5
    return s


@pytest.fixture
def counted(monkeypatch):
    """Count every fresh digest computation at the module-level functions the
    memoized read goes through."""
    calls = {"manifest": 0, "classmap": 0}
    real_manifest = _session._base_manifest_hash_of
    real_classmap = _session._class_map_digest_of

    def counting_manifest(ir):
        calls["manifest"] += 1
        return real_manifest(ir)

    def counting_classmap(class_map):
        calls["classmap"] += 1
        return real_classmap(class_map)

    monkeypatch.setattr(_session, "_base_manifest_hash_of", counting_manifest)
    monkeypatch.setattr(_session, "_class_map_digest_of", counting_classmap)
    return calls


def test_a_repeated_read_computes_once(counted):
    s = _surface_session()
    first = s._surface_digests()
    second = s._surface_digests()
    assert counted == {"manifest": 1, "classmap": 1}
    assert first == second
    assert first["baseManifestHash"] is not None
    assert first["classMapDigest"] is not None


def test_the_memo_answers_what_a_fresh_computation_gives(counted):
    s = _surface_session()
    served = s._surface_digests()
    assert served["baseManifestHash"] \
        == _session._base_manifest_hash_of(s.ir)
    assert served["classMapDigest"] \
        == _session._class_map_digest_of(s._class_map)


def test_a_rebound_ir_is_a_miss_even_when_the_content_compares_equal(counted):
    """`apply` rebinds `self.ir` to the candidate before `_generation` moves, so
    the counters alone cannot key the memo: a rebind must recompute even when
    the new object compares equal."""
    s = _surface_session()
    before = s._surface_digests()
    s.ir = copy.deepcopy(s.ir)
    after = s._surface_digests()
    assert counted == {"manifest": 2, "classmap": 2}
    assert after == before, "an equal-content rebind digests identically"


def test_a_rebound_class_map_under_held_counters_is_a_miss(counted):
    """The load-bearing case: the class map is rebound over a reclassified
    provider while the generation and epoch hold — the shape
    `test_admit_two_phase` proves the CAS must refuse on. A counters-only key
    would serve the stale digest here; the memo must recompute, and the digest
    must move."""
    from revl.mcp.approval import ClassMap
    s = _surface_session()
    before = s._surface_digests()
    s._class_map = ClassMap(_compile(_SRC_NOOP))
    after = s._surface_digests()
    assert counted == {"manifest": 2, "classmap": 2}
    assert after["baseManifestHash"] == before["baseManifestHash"], \
        "guard: the manifest must be held fixed"
    assert after["classMapDigest"] != before["classMapDigest"]


def test_a_generation_move_is_a_miss(counted):
    s = _surface_session()
    s._surface_digests()
    s._generation += 1
    s._surface_digests()
    assert counted == {"manifest": 2, "classmap": 2}


def test_an_epoch_move_is_a_miss(counted):
    """The turn adoption mutates `self.ir` in place and publishes the move by
    bumping the epoch in the same block — the counter half of the key."""
    s = _surface_session()
    s._surface_digests()
    s._surface_epoch += 1
    s._surface_digests()
    assert counted == {"manifest": 2, "classmap": 2}


def test_the_answer_is_a_copy(counted):
    """A caller used to hold a fresh dict; one that mutates its answer must not
    corrupt the memo for the next reader."""
    s = _surface_session()
    answer = s._surface_digests()
    answer["baseManifestHash"] = "sha256:tampered"
    answer["classMapDigest"] = "sha256:tampered"
    again = s._surface_digests()
    assert counted == {"manifest": 1, "classmap": 1}
    assert again["baseManifestHash"] != "sha256:tampered"
    assert again["classMapDigest"] != "sha256:tampered"
    assert again == s._surface_digests()


def test_the_decision_record_reads_stay_fresh(counted):
    """The load-bearing `_base_manifest_hash()` reads (the WAL decision record,
    forward recovery) do not come through `_surface_digests` and must keep
    computing fresh, memo or no memo."""
    s = _surface_session()
    s._surface_digests()
    s._surface_digests()
    assert counted["manifest"] == 1
    s._base_manifest_hash()
    s._base_manifest_hash()
    assert counted["manifest"] == 3


def test_an_unloaded_session_memos_the_none_digests(counted):
    s = Session()
    assert s._surface_digests() == {"baseManifestHash": None,
                                    "classMapDigest": None}
    assert s._surface_digests() == {"baseManifestHash": None,
                                    "classMapDigest": None}
    assert counted == {"manifest": 1, "classmap": 1}
