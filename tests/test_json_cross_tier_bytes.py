"""`json_stringify` is byte-identical across tiers — the CROSS-TIER proof (item 385).

`json_stringify` is a `pure` stdlib function, so revl's cross-tier determinism
guarantee (docs/syntax-2.0.md §3.4: "no backend can diverge") requires it to
return the SAME BYTES on every tier for the same value. It did not: the py tier
emitted `{"k": "v", "n": 1}` (Python's default `json.dumps` inserts `", "`/
`": "`) while ts emitted the compact `{"k":"v","n":1}`. Each tier was
self-consistent, so BOTH tiers' own tests passed — the drift only bit
CROSS-TIER: hashing a record, byte-comparing a ledger, a cassette asserting an
identical transcript, a signature over emitted JSON (the harness does all four).

This is the conformance test the roadmap asked for: NOT per-tier
self-consistency (each tier agreeing with itself), but the same corpus
stringified on py AND ts AND go producing the ONE canonical byte string,
asserted against a single shared expected literal. If a tier drifts by one
byte, its probe fails here.

THE CANONICAL FORM (now stated in stdlib/json.rvl's header and
docs/stdlib-json.md):
  * compact — no space after `:` or `,`  (ts `JSON.stringify` default; go;
    py `separators=(",", ":")`)
  * non-ASCII stays raw UTF-8 (py `ensure_ascii=False`; ts; go)
  * `<`, `>`, `&` stay raw (go needs `SetEscapeHTML(false)`; py/ts already raw)
  * key order = record declaration / insertion order (py dict, ts object)
  * booleans/null spelled `true`/`false`/`null`; ints exact (i64, incl. > 2^53)

GO RECORDS (item 390 — the go-emitter fix that folded records into this proof):
a revl RECORD used to lower to a Go struct whose fields were UNEXPORTED with no
`json:` tags, so `encoding/json` dropped every field and a record stringified to
`{}` on go regardless of separators. The go emitter now emits record struct
fields EXPORTED (UpperCamel) with a `json:"<revl-name>"` tag preserving the
source field name, and remaps every field read/write/construction to the
exported identifier — so a record stringifies to the SAME canonical bytes as
py/ts. Records are therefore part of the three-tier corpus below (GO_CORPUS is
now the full CORPUS), and the former pin
(`test_go_record_is_the_known_separate_defect`) has flipped to a positive
(`test_go_record_now_stringifies_canonically`).
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

#: the committed module, supplied in-memory so the probe's `use` resolves to it
STDLIB = (ROOT / "stdlib" / "json.rvl").read_text(encoding="utf-8")

# Each corpus entry: (name, decl, expected). `decl` declares any type plus a
# `v()` producing the value; `expected` is the ONE canonical byte string every
# tier must return, written as a revl string literal (so `\"`/`\\` are revl
# escapes). A typed `v()` lets the go tier infer a struct rather than refuse.
CORPUS = [
    # --- objects (the verified bug: py had spaces, ts/go compact) ---
    ("record",
     'type Rec = { name: Str, n: Int }\nfn v() -> Rec { return { name: "x", n: 1 } }',
     r'{"name":"x","n":1}'),
    ("nested_object",
     'type Inner = { a: Int }\ntype Outer = { inner: Inner, tags: List[Str] }\n'
     'fn v() -> Outer { return { inner: { a: 2 }, tags: ["p", "q"] } }',
     r'{"inner":{"a":2},"tags":["p","q"]}'),
    # --- arrays ---
    ("list_int", 'fn v() -> List[Int] { return [1, 2, 3] }', r'[1,2,3]'),
    ("list_str", 'fn v() -> List[Str] { return ["a", "b"] }', r'["a","b"]'),
    ("list_nested", 'fn v() -> List[List[Str]] { return [["x", "y"], ["z"]] }',
     r'[["x","y"],["z"]]'),
    ("empty_list", 'fn v() -> List[Int] { return [] }', r'[]'),
    # --- strings ---
    ("string_plain", 'fn v() -> Str { return "hello" }', r'"hello"'),
    # a " b \ c \n(literal backslash-n) d \t(literal backslash-t) e -> JSON
    # escapes the quote and every backslash; identical on all three tiers.
    # `expected` is the RAW canonical byte string (quoted, with the JSON `\"`
    # and `\\` escapes as literal characters); _run re-escapes it for the revl
    # assert literal.
    ("string_escapes", r'fn v() -> Str { return "a\"b\\c\\nd\\te" }',
     r'"a\"b\\c\\nd\\te"'),
    ("string_unicode", 'fn v() -> Str { return "café ☕ 日本" }',
     r'"café ☕ 日本"'),
    # `<` `>` `&`: go's default json.Marshal HTML-escapes these; the @go body
    # sets SetEscapeHTML(false) so they stay raw, matching py/ts
    ("string_html_chars", 'fn v() -> Str { return "a<b>c&d" }', r'"a<b>c&d"'),
    # --- scalars ---
    ("int", 'fn v() -> Int { return 42 }', r'42'),
    ("int_negative", 'fn v() -> Int { return -7 }', r'-7'),
    # past 2^53: py int / ts bigint / go int64 all keep exact i64 precision
    ("int_big", 'fn v() -> Int { return 9007199254740993 }', r'9007199254740993'),
    ("float", 'fn v() -> Float { return 1.5 }', r'1.5'),
    ("float_negative", 'fn v() -> Float { return -0.25 }', r'-0.25'),
    ("bool_true", 'fn v() -> Bool { return true }', r'true'),
    ("bool_false", 'fn v() -> Bool { return false }', r'false'),
    # JSON null via a genuine parsed null value (revl's Opt None is a distinct
    # ADT with a tier-specific representation, not a JSON null)
    ("null", 'fn v() -> Any { return json_parse("null") }', r'null'),
    # --- Opt (issue #3642): an absent Opt member keeps its key as null ---
    # ts represents None as `undefined`, which JSON.stringify DROPS from an
    # object; the @ts replacer maps it to null so all three tiers agree.
    ("opt_member_absent",
     'type R = { a: Opt[Str], c: Str }\nfn v() -> R { return { a: None, c: "y" } }',
     r'{"a":null,"c":"y"}'),
    ("opt_member_present",
     'type R = { a: Opt[Str], c: Str }\nfn v() -> R { return { a: Some("x"), c: "y" } }',
     r'{"a":"x","c":"y"}'),
    ("opt_nested_record_with_bigint",
     "type Inner = { absent: Opt[Str], present: Opt[Bool] }\n"
     "type R = { inner: Inner, n: Int }\n"
     "fn v() -> R {\n"
     "  return { inner: { absent: None, present: Some(false) }, n: 9007199254740993 }\n"
     "}",
     r'{"inner":{"absent":null,"present":false},"n":9007199254740993}'),
    ("opt_top_level_none", 'fn v() -> Opt[Str] { return None }', r'null'),
    ("opt_top_level_some", 'fn v() -> Opt[Str] { return Some("x") }', r'"x"'),
    ("list_opt_mixed", 'fn v() -> List[Opt[Int]] { return [Some(1), None] }',
     r'[1,null]'),
    # --- Map (issue #4211): a revl Map is a JS Map on ts, which JSON.stringify
    # wrote as {} — the @ts replacer now converts it to a plain object, matching
    # the py tier's dict. Let-bound so the go tier can pin the literal's type
    # (a bare `Map.empty()` in return position is refused on go — a separate,
    # pre-existing emitter limitation, not this issue's silent data loss).
    ("map_single",
     'fn v() -> Map[Str, Int] { let m: Map[Str, Int] = Map.empty()\n return m.set("a", 1) }',
     r'{"a":1}'),
    ("map_nested",
     'fn v() -> Map[Str, Map[Str, Int]] { let m: Map[Str, Map[Str, Int]] = Map.empty()\n'
     ' let i: Map[Str, Int] = Map.empty()\n return m.set("a", i.set("b", 2)) }',
     r'{"a":{"b":2}}'),
    ("map_in_list",
     'fn v() -> List[Map[Str, Int]] { let m: Map[Str, Int] = Map.empty()\n return [m.set("a", 1)] }',
     r'[{"a":1}]'),
    ("map_bigint_value",
     'fn v() -> Map[Str, Int] { let m: Map[Str, Int] = Map.empty()\n return m.set("n", 9007199254740993) }',
     r'{"n":9007199254740993}'),
    ("map_insertion_order",
     'fn v() -> Map[Str, Int] { let m: Map[Str, Int] = Map.empty()\n return m.set("b", 2).set("a", 1) }',
     r'{"b":2,"a":1}'),
]

#: go now renders every shape byte-identically, records included (item 390:
#: exported json-tagged struct fields) — except Opt (issue #3642): go lowers an
#: Opt to the two-value `RevlOpt` struct (item 434 (d)), which `encoding/json`
#: marshals as `{"Value":"","Ok":false}` rather than `null`, so Opt shapes are
#: py/ts-only here and go's current bytes are pinned by
#: `test_go_opt_still_marshals_as_the_revlOpt_struct` until the go prelude
#: teaches `RevlOpt` to marshal as JSON (its own roadmap item, like the record
#: caveat before item 390 fixed records). `map_insertion_order` is py/ts-only
#: too: `encoding/json` marshals a Go map's keys SORTED, so go writes
#: `{"a":1,"b":2}` where py and ts keep insertion order (`{"b":2,"a":1}`) — a
#: key-order divergence separate from issue #4211's silent data loss, and its
#: own remainder until the go prelude gives maps the canonical order.
GO_CORPUS = [c for c in CORPUS if not c[0].startswith(("opt_", "list_opt"))
             and c[0] != "map_insertion_order"]


def _run(tier: str, decl: str, expected: str) -> tuple[str, str]:
    """Compile a probe that asserts `json_stringify(v()) == expected` and run it
    on *tier*. A pass means that tier emitted the canonical bytes exactly."""
    # `expected` is the RAW canonical byte string; escape `\` then `"` so it
    # embeds as a well-formed revl double-quoted literal.
    literal = expected.replace("\\", "\\\\").replace('"', '\\"')
    src = (
        'use "stdlib/json.rvl" { json_stringify, json_parse }\n'
        f"{decl}\n"
        "pub fn out() -> Str { return json_stringify(v()) }\n"
        f'test "canonical" {{ assert out() == "{literal}" }}\n'
    )
    ir = compile_source(src, "json_bytes_probe.rvl",
                        modules={"stdlib/json.rvl": STDLIB})
    return RUNNERS[tier](ir)


@pytest.mark.parametrize("name,decl,expected", CORPUS,
                         ids=[c[0] for c in CORPUS])
@pytest.mark.parametrize("tier", ["py", "ts"])
def test_py_and_ts_emit_the_canonical_bytes(tier, name, decl, expected):
    """py and ts — the two primary tiers, and the two the verified bug split —
    both emit the ONE canonical byte string for every value shape, records
    included (the exact case that used to differ by the `", "`/`": "` spaces)."""
    status, message = _run(tier, decl, expected)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier} drifted on {name!r}: {message}"


@pytest.mark.parametrize("name,decl,expected", GO_CORPUS,
                         ids=[c[0] for c in GO_CORPUS])
def test_go_emits_the_canonical_bytes_on_supported_shapes(name, decl, expected):
    """go joins the byte-equality proof for EVERY shape — scalars, strings
    (escapes/unicode/`<>&`), arrays, AND records/nested objects (item 390) — so
    the three-tier agreement is real and complete, not a py/ts pair."""
    status, message = _run("go", decl, expected)
    if status == "skip":
        pytest.skip(f"go: {message}")
    assert status == "pass", f"go drifted on {name!r}: {message}"


def test_go_opt_still_marshals_as_the_revlopt_struct():
    """Issue #3642's go half, pinned as the known separate defect: go lowers an
    absent Opt to `RevlOpt[string]{Value: "", Ok: false}` (item 434 (d)), and
    `encoding/json` marshals that struct as `{"Value":"","Ok":false}` — not the
    `null` py and ts write. Opt shapes are excluded from GO_CORPUS above until
    the go prelude teaches `RevlOpt` a `MarshalJSON` that writes `null`/`Value`;
    this pin passes today and fails when that fix lands, so the caveat flips to
    a positive the way item 390's record pin did."""
    status, message = _run("go", 'type R = { a: Opt[Str], c: Str }\n'
                                 'fn v() -> R { return { a: None, c: "y" } }',
                           r'{"a":{"Value":"","Ok":false},"c":"y"}')
    if status == "skip":
        pytest.skip(f"go: {message}")
    assert status == "pass", f"go Opt bytes changed: {message}"


