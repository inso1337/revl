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
  * go and rust run the same `test` blocks (issue #3611 slice 2), and a
    wider document (`Bytes`, an `Opt` of a record, a `List` of a variant, a
    `Map` of a `List`) plus each tier's `Int` range; a component body there,
    and every form on java and wasm, refuse by name (`TIER_REFUSED`);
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
  let m: Map[Str, Int] = Map.empty()
  return { verdict: Reject("too short"), score: 3, notes: None, tags: ["a", "b"], counts: m.set("x", 1), inner: { label: "l", weight: 1.5 } }
}

fn other() -> Assessment {
  let s = sample()
  return { verdict: Accept, score: s.score, notes: Some("n"), tags: s.tags, counts: s.counts, inner: s.inner }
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

test "an integer literal is an integer on every tier, -0 included" {
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":-0,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":\"q\",\"weight\":2}}") == "ok"
  assert err_of("{\"verdict\":{\"tag\":\"Accept\"},\"score\":1,\"notes\":null,\"tags\":[],\"counts\":{},\"inner\":{\"label\":99999999999999999999,\"weight\":2}}") == "$.inner.label|Str|integer"
}

test "encode writes every member, None as null, a variant tagged" {
  assert encoded_text(sample()) == "{\"verdict\":{\"tag\":\"Reject\",\"value\":\"too short\"},\"score\":3,\"notes\":null,\"tags\":[\"a\",\"b\"],\"counts\":{\"x\":1},\"inner\":{\"label\":\"l\",\"weight\":1.5}}"
}

