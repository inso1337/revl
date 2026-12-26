"""PERF-38: unresolved_crossings precomputes activation-boundary index (issue #4387).

For every activation-scope `approval-consumed` record, the original code
sliced `records[index + 1:]` (an O(n) list copy) and scanned forward for the
next `header`/`generation`/`activation-complete` boundary — O(k·n) on a WAL
that crashed without `activation-complete`, paid on every
`--require-settled-wal` boot. The fix precomputes, in one reverse pass,
whether an `activation-complete` appears before the next boundary after each
position, making each check O(1).

These tests verify:
1. Correctness: identical results to the slice-and-scan approach.
2. Performance: no list slicing occurs during the per-record loop.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.wal import unresolved_crossings  # noqa: E402


def test_correctness_activation_complete_after_settles():
    """An activation-complete after the approval-consumed settles it."""
    records = [
        {"record": "approval-consumed", "requestId": "r", "use": 1,
         "seq": 2, "scope": "activation"},
        {"record": "activation-complete"},
    ]
    assert unresolved_crossings(records) == []


def test_correctness_generation_boundary_blocks_settlement():
    """A generation boundary before activation-complete means no settlement."""
    records = [
        {"record": "approval-consumed", "requestId": "r", "use": 1,
         "seq": 2, "scope": "activation"},
        {"record": "generation", "fromSeq": 3},
        {"record": "activation-complete"},
    ]
    result = unresolved_crossings(records)
    assert len(result) == 1
    assert result[0]["kind"] == "approval-consumed"


def test_correctness_header_boundary_blocks_settlement():
    """A header boundary before activation-complete means no settlement."""
    records = [
        {"record": "approval-consumed", "requestId": "r", "use": 1,
         "seq": 2, "scope": "activation"},
        {"record": "header"},
        {"record": "activation-complete"},
    ]
    result = unresolved_crossings(records)
    assert len(result) == 1


def test_correctness_no_boundary_no_settlement():
    """No activation-complete and no boundary means no settlement."""
    records = [
        {"record": "approval-consumed", "requestId": "r", "use": 1,
         "seq": 2, "scope": "activation"},
        {"record": "effect", "kind": "emission", "seq": 5},
    ]
    result = unresolved_crossings(records)
    # Both the unsettled emission and the approval-consumed are outstanding
    kinds = {r["kind"] for r in result}
    assert "approval-consumed" in kinds
    assert "emission" in kinds


def test_correctness_non_activation_scope_unaffected():
    """Non-activation-scope approval-consumed records are always outstanding."""
    records = [
        {"record": "approval-consumed", "requestId": "r", "use": 1, "seq": 2},
        {"record": "activation-complete"},
    ]
    result = unresolved_crossings(records)
    assert len(result) == 1


def test_correctness_multiple_approvals_mixed_scopes():
    """Multiple approval-consumed records with mixed scopes and boundaries."""
    records = [
        {"record": "approval-consumed", "requestId": "a", "use": 1,
         "seq": 1, "scope": "activation"},
        {"record": "activation-complete"},
        {"record": "approval-consumed", "requestId": "b", "use": 2,
         "seq": 3, "scope": "activation"},
        {"record": "generation", "fromSeq": 4},
        {"record": "activation-complete"},
        {"record": "approval-consumed", "requestId": "c", "use": 3,
         "seq": 5, "scope": "activation"},
        {"record": "activation-complete"},
    ]
    result = unresolved_crossings(records)
    # a: settled by AC at position 1
    # b: NOT settled (generation boundary at position 3 blocks AC at position 4)
    # c: settled by AC at position 6
    assert len(result) == 1
    assert result[0]["requestId"] == "b"


def test_no_slice_during_scan():
    """The per-record loop does not slice the records list.

    Uses a list subclass that tracks slice access. On the base code,
    `records[index + 1:]` creates a slice on every activation-scope
    approval-consumed record. With the fix, the reverse pass uses integer
    indexing only.
    """

    class SliceTrackingList(list):
        def __init__(self, *args):
            super().__init__(*args)
            self.slice_count = 0

        def __getitem__(self, key):
            if isinstance(key, slice):
                self.slice_count += 1
            return super().__getitem__(key)

    records = SliceTrackingList([
        {"record": "approval-consumed", "requestId": "a", "use": 1,
         "seq": 1, "scope": "activation"},
        {"record": "approval-consumed", "requestId": "b", "use": 2,
         "seq": 2, "scope": "activation"},
        {"record": "approval-consumed", "requestId": "c", "use": 3,
         "seq": 3, "scope": "activation"},
        {"record": "activation-complete"},
    ])
    unresolved_crossings(records)
    assert records.slice_count == 0, (
        f"expected 0 slice operations, got {records.slice_count} — "
        f"the O(n) slice is still present"
    )


def test_source_inspection_has_reverse_pass():
    """Verify the reverse-pass precompute is present."""
    import inspect
    from revl.wal import unresolved_crossings

    src = inspect.getsource(unresolved_crossings)
    assert "ac_before_boundary" in src, (
        "expected `ac_before_boundary` precompute in unresolved_crossings"
    )
    # The old slice pattern should be gone from the function body
    body_lines = []
    in_docstring = False
    for line in src.split("\n"):
        if '"""' in line:
            in_docstring = not in_docstring
            continue
        if not in_docstring:
            body_lines.append(line)
    body = "\n".join(body_lines)
    assert "records[index + 1:]" not in body, (
        "the O(n) slice `records[index + 1:]` should be gone from the body"
    )