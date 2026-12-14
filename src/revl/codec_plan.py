"""The plan a statically typed tier needs to emit `decode T from v` and
`encode v` (issue #3611).

The py and ts tiers walk a type table at run time (`decode_value` /
`encode_value`). The go and rust tiers have no such walk over their own
values: a record is a struct and a variant an enum or a sealed interface, so
those emitters write one decode function and one encode function per type the
document's codec forms reach. This module is the part those emitters share:
which `decode`/`encode` nodes a document holds, which type strings they reach,
the name each type's functions get, and the expected-type text a refusal
carries, which must match the py tier's word for word.

The frontend has already refused every type the `validated` gate cannot
express (an untagged `Result`, a non-`Str` map key, a null-ambiguous `Opt`, a
cycle, a generic record) and every `Secret` member, so the walk is finite and
meets only scalars, `Opt`, `List`, `Map[Str, _]`, records and variants.
"""

from __future__ import annotations

CODEC_SCALARS = ("Str", "Int", "Float", "Bool", "Bytes", "Unit")


def split_type(name: str) -> tuple[str, list[str]]:
    """`Map[Str, Int]` -> ("Map", ["Str", "Int"]); a bare name -> (name, [])."""
    name = name.strip()
    if "[" not in name or not name.endswith("]"):
        return name, []
    head, _, rest = name.partition("[")
    inner = rest[:-1]
    args, depth, start = [], 0, 0
    for i, ch in enumerate(inner):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(inner[start:i].strip())
            start = i + 1
    args.append(inner[start:].strip())
    return head.strip(), args


def is_codec_node(node) -> bool:
    return (isinstance(node, dict) and node.get("kind") in ("decode", "encode")
            and "type" in node and "value" in node)


def codec_nodes(section) -> list[dict]:
    """Every `decode`/`encode` node under `section`, in document order."""
    found: list[dict] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if is_codec_node(node):
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(section)
    return found


def reach(roots, types: dict) -> list[str]:
    """Every type string the codec of `roots` needs a function for, each once,
    in first-reached order."""
    out: list[str] = []
    seen: set[str] = set()

    def walk(name: str) -> None:
        name = (name or "").strip()
        if not name or name in seen:
            return
        seen.add(name)
        out.append(name)
        head, args = split_type(name)
        if args:
            for arg in args:
                walk(arg)
            return
        spec = types.get(name)
        if not isinstance(spec, dict):
            return
        if spec.get("kind") == "record":
            for ftype in (spec.get("fields") or {}).values():
                walk(ftype)
        elif spec.get("kind") == "variant":
            for case in spec.get("cases") or []:
                if case.get("payload"):
                    walk(case["payload"])

    for root in roots:
        walk(root)
    return out


def mangle(name: str) -> str:
    """An identifier suffix for a type string, one to one: `_` doubles, and
    the punctuation of a type application becomes `_L`, `_R` and `_C`
    (spaces dropped), so `List[Map[Str, Int]]` is `List_LMap_LStr_CInt_R_R`."""
    out: list[str] = []
    for ch in name:
        if ch == "_":
            out.append("__")
        elif ch == "[":
            out.append("_L")
        elif ch == "]":
            out.append("_R")
        elif ch == ",":
            out.append("_C")
        elif ch == " ":
            continue
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append(f"_{ord(ch):x}_")
    return "".join(out)


def variant_expected(name: str, spec: dict) -> str:
    """The expected text a variant refusal carries: `Verdict (Accept | Reject)`
    (the py tier's `_variant_expected`)."""
    cases = " | ".join(c.get("name", "") for c in spec.get("cases") or [])
    return f"{name} ({cases})"


def decode_error_type(types: dict) -> str | None:
    """The name `stdlib/json.rvl`'s `DecodeError` has in this document: its own
    name, or the one the module-privacy pass renamed it to."""
    shape = {"path": "Str", "expected": "Str", "found": "Str"}
    spec = types.get("DecodeError")
    if isinstance(spec, dict) and spec.get("fields") == shape:
        return "DecodeError"
    for name, spec in types.items():
        if (name.startswith("DecodeError__") and isinstance(spec, dict)
                and spec.get("kind") == "record" and spec.get("fields") == shape):
            return name
    return None
