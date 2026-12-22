# Review: design group 1 (`revl test` and assertions)

Reviewed against origin/main f529585c2. Tests run from a `git archive` extract in
a temporary directory (PYTHONPATH pointed at the extract).

## Verified claims

- 005accb41 adds only tests/test_3513_assert_and_chain_reports_operand.py (106 lines),
  although its subject says "lower:". b09503f91 ports the split to selfhost/lower.rvl.
  6dbc0321b deletes `_split_and_chain` and the split loop that wrote `step["src"]` from
  src/revl/lower.py. Correct.
- tests/test_3513_* plus tests/test_3499_* on origin/main: 10 failed, 4 passed
  (5 failed in each file). Correct. Main CI (`.github/workflows/ci.yml`) is red on f529585c2.
- AssertStmt has both `source` and `src` (parser.py 2275-2285), and the lines after the
  `return` are dead in fn_stmt (8945-8948) and lifecycle_stmt (8612-8615). Correct.
- py `_lifecycle_step` assert still emits `where + ': assertion failed'` (backends/python/emit.py 6566-6568). Correct.
- 52cd46ed7 is "test: --report json payload states collected and ran (#3508 item 2)",
  touching src/revl/test.py and tests/test_test_command.py. Subject and stat checked;
  payload content not verified.

## Findings, most severe first

### 1. Selfhost DOES lower and emit lifecycle tests (all issues; worst for #3450, #3461, #3513)
Claim (section 0, 1.6, #3450 plan, landing order): "the selfhost does NOT lower
lifecycle/fault/prop tests (lower.rvl 573-584)", so lifecycle-only changes need no port.
Evidence: lower.rvl 573-584 is the admission gate stepping over a qualified test block.
The IR producer lowers them: `lir_lifecycle_test` (selfhost/lower.rvl 37276), `lir_life_step`
(37178, which emits the assert step with the `"source"` key the design itself cites at 37234),
dispatched from `test_secs_walk` (37449). On an unknown step `life_fail` (37097) makes
`lir_life_steps` set `i = hi`, so the selfhost body is silently cut short, not refused.
selfhost/emit_py.rvl `lifecycle_step` (4631) mirrors the native driver, including
`py_repr(where.concat(": assertion failed"))` (4678).
Fix: drop the exemption. Every lifecycle change needs a selfhost port: the `&&` split
and `operand` key in `lir_life_step`, and the lifecycle assert renderer in emit_py.rvl
`lifecycle_step` (#3513). The same goes for pure statements in `lir_life_step` (#3450) and
for message, note, fails and defer in lifecycle bodies. Otherwise state that lifecycle bodies
are not split. Re-size #3450 to M.

### 2. #3513: the 6dbc0321b squash reverted more than `_split_and_chain`
The design calls #3513 "mostly restoring and reconciling". It does not mention that the
same commit (a single-parent squash, not a merge) also removed: the #3479 fix (test body
walked as one block; `and name not in bound` on the acquire and deferred branches), the
#3480 fix (isolate pins in `_component_header_stub`), and the #3582 refusal (since redone
in another form at lower.py 2365).
Evidence: `git show 6dbc0321b -- src/revl/lower.py`. On origin/main,
tests/test_3479_shadowed_acquire_deferred_extern_names.py gives 1 failed, 8 passed, and
tests/test_3480_stub_carries_isolate_pins.py gives 1 failed, 3 passed (KeyError 'isolate').
Fix: audit the whole 6dbc0321b diff (lower.py, 71 lines deleted) first. Restore #3479 and
#3480 in the first slice or a sibling one, and name them in section 4.
"Green baseline" is not reached by the 14 tests alone.

### 3. #3513: whitespace collapse in `_span_text` breaks native/selfhost byte-exactness
The plan collapses whitespace in the native `_span_text` to satisfy the multiline test.
selfhost/lower.rvl `span_text` (468) concatenates each token's raw `before` text, and
emit_py.rvl prints `source` verbatim. The oracle would then diverge on every multiline
assert. The 3499 tests also pin `src` as the whole statement (`'assert r.status == 303'`),
including stripping a trailing `}`, while `source` is the text after `assert`. Renaming
the key alone does not keep those assertions.
Fix: collapse in both `_span_text` and `span_text` in one PR. State which expected values
in the two test files change and why. Do not loosen what they check. Other callers of
`_span_text`: not verified.

