"""Issue #3611: `decode T from v` and `encode v`, a codec between a parsed JSON
value (`Any`) and a declared type.

The accepted shape is the `validated` boundary's own: the schema is
`type_schema.json_schema_for(T, types, validated=True)` and `T` must pass
`type_schema.fully_expressible`, so a value one door accepts the other accepts
too. Records are closed, an `Opt` member is required but nullable, a variant is
`{"tag": ..., "value": ...}`, a `Map[Str, V]` is an object and `Bytes` is base64.

Checked here:
  * py and ts run the same `test` blocks: a well-formed object decodes, a
    `DecodeError` names the JSON path, the expected type and the kind found
    (never the value), and a record with a nested record, a `List`, a
    `Map[Str, _]`, an `Opt` and a variant round-trips through
    `encode` -> `json_stringify` -> `json_parse` -> `decode`;
  * a type the gate cannot express (untagged `Result`, `Map` keyed by a
    non-`Str`, a null-ambiguous `Opt`, a cycle) is a compile refusal with the
    gate's own wording, and a `Secret` member is refused under `G-SECRET`;
  * the go, rust, java and wasm tiers refuse by name (`TIER_REFUSED`);
  * the same JSON is accepted by the `validated` door's check and by `decode`.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.errors import RevlError  # noqa: E402


def compile_source(source: str, name: str, tmp_path: Path) -> dict:
    """Compile `source` from a real file, so its `use` of the shipped stdlib
    resolves."""
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return compile_files([str(path)])

HEADER = 'use "stdlib/json.rvl" { json_parse, json_stringify, DecodeError }\n'

TYPES = """\
type Verdict = Accept | Reject(Str)
type Inner = { label: Str, weight: Float }
type Assessment = { verdict: Verdict, score: Int, notes: Opt[Str], tags: List[Str], counts: Map[Str, Int], inner: Inner }
"""

PROGRAM = HEADER + TYPES + r"""
fn read(text: Str) -> Result[Assessment, DecodeError] {
  return decode Assessment from json_parse(text)
}

fn err_of(text: Str) -> Str {
  return match read(text) {
    Ok(_) => "ok",
    Err(e) => `${e.path}|${e.expected}|${e.found}`,
  }
}

fn notes_of(text: Str) -> Str {
  return match read(text) {
    Ok(a) => a.notes ?? "none",
    Err(_) => "err",
  }
}

fn sample() -> Assessment {
  let m = Map.empty()
  return { verdict: Reject("too short"), score: 3, notes: None, tags: ["a", "b"], counts: m.set("x", 1), inner: { label: "l", weight: 1.5 } }
}

fn roundtrip(a: Assessment) -> Bool {
  let text = json_stringify(encode a)
  return match read(text) {
    Ok(b) => b == a,
    Err(_) => false,
  }
}

fn encoded_text(a: Assessment) -> Str {
  return json_stringify(encode a)
}

test "a well-formed object decodes" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":2,\"notes\":\"n\",\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "ok"
}

test "a missing member names its path and type" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.score|Int|missing"
}

test "an absent Opt member is an error and a null one is None" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.notes|Opt[Str] (null for None)|missing"
  assert notes_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "none"
  assert notes_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":\"kept\",\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "kept"
}

test "an extra member is an error at its path" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2},\"extra\":1}") == "$.extra|no such member (Assessment is closed)|integer"
}

test "a wrong case tag names the type" {
  assert err_of("{\"verdict\":{\"tag\":\"Maybe\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.verdict.tag|Verdict (Accept | Reject)|unknown case"
}

test "a wrong kind names the kind and not the value" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":\"hunter2\",\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.score|Int|string"
}

