# Review: dx designs group 5 (examples, demos, benchmarks)

Reviewed against revl origin/main f529585c2 (2026-11-29), extracted with
`git archive` into a temporary directory, the
GitHub API, and revl-harness origin/main. Compiler runs used that extract with
PYTHONDONTWRITEBYTECODE=1.

Findings, most severe first.

## 1. #2707 slice 0: making the destructor `pure` by default breaks the importer's G8 rule (high)

Claim: the importer should emit every WIT destructor as `extern pure fn r_drop`.

Evidence: the importer's documented rule (`src/revl/import_wit.py:17-34`) is
"Every imported operation is `emission` unless something explicitly and
positively asserts otherwise", where the only assertions are `/// @revl:pure`
or `--pure <iface>.<func>`. The generated header repeats it. A WIT resource's
destructor runs in the other component, so a blanket `pure` is an unasserted
claim the importer makes for the user, and it takes the drop off the emission
fold and the audit. `sq_close` is a hand-written driver whose author read the
body. It is not precedent for an importer. I confirmed the mechanics: the
appended `Painter` is refused under G5 with the emission spelling and admitted
with `pure`. So the decision unblocks the example. It does not settle soundness.

Fix: keep `emission` as the default. Extend the existing assertion channels
to the destructor (`--pure descriptor.drop`, or `/// @revl:pure` on the
resource or a `drop` doc marker). With the assertion present, emit `extern pure
fn r_drop` and record it in the header as a human claim. The example's WIT
carries the marker. The issue's own constraint, "Destructor correctness stays a
trusted statement", points the same way. If the maintainer still wants
default-pure, get that decision on the issue first and say why G8 does not
apply.

## 2. #2277 step 2: the fork-per-arm runner already exists downstream (high, plan is stale)

Claim: "Fork-per-arm runner, downstream (M, harness). In tools/run_tests.py ...".

