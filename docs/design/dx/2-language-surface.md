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
reason), and every camelCase builtin shares its name with a TypeScript
`String`/`Array` prototype method. The meaning is revl's, not TypeScript's:
indices and lengths count code points, not UTF-16 units, and `push` returns a
new list where TypeScript mutates and returns a length (the whole of #3448).
The snake_case ones are revl's own additions with no TypeScript twin, plus one
pinned exception, `codepoint_at`, which TypeScript spells `codePointAt` and
revl renamed when it gave it a code-point index.

Rule, to be written into docs/stdlib-2.0.md §The surface and pinned by a test:

1. A builtin method that shares its name with a TypeScript `String` or `Array`
   prototype method keeps the TypeScript spelling and carries revl's code-point
   and value semantics: `length`, `push`, `slice`, `charAt`, `charCodeAt`,
   `indexOf`, `concat`, `split`, `join`, `repeat`, `startsWith`, `endsWith`,
   `trim`. `push` is the deliberate value-semantics exception and the doc row
   says so (#3448). This set is closed by an allowlist in the test.
2. Every builtin method revl adds that TypeScript does not have is snake_case:
   `to_str`, `to_int`, `to_int32`, `to_char`, `is_alnum`, `div_*`, `mod`,
   `checked_*`, and every future one. `codepoint_at` is the one snake_case
   name with a TypeScript twin; the allowlist test pins it as an exception
   rather than renaming it.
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
| `len`, `count` | Str / List | `length()` |
| `char_at`, `starts_with`, `ends_with`, `index_of`, `char_code_at` | Str | the camelCase builtin, by D1 |
| `append`, `add` | List | `xs = xs.push(x)` |
| `find` | Str / List | `indexOf(v)` |

`size` is not a row: it is already a builtin (`Map.size()`, src/revl/lower.py
:362), and both component refusal sites return early for any name in
`_BUILTIN_METHODS` (:18286), so a `size` row could never fire; a `Str`/`List`
receiver calling `size()` is refused by the checker's family check instead
(`builtin size needs a Map receiver`), which already names the right receiver.
Rows whose target does not exist yet ride with the slice that creates it:
the `Result` rows (`unwrap_or`, `is_ok`, `unwrap` -> `result_unwrap_or(r, d)`
from stdlib/result.rvl, or `try`) with #3453, and the `match`/`search`/`test`/
`matchAll`/`replace` rows with #3451. `upper` and `lower` exist in
stdlib/str.rvl (:259, :275) but are missing from `_STDLIB_FREE_FNS["stdlib/
str.rvl"]` (:298 to :300); #3494 adds them there so the rows above pass the
target check.

All three refusal sites consult it: the fn-body one (src/revl/lower.py:8209,
`_lower_pure_expr`'s method branch) and the component-body pair
(`_refuse_value_method` at :18273, `_refuse_record_method` at :18303).
The table is data, so the test pins it against the real surface the way
tests/test_3500_refused_method_names_stdlib_fn.py pins `_STDLIB_FREE_FNS`:
every target is a key of `_BUILTIN_METHODS`, a member of `_STDLIB_FREE_FNS`,
or the word `try`.

### D3. The plain-sentence refusal contract (#3498, reused by #3439, #3514, #3448, #3434)

#3489 gave the eleven admit_profile.py refusals a `plain=` sentence, and
`RevlError` already carries the field (src/revl/errors.py:50, structured only,
so rendered text is unchanged) and `diagnostics.classify` projects it
(src/revl/diagnostics.py:693). The contract this group adopts, and the one
every design under docs/design/dx adopts for its own refusals: any new
`RevlError` raise site introduced by any of those designs follows rules 1 to 5
below, whichever group it lands in. In particular, every new code needs an
`OTHER_CODES` row or an existing catalogue row (rule 4), or
tests/test_explain_coverage_2028.py fails on that design's slice.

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
   `message`: `gate.Verdict`, `gate.AdmitResult`, `gate.GateError`,
   `gate.ProposeResult`, `mcp.session.AdmitVerdict`. In structured views only
   (`as_dict`, attributes): `Verdict.to_json()` is the fixed cross-tier wire
   shape and is not touched. The MCP server already has `_plain_field`
   (src/revl/mcp/server.py:1303) and uses it on the `refusal` payload.
4. Every refusal has a code `revl explain` answers for. Use an existing family
   where it is honest (`T1` for a type mismatch, `G6` for a binding or purity
   fact); otherwise add a catalogue entry to `diagnostics.OTHER_CODES` with
   `category`, `guarantee`, `meaning` and `fix`.
   tests/test_explain_coverage_2028.py derives the roster from every
   `code="..."` string in the tree, so a new code without an entry fails
   there. New codes this group introduces: `DROPPED_VALUE` (#3448),
   `FALSE_ESCAPE` (#3434), `EFFECT_ANNOTATION` (#3439), `CONFINEMENT` (#3498,
   for `_confine_use`). Also register `SYNTAX`:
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
`lower._BUILTIN_METHODS` on a value receiver computes a value and drops it, so
it is refused by name. A host handle is exempt, and the two lowering paths tell
one apart differently: the fn path marks it `scope[name] == "host"`
(src/revl/lower.py:7319, read by `_is_host_valued` at :505); the component path
maps `scope` to mangled names and keeps handles in `env.host_handles` (:1092,
filled at :15432, consulted as `scope[root] in env.host_handles` at :11271).
The exemption matters because `_BUILTIN_METHODS` holds `set`, `remove`, `has`,
`keys`, `size`, `lookup` (:362 to :363) and `remove` is a sanctioned overlap
with the host verbs (src/revl/typecheck.py:2096): `m.remove(k)` as a statement
on `let m = effect Map.new() undo m.drop()` is a real effect and must compile.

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
- src/revl/lower.py: `_refuse_dropped_builtin(expr, is_host, filename)` called
  at the top of the `ExprStmt` branch in `_lower_pure_stmt` (:7482) with
  `is_host=lambda name: scope.get(name) == "host"`, and in the component
  variant (:11664) with `is_host=lambda name: scope.get(name) in
  env.host_handles` (the #1968 predicate). Shape test: `isinstance(expr,
  ExprCall)`, callee an `ExprField` whose method is in `_BUILTIN_METHODS`,
  receiver root a name for which `is_host` is false. The hint specialises on
  `push`/`set`.
- src/revl/diagnostics.py: `OTHER_CODES["DROPPED_VALUE"]`.
- The plain table (D3) gets `DROPPED_VALUE: {"push", "set", "other"}`.
- selfhost/lower.rvl: the fn path's statement lowering gets the same refusal
  (mirror; find the `ExprStmt` arm there).
- docs/stdlib-2.0.md §push and docs/rejections.md: one paragraph each.

Test. tests/test_3448_dropped_push_refused.py: (1) the issue's program is
refused, the message names `push` and the hint names `xs = xs.push(1)`;
(2) the same program with `xs = xs.push(1)` passes `build() == 2` under
`run_py` and `run_ts` (src/revl/test.py); (3) a component body with `let m =
effect Map.new() undo m.drop()` whose setup calls `m.remove(k)` and `m.set(k,
v)` as statements still compiles (both names are in `_BUILTIN_METHODS`, so
this is the test that catches a wrong host predicate; `m.put` would not); the
same two calls on a value `let m = Map.empty()` in a fn body are refused;
(4) the `report()` record carries `code == "DROPPED_VALUE"` and a `plain`.
(1) fails today (compiles), (2) and (3) pass today and stay green.

Open questions and risks. A bare pure user fn call `f(x)` as a statement is not
refused by this slice (it may be a test of "does not fault"); say so in the
docs. The acceptance "the same on every tier" holds because the refusal is in
the frontend. Size S. Depends on D3's table module (can inline `plain=` and
move it when #3498 lands).

### #3434 a plain string `"a\nb"` silently means backslash-n

Problem. `_lex_string` (src/revl/lexer.py:637) honours only `\"` and `\\`; a
`\n`, `\t` or `\r` is kept as two characters, by design (docs/strings.md item
183), and nothing says so. Every author and every model writes `"\n"`.

Decision. A refusal, in two slices: first migrate the tree, then refuse
everywhere. The alternatives the issue allows were weighed:

- A non-fatal record. The compiler does have one non-error shape, the holes
  report (`"ok": True`, `"severity": "obligation"`, src/revl/diagnostics.py
  :772 to :784), so "no warning channel" is too strong. It was rejected
  because the defect reported is wrong text going live after admission: an
  obligation record does not stop the compile, `revl test` stays green, and a
  product has to opt in to reading it. The precedent is #3502, which refused
  `${...}` in a plain string for the same "compiles to the wrong text" reason,
  in the same function.
- A refusal under the untrusted-author profile only. It would cover the
  playground reporter but not the three sightings in the issue's comment
  (test kits and operator scripts, all trusted authors), which is where the
  failing runs were paid for. So the scope is every author, and the phasing
  below handles the in-tree cost.

The escape is `\\n`, as the issue asks. Triple-quoted strings are untouched
(`"""..."""` is the documented carrier for text-as-data); backtick templates
are left alone in this slice (open question below).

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

Migration. The tree is not clean: a grep over `*.rvl` for a plain string
holding `\n`, `\t` or `\r` on a non-comment line finds on the order of 40 to
90 sites (the count depends on how the grep treats two strings on one line and
`\\n`): selfhost about 38 to 87, stdlib 6 to 9, examples 1, tests 2. Strings
inside host blocks (`@py { ... }`, `@ts { ... }`) do not reach `_lex_string`:
the host body is a raw-brace scan whose `_Trivia` tables (src/revl/lexer.py
:121 to :155, `_skip_span` at :220) only skip over quoted spans, so a `"\n"`
in Python or TypeScript host code keeps its host meaning and is exempt. The
rest is revl code and splits into two intended meanings, both of which the
inventory lists per site before the lexer changes:

- Sites that meant the two characters (the emitters writing `\n` into
  generated host source, for example selfhost/emit_py.rvl's string builders)
  become `"\\n"`, the escape the issue grants. Same text out, no behaviour
  change; a golden test pins each emitter's output before and after.
- Sites that meant the control character are bugs today.
  selfhost/checker.rvl:4170 is one: `fn is_space_ch(c: Str) -> Bool { return
  c == " " || c == "\t" || c == "\n" || c == "\r" }` compares against
  two-character strings and never matches a tab, LF or CR, so the self-host
  checker's whitespace test is wrong now. It becomes `str_tab()`,
  `str_newline()`, `str_char(13)` (or `c.is_space()`) in its own commit with
  its own test, filed as its own bug, and the differential oracle's expected
  output is re-pinned where the fix changes it.

A Windows path `"C:\new"` or a regex `"\t+"` written in a plain string writes
`\\`. A one-paragraph migration note goes in docs/strings.md; no `revl fmt
--migrate` rule (the rewrite is not meaning preserving in general, as the two
classes above show).

Plan, slice 1 (inventory and migration, no lexer change).
- A throwaway script applies the slice-2 rule to selfhost/, stdlib/,
  examples/ and the embedded sources in tests/ and prints every site; the PR
  body lists them with the intended meaning of each.
- Fix selfhost/checker.rvl:4170 as its own commit with a test that
  `is_space_ch` answers true for a real tab, LF and CR (built with `str_char`),
  and re-pin whatever oracle output changes.
- Rewrite the two-character sites to `\\n`/`\\t`/`\\r`; the emitter golden
  tests pin that generated output is byte-identical.
- The full suite passes with the rule applied as a check-only script, which is
  the gate for slice 2.

Plan, slice 2 (the refusal).
- src/revl/lexer.py `_lex_string`: in the main loop, when `c == "\\"` and the
  next char is in `n t r` (not the quote, not `\`), record `(column, char)`;
  after the closing quote raise once for the first occurrence (mirroring
  `_reject_dollar_interpolation` at :697). Column = `i - source.rfind("\n", 0,
  i)`. Both `"` (:422) and `'` (:430) call sites get it for free; host blocks
  never reach this function (above).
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
`"\d+"` (not in the set) compiles; an `extern ... = @py { return "a\nb" }`
host body compiles unchanged. The first assertion fails today. Slice 1's test
is the `is_space_ch` one above, which fails today against the two-character
comparison.

Open questions and risks. Should a backtick template with `\n` be refused too?
A template takes only the plain string's two escapes (`\\` and an escaped
backtick, #3503; docs/strings.md), so `` `a\nb` `` is still a backslash and an
`n` and has the same trap; the escape a
template offers is a real line break inside it. A template is also where
authors paste JS as text, so leave it for a follow-up and measure the in-tree
count first. Interplay with #3451: regex escapes `\d \w \s` are outside the set
and pass; a pattern needing a tab or newline writes `\\t`, which the regex
engine reads as its own tab escape, so the two agree. Size M (two slices; the
inventory and the self-host fix are most of it).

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
  (:311) and store `declared` at :6683 and :6705 instead of raising.
- src/revl/lower.py: the component `LetEffect` lowering already computes
  `acquired_type` (:15400 to :15433): `infer_ir` for a spawn or an extern
  return, `_host_result_type` for a host verb, and `<family>[Any, Any]` for a
  bare host family such as `Map`. Compare `declared` there, after
  `acquired_type` is settled and before `env.host_handles.add` (:15432):
  `declared is None` passes; `parse_type(declared) == (parse_type(acquired_type)
  [0], [])` passes; a different head raises `T1`/`annotation`; a head that
  matches with type arguments raises `EFFECT_ANNOTATION`. No second derivation
  from the acquisition head, so `Frame`, `Job`, `Pool`, spawned components and
  extern returns are covered by the one table that already exists.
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
- src/revl/lower.py `_lift_block_arm` (:3253, `arm_scope[cap] = "host" if
  scope.get(cap) == "host" else False`): replace only the `False` branch with
  a falsy sentinel `CAPTURED` (a class whose `__bool__` is False, so every
  `if not scope[name]` keeps working) and keep the `"host"` branch as it is,
  since `_is_host_valued` reads that string; the `AssignStmt`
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

Decision. A pure revl module stdlib/result.rvl using the explicit generic
form `fn result_unwrap_or[T, E](r: Result[T, E], d: T) -> T`, the one
stdlib/list.rvl:128 uses for `list_reverse[T]` (the implicit single-uppercase
form, docs/generics.md:6 to :17, means the same thing to the checker; the
explicit one is chosen so `E` is visibly a parameter), so it compiles on every
tier with no emitter work. Names per D1.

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
`result_is_ok`, `opt_unwrap_or`, run under `run_py`, `run_ts`, `run_rust`,
`run_go`, `run_java` and `run_wasm` (the first-order helpers carry no function
values, so every tier runs them; the acceptance says "on every tier", so the
test does not skip a tier whose toolchain is absent, it fails). The
function-valued trio is tested on py/ts/rust/go only and asserted to refuse at
emit on java/wasm, as tests/test_list_transforms.py does. The `if let` redirect
test asserts the hint names `try` and `match`. The acceptance fails today
(`use "stdlib/result.rvl"` cannot be found).

Open questions and risks. Does the checker unify two type parameters across
the module boundary for a `pub fn` (`list_reverse[T]` has one). Check with a
mismatched call (`result_unwrap_or(Ok(3), "s")` must be refused). `try` is
refused in a provide method and a component body (docs/syntax-2.0.md:347 to
:349), so the "early return" half is closed for fn bodies only; the helpers
are what a provide method uses. Size S.

### #3498 refusals outside admit_profile.py and rewrapped refusals carry no plain sentence

Problem. The refusals an untrusted author can meet outside admit_profile.py
have no `plain`, and every rewrapping result drops it: `_verdict_from_error`
copies `code` and `str(error)` (src/revl/gate.py:214), `AdmitVerdict` has no
field (src/revl/mcp/session.py:573, built at :6478), `ProposeResult` has none
(src/revl/gate.py:522), `AdmitResult` (src/revl/gate.py:500, the return of
`Gate.admit` at :885) is built from `verdict.code`/`verdict.message` only
(:905), and `raise GateError(str(error))` repeats at src/revl/gate.py:497, :857, :877,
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
    module with the change instead."). It passes `category="admission"` and
    no `code` today (:681 to :697); it gets a new `OTHER_CODES["CONFINEMENT"]`
    row (guarantee: a `use` written by an untrusted author never reads a path
    outside the admitting directory), since no existing guarantee names
    confinement.
  - src/revl/mcp/server.py:1014 and :1024 (in-memory module key refusals):
    both have `category="admission"` and no `code`; they get `code="G2"`
    (one provider per key is the guarantee a malformed key would defeat), with
    plain sentences naming the key.
  - src/revl/taint.py:721, :743, :753, :784, :795, :805 (and :817, :829 if they
    are author-reachable under the strict profile): one sentence per kind
    ("`{name}` would keep data past the time it may be kept: remove the write,
    or use a shorter-lived store."). The `G-RETAIN` sites already carry a
    code; the two `Retained[T]` policy-label sites (:743, :753) have none and
    get `G-RETAIN` too.
  - The placeholder (`G2`) and hole (`T3`) sites already carry codes.
- Wrappers:
  - `gate.Verdict`: add `plain` to `__slots__`, `__init__` and `as_dict`;
    `_verdict_from_error` copies `getattr(error, "plain", None)`.
    `Verdict.to_json()` (:154 to :172) is hand-built with exactly `verdict`,
    `admitted`, `code`, `message` and is byte-equal to the native crate's on
    the `refused` arm; it is not changed, and the crate is not changed. A py
    refusal would carry `plain` where the native gate never does, so adding
    the field to the wire shape would break parity on the shared arm for the
    same input; `as_dict()` is the structured twin for a py caller and is
    where `plain` lives.
  - `gate.AdmitResult` (:500): add `plain` to `__slots__`, `__init__` and
    `as_dict`; the refusal branch at :905 copies `verdict.plain` beside
    `verdict.code` and `verdict.message`.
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
  src/revl/plain.py's table too. New tests: the module-level `gate.admit()`
  (:258) of a candidate with a `use "../x.rvl"` returns a `Verdict` whose
  `as_dict()["plain"]` is the sentence and whose `to_json()` is byte-identical
  to today's; `Gate.admit()` (:885) of the same candidate returns an
  `AdmitResult` with `.plain` and `as_dict()["plain"]`; `Session.admit`
  (in-language) returns an `AdmitVerdict` with `plain`; `Gate.propose` of a
  candidate with an open hole returns `rejection["plain"]` and `plain`; a
  `GateError` from `compile_to` carries `.plain`. All fail today (no attribute
  or `None`), except the `to_json()` assertion, which pins the wire shape.

Open questions and risks. Which taint refusals an untrusted author can
actually reach decides the roster; read the strict profile's call path rather
than guess. The `CONFINEMENT` code is new wire vocabulary (codes are
append-only, so it cannot be renamed later); confirm no existing guarantee
already covers it before adding the row. Size M.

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
  add `upper`, `lower`, `lines`, `slice_from` to `_STDLIB_FREE_FNS["stdlib/
  str.rvl"]` (they exist in stdlib/str.rvl and are missing from the table);
  `_stdlib_fn_pointer` (:306) consults `_NEAR_NAMES` before the fold; the
  three refusal sites (:8209, `_refuse_value_method` :18273,
  `_refuse_record_method` :18303) put the pointer in the message when present.
  The table in this slice holds only rows whose targets exist on main; the
  `Result` rows come with #3453 and the regex rows with #3451 (D2).
- docs/stdlib-2.0.md §The surface: the D1 rule as a paragraph and a column
  "also written as" listing the refused spellings per row.
- tests/test_3494_builtin_naming_rule.py: every key of `lower._BUILTIN_METHODS`
  is in the TypeScript allowlist, is snake_case, or is the pinned exception
  `codepoint_at` (fails if someone adds `toUpper`); every `_NEAR_NAMES` target
  names a key of `_BUILTIN_METHODS`, a member of `_STDLIB_FREE_FNS` or `try`;
  every `_STDLIB_FREE_FNS` member is a `pub fn` of its module (the #3500 test
  already does this half); the issue's two programs produce the two messages
  above; an unknown `frobnicate` keeps the plain hint.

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
  helper each tier ships. The lines below are the primary renderer and helper
  per tier; each emitter has further `indexOf` sites (type inference, scan
  tables, the v3 paths: python :1951; ts :3880, :4878 to :4884, :5160, :5224,
  :5395; go :8541, :12297; java :2178, :3921, :7182; rust :933, :4800, :7152,
  :8213, :8458; wasm :2997 to :3002, :4846 to :4937, :5342, :7049 to :7081),
  so the change greps `indexOf` in each emit.py and visits every hit rather than
  trusting this list:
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
  assert_eol), and the Pike VM over `s.codepoint_at(i)`. All on existing
  builtins (`length`, `codepoint_at`, `slice`, `push`, records,
  `List[Opt[Str]]`, `match` on `Opt`/`Result`, `while`), so every tier that
  runs stdlib/list.rvl runs it. The `regex_*` one-call forms are `match
  regex_compile(p) { Ok(re) => Ok(...), Err(e) => Err(e) }`.
- Data layout, so the VM is linear on every tier and not only on paper. Two
  tier facts decide it. On rust, `codepoint_at(i)` lowers to `chars().nth(i)`,
  which is O(i); the O(1) `&[char]` view (item 277, backends/rust/emit.py:946
  to :1087) is threaded only from a `pub` entry through `Str` parameters to
  non-pub helpers, and is not available to a `Str` held in a record field or
  reached from a second `pub` call. And `push` is persistent (`x + [v]`,
  `[...x, v]`), so a list built by `push` inside the per-character loop costs
  O(length) per push.
  - The input `s` is a `Str` parameter on every non-pub helper the matcher
    calls (`step`, `add_thread`, `run_from`), never a record field; the `pub`
    entry points (`regex_find`, `regex_find_from`, `regex_find_all`,
    `regex_is_match`) each call one non-pub driver once, and `regex_find_all`
    loops inside a non-pub helper over `from` rather than calling the `pub`
    `regex_find_from` per match (which would re-materialise the view and go
    O(matches * n)).
  - The program is a `List[Inst]` of records built once in `regex_compile`;
    the VM indexes it and never copies it.
  - The thread lists (current and next) are `List[Int]` of program counters
    with a parallel `List[Int]` of capture-slot handles, preallocated to the
    program length once per `run_from` and reused by index assignment across
    steps (a `var` list rebound by `set`-style replacement at a known index,
    not `push`); the active count is an `Int` the step keeps. If the tiers
    offer no O(1) index write on a list, the lists are rebuilt once per step
    by one `slice`-free pass, which is O(program) and still linear overall;
    the slice measures which before choosing.
  - The visited set per step is a generation-stamped `List[Int]` of length
    `program.length()`: `visited[pc] == step` means seen this step, so no
    clearing and no `Map` allocation per character.
  - Captures are a `List[Int]` of slots per thread, shared between threads
    that have not written since they forked and copied only on `save`
    (copy-on-write by handle), so a `split` costs O(1) and a `save` costs
    O(groups), never O(threads * groups).
  - `Match.groups` strings are cut with `slice` once, after the match, from
    the recorded code-point offsets.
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
`run_go`, `run_java` and `run_wasm` (the engine carries no function values,
so the acceptance's "every tier" is testable and the test fails rather than
skips when a toolchain is absent); a differential test on py only compares the
table against Python's `re` for the subset, as an oracle for the engine (the
oracle is a test-time check, not a dependency). A timed test, before the word
"linear" goes in the docs: a 64 KB input (a repeated page fragment with a
match every 2 KB) against a 40-instruction pattern through `regex_find_all`,
under `run_py` and `run_rust`, with a wall-clock budget per tier (first
measured, then pinned at twice the measurement) and a second input of 128 KB
that must take no more than about 2.5 times the first; a quadratic layout fails
the ratio check on rust at once. All fail today (`use "stdlib/regex.rvl"` not
found).

Open questions and risks. Code size: roughly 700 to 1000 lines of revl, the
largest pure module in stdlib; split into regex_parse.rvl / regex.rvl if the
emitters' per-module limits bite. The complexity claim is `O(len(s) *
len(program))` only with the data layout above; the two traps it avoids
(`codepoint_at` through a record field or a second `pub` call on rust, and
`push` inside the per-character loop on every tier) each make it quadratic
without any change to the algorithm, which is why the timed test is part of
the acceptance and not a follow-up. Whether every tier gives an O(1) indexed
write on a `var` list is unverified; the fallback (rebuild per step) is still
linear. Case folding is ASCII only in v1. `regex_replace` is left for v2. Size
L. Depends on #3453 (the `try` idiom and `Result` helpers in docs and D2) and
benefits from #3512 (`regex_find_from` is the engine's natural entry point; no
code dependency).

## Landing order

1. #3498 plain-sentence contract: the table module, the wrapper fields and the
   generalised test. Everything after it adds rows instead of inventing the
   shape. (M)
2. #3448 dropped `push`: a p1 correctness bug with a one-function fix; adds the
   `DROPPED_VALUE` row. (S)
3. #3434 false escapes, two slices: the in-tree inventory and migration with
   the selfhost/checker.rvl:4170 fix, then the lexer refusal in the #3502
   shape, adding `FALSE_ESCAPE`. Lands before #3451 so the regex doc can state
   the `\\t` rule. (M)
4. #3514 match arm messages: parser hint and the `CAPTURED` sentinel; adds the
   `SYNTAX` catalogue row. (S)
5. #3439 effect annotation: accept the family, refuse the rest with
   `EFFECT_ANNOTATION`. (M; S if the fallback is taken)
6. #3494 naming rule and near-name table, with only the rows whose targets
   exist on main; the `Result` and regex rows ride with #3453 and #3451 so the
   D2 target check never names a function that does not exist yet. The rule is
   on record before the surface grows. (S)
7. #3512 `indexOf(v, from)`: six emitters, selfhost, stdlib. (M)
8. #3453 stdlib/result.rvl and the `if let` redirect; close the early-return
   half against `try` (#1900). (S)
9. #3451 stdlib/regex.rvl. (L)

Items 2 to 6 are independent of each other after 1 and can run in parallel
slices; 7 and 8 are independent; 9 goes last.

## Already done or to be merged

- #3434, third acceptance item: docs/guide-ai-agents.md:83 already states the
  two escapes and matches docs/strings.md on main; cite it, do not redo it.
- #3453, the "early return on Err" half: `try e` (docs/syntax-2.0.md §3.6,
  #1900) does it in fn bodies; it is still refused in a provide method and a
  component body (docs/syntax-2.0.md:347 to :349). The issue was measured
  before `try` landed. Close that half with the doc pointer, saying it covers
  fn bodies, and keep the helper module, which is what the other two positions
  use.
- #3494's "longer term" half folds into D1; no separate issue is needed.
- `revl explain SYNTAX`: likely answers "unknown" today although `classify`
  emits the code; a one-row fix that rides with #3498 once confirmed.