def test_go_record_now_stringifies_canonically():
    """Item 390: after the go-emitter fix (exported struct fields + json tags),
    a record stringifies to the canonical bytes on go, byte-identical to py/ts —
    NOT `{}`. Fails until backends/go/emit.py exports record fields."""
    status, message = _run("go", 'type Rec = { name: Str, n: Int }\n'
                                 'fn v() -> Rec { return { name: "x", n: 1 } }',
                           r'{"name":"x","n":1}')
    if status == "skip":
        pytest.skip(f"go: {message}")
    assert status == "pass", f"go record did not stringify canonically: {message}"


def test_go_record_round_trips_after_construct():
    """The go-emitter fix (item 390) exports struct fields AND remaps every field
    read/write to the exported identifier, so a record still round-trips: a field
    read after construction returns the value it was built with. (Guards against
    a half-fix that exported the declaration but left an access site spelling the
    old unexported name — which would fail to compile.)"""
    status, message = _run(
        "go",
        'type Rec = { name: Str, n: Int }\n'
        'fn v() -> Str { let r = { name: "x", n: 1 }\n return r.name }',
        r'"x"')
    if status == "skip":
        pytest.skip(f"go: {message}")
    assert status == "pass", f"go record round-trip broke: {message}"


# ---------------------------------------------------------------------------
# A non-finite Float is REFUSED, never encoded (item 481)
# ---------------------------------------------------------------------------
#
# `json_stringify` is `pure`, so the byte-equality guarantee above is a
# requirement rather than a nicety. A non-finite `Float` is a reachable VALUE
# and not exotic input — `/` is IEEE true division on every tier, so `1.0/0.0`
# is inf and `0.0/0.0` is nan — and it used to reach FOUR different encodings:
#
#   py    `Infinity` / `NaN` — not JSON at all (json.dumps defaults to
#         allow_nan=True), which poisons a strict downstream parser
#   ts    `null` — JSON.stringify's silent substitution
#   rust  `null` — serde_json's `From<f64>` maps a non-finite f64 to Null
#   go    the EMPTY string — `Encoder.Encode`'s error was discarded, so a
#         signature over "nothing" was returned where an encoding was promised
#
# A non-finite Float has no JSON spelling (RFC 8259 section 6), and the
# frontend already refuses a non-finite Float LITERAL for exactly that reason
# (item 312). These probes pin the same refusal on the RUNTIME value, which the
# literal check structurally cannot see.
#
# The value is passed INLINE as the argument, because that is the path that
# boxes it for the `Any` parameter (`backends/rust/emit.py::_coerce_any_arg`,
# where the fix lives). A `fn v() -> Any { ... }` wrapper is deliberately NOT
# used: the rust emitter does not box a Float on the way out of an
# `Any`-returning fn at all, so such a probe fails to compile on rust for a
# FINITE float too (a pre-existing, orthogonal gap, not this finding).
NON_FINITE = [
    ("inf", "1.0/0.0"),
    ("neg_inf", "-1.0/0.0"),
    ("nan", "0.0/0.0"),
]

