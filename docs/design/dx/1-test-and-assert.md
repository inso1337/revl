# Design group 1: `revl test` and assertions

Issues: #3513, #3495, #3504, #3462, #3461, #3449, #3450, #3508.
Code read at origin/main f529585c2 (the shared checkout lags it by about 11k
lines in the files touched here; every path and line below is origin/main).

## 0. Where the code lives

| concern | file : function (origin/main) |
|---|---|
| `test` / `lifecycle test` parse | src/revl/parser.py : `test_decl` (8481), `lifecycle_stmt` (8560), `_call_stmt` (8676, the "expected `call` after `let x =`" refusal), `_reject_lifecycle_stmt_here` (8512), `fn_stmt` assert branch (8941) |
| assert AST | src/revl/parser.py : `AssertStmt` (2275, carries BOTH `source` and `src`), `_span_text` (2632), `_assert_source` (2782) |
| foreign-keyword refusal (`print`) | src/revl/parser.py : `_FOREIGN_STMT_KEYWORDS` (2588); src/revl/lower.py : `_FOREIGN_NAME_REDIRECTS` (222), `_reject_foreign_name` (274) |
| test lowering | src/revl/lower.py : `_lower_tests` (6467), `_lower_lifecycle_body` (6768), `_assert_step` (7287), `_lower_pure_stmt` AssertStmt branch (7485) |
| py emitter | backends/python/emit.py : `_assert_head` (5808), `_emit_assert` (5822), `_fn_stmt` (5755), `_emit_tests` (6229), `_emit_lifecycle_test` (6452), `_lifecycle_step` assert branch (6566, still prints `where: assertion failed` with no values) |
| ts emitter | backends/typescript/emit.py : `_v3_stmt` assert branch (4440-4500), `_emit_ts_tests` (`it(` at 6062), `_emit_ts_lifecycle_tests` (6082; assert at 6177 reuses `_v3_stmt`) |
| runner | src/revl/test.py : `run_py` (433; per-test loop 503-527), `_render_report` (365), `collected_tests` (1726), `select_tests` (1749), `list_command` (1821), `test_command` (1840), `run_ts` (821), `_ts_foreground` (723), `_vitest_passed` (242), `_count_disagreement` (264) |
| CLI | src/revl/cli/parser.py : `test` subparser 1287-1372 (`--list` dest `list_tests`, `--filter`, `-v`, `--report`); src/revl/__main__.py 132-133 |
| vitest | backends/typescript/vitest.config.ts (calls `emitFixtures()` at config load); backends/typescript/scripts/emit-fixtures.ts : `emitFixtures` (about 30 `emit.py` spawns) |
| self-hosted front end | selfhost/parser.rvl, selfhost/lower.rvl (`split_and_chain` at 35146, assert `"source"` key at 30335/35275/37234), selfhost/emit_py.rvl (assert at 962-969). The selfhost does NOT lower lifecycle/fault/prop tests (lower.rvl 573-584), so lifecycle-only changes need no port; anything in `fn_stmt`/plain `test` bodies does. Gates: tests/test_selfhost_*.py (differential oracle) |
| grammar artefacts | grammar/revl.ebnf (`r_test_decl` 18, `r_lifecycle_stmt` 52, `r__fn_stmt` 98), tree-sitter-revl/grammar.js `test_declaration` (264), docs/syntax-2.0.md §7 (910), §7.1 grammar (974-985), appendix `stmt`/`lcstmt` (1195-1198), docs/commands-reference.md `revl test` (2379) |
| existing tests | tests/test_3513_assert_and_chain_reports_operand.py, tests/test_3499_assert_failure_prints_source.py, tests/test_assert_diagnostics.py, tests/test_test_command.py, tests/test_2975_lifecycle_driver_locals.py |

## 1. Shared decisions

**1.1 One assert step shape serves #3513, #3495, #3462 and the lifecycle body.**
The IR assert step becomes

```
{"step": "assert", "expr": <Bool expr>, "file": str, "line": int,
 "source": str,                 # the revl text after `assert`, one line
 "message": <Str expr> | absent # #3495
 }
```

and the failure text, on every tier that runs tests, is

