# Design group 1: `revl test` and assertions

Issues: #3513, #3495, #3504, #3462, #3461, #3449, #3450, #3508.
Code read at origin/main f529585c2; every path and line below is that commit.
Revised after an independent review (docs/design/dx/1-test-and-assert.review.md);
each issue ends with a "Review response" note where a finding changed the plan.

## 0. Where the code lives

| concern | file : function (origin/main) |
|---|---|
| `test` / `lifecycle test` parse | src/revl/parser.py : `test_decl` (8481), `_reject_lifecycle_stmt_here` (8514), `lifecycle_stmt` (8544), `_call_stmt` (8676, the "expected `call` after `let x =`" refusal), `prop_test_decl` (8824), `fn_stmt` assert branch (8941) |
| assert AST | src/revl/parser.py : `AssertStmt` (2275, carries BOTH `source` and `src`), `_span_text` (2632, two callers: 8613 and 8946), `_assert_source` (2782, only reached by dead code) |
| foreign-keyword refusal (`print`) | src/revl/parser.py : `_FOREIGN_STMT_KEYWORDS` (2588); src/revl/lower.py : `_FOREIGN_NAME_REDIRECTS` (222), `_reject_foreign_name` (274) |
| test lowering | src/revl/lower.py : `_lower_tests` (6467), `_lower_lifecycle_body` (6768), `_assert_step` (7287), `_lower_pure_stmt` AssertStmt branch (7485); the G4 extern-reach walk `_walk` (4466) applied to test bodies at 4598/4604 |
| py emitter | backends/python/emit.py : `_assert_head` (5808), `_emit_assert` (5822), `_fn_stmt` (5755), `_emit_tests` (6229), `_emit_lifecycle_test` (6452), `_lifecycle_step` assert branch (6566, still prints `where: assertion failed` with no values) |
| ts emitter | backends/typescript/emit.py : `_v3_stmt` assert branch (4440-4500), `_emit_ts_tests` (`it(` at 6062), `_emit_ts_lifecycle_tests` (6082; assert at 6177 reuses `_v3_stmt`) |
| runner | src/revl/test.py : `run_py` (433; per-test loop 503-527), `_render_report` (365), `_cargo_passed` (255), `_go_passed` (275), `collected_tests` (1726), `select_tests` (1749), `list_command` (1821), `test_command` (1840), `run_ts` (821), `_ts_foreground` (723), `_vitest_passed` (242), `_count_disagreement` (264), `_run_wasm_pure` (1266) |
| CLI | src/revl/cli/parser.py : `test` subparser 1287-1372 (`--list` dest `list_tests`, `--filter`, `-v`, `--report`); src/revl/__main__.py 132-133 |
| vitest | backends/typescript/vitest.config.ts (calls `emitFixtures()` at config load); backends/typescript/scripts/emit-fixtures.ts : `emitFixtures` (31 `emitFixture` calls on origin/main, one `emit.py` spawn each; the issue counted 18 at f8b49436e) |
| self-hosted front end | selfhost/parser.rvl; selfhost/lower.rvl: plain-test assert in `lir_one_stmt` (35156, `"source"` key at 35275), `split_and_chain` (35149, defined and never called), lifecycle `lir_life_step` (37178, assert `"source"` at 37234), `lir_life_steps` (37240, an unknown step makes `life_fail` cut the body short rather than refuse), `lir_lifecycle_test` (37276), `test_secs_walk` (37438), `span_text` (468); selfhost/emit_py.rvl: plain assert (962-969), `fn_stmt` (1040), `lifecycle_step` (4631, assert at 4678 prints `where: assertion failed`), `emit_tests` (4719); selfhost/emit_ts.rvl lifecycle drivers (4787). The selfhost lowers AND emits lifecycle tests, so every change below needs a port. Gates: tests/test_selfhost_*.py (differential oracle) |
| grammar artefacts | grammar/revl.ebnf (`r_test_decl` 18, `r_lifecycle_stmt` 52, `r_effect_form` 82 for `effect shared`, `r__fn_stmt` 98), tree-sitter-revl/grammar.js `test_declaration` (264), docs/syntax-2.0.md §7 (910), §7.1 grammar (974-985), appendix `stmt`/`lcstmt` (1195-1198), docs/commands-reference.md `revl test` (2379) |
| existing tests | tests/test_3513_assert_and_chain_reports_operand.py, tests/test_3499_assert_failure_prints_source.py, tests/test_3479_shadowed_acquire_deferred_extern_names.py, tests/test_3480_stub_carries_isolate_pins.py, tests/test_assert_diagnostics.py, tests/test_test_command.py, tests/test_2975_lifecycle_driver_locals.py |

## 1. Shared decisions

**1.1 One assert step shape serves #3513, #3495, #3462 and the lifecycle body.**
The IR assert step becomes

```
{"step": "assert", "expr": <Bool expr>, "file": str, "line": int,
 "source": str,                 # the revl text after `assert`, whitespace folded
 "operand": str | absent,       # #3513: the operand this step checks, when split
 "message": <Str expr> | absent # #3495
 }
```

and the failure text, on every tier that runs tests, is

```
FAIL <test>: <file>:<line>: assert <source>
  failed: <operand>       # only when the assert was an `&&` chain
  left  = <repr>          # only for a comparison operand
  right = <repr>
  message = <Str>         # only when the author wrote one
```