### 4. #3461 is under-sized and leaves soundness questions open
- Undo on signal: a handler that raises a BaseException can fire again during the
  `finally` teardown, or land inside an `undo`, and then an undo is skipped. The plan
  must block or ignore further SIGTERM/SIGINT while shared teardown and defers run,
  and test a second signal arriving during teardown.
- Shared composition across tests: test N's witnessed `call` effects on a shared
  component carry over into test N+1. The plan does not say when the undos of per-test
  calls run, as opposed to the shared component's own undo, or whether test order
  becomes observable. Moving the `no_residue` baseline hides this rather than handling it.
- `defer <call>` in a plain (pure) test must go through the same G4 refusals as the
  rest of the test body (acquire, deferred and emission externs; lower.py 4460-4560).
  Otherwise it is a new route to an effectful extern. The design does not say so.
- ts: whether vitest runs `afterAll` on SIGTERM is not verified. Without proof the
  acceptance's "same when SIGTERM" holds only on py.
- `shared` is already a contextual word for `effect shared` ownership
  (grammar/revl.ebnf:82, parser.py 7236-7252). There is no parse conflict, but the
  meaning is overloaded. Consider another head word, or document it.
Fix: split into (a) `defer` (S-M, as section 4 already suggests), (b) runner signal
teardown, and (c) `shared lifecycle` (L on its own, with the per-test isolation rule
written down first). The dependency on #3462 in the landing order is not justified.

### 5. #3504: ts `console.log` breaks "a green run stays quiet"; reserving `note` breaks programs
- vitest prints per-test console output for passing tests by default. The acceptance
  "never shown otherwise" fails on ts (not run, but this is default vitest behaviour).
  Fix: collect notes in an array and print them only from a failure hook (`onTestFailed`)
  or into the thrown error.
- The Risks section ends with "a user `fn note` is refused" inside tests. That contradicts
  1.3 ("no existing program changes meaning"). Fix: resolve it in lowering (a call
  statement to `note` with no user `fn note` in scope becomes the note step), or keep
  the refusal and say in 1.3 that it is a breaking change.
- The issue also asks for "functions reachable only from tests". The deferral is fine,
  but say it in the issue comment.

### 6. #3449: rust skip reported as pass misses the acceptance
"the pass count does not include it" fails on rust under the design's own plan (an early
`return`, which cargo counts as passed). Fix: on rust, refuse conditional `skip` through
the named by-design skip, or have `run_rust` parse the `SKIP` stderr line into the count.
Also say where `skip` goes on a `prop test` (before or after the parameter list), and
what wasm "evaluate on the harness side" means.

### 7. #3462: mostly sound; small gaps
`with` is not an infix in pure expressions (grammar/revl.ebnf has it only in
load/fault/seam/grant forms), so `assert fails f(x) with "r"` parses. Points to cover:
a refusal raised while evaluating the call's arguments counts as "the call raised";
say so in the docs. Catch `Exception` only, as proposed. Selfhost port per finding 1
in lifecycle bodies.

### 8. #3495: sound; keep the message as pure as the condition
The parser redirect for `assert call ...` (parser.py about 8590-8605) covers only the
condition. `assert x == 1, call k.op()` in a lifecycle body should get the same
"hoist the call" refusal, not an unknown-name error. The go/rust/java "one line each"
claim is not verified.

### 9. #3508: fixture count
The design says "about 30 `emit.py` spawns". The issue says 18 at f8b49436e, and a config
comment says seven. Not re-measured. Quote the number counted on origin/main, or drop it.
The user-config plan is sound. Make sure the generated `revl_test_<pid>.test.ts` is
inside the user config's root and include.

### 10. Line numbers
`lifecycle_stmt` is at parser.py 8544 (not 8560), and `_reject_lifecycle_stmt_here` is
at 8514 (not 8512). Other cited lines checked are correct.

## Verdict per issue
- #3513: needs changes (findings 1, 2, 3)
- #3495: needs changes (findings 1, 8; minor)
- #3504: needs changes (finding 5)
- #3462: sound, apart from the selfhost port (findings 1, 7)
- #3461: needs changes (finding 4)
- #3449: needs changes (finding 6)
- #3450: needs changes (finding 1: "no selfhost port" is wrong)
- #3508: sound (finding 9 is a number fix)