```
FAIL <test>: <file>:<line>: assert <source>
  left  = <repr>          # only for a comparison operand
  right = <repr>
  message = <Str>         # only when the author wrote one
```

The lowerer owns the `&&` split (#3513): a top-level `&&` chain becomes one
assert step per operand, each carrying the whole chain as `source` plus
`"operand": "<operand text>"`, and the same `message`. Emitters never look at
the Bool shape beyond "is it a comparison". The lifecycle assert branch in
every emitter stops hand-rolling `where: assertion failed` and calls the same
assert renderer as a plain test, so lifecycle tests get #3499/#3513/#3495 for
free.

**1.2 Canonical key is `source`, not `src`.** Main carries two half-merged
implementations of #3499: `AssertStmt.source` filled by `_span_text` (what the
lowerer, both emitters and selfhost/lower.rvl + emit_py.rvl read) and
`AssertStmt.src` filled by `_assert_source` (what the two merged test files
read, via unreachable code after a `return` in `fn_stmt` 8945-8948 and
`lifecycle_stmt` 8612-8615). Keep `source`, delete `src`/`_assert_source` and
the dead lines, fold whitespace collapsing into `_span_text`, and point the
two test files at `source`. See #3513 below for why this is the first slice.

**1.3 Test-only forms are contextual words admitted by the parser only inside
a test body**, exactly as `load`/`call`/`no_residue` are today: `note`,
`fails` (after `assert`), `skip` (after the test name), `defer`, `shared`.
Nothing enters the lexer keyword set, so no existing program changes meaning
and the selfhost lexer is untouched. Each new form adds one line to
grammar/revl.ebnf, docs/syntax-2.0.md §7/§7.1 and the appendix, and
tree-sitter-revl/grammar.js.

**1.4 Tier policy.** py is the reference and ts the second tier for every
slice; a slice lands with both. go/rust/java/wasm either get the trivial
mapping in the same PR (named below when it is trivial) or refuse the new step
with a named follow-up through the existing by-design tier skip
(`_lifecycle_refusal` / `_timer_follow_on` pattern in src/revl/test.py), never
a silent pass. `_count_disagreement` must keep agreeing with what ran.

**1.5 Runner status vocabulary.** `run_py` results gain `"skip"` as a third
status next to `pass`/`fail`, with a `reason`, and an optional `notes` list.
`_render_report` (json and tap), the human lines and the summary line all
learn it once, for #3449 and #3504 together.

