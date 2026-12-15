# The stdlib JSON module (FR-3)

**The need:** real tool calls carry structured args (DSH tools take JSON);
revl had no JSON story, so the harness's mock wire protocol was flattened to
`TOOL_CALL name arg1 arg2` and parsed by hand. A real LLM's JSON tool-call
output is not expressible that way. This module is the first fix: a
documented stdlib surface (the FR-3 "suggested shape") built on the extern
mechanism, scoped to the value types the harness needs — Str/Int/Bool/Float/
List/Opt/records.

## The surface

`use "stdlib/json.rvl" { json_parse, json_stringify }` — the file lives in
the repo as `stdlib/json.rvl`, one `pub extern pure fn` per operation:

| fn | signature | semantics |
|---|---|---|
| `json_parse(s)` | `Str -> Any` | the JSON document in `s` as a revl value |
| `json_stringify(v)` | `Any -> Str` | a revl value as a JSON document |

The return type is **`Any`**, the wildcard of the type algebra — the honest
type for a value whose static type only the runtime knows. `Any` flows into
any typed position, which is exactly the harness pattern:

```revl
// `json_parse` comes from stdlib/json.rvl via `use` (the surface above)
pub extern pure fn json_parse(s: Str) -> Any
  = @py { import json; return json.loads(s) }

type ToolCall = { name: Str, args: List[Str] }

fn tool_name(s: Str) -> Str {
  let tc: ToolCall = json_parse(s)   // Any flows into the record position
  return tc.name
}
```

`Any` is deliberately *not* a "JSON value" ADT: the tiers already carry the
host representations (python dict/list/str/int/float/bool/None, TS
object/array/string/number/boolean/undefined), and re-wrapping them into a
revl variant on every tier is exactly the broad surface this pass chose not
to build. The type system's wildcard does the admission for free.

## Decoding into a declared type, and encoding out of one (issue #3611)

`json_parse` hands back an `Any`, and a typed binding (`let tc: ToolCall =
json_parse(s)`) takes it on trust. `decode` checks it instead:

```revl
// `DecodeError` comes from stdlib/json.rvl via `use` (the surface above),
// beside `json_parse` and `json_stringify`
type DecodeError = { path: Str, expected: Str, found: Str }

type Verdict = Accept | Reject(Str)
type Assessment = { verdict: Verdict, score: Int, notes: Opt[Str] }

fn read(doc: Any) -> Result[Assessment, DecodeError] {
  return decode Assessment from doc      // doc = json_parse(s)
}

fn write(a: Assessment) -> Any {
  return encode a                        // json_stringify(encode a) is the text
}
```

`decode T from v` takes an `Any` and returns `Result[T, DecodeError]`;
`encode v` takes a value of a declared type and returns the `Any` that
`json_stringify` writes. Both are keyword forms, as `spawn` is, and
`DecodeError = { path: Str, expected: Str, found: Str }` is declared in
stdlib/json.rvl, which a module that decodes brings into scope.

The JSON shape is the one a `validated` operation's response is checked
against (`type_schema.json_schema_for`), so the two doors accept the same
documents, with one known exception: the `validated` check refuses `null` for
an `Opt` whose payload is a variant, which `decode` accepts as `None` (a bug in
the `validated` check, issue #4012):

| revl type | JSON |
|---|---|
| `Str`, `Bool`, `Float` | string, boolean, number |
| `Int` | an integer number in the signed 64-bit range |
| `Bytes` | a base64 string |
| `List[T]` | an array |
| `Map[Str, T]` | an object |
| record | an object with exactly the declared members, none extra |
| `Opt[T]` member | required, and `null` for `None` |
| variant | `{"tag": "<Case>"}`, plus `"value"` for a case with a payload |

A `DecodeError` names where the document went wrong and what was wanted
there, never the value it found: `path` is a JSON path (`$.inner.weight`,
`$.tags[2]`, `$.verdict.tag`), `expected` the type wanted there, and `found`
the JSON kind that stood in its place (`string`, `null`, `missing`, ...). A
map key or a member name in a path goes through the same secret scrub as
every other diagnostic. A decode reports the first error it meets, and that
error is the same on every tier: extra members are reported first, in sorted
key order, then declared members in declared order; `Map` entries are checked
in sorted key order.

Refused at compile time, with the gate's wording (G4, category
`validated`): a `Map` whose keys are not `Str`, a `Result` (JSON has no tag
for it), an `Opt` whose payload already admits `null` (`Opt[Opt[T]]`), a
recursive type, and a type with no JSON form. A member of type `Secret[T]`
is refused as G-SECRET: a secret is never read from or written to plain
JSON, so it travels beside the value instead. So is an `encode` whose
operand holds a secret: a value declared `Secret[_]` anywhere in its type
(`Secret[Str]`, `List[Secret[Str]]`, `Box[Secret[Str]]`), a `let` of one,
or a value read from a secret source such as a `Secret` config field.
`encode` takes its operand after a space; `encode (x)` and `encode [x]`
read as a call or an index of a name `encode` and are refused as G1, so
bind such an operand to a name first. `decode` with no
`DecodeError` in scope is refused as T1.