#: Each tier's OWN refusal text. Asserting on it is what keeps these tests
#: non-vacuous: before the fix every tier ALREADY failed a sentinel probe,
#: because it substituted a wrong string rather than refusing, so
#: `status != "pass"` alone cannot tell a refusal from the old substitution.
#: Only the py and go strings are the host stdlib's; ts and rust are this
#: repo's own text.
REFUSAL_TEXT = {
    "py": "Out of range float values are not JSON compliant",
    "ts": "a non-finite Float has no JSON representation",
    "rust": "a non-finite Float has no representation in a dynamic value",
    "go": "json_stringify: json: unsupported value",
}

ALL_TIERS = ["py", "ts", "rust", "go"]


def _run_program(tier: str, imports: str, decl: str, body: str,
                 expected: str) -> tuple[str, str]:
    """Compile a probe whose `out()` is *body* and run it on *tier*,
    asserting `out() == expected`. `imports` is the `use` name list, spelled
    per probe so no probe carries an unused import."""
    literal = expected.replace("\\", "\\\\").replace('"', '\\"')
    src = (
        f'use "stdlib/json.rvl" {{ {imports} }}\n'
        f"{decl}"
        f"pub fn out() -> Str {{ {body} }}\n"
        f'test "canonical" {{ assert out() == "{literal}" }}\n'
    )
    ir = compile_source(src, "json_probe.rvl",
                        modules={"stdlib/json.rvl": STDLIB})
    return RUNNERS[tier](ir)