The lowerer owns the `&&` split (#3513): a top-level `&&` chain becomes one
assert step per operand, each carrying the whole chain as `source`, its own
`operand`, and the same `message`. Emitters never look at the Bool shape
beyond "is it a comparison". The lifecycle assert branch in every emitter,
native and selfhost, stops hand-rolling `where: assertion failed` and calls
the same assert renderer as a plain test, so lifecycle tests get
#3499/#3513/#3495 for free.

**1.2 Canonical key is `source`, not `src`; it holds the text after `assert`.**
Main carries two half-merged implementations of #3499: `AssertStmt.source`
filled by `_span_text` (what the lowerer, both native emitters and
selfhost/lower.rvl + emit_py.rvl read and write) and `AssertStmt.src` filled
by `_assert_source` (what the two merged test files read, via unreachable code
after a `return` in `fn_stmt` 8945-8948 and `lifecycle_stmt` 8612-8615). Keep
`source`, delete `src`, `_assert_source` and the dead lines. Whitespace
folding (every run of whitespace, newlines included, becomes one space; no
other change) is added to BOTH `_span_text` (parser.py 2632) and selfhost
`span_text` (lower.rvl 468) in the same PR, so the oracle stays byte-exact on
multiline asserts. The two test files are adjusted, not loosened: the
expectations that read the AST or IR field change from the whole statement
(`"assert r.status == 303"`) to the text after the keyword
(`"r.status == 303"`), and the printed-line expectations
(`g.rvl:4: assert r.status == 303`, `g.rvl:2: assert 1 == 2`, no trailing `}`)
are unchanged because `_assert_head` prepends `assert `.

**1.3 Test-only forms are contextual words admitted by the parser only inside
a test body**, exactly as `load`/`call`/`no_residue` are today: `fails` (after
`assert`), `skip` (after the test name), `defer`, `fixture` (after
`lifecycle` at top level). `note` is NOT reserved: it is resolved in lowering
(see #3504), so a user `fn note` keeps working. Nothing enters the lexer
keyword set, so no existing program changes meaning and the selfhost lexer is
untouched. Each new form adds one line to grammar/revl.ebnf, docs/syntax-2.0.md
§7/§7.1 and the appendix, and tree-sitter-revl/grammar.js.

**1.4 Tier policy.** py is the reference and ts the second tier for every
slice; a slice lands with both. go/rust/java/wasm either get the mapping in the
same PR (named below when it is small and the runner's count parser can see
it) or refuse the new step with a named follow-up through the existing
by-design tier skip (`_lifecycle_refusal` / `_timer_follow_on` pattern in
src/revl/test.py), never a silent pass. `_count_disagreement` must keep
agreeing with what ran, and a skipped unit must never be counted as passed.

**1.5 Runner status vocabulary.** `run_py` results gain `"skip"` as a third
status next to `pass`/`fail`, with a `reason`, and an optional `notes` list.
`_render_report` (json and tap), the human lines and the summary line all
learn it once, for #3449 and #3504 together.

**1.6 Every parser and lowering change is ported to selfhost/parser.rvl and
selfhost/lower.rvl, and every emitter change to selfhost/emit_py.rvl and
emit_ts.rvl, in the same PR.** This includes lifecycle bodies: `lir_life_step`
and `lifecycle_step` exist and the differential oracle compares their output.
A new lifecycle step kind must be added to `lir_life_step` before the native
side emits it, because an unknown step there does not refuse: `life_fail`
makes `lir_life_steps` stop at the step, and the selfhost body is silently
shorter than the native one.

**1.7 Every new refusal carries a code and a plain sentence** (the D3 contract
of 2-language-surface.md: `plain=` on the `RevlError`, a code `revl explain`
answers for, tests/test_explain_coverage_2028.py deriving the roster from every
`code="..."` site). Checked against code: `GUARANTEES` has `G2`, `G4`, `G6`,
`T1`; `OTHER_CODES` (src/revl/diagnostics.py 171) has `TIER_REFUSED` ("a tier
lowers the document or says by name that it cannot") and no test-form code;
the parser's existing test-body refusals ("`load` is only allowed in a
`lifecycle test` body", the `assert call` hoist redirect) carry no code and no
`plain` today, and `_plain(code, kind, name)` with a `PLAIN[code][kind]` table
exists in src/revl/admit_profile.py 72-113. One new catalogue row is added,
`TEST_FORM`, category `usage`:

```
"TEST_FORM": {
    "category": "usage",
    "guarantee": "test-only forms stay inside tests: `note`, `defer`, `assert fails`, "
                 "`skip` and `lifecycle fixture` are admitted only where `revl test` "
                 "runs them, with the shape the grammar gives them (syntax-2.0 §7)",
    "meaning": "a test-only form was written outside a test body, or with a shape "
               "the form does not take",
    "fix": "move the statement into a `test` or `lifecycle test` body, or give the "
           "form its one shape: `note(label, value)`, `defer f(x)`, `assert fails "
           "f(x) [with \"text\"]`, `skip [when cond] \"reason\"`",
},
```

Every refusal this group adds, its code, and its plain sentence (the
`PLAIN[code][kind]` row, `{name}` is the author's identifier; the table lives
beside the raise sites in parser.py and lower.py and is built with the same
`_plain` shape):

| refusal (issue) | code | kind | plain sentence |
|---|---|---|---|
| `note(...)` in a `fn` body (#3504) | TEST_FORM | note-outside | `note` records a value for a test only: move this line into a `test` body, or return the value from `{name}`. |
| `note()` with no argument or more than two (#3504) | TEST_FORM | note-arity | `note` takes a value, or a label and a value: write `note("label", {name})`. |
| `defer` outside a test body (#3461a) | TEST_FORM | defer-outside | `defer` runs a call when a test ends: move `defer {name}` into a `test` body. |
| `defer` operand is not a call (#3461a) | TEST_FORM | defer-shape | `defer` takes a call to run when the test ends: write `defer {name}(...)`. |
| `assert fails` outside a test body (#3462) | TEST_FORM | fails-outside | `assert fails` is a test check: move it into a `test` body, or make `{name}` return a `Result` and match on it. |
| `assert fails` operand is not a call (#3462) | TEST_FORM | fails-shape | `assert fails` checks that one call raises: write `assert fails {name}(...)`. |
| `assert a, b, c` (#3495) | TEST_FORM | message-arity | An `assert` takes one message after the comma: join the parts into one string. |
| `skip` on a form that has no test name (#3449) | TEST_FORM | skip-place | `skip "reason"` goes after the test name (or after a `prop test`'s parameters), before `{`. |
| second `lifecycle fixture` in a file (#3461c) | TEST_FORM | fixture-twice | A file has one `lifecycle fixture`: move the `load {name}` line into the first one. |
| `return` in a lifecycle body (#3450) | TEST_FORM | return-in-lifecycle | A `lifecycle test` body has no `return`: delete it, or move the computation into a `fn`. |
| `call` inside an assert condition or message (#3495; the existing redirect gains the code) | G6 | assert-call | An `assert` only observes: write `let {name} = call ...` on its own line, then assert over `{name}`. |
| `load`/`unload` of a fixture component inside a test (#3461c) | G2 | fixture-load | `{name}` is loaded once for the whole file by `lifecycle fixture`: call through its key, and do not `load` or `unload` it in a test. |
| non-`Str` assert message, non-`Str` note label (#3495, #3504) | T1 | existing `mismatch` | (the existing T1 sentence, with ``interpolate it: `${x}` `` as the hint) |
| non-`Bool` `skip when` condition (#3449) | T1 | existing `_bool_cond` | (the existing T1 sentence) |
| an acquire/deferred/emission extern behind `defer` or `assert fails` (#3461a, #3462) | G4 | existing `_walk` refusal | (the existing G4 sentence; no new site, the walk visits the new nodes) |
| `skip when` on rust; `assert fails`, `defer`, `lifecycle fixture`, pure lifecycle statements on a tier that does not lower them (#3449, #3462, #3461, #3450) | TIER_REFUSED | per tier | This check is not available on the `{name}` tier yet: run it on py or ts, or drop the form for this tier. |

The tier refusals are `EmitError`s, not `RevlError`s; `run_*` reports them as
`fail: emitter refused: <text>` today. The slice that adds the first one also
puts `"code": "TIER_REFUSED"` and `"plain"` on that verdict in `--report json`
and the human line, so the code is lookable there too. The `print`-in-a-test
hint change (#3504) edits an existing refusal; its code is whatever the
language-surface group assigns to the foreign-idiom redirects, and the slice
adds the `plain` sentence ``revl has no `print`; in a test, `note("label",
value)` shows a value with the failure`` while it is there. The existing
"`load` is only allowed in a `lifecycle test` body" family in
`_reject_lifecycle_stmt_here` gains `TEST_FORM` with kind `lifecycle-outside`
in the #3450 slice, since that slice rewrites the dispatch around it.

## 2. Per issue

### #3513  `assert a && b` reports no operand or value

**Problem.** A failed `assert` over `&&` prints only the chain head; the author
splits the line to learn which half failed. On main this is HALF LANDED and
broken: commit 005accb41 added only the test file, b09503f91 added
`split_and_chain` to selfhost/lower.rvl (defined, never called, so the
selfhost does not split either), and the #3499 squash 6dbc0321b removed the
native `_split_and_chain` from src/revl/lower.py. Running
tests/test_3513_*.py and tests/test_3499_*.py against origin/main gives 10
failed, 4 passed, and main CI is red.

The same squash reverted more than the split. `git show 6dbc0321b --
src/revl/lower.py` also deletes: the #3479 fix (test body walked as one
block; the `and name not in bound` guards on the acquire and deferred
branches of the G4 walk), the #3480 fix (`isolate` pins carried by
`_component_header_stub`), and the first form of the #3582 dunder-name
refusal (since redone at lower.py 2365). On origin/main
tests/test_3479_shadowed_acquire_deferred_extern_names.py is 1 failed, 8
passed and tests/test_3480_stub_carries_isolate_pins.py is 1 failed, 3 passed
(KeyError `isolate`). The first slice audits that whole 71-line deletion and
restores #3479 and #3480 with it; "green baseline" means those four test
files pass, not the 14 assert tests alone.

**Surface.** No syntax change. Output for the issue's repro:

```
FAIL and: f.rvl:5: assert a == 1 && b == 2
  failed: b == 2
  left  = 1
  right = 2
```

Short-circuit semantics are unchanged: the steps run left to right and the
first false one raises. A non-comparison operand (`assert ok && x == 1`)
prints `failed: ok` with no values.

**Plan.**
- src/revl/lower.py: audit 6dbc0321b; restore the #3479 guards and the #3480
  `isolate` stub pins verbatim from the parent commit. Reintroduce
  `_split_and_chain(expr) -> list` (top-level `ExprBin` with op `&&`,
  recursive on both sides; anything else is `[expr]`). In `_lower_pure_stmt`
  (AssertStmt branch, 7485) and `_lower_lifecycle_body` (6857) emit one
  `_assert_step` per operand; `_assert_step` gains `operand=` (the operand's
  span text, via `_span_text` on the operand's token range, recorded by the
  parser on the `ExprBin` nodes it builds for `&&`).
- src/revl/parser.py: drop `src`, `_assert_source` and the unreachable lines;
  `_span_text` folds whitespace.
- backends/python/emit.py `_assert_head`: append `\n  failed: <operand>` when
  `operand` is present. Same in backends/typescript/emit.py `_assert_head`.
  backends/python/emit.py `_lifecycle_step` assert branch (6566): call
  `_emit_assert(step, out, indent)` with the `where` prefix instead of
  `where + ': assertion failed'`. ts lifecycle already reuses `_v3_stmt`.
- selfhost/lower.rvl: call `split_and_chain` from `lir_one_stmt` (35268-35276)
  and `lir_life_step` (37230-37236), emitting one step per operand with the
  `operand` key, and fold whitespace in `span_text`. selfhost/emit_py.rvl:
  `lifecycle_step` (4678) renders the assert through the plain-assert path
  (962-969) with the `where` prefix; both `_assert_head`s print `failed:`.
- tests/test_3513_*.py and tests/test_3499_*.py: `src` -> `source`, with the
  value changes named in 1.2.

**Tested by.** The four existing files (3513, 3499, 3479, 3480), red today
and green after; plus one new case in tests/test_assert_diagnostics.py for a
lifecycle test assert printing `left`/`right` on py (fails today: prints
`assertion failed`), and one selfhost oracle case for a multiline `&&` assert
in a lifecycle body.

**Risks.** `tests/test_selfhost_lower_ir.py` pins the IR shape; the `operand`
key lands on both sides at once. The restored #3479/#3480 code must be
re-checked against lower.py as it is now (the surrounding functions moved).

**Size.** M (restoring four fixes across native and selfhost). No
dependencies; everything else in the group builds on it.

**Review response.** Findings 1, 2 and 3 accepted: the selfhost lifecycle
path, the wider revert and the whitespace parity are now in the plan; the
size went from S to M.

### #3495  `assert` takes no message

**Problem.** A failing check cannot carry what it saw; the workaround is a
ternary into an empty string.

**Surface.**

```revl sketch
test "exit code" {
  let ran = run("cmd")
  assert ran.code == 0, ran.stderr
}
```

```
FAIL exit code: e.rvl:3: assert ran.code == 0
  left  = 1
  right = 0
  message = permission denied: /etc/shadow
```

Rules: the message is a pure expression of type `Str`, evaluated only when the
assertion fails, so it may be expensive or interpolate. A non-`Str` message is
refused at compile time: ``an `assert` message must be a `Str` (found `Int`)``
with hint ``interpolate it: `${x}` ``. With an `&&` chain the message is
attached to every operand step (only the first failing one evaluates it).
Lifecycle bodies take the same form, and the message is as pure as the
condition: `assert x == 1, call k.op()` gets the existing "a witnessed `call`
cannot be evaluated inside an `assert`" refusal with its hoist hint (code
`G6`, kind `assert-call`, per 1.7). `assert a, b, c` is refused: ``an `assert`
takes one message`` (`TEST_FORM`, kind `message-arity`). The non-`Str`
message refusal is the existing `T1` mismatch.

**Plan.**
- src/revl/parser.py `fn_stmt` (8941) and `lifecycle_stmt` (8609): after
  `pure_expr()`, `if self.at(","): self.next(); message = self.pure_expr()`.
  In `lifecycle_stmt`, before parsing the message, apply the same
  `call`-lookahead redirect the condition gets (8590-8605). `AssertStmt`
  gains `message: object | None = None`. No ambiguity: `assert` is a
  statement and `,` cannot begin one.
- src/revl/lower.py `_assert_step`: take `message_lowered`; the two call sites
  run `infer_ast` on the message and refuse a non-`Str`
  (`mismatch(filename, line, "`assert` message", "Str", t)`), then
  `_lower_pure_expr` it.
- backends/python/emit.py `_emit_assert`: when `message` is present, append
  `+ '\n  message = ' + str(<msg>)` to the assert's message operand. Python
  only evaluates the message operand on failure, so the "only when false" rule
  is free. backends/typescript/emit.py `_v3_stmt` assert branch: when a
  message is present use the `if (!(cond)) throw new Error(head + ... + "\n
  message = " + <msg>)` form for the `test_mode` equality case too (the
  `expect(...).toBe(want)` form builds its string eagerly).
- go/rust/java: each comparison path already builds a message string from a
  rendered expression; appending the lowered message expression is one more
  concatenation in each emitter's assert branch (not yet verified line by
  line; if one of them cannot render a `Str` expression in that position, it
  refuses with the named follow-up per 1.4). wasm
  (backends/wasm/lifecycle_harness.py line 141) evaluates the IR directly: add
  the message there.
- grammar/revl.ebnf `r__fn_stmt` and `r_lifecycle_stmt`; docs/syntax-2.0.md
  §7 example and appendix `stmt` line; tree-sitter `assert_statement`;
  selfhost/parser.rvl, lower.rvl (`lir_one_stmt` and `lir_life_step`),
  emit_py.rvl (plain assert and `lifecycle_step`), emit_ts.rvl.

**Tested by.** New tests/test_3495_assert_message.py: the issue's repro parses
(today: `expected an expression, found ','`), fails with `message = the
command failed` under `run_py`; a message that is an `Int` is refused with the
text above; a passing assert never evaluates the message (message is a call
to an extern that raises); `assert x == 1, call k.op()` in a lifecycle body
gets the hoist refusal; a selfhost oracle case for the IR.

**Risks.** Grammar growth (§8 prompt-size rule): one optional clause.

**Size.** M (six emitters + selfhost on both plain and lifecycle paths).
Depends on #3513 (shared step shape).

**Review response.** Finding 8 accepted: the `call` redirect now covers the
message, and the go/rust/java claim is marked unverified with the refusal as
fallback. Finding 1 accepted: lifecycle selfhost ports named.

### #3504  No `note`/log form in a test; `print`'s refusal offers none

**Problem.** A test cannot show a value while the author explores; the `print`
refusal points at a service effect, which nobody declares for a one-off probe.

**Surface.**

```revl sketch
test "probe" {
  let status = 200
  note("status", status)
  note(status)              // label defaults to the source text `status`
  assert status == 200
}
```

- `note(value)` / `note(label: Str, value)` is a statement admitted only in a
  `test` or `lifecycle test` body (v1; "fns reachable only from tests" is
  deferred because it needs a reachability pass the compiler does not have;
  the deferral is stated on the issue when the slice lands).
- Shown under the test's line when it fails, and for every test with `-v`;
  never otherwise, so a green run stays quiet, on py and on ts:

```
FAIL probe: l.rvl:5: assert status == 200
  left  = 303
  right = 200
  note status = 303
```

- `--report json` gains `"notes": [{"label", "value"}]` per test.
- The refusal of `print` inside a test body becomes:
  ``revl has no `print` `` with hint ``in a test, `note("label", value)` records
  a value shown with the failure and under `revl test -v` (syntax-2.0 §7)``.
  Outside a test the hint is unchanged.
- A user `fn note` or `extern fn note` in scope wins: the call is an ordinary
  call and nothing is recorded. The docs say so in one sentence.

**Plan.**
- src/revl/parser.py: no new statement class. `note(...)` is an ordinary
  expression statement; in a lifecycle body it reaches `fn_stmt` through the
  #3450 fall-through. Only the `print` hint changes: the `_FOREIGN_STMT_KEYWORDS`
  consumer picks the test hint when `_plain_test_depth > 0` or the new
  lifecycle depth counter is positive.
- src/revl/lower.py: in `_lower_pure_stmt` (ExprStmt branch, 7482) and
  `_lower_lifecycle_body`, when the statement is a call whose callee is the
  bare name `note`, `note` is not in `callables` (no user fn/extern of that
  name), and the body being lowered is a test body (a flag threaded from
  `_lower_tests`), lower to `{"step": "note", "label": <Str expr>, "value":
  <expr>, "file", "line"}`; one or two arguments, label type-checked as `Str`,
  label defaulting to the value's source text via `_span_text`. In a `fn` body
  the same shape is refused with `TEST_FORM`, kind `note-outside` (1.7), and
  a wrong argument count with kind `note-arity`; a non-`Str` label is the
  existing `T1` mismatch. Thread an `in_test` flag into
  `_reject_foreign_name` so the lowering-side `print` redirect matches the
  parser's.
- backends/python/emit.py: module prelude gets `REVL_NOTES = []` and
  `def _revl_note(label, value): REVL_NOTES.append((label, value))`; `_fn_stmt`
  and `_lifecycle_step` emit `_revl_note(<label>, <value>)`.
- src/revl/test.py `run_py`: clear `module.REVL_NOTES` before each test, read
  it after; print `  note <label> = <repr>` lines after a FAIL line always and
  after PASS under `verbose`; put them in `results[i]["notes"]`.
  `_render_report` json emits them.
- backends/typescript/emit.py: the test module keeps a `$revl_notes` array per
  test; the note step pushes into it; the `it` body registers
  `onTestFailed(() => console.error($revl_notes.join("\n")))` (vitest 4.1.12,
  the pinned version) so a passing test prints nothing. `-v` on ts: `run_ts`
  passes `REVL_TEST_VERBOSE=1` and the emitted module prints the array at the
  end of the body when it is set. go `t.Log` (shown only on failure or `-v` by
  `go test` itself), rust: collect and include in the panic message, java:
  collect and append to the `AssertionError` message; each one small, and each
  shown only on failure, which keeps the green-run rule on every tier.
- Docs: syntax-2.0 §7, commands-reference `revl test -v`.
- selfhost/lower.rvl (`lir_one_stmt` and `lir_life_step`), emit_py.rvl
  (`fn_stmt`, `lifecycle_step`), emit_ts.rvl.

**Tested by.** New tests/test_3504_note_in_test.py: the issue's repro with
`print` is refused with the new hint; replacing it with `note` compiles; a
failing test prints `note status = 303`; a passing test prints nothing
without `-v` and the note with `verbose=True`; `--report json` carries it;
`note` in a `fn` is refused; a program with its own `fn note(x: Int) -> Int`
called from a test still compiles and records nothing (pins the
no-breaking-change rule); toolchain-gated ts case: a passing test's vitest
output contains no `note` line.

**Risks.** The label default via `_span_text` needs the argument's token range
on the call node; if the parser does not keep it, the default label is the
rendered expression, which is acceptable.

**Size.** M. Depends on #3450 (lifecycle fall-through) and shares the runner
result shape work with #3449.

**Review response.** Finding 5 accepted on all three points: ts prints notes
only from the failure hook, `note` is resolved in lowering so a user `fn note`
is untouched (1.3 updated), and the reachability deferral is to be stated on
the issue.

### #3462  A test cannot assert that a call raises

**Problem.** A host body that raises can only fail the test; there is no
expect-failure form, and nothing turns a raise into a value.

**Surface.** A statement form under `assert`, test bodies only:

```revl sketch
extern pure fn boom(x: Int) -> Int = @py { raise ValueError("refused") }
test "extern raise" {
  assert fails boom(1)
  assert fails boom(1) with "refused"
}
```

- `assert fails <call-expr> [with <Str expr>]`: passes when evaluating the
  call raises on the host; `with` requires the host error text (type name and
  message, as the runner already renders it: `ValueError: refused`) to contain
  the string. A raise while evaluating the call's arguments counts as "the
  call raised"; the docs say so.
- Failure texts:

```
FAIL extern raise: e.rvl:3: assert fails boom(1)
  returned = 0                       # it did not raise
FAIL extern raise: e.rvl:4: assert fails boom(1) with "refused"
  raised  = ValueError: nope
  wanted  = "refused"
```

- A call that returns `Err(...)` is a normal return and is reported as
  `returned = Err("neg")`; `Result` refusals keep being asserted by value.
- The operand must be a call (fn, extern, method or builtin call), not an
  arbitrary expression, so there is no general `catch` in the language.
- Expression form (`try_call(...) -> Result[T, Str]`) is rejected for v1: it
  would be a value-level catch and leaks into fn bodies.
- `with` is a keyword that is not an infix operator in pure expressions
  (grammar/revl.ebnf has it only in load/fault/seam/grant forms), so the
  clause parses without ambiguity.

**Plan.**
- src/revl/parser.py `fn_stmt`/`lifecycle_stmt`: after `assert`, if next is
  ident `fails` (contextual, like `no_residue`): parse `pure_expr()`, optional
  `with` + `pure_expr()`; `FailsStmt(call, match, line, source)`. Outside a
  test body `fails` after `assert` is refused with `TEST_FORM`, kind
  `fails-outside` (1.7).
- src/revl/lower.py: lower to `{"step": "assert_fails", "call": <expr>,
  "match": <Str expr>|absent, "file", "line", "source"}`; refuse a non-call
  operand (``assert fails` takes a call``, `TEST_FORM`, kind `fails-shape`),
  type-check `match` as `Str` (existing `T1` mismatch). The
  call goes through the same G4 extern-reach walk as any test-body expression
  (`_walk`, 4466), so an acquire/deferred/emission extern is refused exactly
  as it would be in a plain `assert`.
- backends/python/emit.py new `_emit_assert_fails`:

```python
try:
    _revl_r = <call>
except Exception as _revl_e:
    _revl_raised = f"{type(_revl_e).__name__}: {_revl_e}"
    assert <match> in _revl_raised, <head> + "\n  raised  = " + _revl_raised + "\n  wanted  = " + repr(<match>)
else:
    raise AssertionError(<head> + "\n  returned = " + repr(_revl_r))
```

  (the `assert` sits in the `except` body, so its own AssertionError is not
  caught; `Exception` only, so a `BaseException` from #3461's signal handler
  unwinds). Hook it in `_fn_stmt` and `_lifecycle_step`.
- backends/typescript/emit.py `_v3_stmt`: try/catch with `String(e)` and the
  same two messages; in `test_mode` throw `new Error` (vitest prints it).
- go (`recover()` in a closure), rust (`std::panic::catch_unwind`), java
  (`catch (Throwable)`): mechanical but each needs a helper in the emitted
  prelude; land them as a follow-up and have each emitter raise its
  `EmitError("assert fails is not yet lowered on <tier>")`, which run_* already
  reports as a tier failure with the reason (not a pass), carrying
  `TIER_REFUSED` per 1.7. wasm harness: no host raise model; refuse the step
  the same way.
- selfhost/parser.rvl, lower.rvl (`lir_one_stmt` and `lir_life_step`, new
  step kind added before the native side emits it), emit_py.rvl (`fn_stmt`
  and `lifecycle_step`), emit_ts.rvl. Grammar/docs/tree-sitter per 1.3.

**Tested by.** New tests/test_3462_assert_fails.py on py and (toolchain-gated)
ts: the issue's extern passes with and without `with "refused"`; `with "nope"`
fails with `raised`/`wanted`; a returning call fails with `returned = 0`; an
`Err`-returning fn fails with `returned = Err(...)`; `assert fails 1 + 1` is
refused at compile time; `assert fails acquire_ext()` in a plain test is
refused by G4; a selfhost oracle case.

**Risks.** Catching `Exception` also catches a nested AssertionError from a
helper `fn` that itself asserts; acceptable and documented ("the call raised").

**Size.** M. Depends on #3513 (`_assert_head`, step shape).

**Review response.** Finding 7 accepted: argument-evaluation raises, the G4
walk and the selfhost lifecycle port are now stated.

### #3461  No per-file shared setup; no undo when the runner is signalled

**Problem.** Every lifecycle test boots its own composition and a plain test
has no cleanup at all; a SIGTERM to the runner exits without running `undo`.

This is three features with three sizes, landed separately:

#### #3461a  `defer` in a test body (S-M)

```revl sketch
test "cleanup" {
  let id = start()
  defer stop(id)
  assert id == 2
}
```

`defer <call-expr>` runs at the end of the enclosing test body, LIFO, whether
the body passed, failed or raised. Contextual word, test bodies (plain and
lifecycle) only; refused in a `fn` body with `TEST_FORM`, kind
`defer-outside`, and a non-call operand with kind `defer-shape` (1.7); a tier
that does not lower it refuses with `TIER_REFUSED`. The deferred call is a test-body
expression like any other: it is lowered with `_lower_pure_expr` in the test's
scope and visited by the G4 extern-reach walk (`_walk`, lower.py 4466, applied
to test bodies at 4598/4604), so an acquire, deferred or emission extern
behind `defer` is refused exactly as it is behind `let`. `defer` is not a new
route to an effectful extern; it only moves WHEN an already-admitted call
runs.

Plan: parser `DeferStmt(call, line)` in `fn_stmt`/`lifecycle_stmt` when a test
depth is positive; lowering to `{"step": "defer", "call": <expr>}` with the
walk extended to visit `DeferStmt.call`; py `_emit_tests` and
`_emit_lifecycle_test` wrap the body in `try/finally` and emit the deferred
calls LIFO in the `finally` (a deferred call that raises is reported as the
test's failure if the body passed, else appended to the failure text); ts
`try/finally` the same way; go/rust/java/wasm refuse with the named follow-up.
Selfhost: `lir_one_stmt`, `lir_life_step`, emit_py.rvl `fn_stmt` and
`lifecycle_step`, emit_ts.rvl.

Tested by tests/test_3461_defer.py: the comment's repro prints `stopped 1`
after the failed assert (today it never does); two defers run LIFO; a defer
whose call raises after a passing body fails the test with the cause;
`defer acquire_ext()` in a plain test is refused by G4; `defer` in a `fn` is
refused; a selfhost oracle case.

#### #3461b  Runner teardown on SIGTERM/SIGINT (S)

`run_py` installs SIGTERM and SIGINT handlers for the duration of the run.
The handler raises `_RunnerStopped` (a `BaseException` subclass, so neither
the test loop's `except Exception` nor #3462's catch swallows it). In-flight
`defer`s (#3461a), the lifecycle driver's existing `finally` dispose loop and
the fixture teardown (#3461c) run via `finally`. While teardown runs, both
signals are set to a handler that only records "a second signal arrived" and
prints `teardown in progress; the composition is being unloaded` once; the
handlers are restored afterwards. The runner prints `stopped by SIGTERM after
N test(s)` and exits 143 (SIGTERM) or 130 (SIGINT); a recorded second signal
is mentioned in that line. A third mechanism is deliberately absent: there is
no "press again to kill", because killing mid-undo is what the issue reports.

ts: `_ts_foreground` (723) today kills the vitest process group with SIGKILL
on any exit from the wait. Change it to forward SIGTERM to the group first and
SIGKILL after a grace period (the `REVL_TS_TIMEOUT`-derived bound divided by
10, at least 5 s). Whether vitest 4.1.12 runs `afterAll` hooks on SIGTERM is
not verified here and is the first measurement of the slice; if it does not,
the ts acceptance for the signal case is not met and the docs say that
teardown on signal is a py-tier guarantee until it is.

Tested by tests/test_3461_signal_teardown.py (py; runs `revl test` as a
subprocess so the signal is real): a lifecycle test with an `effect ... undo`
that appends to a marker file, a second test that blocks in a host extern;
SIGTERM during the second test; the marker shows the undo ran and the exit
code is 143 (today: no undo mark). A second case sends a second SIGTERM while
the undo is sleeping and asserts exactly one undo mark and the "second
signal" note in the output. Relates to #3437 (`revl run`); the handler helper
is shared.

#### #3461c  Per-file lifecycle fixture (L)

```revl sketch
lifecycle fixture {
  load PgDatabase with { url: "postgres://localhost/test" }
  load Server
}

lifecycle test "one"   { let r = call http.get("/a"); assert r.status == 200 }
lifecycle test "two"   { let r = call http.get("/b"); assert r.status == 200 }
```

Head word: `lifecycle fixture`, not `shared lifecycle`. `shared` is already
the contextual ownership word in `effect shared <cap>.open() undo ...`
(grammar/revl.ebnf `r_effect_form` 82, parser.py 7236-7252) and means "N
holders, torn down at the last release"; reusing it for a per-file block would
overload the meaning. `lifecycle` is already the contextual modifier before
`test` (parser.py 3262), so the parser's "`lifecycle` is a modifier on
`test`" branch gains a second accepted follower; `fixture` is the word the
issue and the host version both use.

Rules, written down before any code:
- At most one `lifecycle fixture { ... }` per file (a second one is refused
  with `TEST_FORM`, kind `fixture-twice`, 1.7); body = `load` steps only
  (`with` allowed) in v1; `call` steps for seeding are an open question for a
  second slice.
- Its components are loaded once before the first lifecycle test of the file
  and unloaded (their `undo`s run, LIFO) after the last, on pass, on failure
  and on signal (#3461b).
- Per-test isolation: there is none, by design, and the docs say so. A
  fixture is a served composition, as a pytest session fixture is: the
  witnessed effects of test N's `call`s on a fixture component persist into
  test N+1, and their inverses run when the fixture component is unloaded at
  the end of the file, LIFO over the whole file, not per test. Test order is
  therefore observable; the runner already runs tests in file order and
  `--filter` changes the set but not the relative order. A test that needs
  isolation loads its own components, as today. A per-test rollback mode
  (each test inside its own session frame on the fixture, aborted at test
  end through the item 377 `_revl_SessionOwner` machinery) is a possible
  later opt-in and is named as such, not promised.
- A test may `call` keys the fixture provides; `load`/`unload` of a fixture
  component inside a test is refused: ``PgDatabase is loaded by the file's
  `lifecycle fixture` `` (code `G2`, kind `fixture-load`, 1.7: a second load
  would be a second live provider of its keys).
- `assert no_residue` inside a test keeps its meaning for what the test
  itself loaded: the baseline is taken after the fixture load, which is not
  hiding the fixture's footprint but scoping the assertion to the test. The
  fixture's own residue is checked once, by the runner, after its teardown
  (`_revl_no_residue` against the pre-fixture baseline), and reported as a
  file-level failure `fixture left residue` so a leaking fixture cannot pass.
- `--filter` that selects no lifecycle test does not boot the fixture;
  `--mock-requires` mocks the fixture's unmet requires once, before the
  first test.

Plan: parser `FixtureDecl(loads, line)` next to the `lifecycle` branch at
3262; lowering into `ir["lifecycle_fixture"] = {"body": [load steps]}` through
`_lower_lifecycle_config`, with `_lower_lifecycle_body` starting
`loaded`/`provided` pre-populated and refusing `load`/`unload` of those names;
py `_emit_tests` emits `REVL_FIXTURE = (setup, teardown)` async drivers built
from `_lifecycle_step` loads and the dispose loop of `_emit_lifecycle_test`,
the per-test driver reusing the fixture's root context and fibers
(module-globals in the `_revl*` namespace per tests/test_2975) with its
residue baseline taken after the fixture loads, and `_REVL_INVERSE_RESIDUE`
partitioned into fixture and per-test lists; `run_py` calls setup before the
loop and teardown in the #3461b `finally`, then the fixture residue check; ts
`beforeAll`/`afterAll` in `_emit_ts_lifecycle_tests`; go/rust/java/wasm refuse
with the named follow-up. Selfhost: `test_secs_walk` learns the fixture
block, `lir_lifecycle_test` the pre-populated keys, emit_py.rvl `emit_tests`
the fixture drivers, emit_ts.rvl the hooks. docs/syntax-2.0.md §7.1 new
subsection, docs/backend-ir.md new section, commands-reference.

Tested by tests/test_3461_lifecycle_fixture.py (py; cordis-gated): the
issue's acceptance with a marker file (three tests, one acquire line, one
undo line; same with the second test failing; same with SIGTERM during the
second test, via #3461b); a test calling the fixture's key sees the previous
test's effect (pins the persistence rule); `load` of a fixture component in a
test is refused; a fixture whose component leaks fails the run with `fixture
left residue`; a selfhost oracle case for the IR.

**Open questions.** `call` steps in the fixture body; a per-test rollback
opt-in; whether `--mock-requires` should refuse a fixture instead of mocking
it once.

**Size.** a: S-M, b: S, c: L. a and b are independent of each other and of
#3462. c depends on a, b and #3450. Landing order within the group: a and b
early, c last.

**Review response.** Finding 4 accepted in full: split into three slices;
second-signal handling specified and tested; the persistence rule for
per-test effects written down instead of a moved baseline, plus a file-level
fixture residue check; `defer` routed through the G4 walk; the vitest
`afterAll`-on-SIGTERM claim marked unverified with a py-only fallback; head
word changed from `shared lifecycle` to `lifecycle fixture` because of
`effect shared`; the dependency on #3462 dropped.

### #3449  A test cannot be marked skipped with a reason

**Problem.** No skip form; the only options are deleting the test or
asserting the other outcome.

**Surface.**

```revl sketch
test "symlink modes" skip "needs CAP_FOWNER" { ... }
test "root ignores modes" skip when uid() == 0 "root ignores file modes" { ... }
prop test "sorted" (xs: List[Int]) skip "generator too slow here" { ... }
```

- `skip STRING` or `skip when <pure Bool expr> STRING` after the name on
  `test` and `lifecycle test`, and after the parameter list on `prop test`
  (the parameters are part of the head; the modifier sits where `{` would
  follow in all three forms). The condition is evaluated at run time on the
  tier, before the body.
- Output: `SKIP symlink modes: needs CAP_FOWNER`; summary `2 test(s) passed,
  1 skipped`; exit 0; `--report json` status `"skip"` with `"reason"`; TAP
  `ok 3 - symlink modes # SKIP needs CAP_FOWNER`. `--list` still lists it
  (unchanged output).
- `_count_disagreement` treats passed + skipped as "ran"; a skipped unit is
  never counted as passed on any tier.

**Plan.**
- src/revl/parser.py `test_decl` (8481): after the name string, if ident
  `skip`: optional `when` (ident, contextual) + `pure_expr()`, then `string`.
  `TestDecl.skip = (cond | None, reason)`. `prop_test_decl` (8824): the same
  after the parameter list.
- src/revl/lower.py `_lower_tests` and `_lower_prop_tests`: type-check `cond`
  as `Bool` with `_bool_cond`, attach `"skip": {"when": <expr>|absent,
  "reason": str}` to the unit. `collected_tests` is unchanged.
- backends/python/emit.py `_emit_tests`: at the top of the test function emit
  `if <cond>: raise _RevlSkip(<reason>)` (unconditional: just the raise);
  `_RevlSkip` is defined in backends/python/runtime.py so the runner can
  `isinstance` it (imported like `Ok`/`Err` in `_builtin_result_imports`).
  Lifecycle drivers: check before creating the context. Prop tests: the
  py prop runner (src/revl/fault.py `run_prop_units`) checks the unit's
  `skip` before generating inputs.
- src/revl/test.py `run_py`: `except _RevlSkip as s: status = "skip";
  reason = str(s)`; print `SKIP name: reason`; do not count in `failures`;
  summary adds `, M skipped`; `_render_report` json/tap as above.
- backends/typescript/emit.py `_emit_ts_tests`: unconditional -> `it.skip(name,
  ...)`; conditional -> `it(name, (ctx) => { if (<cond>) ctx.skip(); ... })`.
  `_vitest_passed` also parses `(\d+) skipped` and `_count_disagreement`
  receives passed + skipped. Lifecycle on ts: same wrapper.
- rust: unconditional skip emits `#[ignore = "<reason>"]` and `_cargo_passed`
  (255) also parses the `N ignored` field of the `test result:` line, so the
  skipped unit is counted as skipped, never as passed; conditional `skip when`
  on rust is refused through the named by-design tier skip with
  `TIER_REFUSED` (1.7; cargo has no runtime skip, and an early `return` would
  be counted as a pass, which fails the acceptance). A `skip` written where
  no test name precedes it is `TEST_FORM`, kind `skip-place`; a non-`Bool`
  `when` is the existing `T1` mismatch.
- go: `t.Skip(reason)` and `_go_passed` (275) gains a `--- SKIP:` count. java:
  JUnit `Assumptions.assumeFalse(cond, reason)` and the java runner parses the
  skipped count from the JUnit summary; if its summary does not carry one,
  refuse like rust.
- wasm: `_run_wasm_pure` (1266) calls exported test functions through
  wasmtime; a `skip when` condition is emitted as a separate exported
  `__revl_skip_<n>() -> i32` the harness calls before the test export, and
  an unconditional skip is a unit the harness does not call; both counted as
  skipped in the wasm verdict.
- Grammar artefacts, docs §7, commands-reference. selfhost/parser.rvl,
  lower.rvl (`lir_plain_test`, `lir_lifecycle_test`, prop test path),
  emit_py.rvl `emit_tests`, emit_ts.rvl.

**Tested by.** New tests/test_3449_skip.py: `test "x" skip "r" {}` parses
(today: ``expected {, found 'skip'``); run_py reports `SKIP x: r`, verdict
`pass`, summary `1 test(s) passed, 1 skipped`; `skip when false "r"` runs the
body; a skipped `prop test` is reported skipped and generates nothing; json
report carries `status: skip, reason`; `--list` lists it; a non-Bool `when`
is refused; `_cargo_passed` on a captured `test result: ok. 2 passed; 0
failed; 1 ignored` line yields passed 2 and skipped 1 (unit test on the
parser, no toolchain); toolchain-gated ts case; a selfhost oracle case.

**Risks.** `skip` as a user identifier before `{` cannot occur in that
position, so no ambiguity. The `REVL_TESTS` tuple shape is kept (status comes
from the raised sentinel), so fault/mock-requires code paths that unpack
`(name, fn)` do not change.

**Size.** M (the per-tier count parsers make it more than S). Shares the
runner status work with #3504; land after #3513.

**Review response.** Finding 6 accepted: rust unconditional skip goes through
`#[ignore]` with the `ignored` count parsed, conditional skip is refused on
rust; `prop test` placement and the wasm mechanism are now specified.

### #3450  Lifecycle test body refuses a pure `let`; docs disagree

**Problem.** `let x = f()` in a lifecycle body is refused (``expected `call`
after `let x =` ``); §7.1 prose says pure statements are not admitted while
its grammar line `(lcstmt | stmt)*` and the tree-sitter grammar say they are.

**Surface.** Admit the pure statement set (`let`, `var`, assignment, `if`,
`for`, `while`, expression statements, `assert`) next to the lifecycle
statements, as the grammar line already reads:

```revl sketch
lifecycle test "revoke redirects" {
  load Server
  let r = call http.post("/account/sessions/revoke", data)
  let location = r.headers.get("Location").split("?")[0]
  assert location == "/account/sessions"
}
```

Rules: a `let` whose right side begins with `call` stays the lifecycle
binding (checked and witnessed as today); any other right side is pure. A
pure `if`/`for` body may not contain lifecycle statements (refused by
`_reject_lifecycle_stmt_here`, which already exists for plain tests; that
family gains `TEST_FORM`, kind `lifecycle-outside`). `return` inside a
lifecycle body is refused (``a lifecycle test body has no `return` ``,
`TEST_FORM`, kind `return-in-lifecycle`, 1.7). A tier whose lifecycle emitter
cannot render a pure statement refuses with `TIER_REFUSED`. The `var` refusal
at 8623 is dropped.

**Plan.**
- src/revl/parser.py `test_decl` lifecycle loop: dispatch on lookahead:
  lifecycle word (`load`/`unload`/`call`/`advance`/bare `abort`/`assert`
  no_residue, `let IDENT = call`) -> `lifecycle_stmt()`; otherwise ->
  `fn_stmt()` with `_reject_lifecycle_stmt_here` applied inside nested
  blocks (bump `_plain_test_depth` while parsing a pure statement inside a
  lifecycle body so nested `emit`/`load` are refused). Update the generic
  "expected a lifecycle statement" hint.
- src/revl/lower.py `_lower_lifecycle_body`: the final `else` becomes
  `_lower_pure_stmt(stmt, scope, callables, {}, body, filename, type_env,
  types)` sharing `scope`/`type_env` so `call` bindings are readable from pure
  code and pure bindings from `call` arguments (both already go through
  `_lower_pure_expr` with the same `scope`). Refuse `ReturnStmt`.
- backends/python/emit.py `_lifecycle_step`: the final `else` delegates to
  `_fn_stmt(step, out, indent)` (sync pure code inside the async driver is
  fine; `_PY_IN_ASYNC` must be set so an `await`-free body renders as today).
  backends/typescript/emit.py `_emit_ts_lifecycle_tests`: delegate to
  `_v3_stmt(step, ctx, body, 2, test_mode=True)`. go/rust/java lifecycle
  emitters: delegate to their fn-statement renderer where one exists, else
  `EmitError` with the follow-up name; backends/wasm/lifecycle_harness.py:
  evaluate `let`/`if` through its small evaluator (lines 69-116) or refuse.
- selfhost/lower.rvl `lir_life_step` (37178): the final `life_fail` fallback
  becomes a call into `lir_one_stmt` (35156) with the lifecycle `env`, so the
  pure statement lowers to the same IR step; the `let IDENT = call` branch
  (37212) keeps precedence. Without this the selfhost body is silently cut
  short at the first pure statement (`life_fail` sets `i = hi`) and the oracle
  diverges. selfhost/emit_py.rvl `lifecycle_step` (4631): the
  `<<UNSUPPORTED-LIFECYCLE-STEP>>` fallback (4681) delegates to `fn_stmt`
  (1040). emit_ts.rvl lifecycle driver: the same delegation.
- docs/syntax-2.0.md §7.1: fix the prose at 983 ("`stmt` is admitted; a
  lifecycle statement is not admitted inside a pure block") and the semantics
  list; appendix `lcstmt` line; grammar/revl.ebnf `r_test_decl__lifecycle_on`;
  tree-sitter already agrees.

**Tested by.** New tests/test_3450_lifecycle_pure_let.py (py, cordis-gated
for execution; the compile part needs no runtime): the acceptance `let y =
f(x) + 1` after a `call` compiles (today: parse error) and `assert y == ...`
reads it; `let x = call ...` still lowers to a `call` step with `bind`; a
`load` inside an `if` is refused; `return` is refused; a selfhost oracle case
with a pure `let` and an `if` between two `call`s (pins that the selfhost
body is not cut short); plus a docs assertion that §7.1 no longer contains
the "not admitted" sentence.

**Risks.** `_lower_pure_stmt` registers mutables/`var` in `scope` as
`scope[name] = True`; lifecycle `call` bindings use the same dict with the
same convention (checked at 6857: `scope` is `dict[str, bool]`). Name clashes
between a pure `let` and a later `let = call` are refused by the existing
single-assignment rule. The selfhost `env: List[Bind]` and the native
`scope`/`type_env` pair must agree on what a pure `let` adds; that is what
the oracle case checks.

**Size.** M (the selfhost lifecycle ports on lower and both emitters). No
dependencies; unblocks #3504 (note in lifecycle bodies) and #3461c.

**Review response.** Finding 1 accepted: the "no selfhost port" claim was
wrong (`lir_life_step`, `lir_lifecycle_test`, emit_py.rvl `lifecycle_step`
all exist); the ports are planned and the size is M.

### #3508  Fixed cost per `revl test` call

**Problem.** (1) `vitest.config.ts` calls `emitFixtures()` on every
`revl test --backend ts`: on origin/main that is 31 `emitFixture` calls, one
`emit.py` spawn each (the issue counted 18 at f8b49436e; the "seven" in the
config's timeout comment is older still), for a user's test file that needs
none of them; (2) a runner that needs the collected count compiles twice
(`--list` then run); (3) nothing is reused between calls.

**State on main.** Item 2 is landed: 52cd46ed7 added `collected` and `ran` to
the `--report json` payload (`_render_report` 365-399, `run_py` 497). Items 1
and 3 are open.

**Surface.**
- Item 1: no user-visible change except time. `revl test --backend ts` runs
  vitest with `--config backends/typescript/vitest.user.config.ts`, which has
  no fixture emission; the compiler's own `npm test` keeps
  `vitest.config.ts`. Second step: `emitFixtures()` becomes incremental (skip
  a fixture whose generated file is newer than its `.ir.json` and than
  emit.py), which also speeds the compiler's own suite.
- Item 2 remainder: the human summary line gains the count too (`3 test(s)
  passed; 3 collected`) and TAP's plan `1..N` uses the collected count with
  `# SKIP` for #3449 skips, so a runner without `--report json` has the same
  liveness check.
- Item 3: out of scope here; note a follow-up "compile cache keyed by source
  hash" (relates to #2277) rather than fold it into this slice.

**Plan.**
- backends/typescript/vitest.shared.ts: move `tsTimeoutSeconds` and the
  `defineConfig` body into an exported `baseConfig`. vitest.config.ts =
  `emitFixtures(); export default baseConfig`. New vitest.user.config.ts =
  `export default baseConfig` with `test.include` set to
  `['tests/generated/revl_test_*.test.ts']` and the same `root`
  (backends/typescript), so the generated `revl_test_<pid>.test.ts` is inside
  the user config's root and include glob (document in a comment why there
  are two configs).
- src/revl/test.py `run_ts` (868): `[*vitest, "run", "--config",
  str(BACKENDS / "typescript" / "vitest.user.config.ts"), str(path)]`; the
  `REVL_PYTHON` env hand-off stays (harmless) but the comment at 875 is
  updated. The runtime-contract rerun (`_ts_runtime_contract`) does not use
  vitest's config, so it is unaffected.
- backends/typescript/scripts/emit-fixtures.ts `emitFixture`: compare
  `statSync` mtimes of `tests/fixtures/<ir>`, `emit.py` and the generated
  file; skip when fresh; `REVL_EMIT_FIXTURES=always` forces. Keep
  `generated_coverage.test.ts`'s expectations (it reads generated files, not
  their freshness).
- src/revl/test.py `run_py` summary and `_render_report` tap plan as above.
- docs/commands-reference.md `revl test --backend ts` and `--report`.

**Tested by.** tests/test_3508_ts_user_config.py: monkeypatch
`_ts_foreground` to capture argv and assert `--config ... vitest.user.config.ts`
(fails today: no `--config`); toolchain-gated: run `revl test --backend ts` on
a one-test file and assert no file under backends/typescript/tests/generated/
other than `revl_test_<pid>.test.ts` changed mtime (fails today: all 31
fixtures rewritten). backends/typescript/tests/emit_fixtures_incremental.test.ts
for the mtime skip. tests/test_test_command.py: the human summary carries
`N collected`.

**Risks.** The `v3_tests.test.ts` generated file is part of the compiler's
suite only, so dropping emission for user runs cannot lose it there. Measure
before/after on the issue's group B (14.5 s, of which about 7 s was fixture
emission, so roughly half is expected back).

**Size.** S for item 1 and the summary line; M with the incremental emitter.
No dependencies.

**Review response.** Finding 9 accepted: the spawn count is now the one
counted on origin/main (31) with the issue's 18 quoted beside it, and the
user config's root and include are specified.

## 3. Landing order

1. **#3513** (audit the 6dbc0321b revert; restore the `&&` split, #3479 and
   #3480; reconcile `source`/`src` with whitespace parity on both sides;
   lifecycle asserts render values natively and in the selfhost). Everything
   else in the group builds on the step shape and on a green baseline.
2. **#3450** (pure statements in lifecycle bodies, native and selfhost): the
   lifecycle fall-throughs it adds are reused by #3504, #3462 and #3461.
3. **#3508 item 1** (user vitest config): small, independent, pays back on
   every ts run of the later slices' tests.
4. **#3461a** (`defer`) and **#3461b** (runner signal teardown): small,
   independent of each other and of the rest.
5. **#3495** (assert message): the step shape from 1 plus one grammar clause.
6. **#3449** (skip) and **#3504** (note) together or back to back: they share
   the runner status/notes plumbing in `run_py` and `_render_report`.
7. **#3462** (assert fails): uses `_assert_head` and the fall-throughs; py + ts
   first, other tiers as a named follow-up.
8. **#3461c** (lifecycle fixture): largest; after 2, 4 and the persistence
   rule being agreed on the issue.

## 4. Already fixed, or to merge

- **#3513**: the fix exists on main only as a test file and an uncalled
  selfhost function; the native lowering was lost in the #3499 squash
  (6dbc0321b), which also reverted #3479 and #3480. tests/test_3499_*.py is
  5 of 8 red, test_3479 1 of 9, test_3480 1 of 4 on main. Treat #3513 as
  "reopen #3499, #3479 and #3480 and fix all four in one slice"; do not close
  #3513 until those test files pass.
- **#3508 item 2** is done (52cd46ed7); the issue stays open for item 1 and
  should say so in its first comment when the item 1 slice lands.
- **#3473** (a FAILED fiber prints no cause) is the lifecycle `load` side of
  the same "a red test should carry its cause" family; once #3513 routes
  lifecycle asserts through `_emit_assert`, #3473 is the natural next slice
  and could be grouped with #3495.
- The comment on **#3461** (plain-test cleanup) is the `defer` slice
  (#3461a); it and the signal slice (#3461b) should each get their own issue
  so the S-sized parts land before the L-sized fixture.
