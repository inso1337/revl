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
  needs the importer to classify a destructor so that it can be an undo
  (decision-2707-wit-destructor.md, option C) before any example can compile.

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
`examples/app/private_notes.rvl:82` has its own memory provider `OwnedMemoryStore` and the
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
(`emissions: store.create [store] ... capabilities: store`); its `--json`
document has the keys `manifest`, `boundary`, `externs`, `distributability`,
`capability_registers`, `recovery_surface`, `cardinality`, and no routes. The
route table lives in the compiled IR, on each service method:
`ir["services"]["NotesApi"]["methods"][op]["route"]` with `method`, `path`
and `bind` (read that way by
`tests/test_app_notes_725.py::test_app_compiles_with_a_derived_route_table`,
lines 226-245; written by `src/revl/lower.py:8717`). The view the issue asks
for is routes to capabilities. Smallest honest shape: a new
`tools/app_audit.py` that `compile_files` the three roots, takes each routed
method, finds the component that provides that service, and joins it to that
component's entry in `revl audit --json`'s `boundary`, then renders
`examples/app/AUDIT.md` with a `--check` mode that byte-compares, the
convention `tools/docgen.py --check` uses. The check joins the drift gates CI
already runs at `.github/workflows/ci.yml:876-888` (`corpus_provenance.py
--check`, `docgen.py --check`). Do not add a new CLI flag until the rendering
has settled in the tool; if it does, `revl audit --routes` is the follow-up.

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
`tools/app_audit.py --check` joins the drift gates at `ci.yml:876-888`. The
affected-test selector sends any change under `examples/` to the FULL gate
(`tools/affected_tests.py:1666`, "reference IR / example ... changed ->
full"), so a change to the example never runs a narrowed selection.

Review response (finding 9): every citation the review could not verify is now
pinned above: the stub path (`tests/test_app_notes_725.py:56` and `:346`), the route
table (IR service methods, not `revl audit --json`, which was wrong in the
first draft), the drift gates (`ci.yml:876-888`), the selector rule
(`tools/affected_tests.py:1666`, FULL rather than "the tests that name it", also
corrected), and the second sqlite provider for `OwnedNoteStore` that slice 2
needs beside `examples/app/private_notes.rvl:82`.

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
Descriptor)` (`src/revl/import_wit.py:914`; the rule in the docstring at
45-48 and the generated header note at 766). The generated file compiles
because nothing in it calls the acquire. The moment a component does,
`let ctx = effect descriptor_new("gpu0") undo descriptor_drop(ctx)`, the
compiler refuses:

```
the `undo` of this bracket calls `descriptor_drop`, which is an emission -
a bracket inverse runs in teardown and may not cross a boundary (G5)
```

I reproduced this with a two-component composition appended to the imported
source. PR #2783's "not in this pass" note says the same. So the example the
issue asks for cannot be written until the destructor's classification is
decided. `docs/design/teardown-contract.md` (table at 44-58) is explicit: a
bracket inverse "may emit in teardown: no (G5)", it is a host-local release.
The hand-written sqlite driver follows that rule because its author read the
body: `extern pure fn sq_close(conn: Conn)` (`examples/model_store_sqlite.rvl:116`)
is the undo of `sq_open` (`:74`).

**Slice 0, prerequisite: how the importer classifies a destructor.** The
recommended answer is option C of
[decision-2707-wit-destructor.md](decision-2707-wit-destructor.md): the
importer emits the destructor as an `acquire` extern with a terminal no-op
undo, the stdlib's own spelling for a release that mutates host state
(`stdlib/socket.rvl:118-123`, `stdlib/channel.rvl:100-104`, the `fs.rvl`
restores at `:263-333`, with the reasoning at `stdlib/fs.rvl:241-262`). For the
`resource.wit` fixture the importer's output becomes (shown with
`--backend py`; the default backend is wasm and both bodies follow
`self.backend`):

```revl
extern acquire fn descriptor_drop(self: Descriptor) -> Unit undo descriptor_settled()
  = @py { # drop the WIT resource descriptor here }
extern pure fn descriptor_settled() -> Unit = @py { return None }
```

Why C, in the decision's terms. A destructor is not an operation a consumer
calls at will; it is one half of the bracket the importer already builds, and
the constructor is already emitted `acquire` without any assertion
(`src/revl/import_wit.py:907`). Classifying the release `acquire` claims no more about
foreign code than that, and strictly less than `pure` would. It also fences:
with `pure` or `local`, a plain `fn leak(d: Descriptor) -> Unit =
descriptor_drop(d)` compiles beside the acquiring component, because the O1
double-close check (`src/revl/lower.py:13854`) covers activation and provide bodies,
not plain `fn` bodies; with `acquire` that fn is refused ("`acquire` extern
`descriptor_drop` cannot be called in the body of fn `leak`; its declared
`undo` teardown would be dropped (G4)"), a bare `effect descriptor_drop(ctx)`
in an activation body is refused by the no-site-undo rule, and once a site
undo is written O1 refuses it as a double close. So the destructor can run in
exactly one place, as the acquiring binding's own undo, which is the WIT
contract. `emission`, what the importer emits today, is unusable as an undo
under G5. The destructor's body stays trusted, not verified, which is the
issue's constraint and what `docs/wit-bridge.md:164-168` already says. No WIT
marker and no import flag is involved, so the example's WIT carries nothing
extra and the drift test compares against a plain import.

Changes (the decision file's list, pinned here):

- `src/revl/import_wit.py:914`: emit the two externs above. The `_settled`
  name takes the resource's snake name so two imported files compiled
  together do not collide (`compile_files` merges top-level names). A resource
  method called `settled` does not collide: it becomes the service operation
  `r_settled` and a `wit_<iface>_r_settled` extern, both distinct from the
  top-level `extern pure fn r_settled()`. The collision that does exist is the
  one `{snake}_new` and `{snake}_drop` already share (resource `wit-foo` in
  interface `foo` plus a free function `settled`, `new` or `drop`), so the
  importer gains one duplicate check over generated top-level extern names
  covering all three. Header note: "destructor classified `acquire`
  by the resource mapping, terminal undo `r_settled`". No change to
  `_is_pure` or the unused-assertion check.
- `tests/test_import_wit.py:149` asserts the `emission` spelling. Replace it
  with the decision's `test_resource_destructor_is_acquire_with_terminal_undo`:
  both spellings are in the output, a component that acquires the resource
  compiles (fails today under G5), and the `leak` fn is refused with the G4
  message.
- `src/revl/export_wit.py` keys the resource block off the constructor's
  acquire and its undo name (`:95-102`, `:201`), not off the destructor's
  class, so the exported WIT is byte-identical before and after (diffed,
  identical); add one assertion in `tests/test_export_wit.py` pinning that
  the exported resource block is unchanged.
- `docs/wit-bridge.md:134` and `docs/import-wit.md:131` both spell
  `extern emission fn r_drop`; both spell the new output.
- CHANGELOG: every committed import with a resource sees a two-line diff.

Alternatives considered. A new `release` extern class: more honest in name,
but the parser already carries five classes (`pure`, `acquire`, `emission`,
`witnessed`, `local`, `src/revl/parser.py:3649`) and a sixth touches the lowerers, the
self-host checker and every tier; not justified by one importer, and if one
lands later C migrates to it by one word. Keeping `emission` and extending
the `--pure` assertion to the destructor: the importer would claim nothing,
but the claim the user is asked to make is the one the stdlib rejects for a
release (`stdlib/fs.rvl:241-262`), it opens the plain-fn drop, and every imported
resource stays unusable until the author edits WIT they may not own. Default
`pure`: unblocks everything but states "no observable effect" about code the
importer has not read, and the plain-fn drop compiles. `local`: compiles as
the undo but means a durable write to local state
(`docs/syntax-2.0.md:777-830`) and fences nothing.

Review response (finding 1 and the decision review): the first draft chose
default `pure`; the second made it an open question with the assertion route
recommended; this version adopts option C from the decision file, which the
decision review marks sound. Finding 7's line corrections (`:914`, `:149`,
`:116`/`:74`, five classes at `:3649`, `docs/import-wit.md:131`) stand.

### What the reader sees

```
examples/wit/
  README.md                what it shows, how to run, what it does not show
  render-context.wit       resource render-context { constructor(w, h); draw; size }, plain WIT, no markers beyond @revl:pure on size
  render_context.rvl       the `revl import wit --backend py` output, byte for byte, nothing appended
  render_context_app.rvl   Painter and Viewer, each acquiring a render context; compiled with the file above
  rust/
    Cargo.toml             no dependencies
    src/lib.rs             a RenderContext with new, draw, Drop; a static log of events
    tests/order.rs         asserts the Drop log order for two contexts
```

```
$ revl import wit examples/wit/render-context.wit --backend py -o /tmp/fresh.rvl
$ diff /tmp/fresh.rvl examples/wit/render_context.rvl            # committed import is current
$ revl compile examples/wit/render_context.rvl examples/wit/render_context_app.rvl -o /tmp/rc.json
$ revl export wit examples/wit/render_context.rvl --service RenderContext   # the WIT revl reconstructs
$ pytest tests/test_wit_render_context_2707.py -q                 # round trip, drift, teardown order
$ cargo test --manifest-path examples/wit/rust/Cargo.toml         # the Rust side
```

The exported WIT is not byte-equal to the source WIT (the exporter adds doc
comments and `@revl:*` markers; 55 diff lines on `resource.wit`), so the
round-trip check is the IR-shape comparison
`tests/test_export_wit.py:155-167` already makes, run by the pytest line, not
a text diff. `revl import wit` has no `--check` flag (`--backend`, `--pure`,
`-o`, `--json-diagnostics` only), so the drift check is the diff above or the
test; adding `--check` is an optional slice, not assumed.

### Implementation plan (after slice 0)

1. `examples/wit/render-context.wit`: one resource, a constructor, one
   emission method `draw`, one `@revl:pure` query `size`, no free functions.
2. Two source files, because a drift check and appended components cannot
   both hold on one file. `examples/wit/render_context.rvl` is the import
   output with `--backend py` (the default is `@wasm`), byte for byte, with
   the drift test; under option C it carries `render_context_drop` as an
   `acquire` with the terminal undo `render_context_settled()`.
   `examples/wit/render_context_app.rvl` holds `Painter` and `Viewer`, each
   acquiring its own `render_context_new(...)` with
   `undo render_context_drop(ctx)`, `Viewer` requiring `Painter`; it is
   compiled together with the import file. The importer's `@py` bodies are
   host comments, so for the runtime order test the test writes a copy of the
   import file into a temp dir with recording bodies substituted for the
   constructor and destructor stubs (same signatures) and compiles that copy
   with the app file; the committed files stay exactly the import output and
   the app.
3. `tests/test_wit_render_context_2707.py`:
   - import, compile, export, compare IR shapes (the
     `test_import_export_round_trip_is_stable` shape in
     `tests/test_export_wit.py:155-167`);
   - the committed `render_context.rvl` equals a fresh `import_wit(...,
     backend="py")` of the committed WIT (drift);
   - teardown order: compile the two files, read the IR's derived LIFO
     teardown order (G7, the same source `revl why` and the E3 demo use) and
     assert `Viewer` releases before `Painter`; on the runtime
     (`needs_cordis`) load the recording copy, unload, and assert the log
     reads `new P, new V, drop V, drop P` with no residue, the
     `tests/test_lifecycle_abort.py` shape;
   - two mutants, both refused: `undo` removed, which the grammar refuses as
     a parse error (`parser.py` grammar comment, "G4: undo is not optional"),
     and the stronger one, a site `undo` that is not the declared inverse
     (`undo some_other_release(ctx)`), refused with "the `undo` of
     `render_context_new` must be the inverse `render_context_drop` declares"
     (`src/revl/lower.py:13583`, issue #1859). Assert both; the second is the
     one the issue's acceptance means by "the teardown order test fails if
     the undo is removed";
   - the fence: a plain `fn leak(ctx: RenderContext) -> Unit =
     render_context_drop(ctx)` beside the app file is refused with the G4
     message, mirroring the importer's own test on the fixture.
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

Review response (findings 5, 6, 7): the layout is split into import output
plus app file, the commands are the ones that exist, the text diff of
exported WIT is dropped for the IR-shape comparison, and the mutant list has
the #1859 refusal beside the parse error.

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
- Option C changes importer output for every WIT with a resource (two lines
  per resource); note it in CHANGELOG. The decision file lists what would
  change the recommendation: a WIT whose destructor is an irreversible
  crossing by design (then an explicit opt-out that leaves the resource
  unacquirable with a named reason, not `emission` for everyone), a ruling
  that `acquire ... undo settled()` is a workaround to retire rather than a
  convention (then a `release` class, to which C migrates by one word), or O1
  extended to plain `fn` bodies (which removes the fencing gap but leaves
  `pure` misstating the effect).
- If slice 0 is not taken, the example cannot be written; #2707 should then
  say so and close, with the bridge-doc paragraph on destructor failure
  landing alone.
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
$ python3 bench/run.py --runner mock --specs 31-web-handler,32-pipeline,33-game-loop,34-build-system --variants v2
$ python3 bench/rescore.py --run mock-declarations
| spec            | admitted | mean retries | declaration refusals (G1/G4/G5/G8/G9) | other |
|-----------------|----------|--------------|---------------------------------------|-------|
| 31-web-handler  | 1/1      | 1.0          | 1  (G4 capability)                    | 0     |
...
```

The committed mock corpus's deliberately wrong declaration shows under the
declaration column; that is the acceptance check.

### Implementation plan

What `run.py` reads from a spec, verified: `spec["id"]`, `spec["brief"]`,
`spec["services"]` (`bench/run.py:506`, `:519`, `:524`, `:412-414`); extra
keys are ignored. What it does not allow without a code change: a new
variant. `load_variant_prompt` (`bench/run.py:104-120`) is an if-chain over
`raw-ts`, `mcp`, `v1`, `v2`, `v2host` that raises `SystemExit("unknown
variant")` for anything else, and `run_mock` (`bench/run.py:410-415`) has one fixed
broken shape. So the acceptance item "`run.py` runs them with no code change"
holds only if the first slice adds specs and nothing else. The plan is cut
along that line.

1. **Specs, no `run.py` change (slice 1).** Append four specs to
   `bench/specs.json` with an optional `"family": "program"` key:
   `31-web-handler` (a `route`d service over `stdlib/http.rvl` with a store
   requirement and an `emission[store]` create), `32-pipeline` (read from a
   source capability, transform, write to a sink capability, with undo on
   the write), `33-game-loop` (a timer-driven tick, the stdlib timer idiom,
   state in a `Map` with undo), `34-build-system` (fs read, fs write, shell
   run with `Untrusted` inputs, so a G9 declaration is in play). Each brief
   says the capabilities and resources it may reach, so the declaration
   failures are decidable. They run under the existing `v2` and `v2host`
   variants with `--specs 31-web-handler,...`, exactly as the acceptance
   says. The scaffold is used, as the issue asks, by putting the
   `revl scaffold` skeleton for each program into the spec's `brief` text
   under a "Start from this skeleton" heading: the brief is already the
   task text the reminder interpolates (`bench/run.py:506`), so the model sees the
   skeleton with no variant and no code change.
2. **Declaration column (slice 2, `rescore.py` only).** In
   `bench/rescore.py::render` (173-210), add a family bucket beside the
   taxonomy: `DECLARATION_CODES = {"G1", "G4", "G5", "G8", "G9"}` with
   categories `binding`, `capability`, `acquire`, `witnessed`, `deferred`,
   `boundary`, `taint`; everything else is "other". Report, per spec,
   admission rate, mean retries (the attempt count to the first green,
   derived from the attempt files `collect` already walks, 160-172), and
   the count of declaration refusals across attempts. Read the `autofixed`
   marker `run.py` writes on the attempt row (`bench/run.py:763`,
   `green_by_autofix` at `:787`) so a declaration fixed by the compiler's
   own edit is reported as such, not as a model success. The mapping is one
   constant in `bench/rescore.py` imported by `demand.py`, so the two cannot
   drift. G9 is in the set and in the table header because `34-build-system`
   puts untrusted input in front of a shell sink on purpose.
3. **The mock corpus (slice 2, data).** The acceptance's third item, "a mock
   run with a deliberately wrong declaration shows up under the declaration
   column", is met without touching `run_mock`: commit
   `bench/results/mock-declarations/` as a hand-written corpus in the shape
   `run.py` writes (`<spec>/<variant>/attempt-1.rvl`, `attempt-2.rvl`,
   `results.jsonl`), where attempt 1 of `31-web-handler` declares
   `emission[store]` and emits through a second key (the
   `g4_capability_not_declared.rvl` shape) and attempt 2 is admitted.
   `rescore.py --run mock-declarations` is model-free and prints the column.
   This is the same convention as `bench/results/hand-corpus/` and
   `mock-pinned/`. Changing `run_mock` to generate that shape is a separate,
   optional slice that would need the acceptance item relaxed on the issue;
   not proposed here.
4. **Report.** `bench/results/declarations-<model>/summary.md` with repeated
   runs (K reps, `compare_runs.py`), failures listed before passes, the
   compiler sha and the model pin from `bench/model_pin.py`. Published with
   the pinned local model the bench already uses; the constraint that single
   runs are not comparable is met by publishing the K-rep table only. Run
   once with and once without `--no-autofix`, as the README asks for any
   published number.
5. **Test.** New `tests/test_bench_declarations_2755.py`: the four specs
   exist and their `services` block compiles; `rescore` over the committed
   mock corpus reports a declaration count of at least one for
   `31-web-handler`; hand-written sources with a missing inverse (G4
   `acquire`), an undeclared requirement (G1 `binding`) and an unclassified
   extern (G8 `boundary`) classify into the set and a type mismatch does not.
   No model, no network, the `tests/test_demand_ranking.py` shape.

Review response (finding 10): (a) accepted; the scaffold variant and the
`run_mock` change were both `run.py` edits and are gone from the slice the
acceptance covers. The skeleton rides in the brief, which `run.py` already
reads; the mock corpus is committed data read by `rescore.py`. If the
maintainer prefers a real `run_mock` shape, that is the optional slice above
and needs the acceptance item restated. (b) accepted; G9 is in both the set
and the header, with the reason.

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
  declaration skill. The skeleton in the brief is the mitigation: it shows
  the forms without a prompt change.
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

**Today, no, and the gap is essentially unchanged on main.** The design study
in the issue's second comment (pinned to fdaf2c3, 2026-10-11) found that
`Session._cut_over` disposes the predecessor and loads the successor with no
teardown report between. On main today `swap` (`src/revl/mcp/session.py:2631`)
calls `_plan_swap` (`:2694`) and then `_cut_over` (`:2700`); `_cut_over`
(`:2861-3012`) calls `driver._dispose_all(self.ir)` at `:2882` and nothing in
it takes a `_teardown_report` or a boundary digest. Two things did land since
the study, and neither closes the gap:

- PR #3698 (merged 2026-11-27, closing issue #3584) refuses a lease-holding
  successor's swap. The check sits in `_plan_swap`, before any teardown, so
  it is a pre-teardown refusal and cannot host a residue check, which by
  definition runs after `_dispose_all`.
- Issue #3381 added `said["compensationResidue"] = _drain_driver_residue(driver)`
  after `_cut_over` returns (`:2704-2709`). `_drain_driver_residue` (`:277`)
  takes the driver's `NotReversed` records of disposed frames: an `undo` that
  did not put a key back. That is a real residue field on the swap answer,
  and the first draft was wrong to say there was none. It covers one channel,
  the declared inverses of the disposed generation. It is not the R4 report
  (registry size, reflect store, disposables, event hooks against a boot
  baseline) and it says nothing about runtime registers, threads, env or
  unwitnessed host reach, so it does not make a same-process A/B admissible.

`docs/swap.md` on main (238 lines) describes the drain and residue proof of
the cross-process `revl swap` and lists its refusals; it does not mention
`compensationResidue` and says nothing about same-process differential
evidence, so a downstream reader still finds an invitation and no answer.

The soundness argument in the study holds: the emitted module is fresh per
generation (`src/revl/run.py:1981` `_emit_module`), but `backends/python/runtime.py`
holds process-global registers that the generation boundary does not reset,
cordis caches are shared per driver, and any composition reaching the host
through a bare `@py` body has an unenumerable footprint. The language can
state that an undo exists (G4), that LIFO order holds (G7) and now that no
declared inverse failed (`compensationResidue`); it cannot yet state that the
process after N equals the process before N.

**Downstream state, also evidence.** Two of the study's recommendations
already exist in the harness on origin/main:

- `tools/affected_targets.py` (H30): a conservative-superset selector with
  `--run`, whose docstring says `--affected / --only IS THE INNER LOOP, NEVER
  THE GATE` and sizes the full gate at 29 compositions per backend plus
  `verify_product.py` and the cassettes.
- `tools/fork_arm.py` (issue #309, about 750 lines, with
  `tools/test_fork_arm.py`): the fork-per-arm runner itself. Its docstring
  states the same soundness argument as the study (a swap attaches no proof
  obligation to the boundary, so the kernel separates the arms instead), it
  runs the arms one after the other (#1666, merged), the shared-port problem
  is closed (#1522), and `run_tests.py:1894-1899` runs its unit tests as a
  gate job. The landing commit (2a623fd5, 2026-11-10) says "Nothing wires the
  forked arms into a gate result yet", and #309 is still open.

The 8 to 11.5 hour figure in the issue predates both tools; the current gate
size is 29 compositions per backend, and the figure should be re-measured
before any further gate work is sized.

### Concrete plan

Order follows the study, adjusted for what has landed.

1. **Write the answer down (S, revl, now).** A new section in `docs/swap.md`,
   "Same-process differential evidence", stating: a swap disposes the
   predecessor and today attaches no proof that the predecessor's residue
   cannot reach the successor; a same-process A/B is therefore not admissible
   evidence; what the swap answer's `compensationResidue` field does cover
   (declared inverses that did not put a key back, #3381) and does not; the
   list of channels (runtime registers, cordis caches, threads, env,
   unwitnessed host reach) and which of them revl can enumerate; and the
   refusal names the eventual verb will use (`RESIDUE_LEFT`, `UNVERIFIED`,
   `HOST_RESOURCE_UNPAIRED`, `ESCROW_OPEN`, `TICKET_OPEN`, `UNSCOPED_EXTERN`,
   `REGISTER_DRIFT`, `THREAD_LEFT`, `ENV_DRIFT`, `FS_UNWITNESSED`,
   `TIER_UNSUPPORTED`). This alone closes the question as asked; the issue
   says a written "not sound today" is a useful answer.
2. **Wire `tools/fork_arm.py` into a gate result, downstream (S to M,
   harness #309).** The runner exists; what is missing is the step that
   feeds its per-arm verdicts into `run_tests.py`'s pass/fail and records a
   `fork_preflight` refusal as "measured cold instead", never as a pass.
   Measure the gate before and after on the current 29-composition shape.
   This needs no language change and is where the boot time goes.
3. **Proof obligation at the swap boundary, revl (M).** `revl_swap {...,
   proveBoundary: true}`. The seal runs inside `_cut_over`, between
   `driver._dispose_all(self.ir)` (`:2882`) and the successor's load, and
   nowhere earlier: a residue check before teardown measures nothing, so the
   `_plan_swap` spot PR #3698 used is not available to it. The seal takes
   the R4 `_teardown_report` plus a boundary snapshot (digest of the
   enumerated runtime registers, thread and task delta, `os.environ` delta,
   `sys.modules` keys outside the generation namespace, open fds) and
   refuses on any drift with the names above.

   What a refusal does, since the predecessor is already torn down: it goes
   down the path `_cut_over` already has for any post-teardown failure,
   `_abort_swap`, which reboots the predecessor so the running system keeps
   serving. That reboot re-runs the predecessor's acquires in the very
   process the seal just found dirty, so the rebooted generation is itself
   not proven clean. The answer is therefore three-valued and the docs say
   so: `swapped` with a boundary proof; `refused, predecessor rebooted,
   process not proven clean` (the refusal name says which channel); or a
   fault from the reboot itself, which is today's behaviour. The study's exit
   test 1 ("`revl_call` still answers from the base generation") holds
   through that reboot and should additionally assert the answer carries
   `boundary.proven == false`.

   On the result, `boundary: {noResidue, checks, refusals}` sits beside the
   existing `compensationResidue` (`:2709`) and does not replace or restate
   it: `compensationResidue` is the declared-inverse channel, `boundary` is
   the process channels, and a reader needs both. The seven exit tests in the
   study's section 4 are the slice's tests, filed as
   `tests/test_swap_boundary_2277.py`, with the `boundary.proven` assertion
   added to test 1. Production hot-swap wants this regardless of the
   differential question.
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

- Whether the harness gate is still 8 to 11 hours: measure before sizing
  step 2 further. The gate is now 29 compositions per backend and the fork
  runner exists; if the lock and the serial order are the real cost, the
  remaining payoff is boot time only.
- A boundary snapshot is only as complete as its enumerated register set; a
  register added later is a hole until enumerated. Pin the set with a test
  that scans `backends/python/runtime.py` for module-level mutable names and
  fails on an unlisted one, the `_SURVIVES_A_FAILED_LOAD` ratchet shape.
- A refusal after teardown leaves the system on a rebooted predecessor in an
  unproven process. That is no worse than today's post-teardown failure
  path, but the docs must not let a reader read "refused" as "nothing
  changed".
- Compositions reaching the filesystem or network through bare `@py` bodies
  will refuse `UNSCOPED_EXTERN` under step 4; that is most downstream
  compositions. Step 4 may never pay for itself downstream, which is another
  reason to finish step 2 first.

Size: step 1 S, step 2 S to M (downstream), step 3 M, step 4 L. Step 4
depends on 3; nothing else depends on anything open.

Review response (findings 2, 3, 4): all three accepted. Step 2 is restated as
wiring the existing `tools/fork_arm.py` into a gate result (harness #309).
Step 3 names the hook point after `_dispose_all` inside `_cut_over`, says a
refusal goes down the existing `_abort_swap` reboot, states the three-valued
answer, and corrects #3584 (an issue) to PR #3698 merged 2026-11-27 with its
check in `_plan_swap`. The answer section now describes `compensationResidue`
(#3381, `:2704-2709`), what it covers and what it does not, and step 3's
`boundary` object sits beside it. `_emit_module` is cited at `src/revl/run.py:1981`.

## 6. Suggested landing order

1. **#2691: close** after one clean `make demo-escape`. Landed in PR #2783;
   no code.
2. **#2277 step 1**, the `docs/swap.md` section. Smallest change with the
   largest downstream effect: it answers the question the issue was opened
   for. Step 2 is downstream and already half built (#309); steps 3 and 4
   proceed on their own schedule.
3. **#2707 slice 0**, the destructor classification (option C of the
   decision file: `acquire` with a terminal `settled` undo), then the
   importer change, tests and the two doc rows. It unblocks the example.
4. **#2703 slice 2** (sqlite drivers for both stores), then slice 3 (audit
   view), then the README with slice 4's text. Each a separate PR as the
   issue asks.
5. **#2707 example**, tests and the Rust crate, then the destructor-failure
   section of the bridge doc.
6. **#2755**, specs first (no `run.py` change), then the column and the mock
   corpus, the test, then the published K-rep table. Last because it is the
   only one that needs a model run to deliver its headline artifact, and
   because its prompt-coverage risk should be checked against the v2 prompt
   first.
7. **#2277 step 3**, the swap-boundary proof, when there is room for an M
   slice; step 4 only after step 3 and after the downstream gate has been
   measured.