test "nested paths reach payloads, list items and map values" {
  assert err_of("{\"verdict\":{\"tag\":\"Reject\",\"value\":3},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.verdict.value|Str|integer"
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[\"a\",4],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.tags[1]|Str|integer"
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{\"k\":true},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.counts.k|Int|boolean"
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\"}}") == "$.inner.weight|Float|missing"
  assert err_of("[1]") == "$|Assessment|array"
}

test "encode writes every member, None as null, a variant tagged" {
  assert encoded_text(sample()) == "{\"verdict\":{\"tag\":\"Reject\",\"value\":\"too short\"},\"score\":3,\"notes\":null,\"tags\":[\"a\",\"b\"],\"counts\":{\"x\":1},\"inner\":{\"label\":\"l\",\"weight\":1.5}}"
}

test "a record round-trips through encode and decode" {
  assert roundtrip(sample())
  assert roundtrip({ sample() | notes = Some("n"), verdict = Accept })
}
"""


def _run_tier(tmp_path: Path, tier: str, source: str) -> str:
    src = tmp_path / f"decode_{tier}.rvl"
    src.write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "test", "--backend", tier, str(src)],
        capture_output=True, text=True, cwd=tmp_path, timeout=600)
    out = proc.stdout + proc.stderr
    if f"[{tier}] skip" in out:
        pytest.skip(f"{tier} toolchain not present: {out.strip()[-200:]}")
    assert proc.returncode == 0, out[-4000:]
    return out


@pytest.mark.parametrize("tier", ["py", "ts"])
def test_decode_and_round_trip_run_on_the_tier(tmp_path, tier):
    out = _run_tier(tmp_path, tier, PROGRAM)
    assert f"[{tier}] pass" in out, out[-2000:]


def test_the_ir_carries_the_boundary_schema(tmp_path):
    ir = compile_source(PROGRAM, "decode.rvl", tmp_path)
    nodes = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("kind") in ("decode", "encode"):
                nodes.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(ir.get("functions"))
    decodes = [n for n in nodes if n["kind"] == "decode"]
    encodes = [n for n in nodes if n["kind"] == "encode"]
    assert decodes and encodes
    from revl.type_schema import json_schema_for
    types = {k: v for k, v in ir["types"].items() if not k.startswith("__")}
    assert decodes[0]["type"] == "Assessment"
    assert decodes[0]["schema"] == json_schema_for("Assessment", types, validated=True)
    # an Opt member is required (the boundary rule), and nullable
    assert "notes" in decodes[0]["schema"]["required"]
    assert decodes[0]["schema"]["properties"]["notes"].get("nullable") is True
    assert encodes[0]["type"] == "Assessment"


# ------------------------------------------------------------ refusals


def _refusal(tmp_path: Path, body: str, types: str = "") -> RevlError:
    source = HEADER + types + body
    with pytest.raises(RevlError) as info:
        compile_source(source, "refuse.rvl", tmp_path)
    return info.value


@pytest.mark.parametrize("target,needle,plain_needle", [
    ("Result[Int, Str]", "untagged `Result[Int, Str]`", "variant"),
    ("Map[Int, Str]", "key type `Int` is not expressible", "key it by `Str`"),
    ("Opt[Opt[Int]]", "already accepts `null`", "null"),
])
def test_an_inexpressible_decode_target_is_refused_with_the_gate_wording(
        tmp_path, target, needle, plain_needle):
    err = _refusal(tmp_path, 
        "fn f(v: Any) -> Bool {\n"
        f"  return match decode {target} from v {{ Ok(_) => true, Err(_) => false }}\n"
        "}\n")
    assert err.code == "G4" and err.category == "validated"
    assert needle in err.message
    assert err.plain and plain_needle in err.plain


def test_a_member_path_is_named_in_the_plain_sentence(tmp_path):
    err = _refusal(tmp_path, 
        "fn f(v: Any) -> Bool {\n"
        "  return match decode Scores from v { Ok(_) => true, Err(_) => false }\n"
        "}\n",
        "type Scores = { name: Str, scores: Map[Int, Str] }\n")
    assert err.code == "G4"
    assert "`Scores.scores`" in err.plain
    assert "Map[Int, Str]" in err.plain


def test_a_recursive_type_is_refused(tmp_path):
    err = _refusal(tmp_path, 
        "fn f(v: Any) -> Bool {\n"
        "  return match decode Tree from v { Ok(_) => true, Err(_) => false }\n"
        "}\n",
        "type Tree = Leaf | Node(List[Tree])\n")
    assert err.code == "G4" and "recursive" in err.message


def test_encode_of_an_inexpressible_value_is_refused(tmp_path):
    err = _refusal(tmp_path, 
        "fn f(r: Result[Int, Str]) -> Any {\n"
        "  return encode r\n"
        "}\n")
    assert err.code == "G4" and "untagged `Result[Int, Str]`" in err.message


@pytest.mark.parametrize("form", ["decode", "encode"])
def test_a_secret_member_is_refused(tmp_path, form):
    types = "type Creds = { user: Str, token: Secret[Str] }\n"
    if form == "decode":
        body = ("fn f(v: Any) -> Bool {\n"
                "  return match decode Creds from v { Ok(_) => true, Err(_) => false }\n"
                "}\n")
    else:
        body = "fn f(c: Creds) -> Any {\n  return encode c\n}\n"
    err = _refusal(tmp_path, body, types)
    assert err.code == "G-SECRET"
    assert "`Creds.token`" in err.plain
    assert "Secret[Str]" in err.message


def test_decode_needs_the_decode_error_type_in_scope(tmp_path):
    source = ("type P = { x: Int }\n"
              "fn f(v: Any) -> Bool {\n"
              "  return match decode P from v { Ok(_) => true, Err(_) => false }\n"
              "}\n")
    with pytest.raises(RevlError) as info:
        compile_source(source, "scope.rvl", tmp_path)
    assert "DecodeError" in info.value.message


# ------------------------------------------------------------ tier refusals

@pytest.mark.parametrize("tier", ["go", "rust", "java", "wasm"])
def test_the_other_tiers_refuse_by_name(tier):
    """The gate turns a tier's named refusal into `TIER_REFUSED`
    (`gate._emit_for_tier` raises `TierRefusal`, which `compile_to` reports
    under that code). The document is the tier's refusal fixture, which
    tools/selfhost_line_coverage.py also drives through the reference."""
    from revl.gate import TierRefusal, _emit_for_tier
    doc = ROOT / "tests" / "fixtures" / f"emit_{tier}_refusals" / "codec_decode_encode.rvl"
    ir = compile_files([str(doc)])
    with pytest.raises(TierRefusal) as info:
        _emit_for_tier(ir, tier)
    message = str(info.value)
    assert f"`decode` is not available on {tier} yet" in message


# --------------------------------------------- agreement with `validated`


def _py_runtime():
    spec = importlib.util.spec_from_file_location(
        "revl_py_runtime_3611", ROOT / "backends" / "python" / "runtime.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    sys.path.insert(0, str(ROOT / "backends" / "python"))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(ROOT / "backends" / "python"))
    return module


AGREEMENT = [
    {"verdict": {"tag": "Accept"}, "score": 1, "notes": None, "tags": [],
     "counts": {}, "inner": {"label": "a", "weight": 1}},
    {"verdict": {"tag": "Reject", "value": "x"}, "score": 1, "notes": "n",
     "tags": ["a"], "counts": {"k": 2}, "inner": {"label": "a", "weight": 1.5}},
    {"verdict": {"tag": "Accept"}, "score": 1, "tags": [], "counts": {},
     "inner": {"label": "a", "weight": 1}},
    {"verdict": {"tag": "Accept", "value": 1}, "score": 1, "notes": None,
     "tags": [], "counts": {}, "inner": {"label": "a", "weight": 1}},
    {"verdict": {"tag": "Reject"}, "score": 1, "notes": None, "tags": [],
     "counts": {}, "inner": {"label": "a", "weight": 1}},
    {"verdict": {"tag": "Accept"}, "score": 1.5, "notes": None, "tags": [],
     "counts": {}, "inner": {"label": "a", "weight": 1}},
    {"verdict": {"tag": "Accept"}, "score": True, "notes": None, "tags": [],
     "counts": {}, "inner": {"label": "a", "weight": 1}},
    {"verdict": {"tag": "Accept"}, "score": 1, "notes": None, "tags": [],
     "counts": {"k": "v"}, "inner": {"label": "a", "weight": 1}},
    {"verdict": {"tag": "Accept"}, "score": 1, "notes": None, "tags": [],
     "counts": {}, "inner": {"label": "a", "weight": 1, "x": 0}},
    {"verdict": "Accept", "score": 1, "notes": None, "tags": [],
     "counts": {}, "inner": {"label": "a", "weight": 1}},
    [], None, "text",
]


def test_decode_and_the_validated_check_accept_the_same_documents(tmp_path):
    """The `validated` door checks a completion with `_json_schema_error`
    against the derived schema; `decode` must accept exactly the documents
    that check accepts, and refuse exactly the ones it refuses."""
    ir = compile_source(PROGRAM, "decode.rvl", tmp_path)
    types = {k: v for k, v in ir["types"].items() if not k.startswith("__")}
    from revl.type_schema import json_schema_for
    schema = json_schema_for("Assessment", types, validated=True)
    rt = _py_runtime()
    ctors = {"Verdict": {"Accept": lambda *a: ("Accept",) + a,
                         "Reject": lambda *a: ("Reject",) + a}}
    for doc in AGREEMENT:
        doc = json.loads(json.dumps(doc))
        door = rt._json_schema_error(doc, schema, "$") is None
        decoded = rt.decode_value(doc, "Assessment", types, ctors)
        assert door == (type(decoded).__name__ == "Ok"), (doc, door, decoded)