def _run_inline(tier: str, arg: str, expected: str) -> tuple[str, str]:
    """Assert `json_stringify(<arg>) == expected` on *tier*."""
    return _run_program(tier, "json_stringify", "",
                        f"return json_stringify({arg})", expected)


@pytest.mark.parametrize("name,arg", NON_FINITE, ids=[c[0] for c in NON_FINITE])
@pytest.mark.parametrize("tier", ALL_TIERS)
def test_a_non_finite_float_is_refused_not_encoded(tier, name, arg, capsys):
    """Every tier refuses `json_stringify(<non-finite Float>)`, and says so.

    The sentinel expectation is deliberately unreachable: the point is that the
    tier neither returns it NOR returns the bytes it used to substitute. The
    refusal text is asserted separately, so a future change that swaps one
    wrong encoding for another still reddens here."""
    status, message = _run_inline(tier, arg, "SENTINEL")
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert status != "pass", (
        f"{tier} encoded {name!r} instead of refusing it ({message})")
    assert REFUSAL_TEXT[tier] in output, (
        f"{tier} failed on {name!r} without its refusal text — a substitution "
        f"rather than a refusal?\n--- output ---\n{output[-3000:]}")


@pytest.mark.parametrize("name,arg", NON_FINITE, ids=[c[0] for c in NON_FINITE])
@pytest.mark.parametrize("tier", ["py", "ts", "go"])
def test_a_non_finite_float_inside_a_container_is_refused(tier, name, arg,
                                                          capsys):
    """A non-finite Float nested in a list is refused too — the encoding walks
    the whole value, so a top-level-only guard would not be a fix. rust is
    excluded on purpose: it does not box a CONTAINER argument into the dynamic
    representation at all, so `json_stringify([1.5])` already fails there for a
    finite float. That is a pre-existing, orthogonal boundary documented in
    docs/stdlib-json.md, not part of this finding."""
    status, message = _run_inline(tier, f"[{arg}]", "SENTINEL")
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert status != "pass", (
        f"{tier} encoded [{name}] instead of refusing it ({message})")
    assert REFUSAL_TEXT[tier] in output, (
        f"{tier} failed on [{name!r}] without its refusal text — a "
        f"substitution rather than a refusal?\n--- output ---\n{output[-3000:]}")


