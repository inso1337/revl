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
  * the same JSON is accepted by the `validated` door's check and by `decode`,
    including an `Opt[<variant>]` member holding null.
"""

from __future__ import annotations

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

test "the first error is the same on every tier: map entries in sorted key order" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{\"x\":\"bad\",\"1\":\"bad\"},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "$.counts.1|Int|string"
}

test "the first error is the same on every tier: extra members in sorted key order" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2},\"b\":1,\"7\":2}") == "$.7|no such member (Assessment is closed)|integer"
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


SECRET_KEY_EXTERN = ('extern pure fn api_key() -> Secret[Str] = @py { return "k" } '
                     '= @ts { return "k"; }\n')


@pytest.mark.parametrize("body,types,named", [
    # a parameter declared `Secret[_]`: the qualifier is gone from its type
    # by lowering, so only the declaration says so
    ("fn f(s: Secret[Str]) -> Any {\n  return encode s\n}\n", "", "`s`"),
    # a secret nested in a container or a generic argument mints no taint
    ("fn f(xs: List[Secret[Str]]) -> Any {\n  return encode xs\n}\n", "", "`xs`"),
    ("fn f(o: Box[Secret[Str]]) -> Any {\n  return encode o\n}\n",
     "type Box[T] = { v: T }\n", "`o`"),
    # a `let` of a secret, from a parameter and from an extern's return
    ("fn f(s: Secret[Str]) -> Any {\n  let t = s\n  return encode t\n}\n", "", "`t`"),
    ("fn f() -> Any {\n  let k = api_key()\n  return encode k\n}\n",
     SECRET_KEY_EXTERN, "`api_key()`"),
    ("fn f() -> Any {\n  return encode Some(api_key())\n}\n",
     SECRET_KEY_EXTERN, "`api_key()`"),
], ids=["parameter", "nested", "generic", "let", "extern_let", "constructor"])
def test_encode_of_a_secret_value_is_refused(tmp_path, body, types, named):
    """`encode` of a value declared or tainted `Secret[_]` is G-SECRET: the
    declared type of the operand (whose qualifier lowering no longer sees) or
    the taint the value carries, not only the members of its type."""
    err = _refusal(tmp_path, body, types)
    assert err.code == "G-SECRET", (err.code, err.message)
    assert named in err.message
    assert "plain JSON" in err.plain


def test_encode_of_a_secret_config_field_is_refused(tmp_path):
    source = HEADER + """\
service Log { emission fn write(line: Str) -> Int }
service Api { emission fn go() }
component C requires log: Log provides api: Api {
  config { token: Secret[Str], label: Str }
  provide api {
    fn go() {
      emit log.write(json_stringify(encode config.token))
    }
  }
}
"""
    with pytest.raises(RevlError) as info:
        compile_source(source, "cfg.rvl", tmp_path)
    assert info.value.code == "G-SECRET"
    assert "`config.token`" in info.value.message


def test_encode_of_a_plain_config_field_compiles(tmp_path):
    """`encode config.x` reads the field: `config` is a keyword, so the form
    takes it as an operand."""
    source = HEADER + """\
service Log { emission fn write(line: Str) -> Int }
service Api { emission fn go() }
component C requires log: Log provides api: Api {
  config { label: Str }
  provide api {
    fn go() {
      emit log.write(json_stringify(encode config.label))
    }
  }
}
"""
    ir = compile_source(source, "cfg.rvl", tmp_path)
    assert '"kind": "encode"' in json.dumps(ir["components"])


@pytest.mark.parametrize("operand", ["(x)", "[x]"])
@pytest.mark.parametrize("where", ["fn", "component"])
def test_a_bracketed_operand_names_the_form(tmp_path, operand, where):
    """`encode (x)` reads as a call of a name `encode` and `encode [x]` as an
    index: the refusal says how the form is written, not "not declared"."""
    if where == "fn":
        source = HEADER + f"fn f(x: Str) -> Any {{\n  return encode {operand}\n}}\n"
    else:
        source = HEADER + f"""\
service Log {{ emission fn write(line: Str) -> Int }}
service Api {{ emission fn go(x: Str) }}
component C requires log: Log provides api: Api {{
  provide api {{
    fn go(x) {{
      emit log.write(json_stringify(encode {operand}))
    }}
  }}
}}
"""
    with pytest.raises(RevlError) as info:
        compile_source(source, "op.rvl", tmp_path)
    err = info.value
    assert err.code == "G1"
    assert "read here as a name, not as the `encode v` form" in err.message
    assert "bind the operand to a name first" in err.hint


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
    from _load_by_path import load_by_path

    sys.path.insert(0, str(ROOT / "backends" / "python"))
    try:
        return load_by_path("revl_py_runtime_3611",
                            ROOT / "backends" / "python" / "runtime.py")
    finally:
        sys.path.remove(str(ROOT / "backends" / "python"))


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


# ------------------------------- agreement: an `Opt` of a variant member
#
# `json_schema_for` renders `Opt[V]` for a named variant `V` as
# `{"oneOf": [...], "nullable": true}`: the `nullable` flag rides on the
# union schema itself. The `validated` door's `_json_schema_error` must reach
# its `nullable` early return BEFORE the `oneOf` arms are tried, or a null
# member matches no arm and the door refuses a document `decode` accepts.

OPT_VARIANT_PROGRAM = HEADER + """\
type Switch = Off | On(Int)
type Panel = { setting: Opt[Switch], label: Str }

fn read_panel(text: Str) -> Result[Panel, DecodeError] {
  return decode Panel from json_parse(text)
}
"""

OPT_VARIANT_AGREEMENT = [
    # an `Opt[<variant>]` member holding null: both doors accept
    {"setting": None, "label": "l"},
    {"setting": {"tag": "Off"}, "label": "l"},
    {"setting": {"tag": "On", "value": 3}, "label": "l"},
    # and refuse the same malformed documents
    {"setting": {"tag": "Dim"}, "label": "l"},   # unknown case
    {"setting": {"tag": "On"}, "label": "l"},    # missing payload
    {"setting": 5, "label": "l"},                # wrong kind
    {"label": "l"},                              # absent member
    {"setting": None, "label": "l", "extra": 1},  # extra member
]


def test_an_opt_variant_member_holding_null_agrees_at_both_doors(tmp_path):
    """The ticket's case: a `validated` emission whose response has an
    `Opt[V]` member could never answer None for it, because the door tried
    the union arms before the `nullable` flag. FAILS before the fix: the door
    refuses `{"setting": null, ...}` while `decode` accepts it."""
    ir = compile_source(OPT_VARIANT_PROGRAM, "opt_variant.rvl", tmp_path)
    types = {k: v for k, v in ir["types"].items() if not k.startswith("__")}
    from revl.type_schema import json_schema_for
    schema = json_schema_for("Panel", types, validated=True)
    setting = schema["properties"]["setting"]
    assert setting.get("nullable") is True and "oneOf" in setting
    rt = _py_runtime()
    ctors = {"Switch": {"Off": lambda *a: ("Off",) + a,
                        "On": lambda *a: ("On",) + a}}
    for doc in OPT_VARIANT_AGREEMENT:
        doc = json.loads(json.dumps(doc))
        door = rt._json_schema_error(doc, schema, "$") is None
        decoded = rt.decode_value(doc, "Panel", types, ctors)
        assert door == (type(decoded).__name__ == "Ok"), (doc, door, decoded)