Evidence: revl-harness origin/main has `tools/fork_arm.py` (750 lines, "Fork-per-arm
runner for the harness gate's py compositions (issue #309)") and
`tools/test_fork_arm.py`. `tools/run_tests.py:1894-1899` runs it as its own job.
Commit 2a623fd5 (2026-11-10): "Nothing wires the forked arms into a gate result
yet". Sequential arms are #1666 and port collisions #1522.

Fix: restate step 2 as "wire tools/fork_arm.py into a gate result (harness #309)".
The size and scope then shrink. Also check the 8 to 11 hour figure against the
current gate (affected_targets.py now says 29 compositions per backend).

## 3. #2277 step 3: wrong hook point, and no rollback semantics (medium-high)

Claim: "The lease refusal from #3584 is the place in `_cut_over` to add it", and
"#3584 (2026-11-24)".

Evidence: #3584 is an issue. It was closed by PR #3698, merged 2026-11-27, which put the
check in `_plan_swap` ("refuses up front, before any teardown").
`src/revl/mcp/session.py:2694` calls `_plan_swap` before `_cut_over` at :2700. A residue or
boundary check has to run after `_dispose_all` (`_cut_over`, :2882), so the
#3698 spot cannot hold it. The design also leaves out what a refusal does after the predecessor
is already torn down. On main, `_cut_over` handles any post-teardown failure by
rebooting the predecessor, which re-runs its acquires. That reboot happens in the
very process the check just found dirty. The study's exit test 1 ("revl_call still
answers from the base generation") depends on that reboot.

Fix: put the seal between `_dispose_all` (:2882) and the successor load inside
`_cut_over`. Say that a refusal goes down the existing reboot path. State that the
answer is "refused, predecessor rebooted, process not proven clean". Fix the
PR number and date.

## 4. #2277 answer: the swap result already carries a residue field (medium)

Claim: no residue verdict on the swap path.

Evidence: `src/revl/mcp/session.py:2704-2709` (issue #3381) sets `said["compensationResidue"] =
_drain_driver_residue(driver)` after `_cut_over`, which reports the `NotReversed`
records of disposed frames. This is not an R4 teardown report or a process proof, but it is
a residue field at the swap boundary. The design and docs/swap.md text should
say what it does and does not cover. Step 3's `boundary` object should sit
next to it, not duplicate it. `_cut_over` itself (2861-3012) does contain no
`_teardown_report`, and that part of the claim holds. Minor: `_emit_module` is at
`src/revl/run.py:1981`, not 1553.

## 5. #2707 example layout contradicts its own drift test (medium)

Claim: `render_context.rvl` is "the import output, committed, with two
components appended" and `@py` bodies, plus "the committed .rvl matches a fresh
import (drift)".

Evidence: those two cannot both hold. The importer's default backend is `@wasm`
(`revl import wit --help`, the header text), so `@py` bodies need `--backend py`,
and any appended component breaks byte equality.

Fix: use two files. `render_context.rvl` is the pure import output (`--backend py`
plus the destructor assertion) and gets the drift check. A separate
`render_context_app.rvl` holds Painter and Viewer and the recording bodies,
compiled together with the first.

## 6. #2707 commands that do not exist or do not do what is shown (medium)

- `revl import wit ... --check`: there is no `--check` flag (`revl import wit --help`
  lists --backend, --pure, -o, --json-diagnostics, --trust-exported). Fix: use
  the pytest drift test, or add the flag as an explicit slice.
- `revl export wit /tmp/rc.json | diff - render-context.wit`: export takes `.rvl`
  sources, not IR JSON ("expected a top-level declaration, found '{'"), and needs
  `--service` or `--composition`. Even with the right arguments, the exported text
  is not byte-equal to the source WIT (55 diff lines on `resource.wit`; the export
  adds doc comments and `@revl:emission` markers). The existing round-trip test
  compares IR shapes (`tests/test_export_wit.py:155-167`). Fix: drop the text
  diff from the README and keep the shape comparison.

## 7. #2707 smaller factual errors (low)

- Alternatives section: "parser.py 3213 lists the four classes". There are five
  (`pure, acquire, emission, witnessed, local`), at `src/revl/parser.py:3649` on main. A
  `local` destructor also compiles as the undo (tested). The design should say why
  `local` is wrong: per `docs/syntax-2.0.md:777-830` it means a durable write,
  "not pure".
- The test assertion to flip is `tests/test_import_wit.py:149`, not line 13.
- `docs/import-wit.md:131` also spells `extern emission fn r_drop` and is not
  in the change list. Add it.
- `sq_close` is at `examples/model_store_sqlite.rvl:116` (sq_open 74), not 60-69.
- The removed-undo mutant: the grammar makes `undo` mandatory, so deleting it is
  only a parse error. A stronger mutant is a site undo that is not the declared
  inverse. I tested that one and it is refused with "must be the inverse
  `descriptor_new` declares" (issue #1859). Assert both.
- Verified correct: importer emits `extern emission fn {snake}_drop` at
  `src/revl/import_wit.py:914`, docstring at 45-48, header note at 766; the G5
  message text; the PR #2783 "not in this pass" note; export_wit does not read
  the destructor class, so exported WIT is identical before and after the flip (tested).

## 8. #2691: landed in substance, but the issue is still open (low)

Verified: PR #2783 merged 2026-10-22 with `demo/escape/{README.md,programs.py,
run_demo.py}`, Makefile, `tests/test_escape_demo_2691.py`,
`g4_emission_widens_declared_capability.rvl`, and reports "25 checks, exit 0" and
"5 passed". The PR says "Part of #2691", so the issue did not auto-close. Not
verified: the contents of the three scenarios on main (I did not read
demo/escape/programs.py). Fix: before closing, run `make demo-escape` on a clean
main checkout, then close with a pointer to PR #2783.

## 9. #2703 (low)

Verified: PR #2952 merged 2026-10-25, "Part of #2703", files and test list as
described. Its "What remains" list matches the design's slices 2 to 4, plus the
create route and README. Not verified: `tools/affected_tests.py` mapping of
`examples/app/**`, the `HttpComposedServer` stub path, `revl audit --json`
carrying route tables, and the "drift gates CI already runs" location for
`tools/app_audit.py --check`. Pin each to a file:line before slicing. Slice 2
needs both `NoteStore` and `OwnedNoteStore` from sqlite, so it probably touches
`private_notes.rvl`'s provider too. Say so.

## 10. #2755 (not verified)

I did not check `bench/run.py`, `bench/rescore.py`, `bench/demand.py`,
`diagnostics.classify` or `revl scaffold`. Two design points to check against
the issue: (a) acceptance says `run.py` runs the new specs "with no code change",
but the design adds a prompt-variant entry to the `prompts` lookup in `run.py`
(~99-112) and a second mock shape in `run_mock`. Both are code changes to
`run.py`. Either drop the scaffold variant from slice 1 or say on the issue that
the acceptance item is relaxed. (b) `DECLARATION_CODES` includes G9 in step 2
but the reader table header lists G1/G4/G5/G8. Make them agree.

## Verdicts

- #2691: sound (close after one clean `make demo-escape`).
- #2703: sound, pending the unverified citations in finding 9.
- #2707: needs changes (findings 1, 5, 6, 7).
- #2755: needs changes (the "no code change" conflict; rest not verified).
- #2277: needs changes (findings 2, 3, 4; the "not sound today" answer itself holds).