test "a record round-trips through encode and decode" {
  assert roundtrip(sample())
  assert roundtrip(other())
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


CODEC_TIERS = ["py", "ts", "go", "rust"]


@pytest.mark.parametrize("tier", CODEC_TIERS)
def test_decode_and_round_trip_run_on_the_tier(tmp_path, tier):
    out = _run_tier(tmp_path, tier, PROGRAM)
    assert f"[{tier}] pass" in out, out[-2000:]


WIDE = HEADER + r"""
type Size = { w: Int, h: Float }
type Shape = Dot | Box(Size) | Tags(List[Str])
type Blob = { data: Bytes, size: Opt[Size], shapes: List[Shape], groups: Map[Str, List[Int]] }
type N = { n: Int }
type S = { s: Str }

fn kind_of(text: Str) -> Str {
  return match decode S from json_parse(text) {
    Ok(_) => "ok",
    Err(e) => e.found,
  }
}

fn int_of(text: Str) -> Str {
  return match decode N from json_parse(text) {
    Ok(v) => `${v.n}`,
    Err(e) => `${e.path}|${e.expected}|${e.found}`,
  }
}

fn blob_of(text: Str) -> Str {
  return match decode Blob from json_parse(text) {
    Ok(b) => json_stringify(encode b),
    Err(e) => `${e.path}|${e.expected}|${e.found}`,
  }
}

fn shapes_back(text: Str) -> Bool {
  return match decode Blob from json_parse(text) {
    Ok(b) => match decode List[Shape] from encode b.shapes {
      Ok(s) => s == b.shapes,
      Err(_) => false,
    },
    Err(_) => false,
  }
}

test "a wider shape round-trips" {
  assert blob_of("{\"data\":\"aGk=\",\"size\":{\"w\":2,\"h\":1.5},\"shapes\":[{\"tag\":\"Dot\"},{\"tag\":\"Box\",\"value\":{\"w\":1,\"h\":0.5}},{\"tag\":\"Tags\",\"value\":[\"a\"]}],\"groups\":{\"g\":[1,2]}}") == "{\"data\":\"aGk=\",\"size\":{\"w\":2,\"h\":1.5},\"shapes\":[{\"tag\":\"Dot\"},{\"tag\":\"Box\",\"value\":{\"w\":1,\"h\":0.5}},{\"tag\":\"Tags\",\"value\":[\"a\"]}],\"groups\":{\"g\":[1,2]}}"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[],\"groups\":{}}") == "{\"data\":\"\",\"size\":null,\"shapes\":[],\"groups\":{}}"
  assert shapes_back("{\"data\":\"\",\"size\":null,\"shapes\":[{\"tag\":\"Dot\"},{\"tag\":\"Tags\",\"value\":[]}],\"groups\":{}}")
}

test "a wider shape names its first error" {
  assert blob_of("{\"data\":\"a\",\"size\":null,\"shapes\":[],\"groups\":{}}") == "$.data|Bytes (base64)|string"
  assert blob_of("{\"data\":1,\"size\":null,\"shapes\":[],\"groups\":{}}") == "$.data|Bytes (base64)|integer"
  assert blob_of("{\"size\":null,\"shapes\":[],\"groups\":{}}") == "$.data|Bytes|missing"
  assert blob_of("{\"data\":\"\",\"size\":{\"w\":1},\"shapes\":[],\"groups\":{}}") == "$.size.h|Float|missing"
  assert blob_of("{\"data\":\"\",\"size\":3,\"shapes\":[],\"groups\":{}}") == "$.size|Opt[Size] (null for None)|integer"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[{\"tag\":\"Box\"}],\"groups\":{}}") == "$.shapes[0].value|Size|missing"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[{\"tag\":\"Dot\",\"value\":1}],\"groups\":{}}") == "$.shapes[0].value|no such member (Shape.Dot is closed)|integer"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[{\"tag\":7}],\"groups\":{}}") == "$.shapes[0].tag|Shape (Dot | Box | Tags)|integer"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[{}],\"groups\":{}}") == "$.shapes[0].tag|Shape (Dot | Box | Tags)|missing"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[\"Dot\"],\"groups\":{}}") == "$.shapes[0]|Shape (Dot | Box | Tags)|string"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[],\"groups\":{\"g\":[1,\"x\"]}}") == "$.groups.g[1]|Int|string"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":[],\"groups\":[]}") == "$.groups|Map[Str, List[Int]]|array"
  assert blob_of("{\"data\":\"\",\"size\":null,\"shapes\":{},\"groups\":{}}") == "$.shapes|List[Shape]|object"
}

test "an Int is read as this tier's Int contract says" {
  assert int_of("{\"n\":-9223372036854775808}") == "@MIN@"
  assert int_of("{\"n\":9007199254740991}") == "9007199254740991"
  assert int_of("{\"n\":9007199254740993}") == "@P53@"
  assert int_of("{\"n\":9223372036854775807}") == "@MAX@"
  assert int_of("{\"n\":9223372036854775808}") == "$.n|Int|integer out of range"
  assert int_of("{\"n\":18446744073709551616}") == "$.n|Int|integer out of range"
  assert int_of("{\"n\":1.5}") == "$.n|Int|number"
  assert int_of("{\"n\":2.0}") == "@WHOLE@"
  assert int_of("{\"n\":-0}") == "0"
  assert int_of("{\"n\":-0.0}") == "@NEGZERO@"
  assert int_of("{\"n\":1e19}") == "@E19@"
}

test "the kind found is the one this tier can tell" {
  assert kind_of("{\"s\":99999999999999999999}") == "integer"
  assert kind_of("{\"s\":-0}") == "integer"
  assert kind_of("{\"s\":2.5}") == "number"
  assert kind_of("{\"s\":2.0}") == "@KIND_WHOLE@"
  assert kind_of("{\"s\":1e19}") == "@KIND_E19@"
}
"""

# Each tier's `Int` contract for a decoded JSON integer, and the JSON kind it
# can tell. py and ts read an integer literal exactly (int, bigint) and take
# the whole i64 range; a literal with `.` or an exponent is a `number`.
# rust reads an integer literal as an i64 or a u64, except `-0` and a literal
# past 2^64 - 1, which serde_json reads as an f64 with no spelling kept: a
# negative zero and a whole f64 of 2^63 or more count as integers there, so
# `-0.0` decodes to 0 and `1e19` is an integer out of range. go's
# `json_parse` reads every number as a float64, so an integer of 2^53 or more
# is already rounded (2^53 + 1 reads as 2^53) and decode refuses it, and any
# whole float64 (`2.0`, `1e19`, `-0.0`) is an integer, as the `validated`
# check on go counts it.
OUT_OF_RANGE = "$.n|Int|integer out of range"
EXACT_INTS = {"@MIN@": "-9223372036854775808", "@P53@": "9007199254740993",
              "@MAX@": "9223372036854775807", "@WHOLE@": "$.n|Int|number",
              "@NEGZERO@": "$.n|Int|number", "@E19@": "$.n|Int|number",
              "@KIND_WHOLE@": "number", "@KIND_E19@": "number"}
INT_CONTRACT = {
    "py": EXACT_INTS, "ts": EXACT_INTS,
    "rust": dict(EXACT_INTS, **{"@NEGZERO@": "0", "@E19@": OUT_OF_RANGE,
                                "@KIND_E19@": "integer"}),
    "go": {"@MIN@": OUT_OF_RANGE, "@P53@": OUT_OF_RANGE,
           "@MAX@": OUT_OF_RANGE, "@WHOLE@": "2", "@NEGZERO@": "0",
           "@E19@": OUT_OF_RANGE, "@KIND_WHOLE@": "integer",
           "@KIND_E19@": "integer"},
}


@pytest.mark.parametrize("tier", CODEC_TIERS)
def test_a_wider_shape_and_the_int_range_run_on_the_tier(tmp_path, tier):
    source = WIDE
    for marker, expected in INT_CONTRACT[tier].items():
        source = source.replace(marker, expected)
    out = _run_tier(tmp_path, tier, source)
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

@pytest.mark.parametrize("tier", ["java", "wasm"])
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
    assert "py, ts, go and rust tiers" in message


@pytest.mark.parametrize("tier", ["go", "rust"])
def test_a_component_body_refuses_on_go_and_rust(tier):
    """go and rust write their codec functions beside the typed core (fns and
    tests); a form in a component body refuses by name there."""
    from revl.gate import TierRefusal, _emit_for_tier
    doc = ROOT / "tests" / "fixtures" / f"emit_{tier}_refusals" / "codec_decode_encode.rvl"
    ir = compile_files([str(doc)])
    with pytest.raises(TierRefusal) as info:
        _emit_for_tier(ir, tier)
    assert (f"`encode` is not available on {tier} yet in a component body"
            in str(info.value))


UNIT = HEADER + r"""
type U = { n: Int, u: Unit }

fn unit_of(text: Str) -> Str {
  return match decode U from json_parse(text) {
    Ok(u) => json_stringify(encode u),
    Err(e) => `${e.path}|${e.expected}|${e.found}`,
  }
}

test "a Unit member is null" {
  assert unit_of("{\"n\":1,\"u\":null}") == "{\"n\":1,\"u\":null}"
  assert unit_of("{\"n\":1,\"u\":0}") == "$.u|Unit|integer"
  assert unit_of("{\"n\":1}") == "$.u|Unit|missing"
}
"""


@pytest.mark.parametrize("tier", ["py", "ts", "rust"])
def test_a_unit_member_runs_on_the_tier(tmp_path, tier):
    out = _run_tier(tmp_path, tier, UNIT)
    assert f"[{tier}] pass" in out, out[-2000:]


def test_a_unit_member_refuses_on_go():
    """A `Unit` member has no Go field type, so go has no codec for a type
    that reaches one; the refusal names it after the fns have rendered."""
    from revl.gate import TierRefusal, _emit_for_tier
    doc = ROOT / "tests" / "fixtures" / "emit_go_refusals" / "codec_unit_member.rvl"
    ir = compile_files([str(doc)])
    with pytest.raises(TierRefusal) as info:
        _emit_for_tier(ir, "go")
    assert ("`decode` of a type that reaches `Unit` is not available on go"
            in str(info.value))


COMBINED = HEADER + r"""
type P = { x: Int, tags: List[Str] }

fn back(t: Str) -> Str {
  return match decode P from json_parse(t) {
    Ok(p) => json_stringify(encode p),
    Err(e) => `${e.path}|${e.expected}|${e.found}`,
  }
}

service Api { fn get() -> Int }
component C provides api: Api {
  provide api {
    fn get() = 1
  }
}

test "a codec fn beside a component" {
  assert back("{\"x\":1,\"tags\":[\"a\"]}") == "{\"x\":1,\"tags\":[\"a\"]}"
  assert back("{\"x\":1}") == "$.tags|List[Str]|missing"
}
"""


@pytest.mark.parametrize("tier", ["go", "rust"])
def test_a_codec_fn_beside_a_component_runs_on_the_tier(tmp_path, tier):
    """go renders a document with a component on its combined path (typed
    core and live components in one package); the codec runs there too."""
    out = _run_tier(tmp_path, tier, COMBINED)
    assert f"[{tier}] pass" in out, out[-2000:]


@pytest.mark.parametrize("tier", ["go", "rust"])
def test_a_document_without_the_forms_carries_no_codec(tmp_path, tier):
    """The codec functions are written only for a document that uses them."""
    from revl.gate import _emit_for_tier
    plain = compile_source(HEADER + TYPES + "fn f(a: Assessment) -> Int {\n"
                           "  return a.score\n}\n", "plain.rvl", tmp_path)
    used = compile_source(PROGRAM, "used.rvl", tmp_path)
    marker = {"go": "revlCodecErr", "rust": "RevlCodecErr"}[tier]
    assert marker not in _emit_for_tier(plain, tier)
    assert marker in _emit_for_tier(used, tier)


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
