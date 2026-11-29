# DX group 2: language and builtin surface, diagnostics

Issues: #3514, #3448, #3439, #3434, #3453, #3498, #3494, #3512, #3451.

Read against origin/main at f529585c2 (the shared checkout at 55f2b234d is
about 1260 commits behind it, so every path and line below is origin/main's).
Nothing in this group is fixed on main yet; two halves of two issues already
are (noted under #3434 and #3453).

## Shared decisions

### D1. One naming rule for the builtin text surface (#3494, then #3512 and #3451)

The surface today mixes `indexOf`/`charAt`/`startsWith` with `to_str`/`trim`/
`div_euclid`, and `s.indexOf(x)` (method) with `last_index_of(s, x)` (free
function in stdlib/str.rvl). The split is not random: §0 of the language says
an operator or builtin spelled in TypeScript is spelled as TypeScript spells it
(the `/` decision in src/revl/typecheck.py keeps `7 / 2 == 3.5` for that
reason), and every camelCase builtin is a TypeScript `String`/`Array`
prototype method with the same meaning. The snake_case ones are revl's own
additions with no TypeScript twin.

Rule, to be written into docs/stdlib-2.0.md §The surface and pinned by a test:

1. A builtin method that TypeScript's `String` or `Array` prototype has, with
   the same meaning, keeps the TypeScript spelling: `length`, `push`, `slice`,
   `charAt`, `charCodeAt`, `indexOf`, `concat`, `split`, `join`, `repeat`,
   `startsWith`, `endsWith`. This set is closed by an allowlist in the test.
2. Every builtin method revl adds that TypeScript does not have is snake_case:
   `to_str`, `to_int`, `to_int32`, `to_char`, `is_alnum`, `codepoint_at`,
   `trim`, `div_*`, `mod`, `checked_*`, and every future one.
3. Every stdlib free function is snake_case, prefixed with its module noun
   where the bare word would collide or mislead (`list_contains`,
   `str_newline`, `regex_find`); `index_of`/`last_index_of` keep their names.
4. No rename of the shipped surface. A rename touches six emitters, the
   self-host mirror, the generated grammar and every example, and buys only
   guessability, which D2 buys for a fraction. The "longer term, pick one
   style" ask in #3494 is answered by the rule plus D2, not by a rename.

Consequences: #3512 extends `indexOf(v)` to `indexOf(v, from)` (TypeScript has
`indexOf(search, position)`) and adds the free function `index_of_from(s, sub,
from)` (revl has no default arguments, so a new arity is a new name). #3451
ships `regex_*` free functions in a pure module.

### D2. A near-name table behind the "no builtin method" refusal

`lower._stdlib_fn_pointer` (src/revl/lower.py:306) already turns a refused
method into "use `contains(s, part)` from stdlib/str.rvl" by a camelCase to
snake_case fold against `_STDLIB_FREE_FNS` (#3500). D2 adds a small table of
spellings authors arrive with, consulted first, keyed by (receiver family or
`*`, written name):

| written | receiver | the refusal says |
|---|---|---|
| `lastIndexOf` | Str | use `last_index_of(s, x)` from stdlib/str.rvl |
| `toString` | any value | use `.to_str()` |
| `toUpperCase`, `toLowerCase`, `upper`, `lower` | Str | use `upper(s)` / `lower(s)` from stdlib/str.rvl |
| `includes`, `contains` | Str / List | existing #3500 pointer |
| `strip`, `trimEnd`, `trimStart` | Str | `trim()`, `rstrip(s)`, `lstrip(s)` |
| `substring`, `substr` | Str | `slice(a, b)` |
| `len`, `size`, `count` | Str / List | `length()` |
| `char_at`, `starts_with`, `ends_with`, `index_of`, `char_code_at` | Str | the camelCase builtin, by D1 |
| `append`, `add` | List | `xs = xs.push(x)` |
| `find` | Str / List | `indexOf(v)` |
| `unwrap_or`, `is_ok`, `unwrap` | Result | `result_unwrap_or(r, d)` from stdlib/result.rvl, or `try` (#3453) |

Both refusal sites consult it: the fn-body one (src/revl/lower.py:8209,
`_lower_pure_expr`'s method branch) and the component-body pair
(`_refuse_unknown_value_method` at :18292, `_refuse_record_method` at :18319).
The table is data, so the test pins it against the real surface the way
tests/test_3500_refused_method_names_stdlib_fn.py pins `_STDLIB_FREE_FNS`.

### D3. The plain-sentence refusal contract (#3498, reused by #3439, #3514, #3448, #3434)

#3489 gave the eleven admit_profile.py refusals a `plain=` sentence, and
`RevlError` already carries the field (src/revl/errors.py:50, structured only,
so rendered text is unchanged) and `diagnostics.classify` projects it
(src/revl/diagnostics.py:693). The contract this group adopts:

1. Every `RevlError` an author can meet from source they wrote carries
   `plain=`. One sentence, two at most. It names the author's own identifier in
   backticks, says what to write instead, and contains no diagnostic code, no
   item or issue number, no compiler file name, and none of the words the
   forbidden list in tests/test_untrusted_refusal_plain_3432.py rejects
   (`profile`, `admission`, `host-block`, `extern`, `G8`, `item 24`).
2. Sentences live in a table keyed by (code, kind) next to the raise sites and
   are built with the same `_plain(code, kind, name)` shape admit_profile.py
   uses, so the ast-reading test there generalises: `_raise_sites()` reads a
   list of (module, function) pairs instead of one module.
3. Every wrapper that rewraps a refusal carries `plain` beside `code` and
   `message`: `gate.Verdict`, `gate.GateError`, `gate.ProposeResult`,
   `mcp.session.AdmitVerdict`. The MCP server already has `_plain_field`
   (src/revl/mcp/server.py:1303) and uses it on the `refusal` payload.
4. Every refusal has a code `revl explain` answers for. Use an existing family
   where it is honest (`T1` for a type mismatch, `G6` for a binding or purity
   fact); otherwise add a catalogue entry to `diagnostics.OTHER_CODES` with
   `category`, `guarantee`, `meaning` and `fix`.
   tests/test_explain_coverage_2028.py derives the roster from every
   `code="..."` string in the tree, so a new code without an entry fails
   there. New codes this group introduces: `DROPPED_VALUE` (#3448),
   `FALSE_ESCAPE` (#3434), `EFFECT_ANNOTATION` (#3439). Also register `SYNTAX`:
   `classify` assigns it by message pattern (src/revl/diagnostics.py:658) but
   `OTHER_CODES` has no row, so `revl explain SYNTAX` answers "unknown" today.
   Confirm that before fixing it; it rides with the #3498 slice.
5. `plain` is structured only. No golden, census or byte-equality test changes.

### D4. Tier parity and the self-host mirror

A rule in the lexer, parser or lowering applies to all six tiers in one place.
Emitters change only when a builtin's lowering changes (#3512; #3451 does not,
it is pure revl). The self-host front end (selfhost/lexer.rvl, parser.rvl,
checker.rvl, lower.rvl, emit_*.rvl) is cross-checked against the reference as a
differential oracle (CHANGELOG, 0.3.0rc1), so a new lexer or parser rule needs
its mirror or a pinned divergence; each issue below names the mirror lines.
grammar/revl.{gbnf,ebnf,lark} are generated by `revl grammar` from parser.py
and are regenerated only when the parser's shape changes (#3514 option A only).

## Per issue

### #3448 `xs.push(x)` on a var list compiles and does nothing

Problem. `push` is a persistent append (docs/stdlib-2.0.md table: "returns a
new list"), and a bare `xs.push(1)` statement lowers to `{"step": "expr"}`
(src/revl/lower.py:7482, `_lower_pure_stmt`; :11664 for component bodies),
whose value every tier drops. The program is accepted and the list stays empty.

Decision. Keep `push` persistent (the value semantics every emitter relies on:
`x + [v]`, `[...x, v]`) and refuse a dropped pure builtin result. The rule is
general: an expression statement whose expression is a call of a method in
`lower._BUILTIN_METHODS` on a value receiver (not a host handle, `scope[name]
!= "host"`) computes a value and drops it, so it is refused by name.

Surface.

```
error: push_tests.rvl:3: `xs.push(1)` builds a new list and drops it: `push` does not change `xs`
  lists are values; keep the result: `xs = xs.push(1)` (docs/stdlib-2.0.md §push)
```

`plain`: "`push` gives you a new list and leaves `xs` as it was: write
`xs = xs.push(1)` to keep it." For `set` on a Map the hint reads `m = m.set(k,
v)`; for every other builtin (`trim`, `slice`, `concat`, `to_str`...) the hint
is "use the result or remove the line". Code `DROPPED_VALUE`, category `purity`.
Migration: none; every refused program was a no-op.

Plan.
- src/revl/lower.py: `_refuse_dropped_builtin(expr, scope, filename)` called
  at the top of the `ExprStmt` branch in `_lower_pure_stmt` (:7482) and the
  component variant (:11664). Shape test: `isinstance(expr, ExprCall)`, callee
  an `ExprField` whose method is in `_BUILTIN_METHODS`, receiver root a name
  whose `scope` entry is not `"host"`. The hint specialises on `push`/`set`.
- src/revl/diagnostics.py: `OTHER_CODES["DROPPED_VALUE"]`.
- The plain table (D3) gets `DROPPED_VALUE: {"push", "set", "other"}`.
- selfhost/lower.rvl: the fn path's statement lowering gets the same refusal
  (mirror; find the `ExprStmt` arm there).
- docs/stdlib-2.0.md §push and docs/rejections.md: one paragraph each.

Test. tests/test_3448_dropped_push_refused.py: (1) the issue's program is
refused, the message names `push` and the hint names `xs = xs.push(1)`;
(2) the same program with `xs = xs.push(1)` passes `build() == 2` under
`run_py` and `run_ts` (src/revl/test.py); (3) a component body calling
`m.put(k, v)` on `effect Map.new()` still compiles (host verbs are not
builtins); (4) the `report()` record carries `code == "DROPPED_VALUE"` and a
`plain`. (1) fails today (compiles), (2) passes today and stays green.

Open questions and risks. A bare pure user fn call `f(x)` as a statement is not
refused by this slice (it may be a test of "does not fault"); say so in the
docs. The acceptance "the same on every tier" holds because the refusal is in
the frontend. Size S. Depends on D3's table module (can inline `plain=` and
move it when #3498 lands).

### #3434 a plain string `"a\nb"` silently means backslash-n

Problem. `_lex_string` (src/revl/lexer.py:637) honours only `\"` and `\\`; a
`\n`, `\t` or `\r` is kept as two characters, by design (docs/strings.md item
183), and nothing says so. Every author and every model writes `"\n"`.

Decision. A refusal, not a warning: the compiler has no warning channel
(every diagnostic is a `RevlError` and `classify` knows one severity), and the
precedent is #3502, which refused `${...}` in a plain string for the same
"compiles to the wrong text" reason, in the same function. The escape is
`\\n`, as the issue asks. Templates and triple-quoted strings are untouched:
`"""..."""` is the documented carrier for text-as-data, and a backtick template
is left alone in this slice (open question below).

Surface.

```
error: f.rvl:3:17: a plain string holds `\n`, which is a backslash and an `n`, not a line break
  write the line break itself inside a backtick template spanning two lines, or `str_newline()` from stdlib/str.rvl, or a `"""..."""` block; for a literal backslash and `n` write `\\n` (docs/strings.md)
```

`plain`: "`\n` in a plain string is two characters, a backslash and an `n`. For
a real line break use a backtick template over two lines or `str_newline()`;
for a real backslash write `\\n`." Code `FALSE_ESCAPE`, category `lex`.
`RevlError` has no column field, so the column rides in the message text
after the line, as the acceptance asks. The same for `\t` (`str_tab()`) and
`\r` (`str_crlf()` or `str_char(13)`).

Migration: an existing `"a\nb"` that really meant two characters becomes
`"a\\nb"`; a program with a Windows path `"C:\new"` or a regex `"\t+"` writes
`\\`. Both are the escape the issue grants. A one-line migration note in
docs/strings.md; no `revl fmt --migrate` rule (the rewrite is not meaning
preserving in general).

Plan.
- src/revl/lexer.py `_lex_string`: in the main loop, when `c == "\\"` and the
  next char is in `n t r` (not the quote, not `\`), record `(column, char)`;
  after the closing quote raise once for the first occurrence (mirroring
  `_reject_dollar_interpolation` at :697). Column = `i - source.rfind("\n", 0,
  i)`. Both `"` (:422) and `'` (:430) call sites get it for free.
- src/revl/diagnostics.py: `OTHER_CODES["FALSE_ESCAPE"]`; a `_PATTERNS` row is
  not needed when the raise names the code.
- selfhost/lexer.rvl: the escape-aware `"` span (around :227 and :388 to :396)
  mirrors the refusal, or the oracle test pins the divergence.
- docs/strings.md §Literal syntax (:175): the rule and the three spellings.
  docs/guide-ai-agents.md:83 already states the two escapes (that half of the
  issue is done on main); cite it in the PR.

Test. tests/test_3434_false_escape_in_plain_string.py: `"a\nb"` refused with
`:3:` line, a column, both `backtick template` and `"""` in the hint and
`str_newline()`; `'a\nb'` same; `"a\\nb"` compiles and `length() == 4` under
`run_py`; `"""a\nb"""` compiles unchanged; `"a\\b"` and `"a\"b"` unchanged;
`"\d+"` (not in the set) compiles. The first assertion fails today.

Open questions and risks. Should a backtick template with `\n` be refused too?
#3503 gave templates the same two escapes, so `` `a\nb` `` has the same trap,
but a template is also where authors paste JS. Leave it for a follow-up and
measure. Interplay with #3451: regex escapes `\d \w \s` are outside the set and
pass; a pattern needing a tab or newline writes `\\t`, which the regex engine
reads as its own tab escape, so the two agree. Size S.

### #3439 `let x: T = effect ...` refused with a generic code and no way forward

Problem. src/revl/parser.py:6683 refuses any annotation on an acquisition
binding with the catch-all code (`REVL`, `unclassified`) and a hint that points
into src/revl/typecheck.py. The `subscribe` sibling at :6705 has the same shape.
Two product teams listed it as a language gap.

Decision. Accept the annotation when it names what the checker already knows
about the binding, and refuse the rest with a code, a plain sentence and an
explain entry. The checker is not blind here: a bound acquisition has a host
family (`_HOST_FAMILIES` in src/revl/typecheck.py:2077, consulted by
`host_family_check` for `m.put(...)`), a `spawn` binds the spawned component,
and a `subscribe` binds a tracked `Stream[T, Active]`.

Surface.

```revl sketch
let m: Map = effect Map.new() undo m.drop()          // accepted, same IR as unannotated
let p: Pool = effect Pool.open("db") undo p.close()  // accepted
let w: Worker = effect spawn Worker { } undo w.stop() // accepted
let m: Str = effect Map.new() undo m.drop()
// error: bad.rvl:3: `m` is bound to `Map.new()`, which is a `Map`; the annotation says `Str`   (T1)
let m: Map[Str, Int] = effect Map.new() undo m.drop()
// error: bad.rvl:3: `Map.new()` makes a host map, which carries no element types: write `: Map`   (EFFECT_ANNOTATION)
```

`plain` for the mismatch: "`m` holds the map that `Map.new()` makes: write `:
Map`, or leave the type off." For the parameters case: "`Map.new()` makes a
host map, not a `Map[K, V]` value: write `: Map`." The two `Map`s share a name
(the persistent value `Map[K, V]` with `set`/`lookup`, and the host map with
`put`), which is why the parameterised spelling is refused rather than ignored
(#3212 is the open report about an annotation accepted and not checked).
Migration: none; everything accepted today stays accepted.

Plan.
- src/revl/parser.py: add `declared: str | None = None` to `class LetEffect`
  (:1905 region) and store `declared` at :6683 and :6705 instead of raising.
- src/revl/lower.py: in the activation-body lowering of `LetEffect` (the
  `isinstance(stmt, LetEffect)` branch that records `scope[bind] = "host"`),
  derive the binding's family from the acquisition head (`Map.new` -> `Map`,
  `Pool.open` -> `Pool`, `Job.run` -> `Job`, `spawn C` -> `C`, `subscribe`
  -> the tracked stream type) and compare with `declared`: equal or `None`
  passes; a different head raises `T1`/`annotation`; a parameterised host
  family raises `EFFECT_ANNOTATION`.
- src/revl/diagnostics.py: `OTHER_CODES["EFFECT_ANNOTATION"]`.
- docs/syntax-2.0.md (the `let ... = effect` section): one sentence that the
  annotation, when written, must be the acquisition's family.
- selfhost/parser.rvl: its `let` path must accept the annotation (today it
  presumably mirrors the refusal); checker.rvl gets the comparison or the
  oracle pins the divergence.

Fallback slice (S, if the family derivation proves awkward): keep both parser
refusals, give them `code="EFFECT_ANNOTATION"`, `category="annotation"`, the
plain sentence, a hint with no compiler path ("the name takes its type from
what `effect` returns; remove `: Map`"), and the explain entry. This alone
closes the three complaints in the issue except "I wanted to write the type".

Test. tests/test_3439_effect_annotation.py: the issue's `ctl.rvl` compiles;
`bad.rvl` with `: Map` compiles and its IR equals `ctl.rvl`'s; `: Str` is
refused with code `T1` and a `plain`; `: Map[Str, Int]` is refused with code
`EFFECT_ANNOTATION`, `guarantee != "unclassified"` in the `report()` record,
and a `plain`; `revl explain EFFECT_ANNOTATION` exits 0; the `spawn` and
`subscribe` forms with a matching annotation compile. The `: Map` compile fails
today.

Open questions and risks. What is the right family name for a `spawn` binding
(the component, or the service it provides)? Pick the component and document
it. `Frame`, `Job`, `schedule_*` acquisitions: list the heads from
`_HOST_FAMILIES` and accept exactly those. Size M (S for the fallback).

### #3514 a match block arm must end in an expression

Problem. Two messages. The parser (src/revl/parser.py:9736, `_match_block_arm`)
refuses an arm ending in a statement with no way forward; adding a dummy tail
then meets `cannot reassign xs, it is let` (src/revl/lower.py:7358, also
:11653) because `_lift_block_arm` (:3212) hands captured vars to the helper as
immutable parameters (`arm_scope[cap] = False`, :3248), so a correct `var` is
blamed as a `let`.

Decision. Keep the rule (a match is an expression; an arm yields a value) and
fix both messages so each names the working form. A statement-match with
statement arms (the issue's option A) is a grammar change, a new IR step, six
emitters and the self-host mirror; it is sketched under open questions for a
roadmap item, not this slice.

Surface.

```
error: f.rvl:5: a match block arm must end in an expression (its value), found an `if` statement
  a match is a value: make the match the value and assign it,
  `xs = match k { A(n) => if (n > 1) { xs.push(n) } else { xs }, B => xs }`;
  an arm that needs several statements ends in the value it yields (docs/records.md §4)
```

```
error: f.rvl:6: `xs` is declared outside this match arm, and an arm cannot assign an outer name
  an arm yields a value instead: `xs = match k { ... }` with every arm yielding the new `xs`,
  or move the work into a fn that returns the new value (docs/records.md §4)
```

`plain` for the first: "Each arm of a `match` must end with the value it
produces. To update `xs`, make the whole `match` the new value: `xs = match k {
... }`." For the second: "`xs` was declared outside this `match`, and an arm
cannot change it. Let each arm produce the new `xs` and write `xs = match k {
... }`." Codes: the first `SYNTAX`/`match-arm` (today it is `REVL`: the message
has no `expected ... found`); the second `G6`/`block-arm` (a binding fact,
where `cannot reassign` already classifies). The class name `IfStmt` in the
message becomes "an `if` statement" via a small kind-to-words map.
Migration: none.

Plan.
- src/revl/parser.py `_match_block_arm` (:9724 to :9739): both refusals get
  `code`, `hint` with the `xs = match ...` form built from the arm's own
  pattern names where cheap (else the generic shape), and `plain`.
- src/revl/lower.py `_lift_block_arm` (:3248): mark captured names with a
  falsy sentinel `CAPTURED` instead of `False` (a class whose `__bool__` is
  False, so every `if not scope[name]` keeps working); the `AssignStmt`
  branches (:7356 and :11650) test `scope[name] is CAPTURED` first and raise
  the outer-name refusal with `G6`, the hint and `plain`. Also `x += e`
  (the same branch) and `LetPatternStmt` rebinding if it reaches the check.
- selfhost/parser.rvl (:902 to :960) mirrors the first message's wording if
  the oracle compares messages; selfhost/lower.rvl's `_refuse_block_arm_stmt`
  path (G6) mirrors the second.
- docs/records.md §4: add the `xs = match ...` idiom next to the `Some(ps)`
  example, and say plainly that an arm cannot assign an outer name.

Test. tests/test_3514_match_arm_messages.py: the issue's first program is
refused and the hint contains `xs = match k`; the second program (arms ending
in `0`, assigning `xs`) is refused with "declared outside this match arm" and
the text does not contain "it is `let`"; the `xs = match k { ... }` rewrite
compiles and `f(A(2)) == 1` under `run_py`; the issue's helper-fn form still
compiles. The second assertion fails today.

Open questions and risks. Option A for the roadmap: `match` at statement start
parsed by `fn_stmt` into a `MatchStmt` whose arms are statement blocks, lowered
without a new IR step by desugaring to an `if`/`else` chain on the variant tag
with the payload bound by `let`, which every tier already emits. The desugar
needs a tag test and payload read in the IR (`is_case`/`case_payload` or the
existing `match` expression nested in `let`), so check what the IR offers
before promising it. Size S for this slice.

### #3453 reading a Result always takes a full match

Problem. `r?`, `r.unwrap_or(d)` and `if let` are refused; every read is a
four-line match. The early-return half is already in the language: `try e`
(docs/syntax-2.0.md §3.6, issue #1900) returns the `Err` from the enclosing fn
and binds the `Ok` payload. The issue was measured at f8b49436e and does not
mention `try`; its "early return on Err" ask is met and can be closed with that
evidence. The helper half is open.

Decision. A pure revl module stdlib/result.rvl using implicit generics
(docs/generics.md: a single-uppercase name in a signature is a type parameter;
`list_reverse(xs: List[T])` already does this), so it compiles on every tier
with no emitter work. Names per D1.

Surface.

```revl sketch
use "stdlib/result.rvl"

pub fn result_unwrap_or(r: Result[T, E], d: T) -> T
pub fn result_is_ok(r: Result[T, E]) -> Bool
pub fn result_is_err(r: Result[T, E]) -> Bool
pub fn result_ok(r: Result[T, E]) -> Opt[T]
pub fn result_err(r: Result[T, E]) -> Opt[E]
pub fn result_unwrap_or_else(r: Result[T, E], f: () -> T) -> T      // function-valued: py/ts/rust/go
pub fn result_map(r: Result[T, E], f: (T) -> U) -> Result[U, E]      // same note
pub fn result_and_then(r: Result[T, E], f: (T) -> Result[U, E]) -> Result[U, E]
pub fn opt_unwrap_or(o: Opt[T], d: T) -> T
pub fn opt_is_some(o: Opt[T]) -> Bool

let n = result_unwrap_or(parse(s), 0)
```

The function-valued trio sits at the foot of the file with the list.rvl note
(java and wasm refuse function values at emit; docs/function-types.md §4).
D2 maps `r.unwrap_or(d)`, `r.is_ok()`, `r.unwrap()` to these names or to
`try`. `if let Ok(v) = r` gets a parser redirect: in the `if` statement when
`(` is followed by the `let` keyword, refuse with "revl has no `if let`; write
`let v = try r` for an early return, or `match r { Ok(v) => ..., Err(e) => ...
}`". The `?` postfix is not catchable cheaply (`?` opens the ternary at
src/revl/parser.py:9203); leave it.

Plan.
- stdlib/result.rvl (new), each fn a `match`; module header in the style of
  stdlib/list.rvl.
- src/revl/lower.py `_STDLIB_FREE_FNS` (:294): a `stdlib/result.rvl` row so
  the #3500 pointer and D2 can name it.
- src/revl/parser.py: the `if let` redirect in the `if` statement parser.
- docs/stdlib-result.md (new, short) and a row in docs/stdlib-2.0.md's module
  list; docs/syntax-2.0.md §3.6 cross-references the helpers.

Test. tests/test_result_stdlib.py in the tests/test_str_trim.py style: one
revl test block asserting `result_unwrap_or(Err("x"), 0) == 0`,
`result_unwrap_or(Ok(3), 0) == 3`, `result_ok(Err("x"))` is `None`,
`result_is_ok`, `opt_unwrap_or`, run under `run_py`, `run_ts`, `run_rust` (and
`run_go`/`run_java` where the toolchain is installed). The `if let` redirect
test asserts the hint names `try` and `match`. The acceptance fails today
(`use "stdlib/result.rvl"` cannot be found).

Open questions and risks. Does the checker unify an implicit `E` across the
module boundary for a `pub fn` (list.rvl's `T` says yes, but `Result[T, E]`
has two). Check with a mismatched call (`result_unwrap_or(Ok(3), "s")` must be
refused). Size S.

### #3498 refusals outside admit_profile.py and rewrapped refusals carry no plain sentence

Problem. The refusals an untrusted author can meet outside admit_profile.py
have no `plain`, and every rewrapping result drops it: `_verdict_from_error`
copies `code` and `str(error)` (src/revl/gate.py:214), `AdmitVerdict` has no
field (src/revl/mcp/session.py:573, built at :6478), `ProposeResult` has none
(:522), and `raise GateError(str(error))` repeats at gate.py:497, :857, :877,
:903, :1213, :1225, :1237, :1262, :1275, :1285. #3489 is merged, so the
dependency is met.

Surface. No source-level change. Each result shape gains `plain` beside `code`
and `message`; the JSON record from `--json-diagnostics` already carries it.

Plan.
- Raise sites, each gets `plain=` from a table in a new module
  src/revl/plain.py exposing `plain(code, kind, **names)` (admit_profile.PLAIN
  stays where it is so tests/test_untrusted_refusal_plain_3432.py keeps
  reading it; the new module holds the other codes):
  - src/revl/realm_placeholders.py:97 (`G2`, unbound placeholder: "This change
    names a place `{name}` that has not been chosen yet: ask the operator to
    choose it, or write a fixed `realm(\"...\")`.") and :119 (duplicate realm).
  - src/revl/holes.py:84 (`T3`: "This change still has {n} unfinished
    place(s) marked `hole`: fill each one in before sending it.").
  - src/revl/compiler.py:681 `_confine_use` ("This change may only import
    files kept beside it: `use \"{path}\"` reaches outside, so include that
    module with the change instead.").
  - src/revl/mcp/server.py:1014 and :1024 (in-memory module key refusals).
  - src/revl/taint.py:721, :743, :753, :784, :795, :805 (and :817, :829 if they
    are author-reachable under the strict profile): one sentence per kind
    ("`{name}` would keep data past the time it may be kept: remove the write,
    or use a shorter-lived store.").
- Wrappers:
  - `gate.Verdict`: add `plain` to `__slots__`, `__init__` and `as_dict`
    (emit the key only when set, see risk); `_verdict_from_error` copies
    `getattr(error, "plain", None)`.
  - `gate.GateError`: add `code` and `plain` attributes and a classmethod
    `from_refusal(error)`; replace the ten `raise GateError(str(error))`
    sites with `raise GateError.from_refusal(error) from error`.
  - `gate.ProposeResult`: `rejection` is already the `classify` record where
    the compile refused, so `plain` arrives there once the raise has it; add a
    top-level `plain` slot and `as_dict` key for the product.
  - `mcp.session.AdmitVerdict`: add `plain` slot and `as_dict` key; :6478
    copies it.
- Tests: generalise tests/test_untrusted_refusal_plain_3432.py's
  `_raise_sites()` to walk a list of (module, function) pairs, the
  AUTHOR_FACING roster: every `RevlError(...)` call inside those functions
  must pass `plain=` and a literal `code=`; the forbidden-term check runs over
  src/revl/plain.py's table too. New tests: `Gate.admit` of a candidate with a
  `use "../x.rvl"` returns a `Verdict` whose `as_dict()["plain"]` is the
  sentence; `Session.admit` (in-language) returns an `AdmitVerdict` with
  `plain`; `Gate.propose` of a candidate with an open hole returns `rejection
  ["plain"]` and `plain`; a `GateError` from `compile_to` carries `.plain`. All
  fail today (no attribute or `None`).

Open questions and risks. `Verdict.kind()`'s docstring promises the py and
rust gates produce byte-equal `to_json()` on the `refused` arm
(crates/revl-gate/src/lib.rs:373, :408). Emit `plain` only when non-empty on
the py side, and add `plain: Option<String>` skipped when `None` to the rust
`Verdict`, so a rust refusal (never a plain) stays byte-equal; find the parity
test (`rg -n "to_json" tests`) before changing `as_dict`. Which taint refusals
an untrusted author can actually reach decides the roster; read the strict
profile's call path rather than guess. Size M.

### #3494 builtin text surface mixes styles and shapes

Problem. `lastIndexOf` and `toString` cost a compile round each; the refusal
lists 41 names and cannot say which one the author meant.

Decision. D1 (the rule, documented and pinned) and D2 (the near-name table).
No rename.

Surface.

```
error: g.rvl:2: no builtin method `lastIndexOf` on values; use `last_index_of(s, x)` from stdlib/str.rvl
  the stdlib surface is charAt, charCodeAt, ... (docs/stdlib-2.0.md)
```

```
error: g.rvl:2: no builtin method `toString` on values; use `.to_str()`
```

The near name moves into the message's first line (the hint keeps the surface
list), because the first line is what a product shows. Code stays `T1`/`stdlib`
(`_PATTERNS` already maps `no builtin method`); `plain`: "`lastIndexOf` is not a
method here: write `last_index_of(s, x)`."

Plan.
- src/revl/lower.py: `_NEAR_NAMES` table beside `_STDLIB_FREE_FNS` (:294);
  `_stdlib_fn_pointer` (:306) consults it before the fold; the three refusal
  sites (:8209, :18292, :18319) put the pointer in the message when present.
- docs/stdlib-2.0.md §The surface: the D1 rule as a paragraph and a column
  "also written as" listing the refused spellings per row.
- tests/test_3494_builtin_naming_rule.py: every key of `lower._BUILTIN_METHODS`
  is in the TypeScript allowlist or is snake_case (fails if someone adds
  `toUpper`); every `_NEAR_NAMES` target names a real builtin, a real
  `_STDLIB_FREE_FNS` entry or `try`; the issue's two programs produce the two
  messages above; an unknown `frobnicate` keeps the plain hint.

Open questions and risks. None of substance; the table is small and the test
pins it against the surface. Size S. Lands before #3512 so the rule is on
record when `indexOf` grows an argument.

### #3512 `Str.indexOf` has no start offset

Problem. `indexOf` is fixed at one argument (`_BUILTIN_METHODS["indexOf"] = 1`,
src/revl/lower.py:328; `_BUILTIN_SIG["indexOf"]` at src/revl/typecheck.py:1827),
so "next occurrence after n" is a slice plus an add, quadratic over a scan.

Decision. `s.indexOf(v, from)` with an optional second argument on both Str
and List receivers (TypeScript spelling per D1), and the free function
`index_of_from(s, sub, from)` in stdlib/str.rvl (no default arguments in revl;
`index_of(s, sub)` stays). Semantics, the same on every tier: `from` is a code
point index clamped to `[0, length]`; the result is the first match at or after
it, else `-1`; an empty needle answers the clamped `from`. A negative `from`
clamps to 0 on List too (JavaScript's "count from the end" for arrays is not
followed; the doc says so).

Surface.

```revl sketch
test "indexOf from" {
  let s = "a.b.c"
  assert s.indexOf(".", 2) == 3
  assert s.indexOf(".", 4) == 0 - 1
  assert s.indexOf(".", 0 - 5) == 1
  assert s.indexOf("", 9) == 5
  assert [1, 2, 1].indexOf(1, 1) == 2
}
```

Three arguments are refused: "builtin `indexOf` takes 1 or 2 argument(s), 3
given". Migration: none; one-argument calls are unchanged.

Plan.
- src/revl/lower.py: `_BUILTIN_METHODS` values become an int or a `(min, max)`
  tuple; the three arity checks (:8225, :11242, :11356) use a helper
  `_arity_ok(method, n)` and render "1 or 2". Only `indexOf` becomes `(1, 2)`.
- src/revl/typecheck.py `_BUILTIN_SIG["indexOf"] = ("sized", ["@member",
  "Int"], "Int")`; the argument sweep already `zip`s, so one argument still
  checks; `_check_method_namespace_disjoint` is unaffected.
- IR: no schema change (`args` is a list).
- Emitters, the `indexOf` branch of each builtin renderer, plus the runtime
  helper each tier ships:
  - backends/python/emit.py `_render_builtin` (:1844) and the preamble
    `_revl_index_of` (:7800): `def _revl_index_of(v, n, start=0)` with the
    clamp, `str.find(n, start)` and `list.index(n, start)`.
  - backends/typescript/emit.py `_ts_builtin` (:3763) and `revlIndexOf`
    (:5281): convert the code point `from` to a UTF-16 offset before
    `x.indexOf(v, pos)` and the result back to code points as it already does;
    arrays loop from `from`.
  - backends/go/emit.py `_v3_builtin` (:1780, and the :6982/:8290 sites),
    `revlStrIndexOf` (:12378) and `revlListIndexOf` (:12529) gain a `from`
    parameter; a one-argument call passes 0.
  - backends/java/emit.py (:1644) and `revlIndexOf` (:1748): `s.offsetByCodePoints
    (0, from)` then `codePointCount` back; the List overload loops from `from`.
  - backends/rust/emit.py (:8517) and the `revl_index_of` trait impls (:8671 to
    :8775): a second `from: i64` with `char_indices().skip(from)`.
  - backends/wasm/emit.py `_builtin_expr` (:6079): extend `$str_index_of` with
    a start parameter, or refuse the two-argument form with the tier's named
    sentence ("indexOf with a start index is not lowerable on this tier yet")
    in the style of its existing List refusal; the latter is acceptable for
    the first landing and is listed in docs/stdlib-2.0.md's tier notes.
- stdlib/str.rvl: `pub fn index_of_from(s: Str, sub: Str, from: Int) -> Int {
  return s.indexOf(sub, from) }`; `_STDLIB_FREE_FNS["stdlib/str.rvl"]` adds it.
- selfhost: checker.rvl (:17944, the `@member` params for `indexOf`) and
  lower.rvl (:31704 arity) accept two arguments; the selfhost emitters
  (emit_py.rvl and siblings) either lower the two-argument form or the oracle
  pins that they refuse it until ported. The selfhost sources themselves use
  only the one-argument form, so the differential corpus is unaffected.
- docs/stdlib-2.0.md table row and a short §Str.indexOf paragraph with the
  clamp rule; docs/stdlib-str.md for `index_of_from`.

Test. tests/test_3512_index_of_from.py in the tests/test_str_trim.py shape:
the block above plus a non-ASCII case (`"éé.b".indexOf(".", 1) == 2`, which
catches a UTF-16 or byte offset) and a Str-with-from-past-end case, run under
`run_py`, `run_ts`, `run_rust`, and `run_go`/`run_java` where available; a
frontend test that three arguments are refused with "1 or 2". The two-argument
assertions fail today with "takes 1 argument(s), 2 given".

Open questions and risks. The wasm tier: ship the refusal or the WAT change in
the same PR (the WAT helper is a byte scan with a code-point counter; adding a
start is small but needs the WAT test setup). Size M (six emitters, selfhost,
docs). Depends on #3494 landing first for the rule text; no code dependency.

### #3451 the stdlib has no regular expressions

Problem. Pattern matching on text is hand-rolled scanners, 10 to 60 lines
each, and one product keeps a Python extern over `re` only for this.

Decision. A pure revl engine in stdlib/regex.rvl: a Pike VM (Thompson NFA with
captures, linear time) over code points, so the answer cannot differ between
host engines and no tier needs a host library or an emitter change. Patterns
are plain `Str` values. A bad pattern is an `Err`, not "no match".

Surface, per D1.

```revl sketch
use "stdlib/regex.rvl"

pub type Match = { start: Int, end: Int, groups: List[Opt[Str]] }   // groups[0] is the whole match

pub fn regex_compile(pattern: Str) -> Result[Regex, Str]              // Regex is an opaque record (the program)
pub fn regex_is_match(re: Regex, s: Str) -> Bool
pub fn regex_find(re: Regex, s: Str) -> Opt[Match]
pub fn regex_find_from(re: Regex, s: Str, from: Int) -> Opt[Match]
pub fn regex_find_all(re: Regex, s: Str) -> List[Match]
pub fn regex_split(re: Regex, s: Str) -> List[Str]

// one-call forms for scripts and tests: compile and run, so a bad pattern surfaces
pub fn regex_match(pattern: Str, s: Str) -> Result[Bool, Str]
pub fn regex_search(pattern: Str, s: Str) -> Result[Opt[Match], Str]
pub fn regex_search_all(pattern: Str, s: Str) -> Result[List[Match], Str]

let m = try regex_search(`name="csrf" value="([0-9a-f]{64})"`, page)
```

Documented subset: literals; `.`; classes `[abc]`, `[a-z]`, `[^...]`; escapes
`\d \w \s \D \W \S` and `\\ \. \[ \( \) \* \+ \? \{ \} \| \^ \$ \t \n \r`;
anchors `^ $`; quantifiers `* + ? {m} {m,} {m,n}` and lazy `*? +? ??`;
groups `(...)` numbered left to right, `(?:...)`; alternation `|`; the flag
prefix `(?i)` for ASCII case folding. Not in: backreferences, lookaround,
named groups, Unicode classes. Counted repeats expand in the compiler with
`n <= 256`; a larger count is an `Err`. A group that did not take part is
`None`. Because of #3434, a pattern written in a plain string spells a tab as
`\\t`, which the engine reads as its own `\t`; a backtick template or `"""`
string may carry the `\t` spelling directly. docs/stdlib-regex.md says this in
its first paragraph.

Plan.
- stdlib/regex.rvl (new): a parser (pattern -> AST), a compiler (AST ->
  instruction list: char, class, any, split, jmp, save, match, assert_bol,
  assert_eol), and the Pike VM over `s.codepoint_at(i)` with a thread list per
  step and capture slots per thread. All on existing builtins (`length`,
  `codepoint_at`, `slice`, `push`, records, `List[Opt[Str]]`, `match` on
  `Opt`/`Result`, `while`), so every tier that runs stdlib/list.rvl runs it.
  The `regex_*` one-call forms are `match regex_compile(p) { Ok(re) =>
  Ok(...), Err(e) => Err(e) }`.
- src/revl/lower.py `_STDLIB_FREE_FNS`: a row so `s.match(p)` style refusals
  point at `regex_search(p, s)` (D2 adds `match`, `search`, `test`,
  `matchAll`, `replace` to the near names for Str receivers).
- docs/stdlib-regex.md (new) with the subset table and the tier note; a row
  in docs/stdlib-2.0.md's module list.
- No emitter, grammar or selfhost change.

Test. tests/test_regex_stdlib.py: a fixed table of (pattern, input, expected
start, end, groups) covering: no match; the empty match (`a*` on `"b"` gives
`0..0`); a class with a range; alternation; a counted repeat; anchors; a lazy
quantifier; a non-participating group (`None`); `find_all` on overlapping
candidates; a non-ASCII input (indices are code points); `regex_compile("(")`
is `Err`. One revl test block, run under `run_py`, `run_ts`, `run_rust`, and
`run_go`/`run_java` where the toolchains are installed; a differential test on py only
compares the table against Python's `re` for the subset, as an oracle for the
engine (the oracle is a test-time check, not a dependency). All fail today
(`use "stdlib/regex.rvl"` not found).

Open questions and risks. Code size: roughly 700 to 1000 lines of revl, the
largest pure module in stdlib; split into regex_parse.rvl / regex.rvl if the
emitters' per-module limits bite. Performance on the wasm and java tiers for a
long page is unmeasured; the Pike VM is linear in `len(s) * len(program)`, so
a 64 KB page with a 40-instruction pattern is a few million steps, fine. Case
folding is ASCII only in v1. `regex_replace` is left for v2. Size L. Depends on
#3453 (the `try` idiom and `Result` helpers in docs and D2) and benefits from
#3512 (`regex_find_from` is the engine's natural entry point; no code
dependency).

## Landing order

1. #3498 plain-sentence contract: the table module, the wrapper fields and the
   generalised test. Everything after it adds rows instead of inventing the
   shape. (M)
2. #3448 dropped `push`: a p1 correctness bug with a one-function fix; adds the
   `DROPPED_VALUE` row. (S)
3. #3434 false escapes: lexer refusal in the #3502 shape; adds `FALSE_ESCAPE`.
   Lands before #3451 so the regex doc can state the `\\t` rule. (S)
4. #3514 match arm messages: parser hint and the `CAPTURED` sentinel; adds the
   `SYNTAX` catalogue row. (S)
5. #3439 effect annotation: accept the family, refuse the rest with
   `EFFECT_ANNOTATION`. (M; S if the fallback is taken)
6. #3494 naming rule and near-name table: the rule is on record before the
   surface grows. (S)
7. #3512 `indexOf(v, from)`: six emitters, selfhost, stdlib. (M)
8. #3453 stdlib/result.rvl and the `if let` redirect; close the early-return
   half against `try` (#1900). (S)
9. #3451 stdlib/regex.rvl. (L)

Items 2 to 6 are independent of each other after 1 and can run in parallel
lanes; 7 and 8 are independent; 9 goes last.

## Already done or to be merged

- #3434, third acceptance item: docs/guide-ai-agents.md:83 already states the
  two escapes and matches docs/strings.md on main; cite it, do not redo it.
- #3453, the "early return on Err" half: `try e` (docs/syntax-2.0.md §3.6,
  #1900) does it; the issue was measured before that landed. Close that half
  with the doc pointer and keep the helper module.
- #3494's "longer term" half folds into D1; no separate issue is needed.
- `revl explain SYNTAX`: likely answers "unknown" today although `classify`
  emits the code; a one-row fix that rides with #3498 once confirmed.