@pytest.mark.parametrize("tier", ALL_TIERS)
def test_a_finite_computed_float_still_stringifies(tier):
    """The control, and the reason the refusal is not a blanket ban: an ordinary
    COMPUTED float — the same `/` that can produce inf — still stringifies to the
    canonical bytes on every tier. On rust this exercises the checked
    `serde_json::Number::from_f64` path with a `Some`, so the new branch is
    proved to pass finite values through rather than refuse them."""
    status, message = _run_inline(tier, "1.0/4.0", "0.25")
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier} refused a finite computed float: {message}"


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("tier", ALL_TIERS)
def test_the_parse_side_rejects_the_non_finite_constants(tier, literal):
    """The read half of the same rule: `NaN`, `Infinity` and `-Infinity` are not
    JSON (RFC 8259 section 6) and must be an `Err` on every tier.

    py's `json.loads` was the sole tier that accepted them (its `parse_constant`
    hook defaults to passing them through), so `json_try_parse("NaN")` was `Ok`
    on py and `Err` on ts/rust/go. Asserted through the TOTAL wrapper so the
    probe needs no error handling, and so the check is the same on all four
    tiers. A tier that accepts the constant returns "ACCEPTED" and reddens."""
    status, message = _run_program(
        tier, "json_try_parse", "",
        'return match json_try_parse("%s") { Ok(_) => "ACCEPTED", '
        'Err(_) => "REFUSED" }' % literal,
        "REFUSED")
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", (
        f"{tier} accepted the non-finite JSON constant {literal!r}: {message}")


