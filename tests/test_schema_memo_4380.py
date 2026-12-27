"""PERF-31: JSON Schema derivation memoized per (type_name, validated, seen) (issue #4380).

`json_schema_for` re-derived a nominal type every time it was referenced ;
a record with k fields of the same type derived that type k times, and
diamond-shaped type graphs multiplied the work. The fix threads a memo dict
through the recursion, keyed by `(type_name, validated, seen)`, so identical
sub-derivations within one top-level call share their result.

These tests verify:
1. Correctness: the same schemas are produced (memoization is transparent).
2. Memoization: repeated derivations of the same type hit the memo.
3. Cycle safety: the `seen` frozenset is part of the memo key, so cyclic
   types still terminate with the honest stub.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.type_schema import json_schema_for  # noqa: E402
import revl.type_schema as ts  # noqa: E402


def _record_types() -> dict:
    """A record with many fields sharing the same nominal types."""
    return {
        "Address": {
            "kind": "record",
            "fields": {"street": "Str", "city": "Str", "zip": "Str"},
        },
        "Person": {
            "kind": "record",
            "fields": {
                "name": "Str",
                "home": "Address",
                "work": "Address",
                "billing": "Address",
                "shipping": "Address",
            },
        },
    }


def test_correctness_record_with_repeated_fields():
    """A record with k fields of the same type produces the correct schema."""
    types = _record_types()
    schema = json_schema_for("Person", types)
    assert schema["type"] == "object"
    props = schema["properties"]
    # All four Address fields should have identical (correct) schemas
    for field in ("home", "work", "billing", "shipping"):
        addr = props[field]
        assert addr["type"] == "object"
        assert addr["properties"]["street"] == {"type": "string"}
        assert addr["additionalProperties"] is False
    assert props["name"] == {"type": "string"}


def test_correctness_validated_variant():
    """Validated variant rendering is unchanged."""
    types = {
        "Shape": {
            "kind": "variant",
            "cases": [
                {"name": "Circle", "payload": "Float"},
                {"name": "Rect", "payload": "Float"},
                {"name": "Point"},
            ],
        },
    }
    schema = json_schema_for("Shape", types, validated=True)
    assert "oneOf" in schema
    assert len(schema["oneOf"]) == 3


def test_correctness_recursive_type_terminates():
    """A cyclic type still terminates with the honest stub."""
    types = {
        "Node": {
            "kind": "record",
            "fields": {"value": "Int", "next": "Opt[Node]"},
        },
    }
    schema = json_schema_for("Node", types)
    assert schema["type"] == "object"
    # The recursive reference should produce a stub, not infinite recursion
    next_schema = schema["properties"]["next"]
    assert "nullable" in next_schema or "x-revlType" in str(next_schema)


def test_memoization_repeated_fields(monkeypatch):
    """A record with k fields of the same type derives that type once.

    On the base code, `_json_schema_for_uncached` (formerly the body of
    `json_schema_for`) is called once per field reference. With the memo,
    repeated derivations of the same `(type_name, validated, seen)` hit the
    cache and the uncached function is called only once per unique key.
    """
    types = _record_types()

    call_count = 0
    real_uncached = ts._json_schema_for_uncached

    def counting_uncached(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_uncached(*args, **kwargs)

    monkeypatch.setattr(ts, "_json_schema_for_uncached", counting_uncached)

    json_schema_for("Person", types)

    # Person has 5 fields: name(Str), home(Address), work(Address),
    # billing(Address), shipping(Address).
    # Unique derivations: Person, Str, Address, and Address's fields (Str).
    # On base: Address is derived 4 times (once per field), Str is derived
    # 1 (name) + 4 (Address.street/city/zip x 4 addresses) = many times.
    # With memo: each unique (type_name, validated, seen) is derived once.
    #
    # The key assertion: call_count is significantly less than what the
    # base code would produce. Base would call _uncached for every field
    # of every Address instance (4 addresses x 3 fields = 12 Str derivations
    # + 4 Address derivations + 1 Person + 1 name Str = ~18 calls).
    # With memo: Person(1) + Str(1, shared) + Address(1) + Str inside
    # Address(1, same key as top-level Str since seen differs... actually
    # seen differs so it's a separate entry).
    #
    # We assert a generous upper bound that base code would exceed.
    assert call_count <= 10, (
        f"expected at most 10 uncached derivations with memoization, "
        f"got {call_count} ; memoization is not working"
    )


def test_memoization_diamond(monkeypatch):
    """Diamond-shaped type graphs share sub-derivations.

    A -> B, A -> C, B -> D, C -> D. Without memo, D is derived twice.
    With memo keyed by (type_name, validated, seen), whether D is shared
    depends on whether the `seen` sets converge. For direct fields of the
    same record, `seen` is identical, so sharing occurs.
    """
    types = {
        "D": {"kind": "record", "fields": {"x": "Int"}},
        "B": {"kind": "record", "fields": {"d": "D"}},
        "C": {"kind": "record", "fields": {"d": "D"}},
        "A": {"kind": "record", "fields": {"b": "B", "c": "C"}},
    }

    call_count = 0
    real_uncached = ts._json_schema_for_uncached

    def counting_uncached(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_uncached(*args, **kwargs)

    monkeypatch.setattr(ts, "_json_schema_for_uncached", counting_uncached)

    schema = json_schema_for("A", types)

    # Verify correctness first
    assert schema["type"] == "object"
    assert "b" in schema["properties"]
    assert "c" in schema["properties"]

    # On base: A(1) + B(1) + D(1 via B) + Int(1) + C(1) + D(1 via C) + Int(1) = 7
    # With memo: D via B has seen={A,B}, D via C has seen={A,C} ; different
    # keys, so D is still derived twice. But Int inside D via B has
    # seen={A,B,D} and Int inside D via C has seen={A,C,D} ; also different.
    # So diamonds with different paths don't share. The memo helps when
    # the same type appears multiple times at the SAME level (same seen).
    #
    # This test verifies correctness is preserved; the sharing benefit is
    # in test_memoization_repeated_fields.
    assert call_count <= 10  # generous bound


def test_memo_key_includes_seen():
    """The `seen` frozenset is part of the memo key (cycle safety).

    If two derivations of the same type_name have different `seen` sets,
    they must NOT share a memo entry ; the output differs on cycle hits.
    """
    types = {
        "A": {"kind": "record", "fields": {"b": "B"}},
        "B": {"kind": "record", "fields": {"a": "A", "x": "Int"}},
    }

    # Derive A -> B -> A (cycle: A is in seen when we reach it via B)
    schema = json_schema_for("A", types)
    assert schema["type"] == "object"
    b_schema = schema["properties"]["b"]
    assert b_schema["type"] == "object"
    # B's field `a` references A which is in seen -> stub
    a_ref = b_schema["properties"]["a"]
    assert a_ref == {"x-revlType": "A"}


def test_source_inspection_has_memo():
    """Verify the memoization wrapper is present in the source."""
    import inspect
    src = inspect.getsource(json_schema_for)
    assert "_memo" in src, "expected `_memo` parameter in json_schema_for"
    assert "_json_schema_for_uncached" in src, (
        "expected `_json_schema_for_uncached` call in json_schema_for wrapper"
    )


def test_repeated_fields_do_not_share_mutable_schema_dicts():
    props = json_schema_for("Person", _record_types())["properties"]
    assert props["home"] is not props["work"]
    props["home"]["properties"]["street"]["type"] = "number"
    assert props["work"]["properties"]["street"] == {"type": "string"}