The forms run on the py, ts, go and rust tiers, with the same `Ok`/`Err`
and the same error text. On go and rust they run in fns and tests; a form
in a component body there is refused by name (`TIER_REFUSED`). java has no
`json_parse` yet (see "Crossing to rust and go" below) and wasm has no `Any`
value, so both refuse the forms by name (`TIER_REFUSED`).

Where the tiers differ is the `Int` each one reads, the JSON kind each one
can tell apart, and the order `encode` gives a `Map`.

An `Int` decodes when the JSON integer is in -2^63 ..= 2^63 - 1 on py, ts and
rust, and in -(2^53 - 1) ..= 2^53 - 1 on go; outside that it is `Err` with
`found: "integer out of range"`. go's `json_parse` reads every JSON number as
a float64, so an integer of 2^53 or more has already been rounded when
`decode` sees it (`9007199254740993` reads as `9007199254740992`), and go
refuses it rather than return a value the document did not hold.

py and ts tell an integer literal from a number by its spelling: a literal
with `.` or an exponent is a `number`. rust and go keep no spelling. rust
reads an integer literal as an i64 or a u64, except `-0` and a literal past
2^64 - 1, which serde_json reads as a float; it counts a negative zero and a
whole float of 2^63 or more as integers. go counts every whole float64 as an
integer, as its `validated` check does. So these documents give a different
answer by tier (`found` is the kind reported for a `Str` member, `Int` the
result for an `Int` member):

| JSON | py, ts | rust | go |
|---|---|---|---|
| `-0` | `Int` 0, found `integer` | `Int` 0, found `integer` | `Int` 0, found `integer` |
| `2.0` | `Int` `number`, found `number` | `Int` `number`, found `number` | `Int` 2, found `integer` |
| `-0.0` | `Int` `number`, found `number` | `Int` 0, found `integer` | `Int` 0, found `integer` |
| `1e19` | `Int` `number`, found `number` | `Int` `integer out of range`, found `integer` | `Int` `integer out of range`, found `integer` |
| `99999999999999999999` | `Int` `integer out of range`, found `integer` | `Int` `integer out of range`, found `integer` | `Int` `integer out of range`, found `integer` |

`encode` keeps a record's members in declared order on every tier. A `Map`
keeps its insertion order on py and ts; go and rust maps have none, so there
`json_stringify(encode m)` writes the entries in sorted key order.

A type that reaches `Unit` (a member, a list element or a payload) is refused
by name on go, which has no field type for it; py, ts and rust read it from
`null`.

## Implementation: extern bodies per tier

Each operation is an `extern` whose implementation is the `@<backend>` body
(docs/syntax-2.0.md §extern; the lowerer keeps one body text per backend and
each emitter refuses an extern that has no body for its tier):