**1.6 Every lowering change is ported to selfhost/parser.rvl and
selfhost/lower.rvl in the same PR** (the differential oracle fails otherwise,
as b09503f91 shows). Lifecycle-body-only changes (#3450, #3461) are exempt.

## 2. Per issue

### #3513  `assert a && b` reports no operand or value

**Problem.** A failed `assert` over `&&` prints only the chain head; the author
splits the line to learn which half failed. On main this is HALF LANDED and
broken: commit 005accb41 added only the test file, b09503f91 ported
`split_and_chain` to selfhost/lower.rvl, and the #3499 merge (6dbc0321b)
removed the native `_split_and_chain` from src/revl/lower.py. Running
tests/test_3513_*.py and tests/test_3499_*.py against origin/main (extracted
with `git archive`, outside the shared checkout) gives 10 failed, 4 passed.
So the issue is open for a real reason, and CI on main is red or those tests
are deselected.

**Surface.** No syntax change. Output for the issue's repro:

```
FAIL and: f.rvl:5: assert a == 1 && b == 2
  failed: b == 2
  left  = 1
  right = 2
```

Short-circuit semantics are unchanged: the steps run left to right and the
first false one raises.

**Plan.**
- src/revl/lower.py: reintroduce `_split_and_chain(expr) -> list` (top-level
  `ExprBin` with op `&&`, recursive on both sides; anything else is `[expr]`),
  mirroring selfhost/lower.rvl `split_and_chain`. In `_lower_pure_stmt`
  (AssertStmt branch, 7485) and `_lower_lifecycle_body` (6857) emit one
  `_assert_step` per operand; `_assert_step` gains `operand=` (the operand's
  span text, via a new `_span_text` call on the operand's token range, or
  rendered from the AST when the parser did not record it).
- src/revl/parser.py: drop `src`, `_assert_source` and the unreachable lines;
  make `_span_text` collapse runs of whitespace (satisfies the "multiline
  collapses to one line" test).
- backends/python/emit.py `_assert_head`: append `\n  failed: <operand>` when
  `operand` is present and differs from `source`. Same in backends/typescript/
  emit.py `_assert_head`. backends/python/emit.py `_lifecycle_step` assert
  branch (6566): call `_emit_assert(step, out, indent)` with the `where`
  prefix instead of `where + ': assertion failed'`.
- selfhost/lower.rvl: emit the `operand` key the same way (byte-exact with the
  native output: the oracle compares IR).
- tests/test_3513_*.py and tests/test_3499_*.py: `src` -> `source`.

**Tested by.** The two existing files, which fail today (10 of 14) and pass
after; plus one new case in tests/test_assert_diagnostics.py for a lifecycle
test assert printing `left`/`right` (fails today: prints `assertion failed`).

**Risks.** The oracle gate `tests/test_selfhost_lower_ir.py` pins the IR
shape; adding `operand` touches both sides at once. Decide whether a
non-comparison operand (`assert ok && x == 1`) prints `failed: ok` with no
values (yes; the test file already pins "a bare Bool operand stays plain").

**Size.** S (mostly restoring and reconciling). No dependencies; everything
else in the group builds on it.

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
Lifecycle bodies take the same form.

**Plan.**
- src/revl/parser.py `fn_stmt` (8941) and `lifecycle_stmt` (8609): after
  `pure_expr()`, `if self.at(","): self.next(); message = self.pure_expr()`.
  `AssertStmt` gains `message: object | None = None`. No ambiguity: `assert`
  is a statement and `,` cannot begin one.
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
- go/rust/java: the comparison path already has a message string; appending a
  host `fmt`/`format!`/concat of the lowered expression is one line each, so
  do it in the same PR; wasm (backends/wasm/lifecycle_harness.py line 141)
  evaluates the IR directly: add the message there.
- grammar/revl.ebnf `r__fn_stmt` and `r_lifecycle_stmt`; docs/syntax-2.0.md
  §7 example and appendix `stmt` line; tree-sitter `assert_statement`;
  selfhost/parser.rvl + lower.rvl + emit_py.rvl/emit_ts.rvl.

**Tested by.** New tests/test_3495_assert_message.py: the issue's repro parses
(today: `expected an expression, found ','`), fails with `message = the
command failed` under `run_py`; a message that is an `Int` is refused with the
text above; a passing assert never evaluates the message (message is a call
to a `fn` that asserts false inside, or an extern that raises).

**Risks.** Grammar growth (§8 prompt-size rule): one optional clause. Plain
`,` could tempt an author to write `assert a, b, c`: refused as
``an `assert` takes one message``.

**Size.** M (six emitters + selfhost). Depends on #3513 (shared step shape).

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
  deferred, it needs a reachability pass the compiler does not have).
- Shown under the test's line when it fails, and for every test with `-v`;
  never otherwise, so a green run stays quiet:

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

**Plan.**
- src/revl/parser.py: in `fn_stmt`, when `tok` is ident `note`, next is `(`
  and `self._plain_test_depth > 0` or we are in a lifecycle body (add a
  `_lifecycle_depth` counter set in `test_decl`), parse `NoteStmt(label_expr |
  None, value_expr, line, source_of_value)`. In `_FOREIGN_STMT_KEYWORDS`
  consumer, pick the test hint when either depth is positive. `lifecycle_stmt`
  admits `note` the same way.
- src/revl/lower.py: `_lower_pure_stmt` and `_lower_lifecycle_body` lower
  `NoteStmt` to `{"step": "note", "label": <Str expr>, "value": <expr>,
  "file", "line"}`; label defaults to the literal value text. Thread an
  `in_test` flag into `_reject_foreign_name` for the lowering-side `print`
  redirect so both paths say the same thing. Also refuse `note` in a `fn`
  body: ``note is a test-only form`` with hint ``move the probe into the test,
  or return the value``.
- backends/python/emit.py: module prelude gets `REVL_NOTES = []` and
  `def _revl_note(label, value): REVL_NOTES.append((label, value))`; `_fn_stmt`
  and `_lifecycle_step` emit `_revl_note(<label>, <value>)`.
- src/revl/test.py `run_py`: clear `module.REVL_NOTES` before each test, read
  it after; print `  note <label> = <repr>` lines after a FAIL line always and
  after PASS under `verbose`; put them in `results[i]["notes"]`.
  `_render_report` json emits them.
- backends/typescript/emit.py: `console.log("note " + label + " = " +
  revlShow(v))` inside the `it` body (vitest attaches per-test stdout). go
  `t.Log`, rust `eprintln!`, java `System.err.println`: one line each.
- Docs: syntax-2.0 §7, commands-reference `revl test -v`.
- selfhost/parser.rvl + lower.rvl (plain-test path).

**Tested by.** New tests/test_3504_note_in_test.py: the issue's repro with
`print` is refused with the new hint; replacing it with `note` compiles; a
failing test prints `note status = 303`; a passing test prints nothing
without `-v` and the note with `verbose=True`; `--report json` carries it;
`note` in a `fn` is refused.

**Risks.** `note` is a plausible user identifier; the check requires the
`(`-call shape at statement start inside a test, and a user `fn note` in scope
wins (parser consults `program.fn_decls` names already collected? it does
not; lower does. Decide: inside a test body the word is reserved, and a user
`fn note` is refused with a hint. Simplest rule, say it in the docs).

**Size.** M. Depends on #3513 (runner result shape work shared with #3449).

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
  the string.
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

**Plan.**
- src/revl/parser.py `fn_stmt`/`lifecycle_stmt`: after `assert`, if next is
  ident `fails` (contextual, like `no_residue`): parse `pure_expr()`, optional
  `with` (keyword, already in the set) + `pure_expr()`; `FailsStmt(call, match,
  line, source)`. Outside a test body `fails` after `assert` is refused with a
  hint naming the test-only rule.
- src/revl/lower.py: lower to `{"step": "assert_fails", "call": <expr>,
  "match": <Str expr>|absent, "file", "line", "source"}`; refuse a non-call
  operand (``assert fails` takes a call``), type-check `match` as `Str`.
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
  caught). Hook it in `_fn_stmt` and `_lifecycle_step`.
- backends/typescript/emit.py `_v3_stmt`: try/catch with `String(e)` and the
  same two messages; in `test_mode` throw `new Error` (vitest prints it).
- go (`recover()` in a closure), rust (`std::panic::catch_unwind`), java
  (`catch (Throwable)`): mechanical but each needs a helper in the emitted
  prelude; land them as a follow-up and have each emitter raise its
  `EmitError("assert fails is not yet lowered on <tier>")`, which run_* already
  reports as a tier failure with the reason (not a pass).
- wasm harness: no host raise model; refuse the step the same way.
- Grammar/docs/tree-sitter/selfhost as per 1.3 and 1.6.

**Tested by.** New tests/test_3462_assert_fails.py on py and (toolchain-gated)
ts: the issue's extern passes with and without `with "refused"`; `with "nope"`
fails with `raised`/`wanted`; a returning call fails with `returned = 0`; an
`Err`-returning fn fails with `returned = Err(...)`; `assert fails 1 + 1` is
refused at compile time.

**Risks.** Catching `Exception` also catches a nested AssertionError from a
helper `fn` that itself asserts; acceptable and documented ("the call raised").
Keep `BaseException` (KeyboardInterrupt) out so #3461's signal handling still
unwinds.

**Size.** M. Depends on #3513 (`_assert_head`, step shape).

### #3461  No per-file shared setup; no undo when the runner is signalled

**Problem.** Every lifecycle test boots its own composition and a plain test
has no cleanup at all; a SIGTERM to the runner exits without running `undo`.

**Surface.** Two small forms plus a runner change.

(a) File-level shared composition:

```revl sketch
shared lifecycle {
  load PgDatabase with { url: "postgres://localhost/test" }
  load Server
}

lifecycle test "one"   { let r = call http.get("/a"); assert r.status == 200 }
lifecycle test "two"   { let r = call http.get("/b"); assert r.status == 200 }
```

- At most one `shared lifecycle { ... }` per file, body = `load` steps only
  (`with` allowed). Its components are loaded once before the first lifecycle
  test of the file and unloaded (their `undo`s run, LIFO) after the last, on
  pass, on failure and on SIGTERM/SIGINT. A test may `call` keys they provide;
  `load`/`unload` of a shared component inside a test is refused
  (``PgDatabase is loaded by the file's `shared lifecycle` block``).
  `assert no_residue` inside a test excludes the shared components' footprint
  (baseline is taken after the shared load).

(b) Test-scoped cleanup for plain and lifecycle tests:

```revl sketch
test "cleanup" {
  let id = start()
  defer stop(id)
  assert id == 2
}
```

`defer <call-expr>` runs at the end of the enclosing test body, LIFO, whether
the body passed, failed or raised. Contextual word, test bodies only.

(c) Runner: `run_py` installs SIGTERM and SIGINT handlers for the duration of
the run that raise a `_RunnerStopped` (BaseException subclass); the per-file
shared teardown and in-flight `defer`s run via `finally`, the runner prints
`stopped by SIGTERM after N test(s); shared composition unloaded` and exits
143/130. For the ts tier `_ts_foreground` already kills the vitest process
group; forward SIGTERM to it as SIGTERM first (so vitest's `afterAll` runs
the shared teardown) and SIGKILL after a grace period.

**Plan.**
- src/revl/parser.py: top-level `shared` ident followed by `lifecycle`
  (`parse_program` next to the `lifecycle` branch at 3262) ->
  `SharedLifecycleDecl(loads, line)`; `defer` in `fn_stmt`/`lifecycle_stmt`
  when a test depth is positive -> `DeferStmt(call, line)`.
- src/revl/lower.py: `_lower_tests` lowers the shared block into
  `ir["shared_lifecycle"] = {"body": [load steps]}` using
  `_lower_lifecycle_config`; `_lower_lifecycle_body` starts `loaded`/`provided`
  pre-populated from it and refuses `load`/`unload` of those names. `defer`
  lowers to `{"step": "defer", "call": <expr>}`; refuse it outside a test.
- backends/python/emit.py: `_emit_tests` emits `REVL_SHARED = (setup, teardown)`
  async drivers built from `_lifecycle_step` loads and the dispose loop of
  `_emit_lifecycle_test`; the per-test driver reuses the shared root context
  (module-global `_revl_shared_root`, `_revl_shared_fibers`) instead of a
  fresh `Context()` when a shared block exists, and takes its residue baseline
  after the shared loads. `defer`: wrap the test body in `try/finally` and
  emit deferred calls LIFO in the `finally`.
- src/revl/test.py `run_py`: call `REVL_SHARED[0]()` before the loop and
  `REVL_SHARED[1]()` in a `finally`; signal handlers as in (c), restored
  afterwards; `test_command` maps `_RunnerStopped` to the exit code.
- backends/typescript/emit.py: `beforeAll`/`afterAll` for the shared block in
  `_emit_ts_lifecycle_tests`; `try/finally` for `defer`.
- go/rust/java/wasm: refuse `shared lifecycle` and `defer` with the named
  follow-up skip.
- Docs: syntax-2.0 §7.1 (new subsection), commands-reference (signal
  behaviour), docs/backend-ir.md (new section + step).

**Tested by.** New tests/test_3461_shared_lifecycle.py (py tier, needs
cordis-py; skip with reason when absent): the acceptance from the issue with a
marker file: three tests, one `acquire` line and one `undo` line; same with
the second test failing; same when the runner (a subprocess `revl test`) gets
SIGTERM during the second test (the second test sleeps through a host
extern). Plus tests/test_3461_defer.py: the comment's repro prints `stopped 1`
after the failed assert (today it never does).

**Risks and open questions.** Largest slice of the group. Cordis-py `Context`
teardown across tests in one process must not leak the shared fibers into
`assert no_residue` (baseline shift handles it, but `_REVL_INVERSE_RESIDUE`
is module-global and needs the same partition). `--filter` that selects no
lifecycle test must not boot the shared block. `--mock-requires` must mock the
shared block's unmet requires once. Interaction with #3437 (`revl run` signal
stop): share the handler helper. Open: should `shared lifecycle` admit `call`
steps (seed data)? Proposed yes but in a second slice.

**Size.** L. Depends on #3450 (pure statements in lifecycle bodies make
`defer` and seeding usable) and #3513 (assert rendering in lifecycle bodies).

### #3449  A test cannot be marked skipped with a reason

**Problem.** No skip form; the only options are deleting the test or
asserting the other outcome.

**Surface.**

```revl sketch
test "symlink modes" skip "needs CAP_FOWNER" { ... }
test "root ignores modes" skip when uid() == 0 "root ignores file modes" { ... }
```

- `skip STRING` or `skip when <pure Bool expr> STRING` between the name and
  `{`, on `test`, `lifecycle test` and `prop test`. The condition is evaluated
  at run time on the tier, before the body.
- Output: `SKIP symlink modes: needs CAP_FOWNER`; summary `2 test(s) passed,
  1 skipped`; exit 0; `--report json` status `"skip"` with `"reason"`; TAP
  `ok 3 - symlink modes # SKIP needs CAP_FOWNER`. `--list` still lists it
  (unchanged output; `--list -v` could append the reason, optional).
- `_count_disagreement` treats passed + skipped as "ran".

**Plan.**
- src/revl/parser.py `test_decl`: after the name string, if ident `skip`:
  optional `when` (ident, contextual) + `pure_expr()`, then `string`.
  `TestDecl.skip = (cond | None, reason)`. Hook `prop_test_decl` too.
- src/revl/lower.py `_lower_tests`: type-check `cond` as `Bool` with
  `_bool_cond`, attach `"skip": {"when": <expr>|absent, "reason": str}` to the
  unit. `collected_tests` is unchanged.
- backends/python/emit.py `_emit_tests`: at the top of the test function emit
  `if <cond>: raise _RevlSkip(<reason>)` (unconditional: just the raise);
  `_RevlSkip` is defined in backends/python/runtime.py so the runner can
  `isinstance` it (the module is exec'd under `revl_test_module`; import it
  from the runtime like `Ok`/`Err` in `_builtin_result_imports`). Lifecycle
  drivers: check before creating the context.
- src/revl/test.py `run_py`: `except _RevlSkip as s: status = "skip";
  reason = str(s)`; print `SKIP name: reason`; do not count in `failures`;
  summary adds `, M skipped`; `_render_report` json/tap as above.
- backends/typescript/emit.py `_emit_ts_tests`: unconditional -> `it.skip(name,
  ...)`; conditional -> `it(name, (ctx) => { if (<cond>) ctx.skip(); ... })`.
  `_vitest_passed` also parses `(\d+) skipped` and `_count_disagreement`
  receives passed + skipped. Lifecycle on ts: same wrapper.
- go `t.Skip(reason)`, rust: `#[ignore]` only fits the unconditional case, so
  emit an early `return` after `eprintln!("SKIP ...")` and accept it is
  reported as passed by cargo but noted by the runner; java JUnit
  `Assumptions.assumeFalse`. All one-liners; wasm pure-test runner: evaluate
  the cond on the harness side.
- Grammar artefacts, docs §7, commands-reference. selfhost/parser.rvl +
  lower.rvl (plain tests are in scope there).

**Tested by.** New tests/test_3449_skip.py: `test "x" skip "r" {}` parses
(today: ``expected {, found 'skip'``); run_py reports `SKIP x: r`, verdict
`pass`, summary `1 test(s) passed, 1 skipped`; `skip when false "r"` runs the
body; json report carries `status: skip, reason`; `--list` lists it; a
non-Bool `when` is refused.

**Risks.** `skip` as a user identifier before `{` cannot occur in that
position, so no ambiguity. The `REVL_TESTS` tuple shape is kept (status comes
from the raised sentinel), so fault/mock-requires code paths that unpack
`(name, fn)` do not change.

**Size.** S-M. Shares the runner status work with #3504; land after #3513.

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
`_reject_lifecycle_stmt_here`, which already exists for plain tests). `return`
inside a lifecycle body is refused (``a lifecycle test body has no
`return` ``). The `var` refusal at 8623 is dropped.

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
- docs/syntax-2.0.md §7.1: fix the prose at 983 ("`stmt` is admitted; a
  lifecycle statement is not admitted inside a pure block") and the semantics
  list; appendix `lcstmt` line; grammar/revl.ebnf `r_test_decl__lifecycle_on`;
  tree-sitter already agrees.
- No selfhost port (lifecycle is outside its scope, lower.rvl 573-584).

**Tested by.** New tests/test_3450_lifecycle_pure_let.py (py, cordis-gated
for execution; the compile part needs no runtime): the acceptance `let y =
f(x) + 1` after a `call` compiles (today: parse error) and `assert y == ...`
reads it; `let x = call ...` still lowers to a `call` step with `bind`; a
`load` inside an `if` is refused; `return` is refused; plus a docs assertion
that §7.1 no longer contains the "not admitted" sentence.

**Risks.** `_lower_pure_stmt` registers mutables/`var` in `scope` as
`scope[name] = True`; lifecycle `call` bindings use the same dict with the
same convention (checked at 6857: `scope` is `dict[str, bool]`). Name clashes
between a pure `let` and a later `let = call` are refused by the existing
single-assignment rule.

**Size.** S-M. No dependencies; unblocks #3461's seeding story.

### #3508  Fixed cost per `revl test` call

**Problem.** (1) `vitest.config.ts` calls `emitFixtures()` on every
`revl test --backend ts`, spawning about 30 `emit.py` processes (7 s) for a
user's test file; (2) a runner that needs the collected count compiles
twice (`--list` then run); (3) nothing is reused between calls.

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
  `export default baseConfig` (document in a comment why there are two).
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
other than `revl_test_<pid>.test.ts` changed mtime (fails today: all
fixtures rewritten). backends/typescript/tests/emit_fixtures_incremental.test.ts
for the mtime skip. tests/test_test_command.py: the human summary carries
`N collected`.

**Risks.** vitest resolves `include` from the config: the user config must not
set `include` (the file is passed explicitly) or must include
`tests/generated/revl_test_*.test.ts`. The `v3_tests.test.ts` generated file
is part of the compiler's suite only, so dropping emission for user runs
cannot lose it there. Measure before/after on the issue's group B
(14.5 s -> about 7 s expected).

**Size.** S for item 1 and the summary line; M with the incremental emitter.
No dependencies.

## 3. Landing order

1. **#3513** (restore the native `&&` split, reconcile `source`/`src`, fix
   the two red test files, lifecycle asserts render values). Everything else
   in the group builds on the step shape and the green baseline.
2. **#3450** (pure statements in lifecycle bodies): small, independent, and
   the lifecycle emitter fall-through it adds is reused by #3504/#3462/#3461.
3. **#3508 item 1** (user vitest config): small, independent, pays back on
   every ts run of the later slices' tests.
4. **#3495** (assert message): the step shape from 1 plus one grammar clause.
5. **#3449** (skip) and **#3504** (note) together or back to back: they share
   the runner status/notes plumbing in `run_py` and `_render_report`.
6. **#3462** (assert fails): uses `_assert_head` and the fall-throughs; py + ts
   first, other tiers as a named follow-up.
7. **#3461** (shared lifecycle, defer, signals): largest; after 2 and 6.

## 4. Already fixed, or to merge

- **#3513**: the fix exists on main only as a test file and a selfhost port;
  the native lowering was lost in the #3499 merge, and tests/test_3499_*.py
  is 5 of 8 red on main for the same reason. Treat #3513 as "reopen #3499 and
  fix both in one slice"; do not close #3513 until those 14 tests pass.
- **#3508 item 2** is done (52cd46ed7); the issue stays open for item 1 and
  should say so in its first comment when the item 1 slice lands.
- **#3473** (a FAILED fiber prints no cause) is the lifecycle `load` side of
  the same "a red test should carry its cause" family; once #3513 routes
  lifecycle asserts through `_emit_assert`, #3473 is the natural next slice
  and could be grouped with #3495.
- The comment on **#3461** (plain-test cleanup) is really a separate small
  feature (`defer`); it could be split into its own issue so the S-sized part
  lands before the L-sized shared composition.