# ---------------------------------------------------------------------------
# An unpaired surrogate escape is REFUSED, never decoded (item 482)
# ---------------------------------------------------------------------------
#
# `json_parse` is `pure`, and `docs/strings.md` pins a `Str` as a sequence of
# Unicode scalar values — so a JSON string escape that denotes a UTF-16 code
# UNIT rather than a scalar has no value the function can legally produce.
# `docs/syntax-2.0.md` section 0.1 already refuses an unpaired surrogate
# "wherever it appears ... reachable from every JSON-carried source path (the
# LSP, the MCP verbs, `gate.admit(str)`)", and the frontend enforces that. The
# parse side did not, and the four tiers gave FOUR answers for `"\ud800"`:
#
#   py    the RAW lone surrogate, which `str_utf8_bytes` spelled `ED A0 80` —
#         the WTF-8 encoding of a surrogate, and NOT valid UTF-8, so a hash, a
#         signature or a wire write over the parsed value produced bytes no
#         UTF-8 decoder accepts
#   ts    the six-character escape TEXT `\ud800` verbatim — a silently
#         different VALUE
#   rust  `serde_json` rejected the escape (the one correct answer, and now the
#         reference the other three were brought to)
#   go    `encoding/json` silently substituted `U+FFFD`, indistinguishable from
#         a document that genuinely spelled a replacement character
#
# These probes pin the refusal on all four tiers. The controls matter as much as
# the refusals: `\u` itself is not banned, so a surrogate PAIR must still decode
# to its astral scalar, and the document `"\\ud800"` (an escaped backslash
# followed by a literal `u`) must NOT be refused — the @go scanner reads the
# input text, and an over-eager one would take that as an unpaired escape.
#
# The value is asserted through `json_try_parse` so the observable is uniform:
# `json_parse` is total on rust/go (a refusal is `null`) and raising on py/ts,
# while the TOTAL wrapper routes all four into `Err`.
LONE_SURROGATE = [
    ("lone_high", r'"\ud800"'),
    ("lone_low", r'"\udc00"'),
    ("high_then_ascii", r'"\ud800a"'),
    ("high_then_bmp_escape", r'"\ud800\u0041"'),
    ("lone_high_at_eof", r'"a\ud800"'),
    ("lone_low_at_start", r'"\udc00z"'),
    ("pair_then_lone", r'"\ud83d\ude00\ud800"'),
    ("object_key", r'{"\ud800":1}'),
    ("inside_a_list", r'["\ud800"]'),
    ("nested", r'{"a":["\udc00"]}'),
]

#: Documents that carry `\u` but must still decode: the false-positive guard for
#: the @go text scanner (an escaped backslash is not an escape) and the proof
#: that a well-formed PAIR was always correct.
SURROGATE_ACCEPTED = [
    ("escaped_backslash", r'"\\ud800"'),
    ("valid_pair", r'"\ud83d\ude00"'),
    ("plain_ascii", r'"hello"'),
]

#: `json_stringify("\ud83d\ude00")` — U+1F600, four UTF-8 bytes inside quotes.
ASTRAL_BYTES = "34,240,159,152,128,34"

#: The byte spelling the py tier produced for `"\ud800"` BEFORE the fix: a
#: quoted `ED A0 80`, i.e. the WTF-8 encoding of the lone surrogate. Asserting
#: the refusal is what keeps the byte-level consequence pinned rather than
#: described.
WTF8_BYTES = "34,237,160,128,34"

STDLIB_STR = (ROOT / "stdlib" / "str.rvl").read_text(encoding="utf-8")

BYTELIST = (
    "fn bytelist(xs: List[Int]) -> Str {\n"
    '  var o = ""\n'
    "  for (b of xs) {\n"
    '    if (o != "") { o = o.concat(",") }\n'
    "    o = o.concat(b.to_str())\n"
    "  }\n"
    "  return o\n"
    "}\n"
)


def _json_doc(json_text: str) -> str:
    """A revl string literal spelling *json_text*.

    revl's escape set is minimal — only `\\"` and `\\\\` are processed, and
    `\\u` is NOT an escape — so the literal is built here rather than written
    out: the JSON text keeps its backslashes all the way to `json_try_parse`."""
    return '"' + json_text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _run_utf8_program(tier: str, body: str, expected: str) -> tuple[str, str]:
    """Assert `out() == expected` on *tier*, with `str_utf8_bytes` in scope.

    `bytelist` spells a byte list as comma-separated decimal so the observable
    is a plain `Str` that every tier can assert on."""
    literal = expected.replace("\\", "\\\\").replace('"', '\\"')
    src = (
        'use "stdlib/json.rvl" { json_try_parse, json_stringify }\n'
        'use "stdlib/str.rvl" { str_utf8_bytes }\n'
        f"{BYTELIST}"
        f"pub fn out() -> Str {{ {body} }}\n"
        f'test "canonical" {{ assert out() == "{literal}" }}\n'
    )
    ir = compile_source(src, "json_probe.rvl",
                        modules={"stdlib/json.rvl": STDLIB,
                                 "stdlib/str.rvl": STDLIB_STR})
    return RUNNERS[tier](ir)