| tier | parse | stringify | status |
|---|---|---|---|
| py | `json.loads(s)` | `json.dumps(v, separators=(",",":"), ensure_ascii=False)` | **executed by tests** (stdlib); compact + raw UTF-8 for the canonical form (item 385) |
| ts | number-preserving recursive descent | `JSON.stringify(v, replacer)` | emitted by tests; parse decodes a JSON integer literal to a JS `bigint` and a float to a `number` (item 311), stringify wraps `JSON.stringify` in a bigint replacer (item 281) — see the `Int` note below |
| rs | `Value::new(serde_json::from_str(&s))` | `serde_json::to_string(v.downcast())` | **runs** (item 140): `Any` erases to `cordis::Value` (a cloneable `Arc<dyn Any>`); the body boxes a parsed `serde_json::Value` into it and recovers it to re-encode (`serde_json` is already pinned in the emitted crate). A structured document survives `stringify∘parse`; `cargo test` runs the round-trip (backends/rust/scenarios/jsonwire.rvl → golden jsonwire.rs). Reading a parsed value into a typed binding for field access is still the erased-`Value` boundary. |
| java | — | — | the tier refuses with `extern `json_parse` has no @java body — not portable to this backend`; a provider's Jackson/Gson plugs in here when one is on the `javac` classpath |
| go | `json.Unmarshal([]byte(s), &v)` | `json.NewEncoder` with `SetEscapeHTML(false)` | **runs** (item 140): `Any` erases to Go's `any`; the @go body reaches `encoding/json` through `//revl:import` directives the emitter hoists into the module's import block. Encodes compact with `<`/`>`/`&` raw for the canonical form (item 385). `go test` runs the round-trip (backends/go/scenarios/emitted/jsonwire/). Record caveat: unexported struct fields marshal to `{}` — see the canonical-form section. |
| wasm | — | — | the tier has no dynamic `Any`/`Value` representation (it carries Int/Int32/Float/Bool/Str/List/record values natively, and Map is a stated limit), so a JSON value cannot be erased there |

The refusal message is the built-in honesty gate, the same shape the
conformance corpus's three bodyless externs already ride (docs/conformance.md):
a tier that cannot run the module says so at emit time, never silently.

## Field access on a dynamic value, and reserved-word keys (items 279, 299)

Reading a field off a *dynamic* value — `tc.function` where `tc: Any` came
straight from `json_parse`, without an intervening typed binding — is a
**py / ts capability only**. Those two tiers carry a runtime key reader (py's
`_revl_field(v, name)`, ts's `obj["key"]`), so the access reaches the raw
runtime key. The statically-typed tiers do not: `Any` erases to Go `any`,
Java `Object`, Rust `cordis::Value`, none of which has arbitrary members, so a
dynamic field access emits a *static* field selection the target compiler
rejects (`type any has no field`, `cannot find symbol`, `no field on type
Value`); wasm has no dynamic value at all and refuses `json_parse` at emit. The
supported shape on every tier is to read the value into a typed binding first
(`let tc: ToolCall = json_parse(s)`), where the field access is a real struct
field.

Item 279 fixed a **silent** form of this on the ts tier: a JSON key named by a
host reserved word (`function`) was renamed on the access (`tc.function` ->
`tc.function_`) while the runtime object kept the raw key, so the ts read was
`undefined` while py read the raw key and worked — the same admitted program
diverging silently between tiers. Item 299 audited rust/go/java/wasm for the
same class and found **none of them reproduce it**: the reserved-word sanitizer
does still fire on the access (Go/Java/Rust mangle a target-reserved key to
`<name>_`), but it is moot, because the mangled access is that same static
selection the compiler rejects — a *loud* build error, never a silent wrong
value. The silent read was unique to JS, where `obj.function` / `obj["function"]`
is a live dynamic lookup on any object. No lower/typecheck or emitter change was
needed; `tests/test_dynamic_reserved_key_cross_tier.py` locks the finding.

## `Int` fields on the ts tier: bigint, not a throw (item 281)

The ts backend maps revl `Int` to JS `bigint` (`backends/typescript/emit.py`
TYPE_MAP), for exact 64-bit two's-complement fidelity. The builtin
`JSON.stringify` throws `TypeError: Do not know how to serialize a BigInt` on
any bigint, so before item 281 `json_stringify` of *any* record carrying an
`Int` field (a token count, an id, a timestamp, an `max_tokens`) type-checked
and emitted clean, then died at runtime on the ts tier only (the py tier
serialized it fine). That is a compiles-implies-runs divergence, found in the
lighthouse workload's provider layer.

The `@ts` stringify body now passes a replacer to `JSON.stringify` that renders
each `bigint` as a **bare JSON number** carrying its exact decimal digits, so
the ts wire matches the py tier's `json.dumps` (a bare number, e.g.
`{"n":7}`, never `{"n":"7"}`, never a throw). The digits are emitted directly
from `bigint.toString()`, **not** via a `Number()` cast: a cast would silently
round any value past `Number.MAX_SAFE_INTEGER` (2^53), and revl `Int` is i64, so
values up to `9223372036854775807` are in range and must round-trip exactly.
Mechanically, the replacer parks each bigint behind a quoted sentinel
(`"@@revlBigInt<zeros>:<n>@@"`) and the enclosing body then strips those quotes,
which is how the digits land unquoted; with no bigint in the value the body
returns the builtin result unchanged. The rewrite runs over the finished text,
so the body counts the sentinel prefix in the output: if the caller's own
strings or object keys spell it (the count exceeds the bigints parked), it
serializes once more under a prefix whose run of `0`s has a length no spelling
in the first output has. That is at most two passes whatever the data holds, and
user text is never rewritten. Regression: `backends/typescript/tests/
fr3_json_int.test.ts` (runtime, under vitest) cross-checked against the py tier
in `tests/test_json_stdlib.py::test_ts_int_serialization_matches_py_tier`,
covering a small, a negative, and a beyond-2^53 `Int`.

