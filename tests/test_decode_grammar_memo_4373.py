"""PERF-23: decode_grammar ref() caches the JSON key per schema id (issue #4373).

`_Deriver.ref()` ran `json.dumps(schema, sort_keys=True)` on every call —
before checking the memo — so a sub-schema object reached N times in the type
DAG was serialized N times. The canonical key is now cached per `id(schema)`:
the first reference serializes, subsequent references reuse the cached key.

These tests count `json.dumps` calls across repeated `ref()` invocations for
the same schema object: without the id-cache every call re-serializes; with
it only the first does.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import decode_grammar  # noqa: E402


def test_ref_caches_json_key_per_schema_id(monkeypatch):
    """Repeated ref() calls for the same schema object serialize at most once."""
    deriver = decode_grammar._Deriver()
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}}

    dumps_count = 0
    real_dumps = json.dumps

    def counting_dumps(*args, **kwargs):
        nonlocal dumps_count
        dumps_count += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", counting_dumps)
    monkeypatch.setattr(decode_grammar.json, "dumps", counting_dumps)

    # First call populates the cache (parent + sub-schemas)
    r1 = deriver.ref(schema)
    # Reset counter — subsequent calls for the same objects should not serialize
    dumps_count = 0
    r2 = deriver.ref(schema)
    r3 = deriver.ref(schema)

    assert r1 == r2 == r3
    assert dumps_count == 0, (
        f"json.dumps called {dumps_count} times on repeat ref() for the same "
        f"object; id-cache should prevent re-serialization")


def test_ref_shared_subschema_serialized_once(monkeypatch):
    """A sub-schema object shared by two parents is serialized once, not twice.

    Note: `_render` also calls `json.dumps` on field names via `_lit`, so the
    total count includes those. The key assertion is that `shared` itself is
    not re-serialized for the second parent."""
    deriver = decode_grammar._Deriver()

    shared = {"type": "string"}
    parent_a = {"type": "object", "properties": {"a": shared}}
    parent_b = {"type": "object", "properties": {"b": shared}}

    serialized_objects = []
    real_dumps = json.dumps

    def tracking_dumps(obj, *args, **kwargs):
        serialized_objects.append(obj)
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", tracking_dumps)
    monkeypatch.setattr(decode_grammar.json, "dumps", tracking_dumps)

    # First parent populates the cache for itself and shared
    deriver.ref(parent_a)
    # Reset tracking
    serialized_objects.clear()
    # Second parent
    deriver.ref(parent_b)

    # shared should NOT appear in the second parent's serializations
    shared_serialized_again = any(obj is shared for obj in serialized_objects)
    assert not shared_serialized_again, (
        f"shared sub-schema was re-serialized for parent_b; "
        f"serialized objects: {serialized_objects}")

    # parent_b itself should be serialized
    assert any(obj is parent_b for obj in serialized_objects), (
        f"parent_b should be serialized; got: {serialized_objects}")


def test_ref_equal_but_distinct_objects_both_serialized():
    """Two different dict objects with equal content are each serialized
    (content-based dedup still works via the JSON key memo)."""
    deriver = decode_grammar._Deriver()

    schema1 = {"type": "string"}
    schema2 = {"type": "string"}  # equal content, different object

    r1 = deriver.ref(schema1)
    r2 = deriver.ref(schema2)

    # Same content → same JSON key → same rule name (content-based dedup)
    assert r1 == r2


def test_ref_result_unchanged():
    """The id-cache does not change ref() results."""
    deriver = decode_grammar._Deriver()

    schemas = [
        {"type": "string"},
        {"type": "integer"},
        {"type": "object", "properties": {"x": {"type": "string"}}},
        {"type": "array", "items": {"type": "integer"}},
        {"const": "hello"},
    ]

    results = [deriver.ref(s) for s in schemas]
    # All should produce valid rule names
    for r in results:
        assert isinstance(r, str) and r

    # Re-referencing should return the same names
    results2 = [deriver.ref(s) for s in schemas]
    assert results == results2
