# dx designs, group 5: examples, demos and benchmarks

Issues: #2691 (escape demo), #2703 (web app: authorization, driver, audit),
#2707 (WIT resource whose destructor is the undo), #2755 (benchmark for
declaration soundness), #2277 (can a swap produce differential evidence).

Read against revl origin/main f529585c2 (2026-11-29) and revl-harness
origin/main of the same day. Compiler runs used that tree with bytecode
writing off. Every path below is a real file unless marked "new". An
independent review of the first draft is in `5-examples-and-bench.review.md`;
each finding is answered in place below.

## 0. Shared decisions

**One example app for #2691, #2707 and #2703? No.** They answer three different
readers with three different toolchains:

- #2691 is a compiler-only demo for a security reader. It already exists on
  main as `demo/escape/` (see section 1); nothing is left to share.
- #2703 is `examples/app/`, a web service for an application developer, and
  its runtime half needs cordis-py.
- #2707 is a Component Model bridge example for a Rust or wasm reader, and it
  needs a decision about how the importer classifies a destructor before any
  example can compile.

Forcing them into one tree would make each one carry the others' toolchain and
skip conditions. What they do share, and should share deliberately:

1. **The demo runner shape.** `demo/legacy_enterprise/run_demo.py` and
   `demo/escape/run_demo.py` (main) both carry the same `_revl`, `_step`,
   `_artifact`, `_check` plumbing: real CLI through `python -P -m revl`,
   `src/` on PYTHONPATH, temp dir, exit nonzero on the first failed check, a
   `--verbose` flag, and a thin pytest wrapper that never skips. Any new demo
   or example script (#2703 slice 3, #2707) copies that shape. A shared
   `demo/_runner.py` is optional and not worth a refactor PR on its own; do it
   if a third copy appears.
2. **The "what this does not show" section.** Each README ends with the list
   of claims the example does not earn and the issue that owns each one. The
   flagship and escape READMEs already do this; #2703 and #2707 must.
3. **`revl audit` as the common proof surface.** The escape demo ends each
   scenario with an audit line; #2703 slice 3 is an audit view per route;
   #2707's teardown test reads the same IR the audit reads. Nothing new is
   needed in the compiler for any of the three to print it.
4. **CI through the root suite, not a new job.** Everything compiler-only is
   carried by `pytest tests/` (the `test_flagship_demo_525.py` and
   `test_escape_demo_2691.py` pattern). Runtime halves use the existing
   `needs_cordis` skip and run in the `frontend-cordis` job. Anything Rust or
   wasm uses the existing gate-wasm job in `.github/workflows/ci.yml`
   (~1684-1730: wasm32 target, wasm-tools, wasmtime). No new workflow.
5. **Two of the five are smaller than filed.** #2691 is done. #2703 slice 1
   landed in PR #2952. #2277 has a full design study in its own comments,
   and the question in its title can be answered now.

## 1. #2691: untrusted component refused, explained, repaired

**Problem.** No single runnable script showed an untrusted component being
refused, the compiler's explanation, and the smallest repair.

**State on main: landed.** PR #2783 (merged 2026-10-22, "Part of #2691") added
`demo/escape/{README.md,programs.py,run_demo.py}`, the Makefile target
`demo-escape`, `tests/test_escape_demo_2691.py` (five tests, never skips) and
the missing rejection example
`examples/rejections/g4_emission_widens_declared_capability.rvl`. The three
scenarios match the issue: a read-only declaration whose body writes (G4), an
`Untrusted[Str]` into a `Trusted[Str]` shell sink (G9, pinned to
`g9_service_return_launders_taint.rvl`), and a `Secret[Str]` to a log
(G-SECRET-FLOW, pinned to `gsecret_service_return_discloses.rvl`). Each step
asserts the refusal code and the compiler's fix line, applies the repair,
asserts admission, and runs `revl audit` to name the permitted crossing. The
README links each scenario to its guarantee and rejection example and has the
"does not show" section. The PR reports 25 checks, exit 0.

**Delta against the acceptance list.** None I can find. The issue's second
scenario offered "a capability argument or a shell sink"; the demo takes the
shell sink. The capability-argument variant (`_sink_kind_for` in
`src/revl/taint.py` returns "a capability name" for a `cap`-scoped sink) is a
one-scenario addition if anyone wants it, not a blocker.

**Recommendation.** Run `make demo-escape` once on a clean main checkout
(the PR said "Part of #2691", so the issue did not auto-close and nobody has
re-run it since), then close #2691 referencing PR #2783. Optionally note the
capability-name sink as a follow-up scenario in `demo/escape/README.md`.

Size: done (S if the fourth scenario is wanted).

Review response (finding 8): agreed; the clean-checkout run is the one step
before closing. The scenario contents on main were read from the README and
the PR body, not from `demo/escape/programs.py`; the pytest wrapper asserts
each scenario is refused then admitted, so the run covers it.

## 2. #2703: the example web app, authorization, a driver, an audit view

**Problem.** `examples/app/notes.rvl` is the only complete revl web service
and it shows none of the properties a reader comes for: capability-gated
routes, a real persistence driver, an audit a reviewer can read.

**State on main.** Slice 1 landed in PR #2952 (2026-10-25):
`examples/app/private_notes.rvl` adds `PrivateNotesApi` over an
`OwnedNoteStore` whose verbs take a `Principal`, so every handler must call
`Auth.validate` (`stdlib/auth.rvl`). `tests/test_app_private_notes_2703.py`
admits the shipped file, removes the validate step from the get and list
routes and asserts the admission refusal, refuses a fabricated principal,
keeps `notes.rvl` as the public control, and (runtime, skipped without
cordis) proves owner served, other owner 404 with the same body as an absent
id, list scoped to the caller, no credential 401. Two limits are recorded in
the file header: the owner is read through a py-only `@py` extern
`subject_of` because `stdlib/auth.rvl` has no accessor (#2951, open), and the
create route cannot sit behind the principal because `emit` is not allowed
inside a match arm. There is still no `examples/app/README.md`.

### What the reader sees when the remaining slices land

```
examples/app/
  README.md            what it demonstrates, what it does not, how to run
  notes.rvl            public routes, memory driver (the control, unchanged)
  private_notes.rvl    authorized routes (slice 1, landed)
  notes_sqlite.rvl     the same NoteStore and OwnedNoteStore from sqlite (slice 2, new)
  AUDIT.md             generated: routes -> capabilities (slice 3, new)
  frontend/            the generated TypeScript client and the Vue console
```

Commands and output:

```
$ pytest tests/test_app_notes_725.py tests/test_app_private_notes_2703.py \
         tests/test_app_notes_sqlite_2703.py -q
$ revl audit examples/app/notes.rvl examples/app/private_notes.rvl stdlib/auth.rvl
component NotesHttp ... boundary: emissions: store.create [store] ...
component PrivateNotesHttp ... requires: auth, owned ... capabilities: ...
$ python3 tools/app_audit.py --check      # AUDIT.md is byte-identical to a fresh render
$ revl dev examples/app/notes.rvl         # one command, app plus Vite (already exists)
```

### Implementation plan, one PR per slice

**Slice 2, persistence.** New `examples/app/notes_sqlite.rvl` modelled on
`examples/model_store_sqlite.rvl` (PR #3175 completed its CRUD surface):
`extern acquire fn sq_open() -> Conn undo sq_close(result)` with `@py`
bodies over the stdlib `sqlite3` `:memory:` connection, every SQL string
inside the driver's extern bodies, `create` an `effect ... undo` DELETE. It
provides the same `NoteStore` (and `OwnedNoteStore`) service bytes as the
memory drivers; the composition picks the driver by which component it
loads. Two sqlite components, `SqliteStore` providing `store: NoteStore` and
`OwnedSqliteStore` providing `store: OwnedNoteStore`, since
`private_notes.rvl:82` has its own memory provider `OwnedMemoryStore` and the
authorized routes need a second driver too. `private_notes.rvl` is otherwise
untouched; the test composes it with the sqlite file instead of relying on
its in-file provider, which means the two memory providers and the two sqlite
providers must not be loaded in one document (G2, one provider per key).
New `tests/test_app_notes_sqlite_2703.py` parametrizes the existing
HTTP-routing assertions from `tests/test_app_notes_725.py` (the runtime-free
stub path: `HttpComposedServer` imported at line 56 and built over a stub
session at line 346) and the `needs_cordis` lifecycle test over
`{MemoryStore, SqliteStore}`, so the acceptance "the app's test suite runs
against the memory and SQLite drivers with the same assertions" is one
parametrize line, not a second suite. Also assert the model and service
declarations are byte-identical across the two driver files the way
`tests/test_model_store_sqlite_752.py::test_the_model_and_store_service_are_byte_identical_across_drivers`
does. The frontend client is unchanged: it talks to routes, not drivers.

**Slice 3, audit view.** `revl audit` already prints per-component boundaries
(`emissions: store.create [store] ... capabilities: store`) and the IR
carries the route table (`test_app_compiles_with_a_derived_route_table`).
The view the issue asks for is routes to capabilities. Smallest honest shape:
a new `tools/app_audit.py` that compiles the three roots, joins each `route`
to its handler's component boundary from the same IR `revl audit --json`
reads, and renders `examples/app/AUDIT.md` with a `--check` mode that
byte-compares, the convention `tools/docgen.py --check` already uses. Add the
check to the drift gates CI already runs. Do not add a new CLI flag until the
rendering has settled in the tool; if it does, `revl audit --routes` is the
follow-up.

**Slice 4, dev and deploy.** `revl dev` exists and is tested
(`test_dev_runs_the_app_and_its_vite_frontend_under_one_command`), and
`src/revl/deploy.py` exists. Slice 4 is README text only: the one dev
command and the two deploy steps, no new command.

**README.** `examples/app/README.md` listing: demonstrates typed routes, the
admission refusal when the authorization step is removed, a driver swap with
no model or handler change, the audit per route; does not demonstrate the ts
binding of `Auth` (item 457 slice 3), a create route behind a principal
(emit in a match arm), a first-party principal accessor (#2951), asset
provenance or live audit panels.

### CI

All compiler-side assertions run in the root `pytest tests/` job on every PR.
Runtime assertions carry `needs_cordis` and run in the `frontend-cordis` job.
`tools/app_audit.py --check` joins the existing drift gates. The affected-test
selector (`tools/affected_tests.py`) already maps `examples/app/**` to the
tests that name it.

### Open questions and risks

- The owner read via `subject_of` is py-only and refused under the
  untrusted-author profile; the sqlite driver is also `@py`. The example
  therefore demonstrates its runtime claims on one tier. Say so in the
  README; do not wait for #2951.
- A `create` route behind a principal needs `emit` inside a match arm or a
  pure helper that unwraps first. If the language does not allow it, the
  README states the gap and the authorized surface stays read-only.
- Slice 3's route-to-capability join depends on IR shape; pin it with a test
  that reads the committed `AUDIT.md` against the IR rather than against
  prose.

Size: slice 2 M, slice 3 M, slice 4 plus README S. Depends on nothing open;
#2951 would simplify but is not required.

## 3. #2707: a WIT resource whose destructor is the revl undo

**Problem.** The bridge doc explains the resource mapping in the abstract
(`docs/wit-bridge.md` 134-168). There is no worked example of compute behind a
resource whose destructor is the undo, and the destructor failure modes are
not discussed.

**A blocker, verified.** Importing `tests/fixtures/wit/resource.wit` yields
`extern acquire fn descriptor_new(path: Str) -> Descriptor undo
descriptor_drop(result)` and `extern emission fn descriptor_drop(self:
Descriptor)` (`src/revl/import_wit.py` ~907-913). The generated file
compiles because nothing in it calls the acquire. The moment a component
does, `let ctx = effect descriptor_new("gpu0") undo descriptor_drop(ctx)`,
the compiler refuses:

```
the `undo` of this bracket calls `descriptor_drop`, which is an emission -
a bracket inverse runs in teardown and may not cross a boundary (G5)
```

I reproduced this with a two-component composition appended to the imported
source. PR #2783's "not in this pass" note says the same. So the example the
issue asks for cannot be written until the destructor's classification is
decided. `docs/design/teardown-contract.md` (table at 44-58) is explicit: a
bracket inverse "may emit in teardown: no (G5)", it is a host-local release.
The hand-written sqlite driver already follows that rule:
`extern pure fn sq_close(conn: Conn)` is the undo of `sq_open`
(`examples/model_store_sqlite.rvl` 60-69).

**Decision (slice 0, prerequisite).** The importer emits a WIT destructor as
the host-local release the teardown contract demands: `extern pure fn
r_drop(self: R)`, with a generated comment saying it is the WIT destructor
and is trusted, not verified. Rationale: a destructor releases a handle the
same process acquired; it is the exact shape `sq_close` has today, and it is
the only shape G5 admits in an undo slot. Changes:

- `src/revl/import_wit.py` ~913: `extern emission fn {snake}_drop` becomes
  `extern pure fn {snake}_drop`; update the module docstring at 45-48 and the
  header note at ~764.
- `tests/test_import_wit.py::test_resource_maps_to_the_acquire_returned_handle_model`
  line 13 asserts the `emission` spelling; flip it, and add the test that was
  missing: a component that acquires the imported resource compiles.
- `src/revl/export_wit.py` keys the destructor off the acquire's `undo` name
  (~180-209), not off its class, so the round trip is unchanged; add one
  assertion that the exported `resource` block is identical before and after.
- `docs/wit-bridge.md` table row at 134: replace `extern emission fn r_drop`
  with `extern pure fn r_drop`, and say why.

Alternative considered: a new `release` extern class. More honest in name,
but it touches the parser (`parser.py` 3213 lists the four classes), the
lowerers, the self-host checker and every tier; not justified by one
importer. If the project later wants a named release class, the importer
flips a word.

### What the reader sees

```
examples/wit/
  README.md                what it shows, how to run, what it does not show
  render-context.wit       resource render-context { constructor(w, h); draw: func(...) -> u32; }
  render_context.rvl       `revl import wit` output, committed, plus Painter and Viewer components
  rust/
    Cargo.toml             no dependencies
    src/lib.rs             a RenderContext with new, draw, Drop; a static log of events
    tests/order.rs         asserts the Drop log order for two contexts
```

```
$ revl import wit examples/wit/render-context.wit --check   # committed source is current
$ revl compile examples/wit/render_context.rvl -o /tmp/rc.json
$ revl export wit /tmp/rc.json | diff - examples/wit/render-context.wit   # round trip
$ pytest tests/test_wit_render_context_2707.py -q
$ cargo test --manifest-path examples/wit/rust/Cargo.toml                 # the Rust side
```

### Implementation plan (after slice 0)

1. `examples/wit/render-context.wit`: one resource, a constructor, one
   emission method `draw`, one `@revl:pure` query `size`, no free functions.
2. `examples/wit/render_context.rvl`: the import output, committed, with two
   components appended, `Painter` and `Viewer`, each acquiring its own
   `render_context_new(...)` with `undo render_context_drop(ctx)`, `Viewer`
   requiring `Painter`. The extern bodies stay the importer's stubs plus `@py`
   bodies that record `new`/`drop` into a module-level list, so the py
   lifecycle driver can observe order.
3. `tests/test_wit_render_context_2707.py`:
   - import, compile, export, compare (the `test_import_export_round_trip_is_stable`
     shape in `tests/test_export_wit.py` 155);
   - the committed `.rvl` matches a fresh import (drift);
   - teardown order: compile the two-component composition, read the IR's
     derived LIFO teardown order (G7, the same source `revl why` and the E3
     demo use) and assert `Viewer` releases before `Painter`; on the runtime
     (`needs_cordis`) load, unload and assert the `@py` log reads
     `new P, new V, drop V, drop P` with no residue, the
     `tests/test_lifecycle_abort.py` shape;
   - removing the `undo` is refused: the grammar makes `undo` mandatory
     (`parser.py` 16, "G4: undo is not optional"), so write the mutant as a
     string edit and assert the refusal.
4. `examples/wit/rust/`: a dependency-free crate whose `RenderContext`
   implements `Drop` and pushes to a static event log; `tests/order.rs`
   creates two contexts and asserts reverse drop order. This is the "plain
   Rust crate with no GPU dependency". It is the reference implementation of
   the WIT, not yet linked to the revl side.
5. `docs/wit-bridge.md`: a new "Destructor failure" section stating, in those
   words, that a destructor is trusted, not verified: revl proves it is
   called at the right point in LIFO order and nothing else; a destructor
   that panics is a `bracket-fault` on the host side (teardown contract,
   "may fail: no, G5-infallible by contract") and revl cannot see it; an
   asynchronously dropped resource is outside the mapping because a bracket
   inverse is synchronous.

### CI

Compiler-side tests run in the root suite. The runtime order test skips
without cordis and runs in `frontend-cordis`. The Rust crate runs under the
existing `pytest backends/rust/ -q` step's job or the gate-wasm job (both
provision cargo, `ci.yml` ~1646-1680, ~1697); add one `cargo test` line
there, offline (no dependencies). A drift test asserts the committed `.rvl`
equals a fresh import so the example cannot rot when the importer changes.

### Open questions and risks

- **Linking revl to the Rust crate for real** is not in this slice. The wasm
  tier emits a WASI P2 component from revl (`backends/wasm/canonical.py`) but
  I found no composition or import linking of a foreign component, and the
  rust tier's `cargo_toml()` (`backends/rust/emit.py` 10164) has a fixed
  dependency list. The README says the two sides share the WIT file and are
  proven separately; cross-boundary execution is a follow-up with its own
  issue. The example then claims exactly what the bridge claims, as the
  constraint requires.
- The classification decision in slice 0 changes importer output; any
  downstream project that committed imported sources will see a one-word
  diff. Note it in CHANGELOG.
- G7 order is a derived property; make sure the test reads the derived order
  from the IR, not a hand-written list.

Size: slice 0 S, example plus tests M, Rust crate S, doc S. Depends on slice 0.

## 4. #2755: can the benchmark see declaration soundness?

**Problem.** `bench/run.py` measures compile rate and iterations-to-green for
30 single-component specs. A missing undo, an undeclared effect or an
over-wide capability is counted as "a failure" alongside a typo.

**What exists that the design can reuse.**
`src/revl/diagnostics.py::classify` already returns `code` and `category`
for every refusal (G1 binding, G4 capability/acquire/witnessed, G5, G8
boundary, G9, T1 type-mismatch, SYNTAX parse). `bench/rescore.py::score_one`
records exactly that per attempt, and `render` prints a failure taxonomy
table by `(code, category)`. `bench/demand.py::classify_demand` sub-classifies
below that. `bench/run.py` on main also applies the compiler's verified edits
between attempts (`--no-autofix` turns it off), and `bench/compare_runs.py`
plus `compare_sweep.py` exist for repeated runs (#2611). `revl scaffold`
(`src/revl/scaffold.py`, `docs/scaffold.md`) emits a holed skeleton with the
acquire/undo pairing and capability bounds already in place, which is the
"scaffold output" the issue wants the model to fill.

### What the reader sees

```
$ python3 bench/run.py --runner mock --specs 31-web-handler,32-pipeline,33-game-loop,34-build --variants v2
$ python3 bench/rescore.py --run mock-declarations
| spec            | admitted | mean retries | declaration refusals (G1/G4/G5/G8) | other |
|-----------------|----------|--------------|------------------------------------|-------|
| 31-web-handler  | 1/1      | 1.0          | 1  (G4 capability)                 | 0     |
...
```

The mock run's deliberately wrong attempt shows under the declaration column;
that is the acceptance check.

### Implementation plan

1. **Specs.** Append four specs to `bench/specs.json` as a family
   `"family": "program"` (a new optional key; `run.py` ignores unknown keys):
   `31-web-handler` (a `route`d service over `stdlib/http.rvl` with a store
   requirement and an `emission[store]` create), `32-pipeline` (read from a
   source capability, transform, write to a sink capability, with undo on
   the write), `33-game-loop` (a timer-driven tick, `stdlib` timer idiom,
   state in a `Map` with undo), `34-build-system` (fs read, fs write, shell
   run with `Untrusted` inputs, so a G9 declaration is in play). Each brief
   says the capabilities and resources it may reach, so the declaration
   failures are decidable. Each spec also carries a `scaffold` field: the
   `revl scaffold` argument list that produces its skeleton, and the v2
   prompt for this family includes the skeleton (`prompts/v2scaffold.md`,
   concatenated like `v2host.md`). `run.py` runs them with no code change,
   as the acceptance requires; the variant addition is a prompt file plus one
   entry in the `prompts` lookup (`run.py` ~99-112).
2. **Declaration column.** In `bench/rescore.py::render`, add a family
   bucket beside the taxonomy: `DECLARATION_CODES = {"G1", "G4", "G5", "G8",
   "G9"}` with categories `binding`, `capability`, `acquire`, `witnessed`,
   `deferred`, `boundary`; everything else is "other". Report, per spec,
   admission rate, mean retries (`green_at` already recorded on the summary
   row), and the count of declaration refusals across attempts. Also read
   the `autofixed` edits on the attempt row so a declaration fixed by the
   compiler's own edit is reported as such, not as a model success. The
   mapping lives in one constant in `bench/rescore.py` and is imported by
   `demand.py`, so the two cannot drift.
3. **Mock.** `bench/run.py::run_mock` attempt 1 is a G1 undeclared access.
   Add a second mock shape for the `program` family: an `emission[db]`
   declaration whose body emits through `bus` (the
   `g4_capability_not_declared.rvl` shape), so the mock run lands one row in
   the declaration column. Attempt 2 stays the minimal valid file.
4. **Report.** `bench/results/declarations-<model>/summary.md` with repeated
   runs (K reps, `compare_runs.py`), failures listed before passes, the
   compiler sha and the model pin from `bench/model_pin.py`. Published with
   the pinned local model the bench already uses; the constraint that single
   runs are not comparable is met by publishing the K-rep table only.
5. **Test.** New `tests/test_bench_declarations_2755.py`: the four specs
   exist and compile their `services` block; the mock run over the family
   produces a declaration-column count of at least one; a hand-written
   attempt with a missing undo classifies as G4; `rescore.render` on a
   fixture `results.jsonl` prints the column. No model, no network, the
   `tests/test_demand_ranking.py` shape.

### CI

The test above runs in the root suite. `tests/test_framework_bench.py` and
`test_bench_compiler_reload_keeps_one_revl.py` already guard `run.py`'s
loading; the new test guards the column. The published table is data under
`bench/results/`, regenerated by hand like the other result files, with its
reproduce line in the header as `rescore.render` already writes.

### Open questions and risks

- The v2 prompt (`bench/prompts/v2.md`) may not teach `route`, timers or
  `Untrusted`; four program specs need those. Check the prompt's coverage
  before writing briefs, or the family measures prompt gaps instead of
  declaration skill. The scaffold variant is the mitigation: the skeleton
  shows the forms.
- A game loop and a build system are not single `.rvl` files in the current
  bench shape; keep each spec one file with two or three components, which
  `compile_source` accepts.
- Declaration codes are the compiler's; if a refusal is miscoded, the column
  is wrong. The acceptance mock covers G4 only; add G1 and G8 fixtures to the
  test.

Size: M. Depends on nothing open; benefits from #2611's repeated-run tooling,
which exists on main.

## 5. #2277: can a swap produce differential evidence?

**The question.** Downstream, every merge gate is a cold compile and boot per
composition because the evidence standard is a named test that fails at base
and passes at head. The swap machinery exists; can a same-process N to N+1
run be admissible evidence, and if not, where is that written down?

### Answer, with evidence

**Today, no, and the gap is unchanged on main.** The design study in the
issue's second comment (pinned to fdaf2c3, 2026-10-11) found that
`Session._cut_over` disposes the predecessor and loads the successor with no
teardown report between. On main today `_cut_over` (`src/revl/mcp/session.py`
~2861) still calls `driver._dispose_all(self.ir)` (~2882) and the 140 lines
that follow contain no `_teardown_report`, no boundary digest and no residue
verdict. What did land since is #3584 (2026-11-24), which refuses a
lease-holding successor's swap before teardown: a refusal gate at the swap
boundary now exists as a hook point, but it checks leases, not residue.
`docs/swap.md` on main (238 lines) describes the drain and residue proof of
the cross-process `revl swap` and lists its refusals; it says nothing about
same-process differential evidence, so a downstream reader still finds an
invitation and no answer.

The soundness argument in the study holds: the emitted module is fresh per
generation (`run.py` 1553 `_emit_module`), but `backends/python/runtime.py`
holds process-global registers that the generation boundary does not reset,
cordis caches are shared per driver, and any composition reaching the host
through a bare `@py` body has an unenumerable footprint. The language can
state that an undo exists (G4) and that LIFO order holds (G7); it cannot yet
state that the process after N equals the process before N.

**Downstream state, also evidence.** The harness now has
`tools/affected_targets.py` (H30): a conservative-superset selector copied
from revl's `tools/affected_tests.py`, with `--run`. Its own docstring says
`--affected / --only IS THE INNER LOOP, NEVER THE GATE`, and it describes the
full gate as "minutes of wall clock" per lane. The 8 to 11.5 hour figure in
the issue is the serial full gate under a machine-wide lock; the two numbers
are not in conflict, they describe the gate and the inner loop. The first
recommended step of the study (affected selection) therefore exists
downstream but is deliberately not allowed to replace the gate.

### Concrete plan

Order follows the study, adjusted for what has landed.

1. **Write the answer down (S, revl, now).** A new section in `docs/swap.md`,
   "Same-process differential evidence", stating: a swap disposes the
   predecessor and today attaches no proof that the predecessor's residue
   cannot reach the successor; a same-process A/B is therefore not admissible
   evidence; the list of channels (runtime registers, cordis caches, threads,
   env, unwitnessed host reach) and which of them revl can enumerate; and the
   refusal names the eventual verb will use (`RESIDUE_LEFT`, `UNVERIFIED`,
   `HOST_RESOURCE_UNPAIRED`, `ESCROW_OPEN`, `TICKET_OPEN`, `UNSCOPED_EXTERN`,
   `REGISTER_DRIFT`, `THREAD_LEFT`, `ENV_DRIFT`, `FS_UNWITNESSED`,
   `TIER_UNSUPPORTED`). This alone closes the question as asked; the issue
   says a written "not sound today" is a useful answer.
2. **Fork-per-arm runner, downstream (M, harness).** In
   `tools/run_tests.py`, import cordis and the runtime, compile and emit each
   composition once, then fork a child per arm before the `Context()` is
   built. Both arms start from byte-identical parent memory and the child is
   discarded, so every channel in the study is closed by the kernel instead
   of by an enumeration revl must keep complete. Measure the gate before and
   after; this is where the 8 hours go, and it needs no language change. A
   fork-safe import order (no threads before fork) is the one constraint.
3. **Proof obligation at the swap boundary, revl (M).** `revl_swap {...,
   proveBoundary: true}`: after `_dispose_all`, take `_teardown_report` plus
   a boundary snapshot (digest of the enumerated runtime registers, thread
   and task delta, `os.environ` delta, `sys.modules` keys outside the
   generation namespace, open fds), refuse on any drift with the names
   above, and carry `boundary: {noResidue, checks}` on the swap result. The
   seven exit tests in the study's section 4 are the slice's tests, filed as
   `tests/test_swap_boundary_2277.py`. Production hot-swap wants this
   regardless of the differential question. The lease refusal from #3584 is
   the place in `_cut_over` to add it.
4. **`revl test --differential BASE HEAD` on py only (L, revl, later).**
   Only after 3, and only behind its refusals. Output stays a named test
   that fails at base and passes at head, with the proof object attached; a
   downstream gate treats `admissible: false` as not measured, never as a
   pass.

### CI

Step 1 is docs; `tools/docgen.py --check` style drift is not needed for
prose. Step 3's tests run in the root suite (session tests do today). Step 2
is downstream CI. Step 4 is gated by step 3's refusal tests, which must each
fail on today's main.

### Open questions and risks

- Whether the harness gate is still 8 to 11 hours: measure before step 2.
  If affected selection plus the lock are the real cost, the fork runner's
  payoff is boot time only.
- A boundary snapshot is only as complete as its enumerated register set; a
  register added later is a hole until enumerated. Pin the set with a test
  that scans `backends/python/runtime.py` for module-level mutable names and
  fails on an unlisted one, the `_SURVIVES_A_FAILED_LOAD` ratchet shape.
- Compositions reaching the filesystem or network through bare `@py` bodies
  will refuse `UNSCOPED_EXTERN` under step 4; that is most downstream
  compositions. Step 4 may never pay for itself downstream, which is another
  reason to do step 2 first.

Size: step 1 S, step 2 M (downstream), step 3 M, step 4 L. Step 4 depends on
3; nothing else depends on anything open.

## 6. Suggested landing order

1. **#2691: close.** Landed in PR #2783; no code.
2. **#2277 step 1**, the `docs/swap.md` section. Smallest change with the
   largest downstream effect: it answers the question the issue was opened
   for. Steps 2 to 4 proceed on their own schedule; step 2 is downstream.
3. **#2707 slice 0**, the destructor classification in the importer. One
   word plus tests and a doc row, and it unblocks the example.
4. **#2703 slice 2** (sqlite driver), then slice 3 (audit view), then the
   README with slice 4's text. Each a separate PR as the issue asks.
5. **#2707 example**, tests and the Rust crate, then the destructor-failure
   section of the bridge doc.
6. **#2755**, specs, column, mock, test, then the published K-rep table.
   Last because it is the only one that needs a model run to deliver its
   headline artifact, and because its prompt-coverage risk should be checked
   against the v2 prompt first.
7. **#2277 step 3**, the swap-boundary proof, when there is room for an M slice;
   step 4 only after step 3 and after the downstream gate has been measured.