That residual whitespace drift was itself a cross-tier bug, now fixed — see
the canonical-form contract below.

## Canonical form: byte-identical across tiers (item 385)

`json_stringify` is a `pure` fn, so revl's cross-tier determinism guarantee
(docs/syntax-2.0.md §3.4: "no backend can diverge") requires it to return the
**same bytes on every tier** for the same value. It did not: the py tier's
default `json.dumps(v)` inserts insignificant whitespace (`{"k": "v", "n": 1}`)
where ts/go emit the compact `{"k":"v","n":1}`. Each tier was self-consistent,
so both tiers' own tests passed; the drift only bit **cross-tier** — hashing a
record, byte-comparing a ledger, a cassette asserting an identical transcript,
a signature over emitted JSON (the harness does all four). A `pure` function
that returns different bytes per tier is exactly the guarantee violation.

The stated **canonical form**, now enforced by
`tests/test_json_cross_tier_bytes.py` (the same corpus stringified on py **and**
ts **and** go, asserted against one shared expected string — not per-tier
self-consistency):

- **Compact** — no space after `:` or `,`. ts `JSON.stringify` default; go; py
  `json.dumps(v, separators=(",", ":"))`.
- **Non-ASCII stays raw UTF-8** — py `ensure_ascii=False`; ts; go. `<`, `>`,
  `&` also stay raw: go's default `json.Marshal` HTML-escapes them, so the @go
  body encodes through a `json.NewEncoder` with `SetEscapeHTML(false)`.
- **Key order** is record-declaration / insertion order (py dict, ts object).
- **Booleans/null** spelled `true`/`false`/`null`; **ints** exact, incl. beyond
  2^53 (py int, ts bigint replacer, go int64 — see the two Int/bigint notes).