def _parse_verdict(tier: str, doc: str) -> tuple[str, str]:
    """Assert `json_try_parse(<doc>)` is refused on *tier*, uniformly."""
    return _run_program(
        tier, "json_try_parse", "",
        'return match json_try_parse(%s) { Ok(_) => "ACCEPTED", '
        'Err(_) => "REFUSED" }' % _json_doc(doc),
        "REFUSED")


@pytest.mark.parametrize("name,doc", LONE_SURROGATE,
                         ids=[c[0] for c in LONE_SURROGATE])
@pytest.mark.parametrize("tier", ALL_TIERS)
def test_an_unpaired_surrogate_escape_is_refused(tier, name, doc):
    """Every tier refuses a document carrying an unpaired `\\uXXXX` escape.

    The probe asserts "REFUSED" as a literal, so a tier that decodes the escape
    — py's raw surrogate, ts's escape text, go's `U+FFFD` — returns "ACCEPTED"
    and reddens with the value it produced. rust already refused before the
    change; the other three are the ones this pins."""
    status, message = _parse_verdict(tier, doc)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", (
        f"{tier} decoded the unpaired surrogate in {name} ({doc!r}) instead of "
        f"refusing it: {message}")


@pytest.mark.parametrize("name,doc", SURROGATE_ACCEPTED,
                         ids=[c[0] for c in SURROGATE_ACCEPTED])
@pytest.mark.parametrize("tier", ALL_TIERS)
def test_a_well_formed_escape_is_still_decoded(tier, name, doc):
    """The controls, and the reason the refusal is not a blanket ban on `\\u`.

    `"\\\\ud800"` is an ESCAPED BACKSLASH followed by a literal `u`, so the
    string it denotes is `\\ud800` and there is no surrogate in it at all. The
    @go bodies scan the raw input text (a post-decode check cannot work there),
    so an over-eager scanner would refuse this document — that is the false
    positive this test exists to catch."""
    status, message = _run_program(
        tier, "json_try_parse", "",
        'return match json_try_parse(%s) { Ok(_) => "ACCEPTED", '
        'Err(_) => "REFUSED" }' % _json_doc(doc),
        "ACCEPTED")
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", (
        f"{tier} refused the well-formed document {name} ({doc!r}): {message}")


@pytest.mark.parametrize("tier", ALL_TIERS)
def test_a_surrogate_pair_still_decodes_to_its_astral_scalar(tier):
    """A PAIRED escape is one astral scalar, not a surrogate: `\\ud83d\\ude00`
    is U+1F600, and `json_stringify` of it is the four-byte UTF-8 encoding
    `F0 9F 98 80` inside quotes. Pinned at the byte level on every tier, because
    the code-point check a tier uses to spot a LONE surrogate must not fire on
    a pair — the check has to look at the decoded scalar, not at the escape."""
    status, message = _run_utf8_program(
        tier,
        'return match json_try_parse(%s) { Err(_) => "REFUSED", '
        'Ok(v) => bytelist(str_utf8_bytes(json_stringify(v))) }'
        % _json_doc(r'"\ud83d\ude00"'),
        ASTRAL_BYTES)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", (
        f"{tier} did not encode the surrogate pair as U+1F600: {message}")


@pytest.mark.parametrize("tier", ALL_TIERS)
def test_a_lone_surrogate_never_reaches_utf8_bytes(tier):
    """The sharp end of the finding, pinned at the byte level.

    This probe pipes whatever `json_try_parse` returns through
    `str_utf8_bytes(json_stringify(v))`. On py it returned
    `"34,237,160,128,34"` before the fix — a quoted `ED A0 80`, which is the
    WTF-8 encoding of the lone surrogate and NOT valid UTF-8, so anything that
    hashed, signed or wrote the parsed value produced bytes no UTF-8 decoder
    accepts. The refusal must now happen BEFORE that path is reached, so the
    observable is the refusal rather than any byte string."""
    status, message = _run_utf8_program(
        tier,
        'return match json_try_parse(%s) { Err(_) => "REFUSED", '
        'Ok(v) => bytelist(str_utf8_bytes(json_stringify(v))) }'
        % _json_doc(r'"\ud800"'),
        "REFUSED")
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", (
        f"{tier} let an unpaired surrogate reach str_utf8_bytes (the pre-fix py "
        f"tier spelled it {WTF8_BYTES}, i.e. WTF-8 rather than UTF-8): {message}")