- **An absent `Opt` member keeps its key as `null`** on py and ts (issue
  #3642): ts represents `None` as `undefined`, which `JSON.stringify` drops
  from an object, so the @ts replacer maps `undefined` to `null` — the same
  bytes py's `json.dumps(None)` writes. **Go caveat:** go lowers an Opt to the
  two-value `RevlOpt` struct (item 434 (d)), which `encoding/json` marshals as
  `{"Value":"","Ok":false}` rather than `null`, on every Opt value — pinned by
  `test_go_opt_still_marshals_as_the_revlopt_struct` until the go prelude
  teaches `RevlOpt` a `MarshalJSON` (its own roadmap item, like the record
  caveat before item 390).
- **Floats**: values that share a decimal form across Python and JS (`1.5`,
  `-0.25`) are byte-identical. A **whole-number float** (`1.0` vs `1`), `-0.0`,
  or an extreme-exponent float can still format differently between the two
  runtimes — canonicalize integral quantities as `Int`, not `Float`.
- **A non-finite `Float` is refused, not encoded** (item 481). `inf`, `-inf`
  and `nan` are *reachable values*, not exotic input: `/` is IEEE true
  division on every tier (docs/arithmetic.md), so `1.0/0.0` is `inf` — the py
  emitter's `_revl_div` manufactures exactly that so py matches the others.
  A non-finite `Float` has no JSON spelling (RFC 8259 §6 has no
  `NaN`/`Infinity` token), and the tiers disagreed four ways about what to do
  with one: py's default `allow_nan=True` emitted the bare tokens
  `Infinity`/`NaN` (**invalid JSON**), ts `JSON.stringify` silently substituted
  `null`, rs mapped it to `null` through `serde_json::Value::from`, and go
  discarded `Encoder.Encode`'s error and returned the **empty string**. Since
  `json_stringify` is `pure`, that is a guarantee violation — and an
  empty-string result is a signature over nothing. All four now **refuse**:
  py `allow_nan=False`, the ts replacer throws, the @go body panics on
  `Encode`'s error, and the rust emitter's `_coerce_any_arg` boxes a `Float`
  through `serde_json::Number::from_f64` (which is `None` for a non-finite
  input) rather than through the silent `From<f64>` mapping. This matches the
  frontend's existing refusal of a non-finite `Float` **literal** (item 312);
  the literal was refused while the runtime-computed value was not, which is
  why the divergence survived.

On the **parse** side the same constants are refused, and here only the py
tier needed changing: `serde_json::from_str` and Go's `encoding/json` are
strict and already reject `NaN`/`Infinity`/`-Infinity`, and the @ts
recursive-descent parser has no `N`/`I` production, so all three already
answered `Err`/`null`. Python's `json.loads` was the sole exception —
`parse_constant` is unset by default, so `json_parse("NaN")` returned a float
where three tiers returned a decode error. The @py body now passes a
`parse_constant` that raises, so `json_parse` and `json_try_parse` agree
across tiers (`json_try_parse("NaN")` is `Err` everywhere).

A **number past the Float range** (`1e400`, or an integer literal so large
its float conversion overflows) is refused the same way on every tier
(issue #3465): `serde_json` errors on it, and the @py body's `parse_float`/
`parse_int` hooks and the @ts parser's `num()` both fail the parse, so
`json_try_parse("1e400")` is `Err` on py, ts and rust alike. Before, py and
ts decoded it to the signed infinity while rust refused the document, so the
same input read on two tiers gave two different program states. Numbers
inside the Float range still parse (py/ts keep an integer literal exact,
matching item 311's bigint rule); only the unrepresentable ones are refused.

A **string** escape has the mirror hazard, and there three of the four tiers
were wrong. RFC 8259 §7 lets a string spell a code point as `\uXXXX`, and a
*paired* escape (`\uD83D\uDE00`) denotes one astral scalar — but an **unpaired**
one (`"\ud800"`, with no low surrogate to follow) denotes a UTF-16 code unit
that is not a Unicode scalar value, so it has no UTF-8 encoding and no byte
spelling at all. `docs/strings.md` pins a `Str` as a sequence of Unicode scalar
values, and `docs/syntax-2.0.md` §0.1 refuses an unpaired surrogate "wherever it
appears … reachable from every JSON-carried source path (the LSP, the MCP
verbs, `gate.admit(str)`)" — but `json_parse` did not, and the four tiers gave
four answers for `"\ud800"`:

- **py** — `json.loads` returned the raw lone surrogate, which
  `str_utf8_bytes` then spelled `ED A0 80`. That is **not valid UTF-8** (it is
  the WTF-8 encoding of a surrogate), so a hash, a signature or a wire write
  over the parsed value produced bytes no UTF-8 decoder accepts.
- **ts** — the recursive-descent parser returned the six-character escape text
  `\ud800` verbatim: a silently different *value*.
- **rust** — `serde_json` rejected the escape. That is the one correct answer,
  and it is the reference the other three were brought to.
- **go** — `encoding/json` silently substituted `U+FFFD`, which is
  indistinguishable from a document that genuinely spelled a replacement
  character.

All four now **refuse**, as `serde_json` always did. The technique is forced by
each runtime rather than chosen: py and ts check the **decoded** value (the @py
body walks `str`/`list`/`dict` with an `isascii()` fast path and raises; the @ts
body iterates the decoded string by code point, so a well-formed pair reports
its astral scalar and passes), while the two @go bodies must scan the **input
text** — `encoding/json` has already replaced the code unit by the time a value
exists, so a post-decode check cannot see the difference. The scanner pairs a
high escape with an immediately following low one and skips an *escaped*
backslash, so `"\\ud800"` (a literal backslash followed by `u`) is not refused.
`json_parse` keeps the split it already had — total on rust/go, raising on py/ts
— and `json_try_parse` routes all four into `Err`. A **paired** escape was
always correct on every tier and still decodes to its astral scalar:
`json_stringify` of `"\ud83d\ude00"` is `34,240,159,152,128,34` (the four-byte
UTF-8 encoding of U+1F600) on all four.

**go record caveat** (a separate, deeper defect, not fixable in json.rvl's @go
body): a revl record lowers to a Go struct whose fields are **unexported**
(lowercase) with no `json:` tags, so `encoding/json` cannot see them and a
record stringifies to `{}` on go. go is canonical for scalars, strings and
lists; the record `{}` behavior is pinned by
`test_go_record_is_the_known_separate_defect` until the go emitter is taught to
export + tag record fields (its own roadmap item).

## Large integers on the ts tier: bigint on *parse* too (item 311)

Item 281 fixed the *stringify* direction; the *parse* direction had the mirror
gap, found by that same work. The builtin `JSON.parse` decodes every JSON number
to a JS `number` (f64), so an integer beyond 2^53 recovered *through* parse came
back rounded on the ts tier (`9007199254740993` → `...992`) while the py tier's
`json.loads` kept it exact — a silent cross-tier value divergence on the parse
side. A `JSON.parse` reviver cannot fix it: the reviver is handed the
already-rounded `number`, so the digits are already gone.

The `@ts` `json_parse` body is therefore a **number-preserving recursive-descent
parse** rather than the builtin. It decodes a JSON **integer literal** (no `.`,
no `e`/`E`) to a JS `bigint` — revl `Int`, full i64 precision — and a JSON
**float** (a literal carrying `.`, `e`, or `E`) to a JS `number` — revl `Float`
— matching the py tier's `int`/`float` split. Strings (including `\uXXXX`
escapes and surrogate *pairs*), arrays, objects, `true`/`false`/`null` decode as
JSON defines; an **unpaired** `\uXXXX` escape is refused rather than decoded
(see "A string escape has the mirror hazard" above). A parsed `bigint`
round-trips straight back to a bare JSON number
through the item-281 stringify replacer, so `json_stringify(json_parse(s))`
agrees with the py tier in both directions. Regression:
`backends/typescript/tests/fr3_json_int.test.ts` (runtime, under vitest) rounds
a large int, i64 max/min, a negative, a float, and a nested mix through
`stringify∘parse`, cross-checked against the py tier in
`tests/test_json_stdlib.py::test_ts_parse_roundtrip_matches_py_tier`.

Reading a parsed value into a typed binding for field access remains the erased
`Any` boundary (an integer JSON literal landing in a `Float`-typed field is a
`bigint` where a `number` is expected — the same dynamic-typing seam the py tier
has), unchanged by this fix; the contract item 311 pins is that a JSON integer
survives `parse` at full i64 precision, matching py.

## Crossing to rust and go (item 140)

`json_parse`/`json_stringify` now ship `@rs` and `@go` bodies, so a
composition that carries structured data over JSON crosses to four tiers, and
the executable round-trip is pinned per tier (`cargo test` / `go test`):

- **rust** — `Any` erases to `cordis::Value`, a cloneable `Arc<dyn Any + Send
  + Sync>`. The @rs body parses with `serde_json::from_str::<serde_json::
  Value>` and boxes the result with `Value::new(..)`; `json_stringify`
  recovers it with `v.downcast::<serde_json::Value>()` and re-encodes with
  `serde_json::to_string`. `serde_json` is already pinned in the emitted
  crate's Cargo.toml, so no new dependency is introduced. The value stays
  opaque at the type level — a parsed value read into a typed binding for
  field access (`let tc: ToolCall = json_parse(s); tc.name`) is still the
  erased-`Value` boundary — but a structured document survives
  `stringify∘parse`, which is what a wire protocol needs.

  **Bounded residual — a *native container* argument is not this boundary**
  (recorded, not closed). Only concrete **scalars** are boxed into the
  `serde_json::Value` representation at the call site
  (`backends/rust/emit.py::_coerce_any_arg`); a container argument is passed
  as its native Rust type, so the body's `downcast::<serde_json::Value>()`
  misses and `json_stringify` returns `""`. That is pre-existing and
  **orthogonal to non-finiteness** — `json_stringify([1.5])` fails the same
  way — and it is why the nested non-finite refusal is proved on py/ts/go
  rather than on rust, where a *scalar* non-finite is what refuses. Closing it
  means boxing containers through a checked `serde_json::to_value` (which
  itself maps a non-finite `f64` to `Null` silently, so the check is not
  free) across every `Any`-taking extern, and it is tracked as its own item
  rather than folded into this one.
- **go** — `Any` erases to Go's `any` (`interface{}`), exactly the shape
  `encoding/json` decodes into (`map[string]any`, `[]any`, `string`,
  `float64`, `bool`, `nil`). A verbatim extern body cannot spell its own
  `import`, so the @go body carries a **`//revl:import encoding/json`**
  directive on its own line; the emitter lifts the package to the module's
  import block and drops the directive from the emitted function body. This
  is the general seam — any `//revl:import <path>` in a @go body is hoisted —
  kept minimal rather than special-cased to `encoding/json`.

What is still left:

1. **java**: no JDK JSON API; add `@java` bodies against a provider jar
   (gson/jackson) and extend the run/test classpath to include it.
2. **wasm**: needs a richer value model (Float, Map, records) on the
   substrate tier — the same prerequisite FR-4/FR-11 raise; documented as a
   deliberate tier refusal until then.

## The multi-tier tradeoff (recorded item 81, closed for rust/go by item 140)

This module's per-tier scope is not a private stdlib detail — it decides how
wide a *composition that carries structured data* can run. The harness made
that concrete. Its milestone-2 switch from a string wire protocol
(`TOOL_CALL add 2 3`, parsed by hand) to a JSON one (`{"kind":"tool",…}`,
parsed by `json_parse`) moved the composition's reach from **"runs on
py/ts/rust/go" to "runs on py/ts"** — because the moment the wire format is
JSON, every tier in the composition must be able to parse JSON, and only py
and ts had `@py`/`@ts` bodies for it. Item 81 recorded that narrowing (the
honesty gate working: no body means an emit-time refusal, never a silent
mis-emit) and named the two structural blockers.

**Item 140 removed both**, so the JSON wire protocol now crosses to rust and
go as well (see "Crossing to rust and go" above):

- **rust** — the `Any` return still erases to `cordis::Value`, but that is
  enough for a wire protocol: the @rs body boxes a parsed `serde_json::Value`
  into the erased value and recovers it to re-encode, so a structured document
  survives `stringify∘parse`. (Reading a parsed value into a typed binding for
  field access — `let tc: ToolCall = json_parse(s); tc.name` — remains the
  erased-`Value` boundary, a narrower gap than "no body at all".)
- **go** — the `//revl:import` hoist lets the @go body reach `encoding/json`,
  and `Any` erases to Go's `any`, the shape `encoding/json` decodes into.

Java and wasm still refuse at emit time (no JDK JSON API on the run classpath;
no rich-enough value model on the substrate). For those two tiers **the string
protocol remains the full-tier fallback**: a composition that flattens its
wire format to `name arg1 arg2` runs on all six tiers, at the price of
positional strings rather than a structured document. Item 80 has since landed, so
the ts tier's residual blocker for a *real* provider is gone: an extern body
declared `async` emits an `async function` and may `await`
(`backends/typescript/golden/async_http.ts`).

## Why externs, not builtins

FR-6/FR-9 (`startsWith`/`endsWith`/`to_int`) are *builtins*: the lowering
per tier is a one-liner and the surface rule ("a method call must name one
of the builtins") admits them. A JSON *parser* is not a one-liner on any
tier, and the harness's provider integration is exactly the place where the
implementation should be the host's own JSON library — that is what the
extern body mechanism is for. The two mechanisms meet the same admission
rule: a call must name something declared.