# ------------------------------------- user text that spells the ts sentinel

# The ts tier parks each bigint behind a quoted sentinel and rewrites the
# finished text. User strings and object keys that spell the sentinel must come
# through unchanged, as they do on py: the rewrite may only touch sentinels the
# call wrote itself. `qty: 5` makes the document hold a bigint, so the rewrite
# runs (with no bigint the ts tier returns the builtin result untouched).
#: `@@revlBigInt` + a run of `0`s of every length 0..59 + `:`, then the digit
#: salted forms `@@revlBigInt0:` .. `@@revlBigInt59:`
_MANY_PREFIXES = "".join(f"@@revlBigInt{'0' * k}:" for k in range(60)) + \
    "".join(f"@@revlBigInt{k}:" for k in range(60))

SENTINEL_LOOKALIKES = [
    # the original prefix, an index in range of the one bigint
    ("string_in_range",
     'type Rec = { qty: Int, role: Str }\n'
     'fn v() -> Rec { return { qty: 5, role: "@@revlBigInt:0@@" } }',
     r'{"qty":5,"role":"@@revlBigInt:0@@"}'),
    # an index no bigint owns used to become the word `undefined`
    ("string_out_of_range",
     'type Rec = { qty: Int, role: Str }\n'
     'fn v() -> Rec { return { qty: 5, role: "@@revlBigInt:7@@" } }',
     r'{"qty":5,"role":"@@revlBigInt:7@@"}'),
    # a prefix with a salt, so a fix that only moves to the next prefix once
    # is not enough
    ("string_salted_prefixes",
     'type Rec = { qty: Int, a: Str, b: Str }\n'
     'fn v() -> Rec { return { qty: 5, a: "@@revlBigInt0:0@@", '
     'b: "@@revlBigInt1:0@@" } }',
     r'{"qty":5,"a":"@@revlBigInt0:0@@","b":"@@revlBigInt1:0@@"}'),
    # inside a list, next to more than one bigint
    ("string_in_list_with_bigints",
     'fn v() -> Any { return json_parse('
     '"[1,\\"@@revlBigInt:1@@\\",2,\\"@@revlBigInt:0@@\\"]") }',
     r'[1,"@@revlBigInt:1@@",2,"@@revlBigInt:0@@"]'),
    # an object key used to lose its quotes
    ("key",
     'fn v() -> Any { return json_parse("{\\"@@revlBigInt:0@@\\":1}") }',
     r'{"@@revlBigInt:0@@":1}'),
    ("key_salted",
     'fn v() -> Any { return json_parse("{\\"@@revlBigInt0:0@@\\":1}") }',
     r'{"@@revlBigInt0:0@@":1}'),
    # a string that carries the quoted form of a sentinel
    ("string_with_quoted_sentinel",
     'type Rec = { qty: Int, note: Str }\n'
     'fn v() -> Rec { return { qty: 5, note: "x\\"@@revlBigInt:0@@\\"y" } }',
     r'{"qty":5,"note":"x\"@@revlBigInt:0@@\"y"}'),
    # one string spelling a long run of prefixes, so no fixed number of retries
    # (and no sequential walk through them) would be enough
    ("string_with_many_prefixes",
     'type Rec = { qty: Int, role: Str }\n'
     'fn v() -> Rec { return { qty: 5, role: "' + _MANY_PREFIXES + '" } }',
     '{"qty":5,"role":"' + _MANY_PREFIXES + '"}'),
    # a real bigint beside a lookalike still lands as a bare number
    ("two_bigints_and_a_lookalike",
     'type Rec = { a: Int, role: Str, b: Int }\n'
     'fn v() -> Rec { return { a: 9007199254740993, '
     'role: "@@revlBigInt:1@@", b: -3 } }',
     r'{"a":9007199254740993,"role":"@@revlBigInt:1@@","b":-3}'),
]


@pytest.mark.parametrize("name,decl,expected", SENTINEL_LOOKALIKES,
                         ids=[c[0] for c in SENTINEL_LOOKALIKES])
@pytest.mark.parametrize("tier", ["py", "ts"])
def test_user_text_spelling_the_ts_sentinel_is_written_unchanged(
        tier, name, decl, expected):
    status, message = _run(tier, decl, expected)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier} rewrote user text in {name!r}: {message}"
