# Developer tooling designs: #3477, #3459, #2854, #2701, #2730, #2202

Code read against `origin/main` at `f529585c` (2026-11-29). The local shared
checkout is at `55f2b234d` (2026-10-04) and lags by two months; line numbers
below are main's, taken from a fetched copy. Churn history comes from the local
clone (4032 commits since 2026-08-16) and from the commit counts the hosting
API reports per path on main.

## 0. State of play: two of the six are already landed

- **#2854 (`revl_brief`) is done.** PR #2881 (merged 2026-10-23) added
  `src/revl/mcp/brief.py` (`CAP = 1200`, `EMPTY = "empty"`, trims reported in
  `trimmed`, `project(session)` recomputes every field, `observe` indexes the
  last judged answer), registered `revl_brief` at `server.py:7483`, hooked
  `_brief.observe` into `handle` at `server.py:8354`, and shipped
  `tests/test_mcp_brief_2854.py`. Three of the four acceptance lines are met by
  construction and tested. The fourth ("one agent run uses it once per step
  with the same steps-to-green or fewer") is a harness-side measurement that
  belongs to the consumer, not to the verb. Recommendation: close #2854 with a
  pointer to PR #2881, and if the steps-to-green measurement still matters,
  file it on revl-harness where the loop runs.
- **#2730 slices 1 and 2 are done.** PR #2786 (2026-10-21) added the attested
  run header (`why_runtime.run_header`, stamped on the first event by
  `_Driver._stamp_header`, `run.py:1600`) and the three span attributes
  (`otel._header_attributes`, `otel.py:250`). PR #2955 (2026-10-25) added the
  `residue` event kind (`why_runtime.RESIDUE`), `metrics._residue_metrics` and
  the `residue` section of `docs/revl-metrics.md`. Tests:
  `tests/test_run_header_2730.py`, `tests/test_residue_event_2730.py`. What
  remains is slice 3, admission rejections, which the PRs explicitly left open
  pending the "where is it recorded" decision. The design below makes that
  decision.

The other four are open and unstarted.

## 1. Shared design decisions

**D1. The in-memory multi-root compile entry point already exists; the MCP
schema just does not expose it.** `compiler.compile_files(paths, sources=...)`
(`compiler.py:1425`) resolves any root path out of the `sources` map (keyed by
absolute path) before the disk. The MCP door `_compile_candidate`
(`server.py:1037`) already uses exactly that shape for the co-root case: it
inserts `<candidate>.rvl` into a virtual filesystem and prepends it to `paths`.
So #3477 is a schema key plus a few lines of routing, not a compiler change,
and it stays behind `compile_under_authoring` (the one compiler door for
transport-carried source, guarded by `tests/test_mcp_authority_gate.py`). The
same `sources` map is what a later multi-file LSP slice (#2701, not in scope
here) would hand the checker.

**D2. LSP features land once, in the reference analysis, and the native server
forwards them.** The Rust server computes no diagnostics or symbols itself. It
drives the embedded reference worker (`crates/revl-lsp/reference/worker.py`,
one JSON op per request) and only answers `definition` and the symbol half of
`hover` natively from `revl_gate::symbols` (`native.rs`), in the direction the
design calls benign (null, never a wrong answer). The issue's "every feature
has to land twice" is therefore: one implementation in
`src/revl/lsp/analysis.py`, one op in `worker.py`, one method arm plus one
capability line in `server.rs`, and the corpus agreement test. A native fast
path is optional and, for `documentSymbol` and `references`, undesirable in the
first slice: an incomplete native symbol list is a wrong answer, not a null.

**D3. A host exposes its running session by serving the existing
authenticated HTTP transport, not by a new attach channel.** `revl serve
--http --operator-listen` already runs `HttpTransport` over the compiler
server's dispatcher against the served composition's session
(`src/revl/mcp/operator_listener.py`, issue #1553), and #3430's tests show
`revl_plan`, `revl_swap` and `revl_undo` work over it. What #3459 needs is the
same class without the `face`: a documented library entry an embedding host
(the harness `tools/server/app.py`, which today sets `srv.SESSION` by hand in
`harness_evolve_bridge.py:227`) can start on its own session. Identity, grants,
loopback-or-TLS, no browser origin and per-request operator binding come for
free and are already tested. Option 2 (the MCP server attaches to a host
channel) would need a second transport and a second authentication story for
no gain; `revl mcp proxy` is a client-side gate for other servers and is not
that channel.

**D4. An admission rejection is a trace event, not a new log.** Slices 1 and 2
of #2730 extended the trace vocabulary additively (`run` header, `residue`
kind) and `revl metrics` counts from the trace. Slice 3 follows: an
`admission` event kind, written by the two places that refuse at the gate
(`revl run` before boot, and the session's admitting verbs), counted by
`revl metrics` and exported as a span. No approval-log coupling: the approval
log records tickets, which are a different question.

**D5. The #2202 refactors are output-identical and ratcheted.** Every stage is
a pure code move or extraction with no IR or emitted-text change, gated by the
oracles that already exist (the self-host differential suites
`tests/test_selfhost_*.py`, the census artifact, backend emit tests) plus one
new ratchet test so the hot spots cannot regrow between stages. Measured on
main, every function the audit named has grown 5 to 25 percent in seven weeks
and none of the "smallest refactor" rows has landed, so the ratchet comes
first.

## 2. #3477: `revl_check` over several in-memory files compiled together

**Problem.** `_SOURCE_INPUT` (`server.py:5835`) offers `source` (one file),
`files` (disk) and `modules` (only consulted for `use`). Two files that share
one namespace without `use`, as `revl compile a.rvl b.rvl` compiles them,
cannot be checked without writing them to disk, and their order matters.

**Surface.** One new key in `_SOURCE_INPUT`, inherited by every verb that
spreads it (`revl_check`, `revl_plan`, `revl_admit`, `revl_load`, `revl_swap`,
`revl_gauntlet`):

```json
"sources": {
  "type": "object",
  "description": "several in-memory .rvl files compiled TOGETHER as one program (no `use` between them), keyed by the path each file is named by in diagnostics, in the order given. Combines with `source` (compiled first, as <candidate>.rvl), `files` (compiled before `sources`) and `modules` (still only for `use`)."
}
```

Rules: `sources` alone is a candidate (so `_carries_candidate` is true);
`source` + `sources` compiles `<candidate>.rvl` first, then `sources` in
order; `files` + `sources` compiles the disk roots first, then the in-memory
ones. A key is subject to the same jail as a `files` entry (relative keys
resolve against the sanctioned root, an absolute key outside every root is
refused) so an agent cannot name `/etc/anything` as a diagnostic path either.
A key that names a file on disk shadows it, exactly as `compile_files(...,
sources=)` already does for `modules`.

**Implementation.**

- `src/revl/mcp/server.py`
  - `_SOURCE_INPUT`: add `sources`; `_SOURCE_MAP_ARGUMENTS` (`:669`): add
    `"sources"` so the argument walkers at `:496`, `:535`, `:680` treat its
    keys as jailed paths and its values as transport-carried text (the
    `_escaping_use` check then applies to every file's `use` lines).
  - `_carries_candidate` (`:4723`): `or bool(arguments.get("sources"))`.
    `_load_shape` (`:2415`): name the shape for refusal text.
  - `compile_under_authoring(source, files, ..., sources=None)` (`:790`) and
    `_compile_candidate(...)` (`:1037`): thread `sources` through. In
    `_compile_once`, when `sources` is present or more than one root exists,
    take the `compile_files` branch: `virtual = in_memory ∪ {abspath(k): v}`,
    `paths = ([<candidate>] if source) + files + [abspath(k) for k in sources]`.
    The single-`source`, no-`sources` case keeps calling `compile_source`, so
    existing answers stay byte-identical (the compile-cost test
    `tests/test_mcp_check_compile_cost_2194.py` relies on that path).
  - `_refuse_provider_displacement` (`:991`): check `sources` keys against
    operator providers as it checks `modules` keys.
  - The origin record built at `:837-842` (`source`/`files`/`modules`) and
    the "check as sent" predicate at `:4669` must know the new key, so
    `revl_source`, `revl_export` and `brief.source` describe a `sources` load
    correctly.
  - The virtual working set (`_edit.compile_virtual`, `_edit.file_modules`,
    `vs` keys at `:945`, `:1099-1114`) is the second slice: in the first slice
    `revl_edit` on a `sources`-loaded composition returns a usage refusal that
    names the limit, rather than silently dropping files.
- `docs/mcp-reference.md:48-60`: a fourth bullet for `sources`, and the
  sentence "you pass exactly one form" becomes "`source`, `files` and
  `sources` may be combined; `modules` is only for `use`".
- `tests/test_mcp_authority_gate.py` needs no change: no new compiler call
  site is added. Run it to prove that.

**Tests** (`tests/test_mcp_check_sources_3477.py`, through `server.handle`
as `tests/test_mcp_check_disk_state_2241.py` does):

1. `a.rvl` declares `fn base() -> Int`, `b.rvl` calls it with no `use`.
   `revl_check {"sources": {"a.rvl": A, "b.rvl": B}}` returns `ok: true` and
   both in the composition summary. Fails today with an unknown-argument or
   "provide `source` or `files`" refusal.
2. Order is honoured: with the two keys reversed the verdict equals, byte for
   byte, `compile_files([b, a])` over the same texts written to a tmp dir
   (diagnostic text compared after normalising the paths).
3. No disk read: the tmp cwd holds `a.rvl` with different content; the
   in-memory text wins (the #3395 shape, here for roots).
4. A key `../escape.rvl` or an absolute path outside the root is refused with
   the same refusal `files` gets.
5. `source` + `sources` compiles the inline text first; `sources` + `modules`
   resolves a `use` from `modules`.
6. `revl_admit` and `revl_load` with `sources` load, and `revl_source {}`
   reports the file names in order.

**Open questions and risks.** JSON object key order is insertion order in
every mainstream client, except integer-like keys in some JavaScript runtimes;
document "keys are file names, not numbers". If a reviewer wants an order that
no client can perturb, the alternative is `sources` as an array of
`{"path", "text"}` objects; the routing is the same either way. Diagnostics
now carry agent-chosen file names; they are jailed, but a name that mimics an
operator file (`./app.rvl`) is allowed and shadows it for this compile only,
which is already true for `modules`.

**Size S. No dependencies.**

## 3. #3459: a host process exposes its running session to the MCP verbs

**Problem.** `SESSION = Session()` (`server.py:1256`) is the only session the
dispatcher drives. A host that embeds revl (the harness) borrows `_tool_check`,
`_tool_admit`, `_tool_plan`, `_tool_swap` by setting `srv.SESSION` itself
(`revl-harness/tools/harness_evolve_bridge.py:225-233`), behind one HTTP route
of its own; an MCP client sees nothing.

**Surface.** A library class, generalised from `OperatorListener`:

```python
from revl.mcp.host_listener import SessionListener   # new module
from revl.mcp.http_guard import Exposure

listener = SessionListener(
    session,                              # the host's live revl.mcp.session.Session
    exposure=Exposure(host="127.0.0.1", port=0),   # loopback or TLS, as every revl listener
    profile_path="ops.profile",           # or registry=...; required, as on the operator listener
    auth="bearer",                        # or "mtls"
    around_dispatch=host.pause_loop,      # optional: fn(callable) -> result, runs each request
                                          # with the host's own loop paused (the harness's _with_loop_paused)
    authoring=dict(author_trust="untrusted", granted=()),   # what the host grants transport authors
)
host, port = listener.start()             # MCP Streamable HTTP at http://host:port/mcp
with listener.host_turn():                # the host's own ship/swap/undo take the one dispatch lock
    session.swap(...)
listener.stop()
```

Off by default: a host that never constructs a listener exposes nothing, and
`revl mcp serve` is unchanged. A CLI spelling for the py tier,
`revl run --operator-listen HOST:PORT --operator-profile P`, is slice 2 and
reuses the class.

**Implementation.**

- `src/revl/mcp/operator_listener.py`: `OperatorListener.__init__` already
  accepts `face=None`, but `start()` raises on it. Split: move the transport
  construction, `SESSION` swap/restore, `_latched`, `describe`, `start` and
  `stop` into a base `SessionListener(session, ...)` in a new
  `src/revl/mcp/host_listener.py`; `OperatorListener(face, ...)` subclasses it,
  passing `face.session`, and keeps only `check_operator_exposure` and
  `face.attach_operator`/`detach_operator`. The 1553 and 3430 test suites
  prove nothing moved.
- `host_turn()`: a context manager over `self.transport.binding.lock` (the
  `DispatchLock` `CallerBinding` already shares with the face), so the host's
  own mutations serialise with MCP requests the way the face's app requests
  do.
- `around_dispatch`: a `HostDispatcher(ServerDispatcher)` in the new module
  whose `handle(message)` returns `around(lambda: server.handle(message))`.
  Nothing in `http_transport.py` changes.
- `authoring`: `start()` calls `server.set_authoring_trust(**authoring)` and
  `stop()` restores the previous `AUTHORING`, the same save/restore it does
  for `SESSION`. The default is the untrusted-author profile with no grants,
  which is also `revl mcp serve`'s default. There is no verb that changes
  `AUTHORING` (`set_authoring_trust` is operator-side wiring), so an attached
  client cannot widen it; the test below pins that.
- Fork: `revl_fork_confirm` replaces `server.SESSION`; `CallerBinding` already
  follows that (`http_transport.py:235, 259`), but an embedding host holds its
  own reference. Slice 1 refuses `revl_fork_confirm` on a `SessionListener`
  without a face (a `before=` refusal in `as_caller`, the hook that exists for
  `_complete_halt`); the host reads `listener.session` if a later slice allows
  it.
- Docs: a section "Embedding: a host exposes its session" in
  `docs/mcp-http-transport.md` after "Beside `revl serve --http`", and a line
  in `docs/mcp-reference.md` under the session verbs.
- Consumer: `revl-harness/tools/harness_evolve_bridge.py:225-233` and
  `tools/server/app.py:825` replace the `srv.SESSION =` dance with a
  `SessionListener(self.session, around_dispatch=self._with_loop_paused, ...)`
  (revl-harness#1591), a separate PR there.

**Tests** (`tests/test_host_session_listener_3459.py`, gated `@needs_runtime`
like `tests/test_mcp_serve.py`; HTTP client helpers copied from
`tests/test_serve_http_operator_listener_1553.py:122-160`):

1. A `Session()` loads a two-component composition in-process with no face.
   `SessionListener.start()` on port 0 with a profile granting operator `ops`
   `swap` and `undo` (`operator.TOOL_VERB` at `operator.py:52` maps
   `revl_swap` to `swap`, `revl_undo` to `undo`, `revl_load` to `load`;
   `revl_check`, `revl_plan` and `revl_admit` have no entry, so they are not
   grant-gated and an authenticated operator reaches them with no grant at
   all; whether `revl_admit` should join the table is an open question for the
   review). Over `tools/call`: `revl_check` of a candidate, `revl_plan`,
   `revl_admit`, `revl_swap` of a changed component body, then `revl_undo`.
   Assert `session.generation` moved 1 to 2 to 1 and that a host-side call on
   the swapped component observed the new behaviour between the two. Fails
   today: nothing in `src/revl/mcp` can be pointed at a host-owned session
   without a face.
2. No credential is 401 before dispatch; a wrong key is 401; an operator whose
   profile lacks `swap` is refused by name (the 3430 shape).
3. Trust cannot widen: `tools/list` on the listener names no verb that
   touches `AUTHORING`; a `revl_check` of a candidate declaring an `extern`
   under the default trust is refused G8 for an authenticated operator;
   `asToken` naming another operator is refused before dispatch.
4. `host_turn()` and a concurrent request serialise (the 1553 "one lock"
   test shape); `stop()` restores `server.SESSION` and `AUTHORING`.
5. A host that constructs no listener: `server.SESSION` is untouched and no
   socket exists (a smoke assertion, so "off by default" is on the record).

**Open questions and risks.** The one-lock model means a long host turn
blocks operator requests, which `docs/mcp-http-transport.md` already names as
a known limit; `revl_estop` still does not queue because the latch path is
unchanged. The host's event loop: `Session.swap` drives the loop with
`run_until_complete`, which is why the harness pauses; `around_dispatch` is
the host's responsibility and the design should say so plainly rather than
try to pause an arbitrary loop from inside revl. Whether `revl_check`,
`revl_plan` and `revl_admit` already have grant names in `operator.py` must be
confirmed before the profile fixture is written.

**Size M.** No revl dependencies. The harness follow-up depends on it.

## 4. #2854: `revl_brief`

Landed in PR #2881; see section 0. Nothing to design. Recommend closing, and
moving the steps-to-green measurement to the harness if it is still wanted.

## 5. #2701: document symbols, references, completion, rename

**Problem.** Both servers advertise sync, hover, definition and quick-fix
only (`src/revl/lsp/server.py:110-120`, `crates/revl-lsp/src/server.rs:344`).
Editors expect outline, find-references, completion and rename.

**Surface** (identical in both servers; `initialize_result()` in `server.rs`
is documented as byte-for-byte the Python result):

| slice | capability line | request | answer |
|---|---|---|---|
| 1 | `"documentSymbolProvider": true` | `textDocument/documentSymbol` | `DocumentSymbol[]` in source order: fn and extern as `Function` (12), type as `Struct` (23), service as `Interface` (11), component as `Class` (5); a component's `config` fields and `requires` as `Property` (7) children |
| 1 | `"referencesProvider": true` | `textDocument/references` | `Location[]` in the same document; `context.includeDeclaration` honoured |
| 2 | `"completionProvider": {"resolveProvider": false, "triggerCharacters": []}` | `textDocument/completion` | `CompletionItem[]`: names in scope at the cursor (globals plus the enclosing fn/component locals) with the hover `detail`, then the keyword set of the lexer |
| 3 | `"renameProvider": {"prepareProvider": true}` | `textDocument/prepareRename`, `textDocument/rename` | the identifier range if it resolves to a declaration in this document; a `WorkspaceEdit` with one `TextEdit` per reference and the declaration; `null` with an error message for a name declared in another file or an extern |

Worker ops (`crates/revl-lsp/reference/worker.py`), one per request, same
envelope as the existing four: `documentSymbol {text, filename, uri}`,
`references {text, filename, uri, line, character, includeDeclaration}`,
`completion {text, filename, line, character}`, `prepareRename` and `rename
{..., newName}`.

**Implementation.**

- `src/revl/lsp/analysis.py`
  - `compute_document_symbols(text, filename) -> list[dict]`: walk the
    `Program` as `_collect` (`:245`) does, but keep source order and ranges.
    `Symbol` (`:198`) gains `end_line` (the next top-level declaration's line
    minus one, already computed by `_next_after`), so a `DocumentSymbol.range`
    exists without touching the parser.
  - `compute_references(text, uri, position, include_declaration, filename)
    -> list[dict]`: resolve the word under the cursor with
    `build_symbols(...).resolve(word, line)`; then run the lexer
    (`src/revl/lexer.py`) over the text and, for every identifier token with
    that name, resolve it at its own line; keep the ones that resolve to the
    same `Symbol` (same kind and declaration line). That is what excludes a
    shadowing `let pick` inside a component from the references of `fn pick`,
    and using the lexer rather than `word_at` keeps string and comment
    contents out.
  - `compute_completions(text, position, filename)`: `SymbolTable` gains
    `visible(at_line) -> list[Symbol]` (globals plus the innermost scope's
    locals); keywords come from the lexer's keyword table so the grammar is
    the single source.
  - `compute_prepare_rename` and `compute_rename`: `references(...,
    include_declaration=True)` turned into edits; refuse when the symbol's
    kind is `extern` or `service` (names a host or a cross-file contract) or
    when the resolved symbol is not in this document.
- `src/revl/lsp/server.py`: four method arms in `handle`, four `_...`
  wrappers in the `_locate` shape, the capability lines in
  `_initialize_result`.
- `crates/revl-lsp/reference/worker.py`: the ops, each calling the analysis
  function by name.
- `crates/revl-lsp/src/engine.rs`: `document_symbol`, `references`,
  `completion`, `rename` forwarding methods beside `hover`/`definition`.
  `crates/revl-lsp/src/server.rs`: arms at `:104-113`, capability lines at
  `:344-355`, the unit test at `:411` extended. `native.rs` is untouched in
  slice 1 (D2); `gate_version.answers` (`:330`) stays as it is because the
  native path answers nothing new.
- `crates/revl-lsp/tests/reference_agreement.rs`: add the four requests to
  the per-document request stream in `binary_matches_the_reference_byte_for_byte`,
  so every new feature is held to byte agreement by the existing gate.
- Fixture: `tests/fixtures/lsp/navigation.rvl` with a `fn pick`, a service, a
  type, an extern, and a component whose body binds `let pick` and calls the
  module `pick` elsewhere; shared by `tests/test_lsp.py` and the Rust corpus
  (the corpus is inline strings today; add the file's text as one more entry).
- Docs: a new `docs/lsp.md` ("Editor support") listing the capabilities per
  slice and the setup for the two servers; `crates/revl-lsp/README.md` section
  "What is native, and what is not" gains the four reference-only verbs. The
  issue asks for the `docs/` page; none exists today.

**Tests that fail before and pass after** (slice 1): in `tests/test_lsp.py`,
`test_initialize_advertises_the_slice_one_capabilities` (`:136`) updated to
the new set; `test_document_symbol_lists_declarations_in_source_order` on the
fixture; `test_references_for_a_function_exclude_shadowing_locals` (expects
the module call sites and not the `let pick` uses);
`test_references_without_declaration_omits_the_declaration_site`;
`test_unknown_request_is_a_method_not_found_error` (`:188`) currently uses
`textDocument/rename` as its unknown method and must switch to another name
by slice 3. In Rust, `initialize_advertises_the_reference_capabilities` and
the agreement corpus run.

**Open questions and risks.** `SymbolTable` scopes are line-granular (a
scope runs from the declaration to the next top-level declaration), so block
shadowing inside one function is approximated; acceptable for slice 1, worth
a note in `docs/lsp.md`. Rename is single-file by the issue's own constraint;
a `pub fn` renamed in one file breaks importers silently, so slice 3 refuses
`pub` declarations too until module resolution is available. Completion of
keywords needs a stable keyword list from `lexer.py`; if the lexer derives it
from a dict, export it as a tuple.

**Size:** slice 1 M, slice 2 S, slice 3 M. No dependencies on the other
issues.

## 6. #2730 slice 3: admission rejections

**Problem.** Slices 1 and 2 are landed (section 0). The gate refuses before a
trace exists, so `revl metrics` cannot count rejections by cause.

**Surface.**

- Trace: a new event kind `ADMISSION = "admission"` in `why_runtime.py` (v3
  stays v3, additive like `residue`), built by
  `make_admission_event(seq, gen, verdict, code, category, door)`:

  ```json
  {"schema": 3, "seq": 0, "gen": 0, "event": "admission", "verdict": "refused",
   "code": "G8", "category": "admission", "door": "run",
   "ts": 0.0, "run": {"compositionHash": "...", "...": "..."}}
  ```

  `door` is `run`, `admit`, `swap` or `load` (which gate refused). No message
  text, no file name: a refusal message can quote source. `component` and
  `transition` are absent, as on `residue`.
- Metrics: `compute_metrics` gains `"admission_rejections": {"total": n,
  "by_code": {...}, "by_door": {...}}`; `render` prints a fourth block; a
  trace without the kind reports `total: 0` (documented as "not recorded", as
  the residue section already says).
- Spans: `build_spans` maps the event to an error span named `admission` with
  `revl.admission.code` and `revl.admission.door`, beside the `residue` span.

**Implementation.**

- `src/revl/why_runtime.py`: the constant, the builder, the docstring list of
  kinds at `:40-50`.
- `src/revl/run.py`: the four `_fail(..., lifecycle.ADMISSION)` returns at
  `:3378`, `:3405`, `:3420`, `:3436` go through a new
  `_fail_admission(args, exc, run_header)` that, when `args.trace` is set,
  writes a one-event trace with `why_runtime.write_trace` carrying the header
  when the attestation loaded before the refusal, then calls `_fail`. The
  code is `exc.code` for a `RevlError` and `"policy"` for the policy refusal
  at `:3420`.
- MCP session: one hook beside `_brief.observe` in `server.handle`
  (`server.py:8354`): `_gate_record.observe(SESSION, verb, payload)` in a new
  `src/revl/mcp/gate_record.py`, which appends an `admission` event through
  the driver when `verb in {"revl_admit", "revl_swap", "revl_load"}`, the
  payload is a refusal with `category == "admission"`, and
  `SESSION._driver is not None and SESSION._driver.tracing`. `_Driver` gains
  `record_admission(code, door)` next to `_record` (`run.py:1609`), stamping
  the header the same way. `revl_check` is a question, not a gate, and is not
  counted; the docs say so.
- `src/revl/metrics.py`: `_admission_metrics(events)` in the shape of
  `_residue_metrics` (`:120`); `compute_metrics` (`:215`) and `render`
  (`:251`).
- `src/revl/otel.py`: the span mapping in `build_spans` (`:267`).
- `docs/revl-metrics.md`: a "Admission rejections (counter)" section after
  residue, and the sentence at `:143` ("Not counted here: admission
  rejections") removed. `docs/why-runtime.md`: the event.

**Tests** (`tests/test_admission_event_2730.py`):

1. `revl run --trace t.jsonl` on a program the gate refuses (a candidate with
   an open hole, or an `extern` under a manifest that forbids it) exits
   nonzero, and `t.jsonl` holds exactly one `admission` event with that code.
   Fails today: no trace file is written on an admission failure.
2. The same with `--attestation` for a different composition: the event
   carries the header when the attestation bound, and no `run` key when the
   refusal came first.
3. `revl metrics --json t.jsonl` reports `admission_rejections.total == 1`
   and `by_code[code] == 1`; a slice-2 trace reports `0`.
4. MCP: load a composition with tracing on (`Session._slo_arm_trace` or the
   driver flag), `revl_admit` a refused candidate, read the driver's events:
   one `admission` event, `door: "admit"`; a refused `revl_check` adds none.
5. `build_spans` yields one error span named `admission` with the two
   attributes.

**Open questions and risks.** A refusal that happens before the IR exists
(syntax error in `revl run`) has no composition hash and is recorded without
a header, which is correct. Writing a trace on refusal changes `revl run
--trace`'s file side effect from "only on boot" to "also on refusal"; the
file is the one the operator named, so this is expected, but
`docs/why-runtime.md` should say it.

**Size S to M.** Depends on nothing; the MCP half reads the hook shape PR
#2881 established.

## 7. #2202: complexity hot spots, staged

**Re-measured on main** (function lengths and branch counts from an AST walk
of the fetched files; commit counts are total commits touching the path):

| file | lines | commits | largest functions now (audit figure in brackets) |
|---|---|---|---|
| `src/revl/lower.py` | 20,746 | 412 | `_lower_provide` 1019 lines / 150 branches (968); `_check_and_lower` 829 (768); `_lower_externs` 762; `_lower_component` 745 (716); `_lower_component_pure_expr_node` 737 / 150; `_lower_pure_expr_node` 468 / 99 |
| `selfhost/lower.rvl` | 1.9 MB | 240 | the mirror |
| `backends/python/emit.py` | 7,998 | 223 | `emit` 591 (555); two `_expr` dispatchers 462 and 236 |
| `backends/rust/emit.py` | 12,311 | 187 | `_render_expr` 646 / 151 (610); `_emit_host_stubs` 393 |
| `src/revl/parser.py` | 10,482 | 185 | `stmt` 371 / 89; `extern_decl` 315; `_parse_program` 242 |
| `src/revl/__main__.py` | 1,886 | 195 | `_run_audit` 502 / 132 (400); `_dispatch` 264 / 88 |
| `backends/typescript/emit.py` | 6,896 | 174 | `_expr` 596 / 136 (589) |
| `backends/go/emit.py` | 14,403 | 170 | `_emit_v3_combined` 406; `_go_v3_expr` 389 / 111; `_emit` 356; v1 `_expr` 340 / 90 |
| `backends/java/emit.py` | 10,790 | 161 | `_expr` 377 / 102; `_emit_revl_frame_runtime` 269 (string builder) |
| `src/revl/mcp/session.py` | 12,083 | 187 | `__init__` 459 lines, 0 branches (410); `_mint_grant` 317 (305); `_wire_turn` 264 |
| `src/revl/cli/parser.py` | 3,361 | 144 | `build_parser` 3097 lines (2492) |
| `src/revl/placement.py` | 6,237 | 107 | `run_placement` 1870 / 325 (1759); `do_swap` 353 |

Every row grew. `src/revl/cli/audit.py` does not exist; `_run_audit` is still
in `__main__.py` (`:514`), dispatched at `:1877`. The two pure-expression
lowerers still exist side by side (`_lower_pure_expr_node` at `lower.py:8023`,
`_lower_component_pure_expr_node` at `:10877`), and their `ExprBin`/`ExprUn`
arms (`:8115-8160` and `:11420-11475`) are the same decision written twice:
the only differences are the recursive call and the type oracle (`infer_ast`
on the AST versus `infer_ir` on the lowered children), plus one error message.

**Stage 0 (S): the ratchet.** `tools/function_sizes.py` (the AST walk above,
30 lines) and `tests/test_function_size_budget.py` reading
`tests/fixtures/function_size_budget.json`: for each file in the table, the
recorded length of each function over 150 lines is a ceiling, and a function
not in the file may not exceed 150 lines. The test fails on growth and is
updated only downward by the stages below. Without this the measured regrowth
continues between stages. Lands first, alone.

**Stage 1 (M): one expression lowerer for the two strata, starting with
`ExprBin`/`ExprUn`.** In `lower.py`, extract
`_lower_bin(expr, lower_child, operand_types, filename)` and
`_lower_un(expr, lower_child, operand_type, filename, try_error)` next to
`_operand_annotation`. `_lower_pure_expr_node` passes
`lower_child=lambda e: _lower_pure_expr(e, scope, ...)` and
`operand_types=lambda l, r: (infer_ast(l, ...), infer_ast(r, ...))`;
`_lower_component_pure_expr_node` passes its own. Then `ExprLit`, `ExprIndex`,
`ExprField` the same way, one PR each, until `_lower_component_pure_expr_node`
is a dispatch that differs from the fn stratum only in the arms that are
genuinely different (`ExprMatch`, the service-call arms). Oracle: the IR must
be byte-identical over `examples/` and the test corpus; `tools/census_artifact.py`
already renders per-example artifacts under `docs/census-artifact/cases/`, so
the gate is "the census is unchanged", plus `tests/test_selfhost_lower.py`,
`tests/test_selfhost_lower_ir.py` and the arithmetic suite behind
`docs/arithmetic.md`. The mirror `selfhost/lower.rvl` does not move: the
differential oracle compares verdicts and IR, not structure, and this stage
changes neither.

**Stage 2 (S each, five PRs): `_binop` per emitter.** For each backend,
extract `_binop(op, left_text, right_text, operands, ctx) -> str` from the
`"bin"` arm and call it from every `_expr`-style dispatcher in that file:
python (`_expr` at `:2741` and `:5341`), typescript (`_expr` `:1194`), rust
(`_expr` `:2698` and `_render_expr` `:7664`), java (`_expr` `:2423`), go
(`_expr` `:684` and `_go_v3_expr` `:7837`). Where the two dispatchers in one
file disagree on an operator, the disagreement is a bug to fix in a separate
commit with a test, never folded silently. Oracle: emitted text byte-identical
over the corpus (`tests/test_selfhost_emit_{py,ts,rust,go,java}.py`, the
backend lifecycle tests, the census artifact). For rust, publish `_snake`
(`:1836`) as the one name authority at the same time (QUAL-03).

**Stage 3 (S): `_run_audit` out of `__main__.py`.** Move `_run_audit`
(`:514`, 502 lines) and `_print_table` to `src/revl/cli/audit.py`, registered
through the `_deferred(".cli.audit", "_run_audit")` pattern already used for
`change.py` (`__main__.py:57-64`); then split it by output section (the audit
has a table per guarantee) into `_audit_<section>(ir, args)` functions.
Gate: `tests/test_cli_*audit*` and a `revl audit` golden output on `examples/`.
Same PR or the next: `_dispatch` (`:1619`, 264 lines) becomes a
`COMMANDS: dict[str, Callable]` lookup.

**Stage 4 (M): `build_parser` per subcommand.** `cli/parser.py` already has
the helper shape (`_add_mcp_http_arguments`, `_add_serve_operator_arguments`,
`:69-170`). Cut `build_parser` (`:231`, 3097 lines) into one
`_add_<command>(sub)` per subcommand, grouped into `cli/parser_mcp.py`,
`cli/parser_run.py`, `cli/parser_tools.py`, with `build_parser` reduced to the
calls. Gate: a new `tests/test_cli_help_snapshot.py` that records
`format_help()` for every subparser before the change and asserts byte
equality after.

**Stage 5 (M): `parser.stmt` as a keyword dispatch.** `stmt` (`:6640`, 371
lines, 89 branches) becomes `_STATEMENT_PARSERS: dict[str, Callable]` keyed by
the leading keyword, with the expression statement as the fallthrough;
`extern_decl` (`:3642`, 315 lines) splits into modifiers, signature and body.
Gate: `tests/test_selfhost_parser.py`, `tests/test_frontend.py`, and the AST
dump of the corpus unchanged.

**Stage 6 (M): session grants out of `session.py`.** `_mint_grant` (`:10567`,
317 lines) and the approval and grant state that `__init__` (`:1385`, 459
lines of field assignments) sets up move to `src/revl/mcp/grants.py` as a
`GrantBook` the session holds; `__init__` shrinks to constructing sub-objects.
Gate: the mcp session suites and `tests/test_mcp_authority_gate.py`.

**Stage 7 (L, last): `run_placement` and go's v1 `_expr`.** `run_placement`
(`placement.py:4368`, 1870 lines, 325 branches) gets one adapter object per
tier for the `adapt_spec` branches; go's v1 `_expr` is retired once a census
(`rg -n '_expr\(' backends/go/emit.py`) shows every caller can take the v3
path. Both are behaviour-adjacent and come after the ratchet has held through
stages 1 to 6.

**On the mirror (row 5).** The doubled cost is inherent to a differential
oracle: when `lower.py` changes behaviour, `selfhost/lower.rvl` must follow.
The refactors above change no behaviour, so they cost nothing there; shrinking
`lower.py` makes each future behaviour change smaller on both sides. Generating
the mechanical parts of the mirror is a separate proposal and is not planned
here.

**Open questions and risks.** Stage 1 touches the hottest file in the tree
(412 commits); land each arm as its own small PR and rebase often. The census
artifact must be confirmed as byte-stable across unrelated changes before it is
used as the oracle, otherwise the IR snapshot comparison runs on a tmp dir in
the PR's own CI job. Stage 4's help snapshot will show any accidental flag
reorder, which is the point.

**Size L overall; stages 0 and 3 are S, 1, 2, 4, 5, 6 are M, 7 is L.** No
dependencies on the other issues; stage 0 before everything else in this
group.

## 8. Recommended landing order

1. **#2854**: close (landed in PR #2881).
2. **#3477** (S): a schema key and routing through the existing door;
   unblocks checking two-file changes before they are written.
3. **#2730 slice 3** (S to M): one event kind, two record points, one metric;
   closes the issue.
4. **#2202 stage 0** (S) then **stage 3** (S): the ratchet, and the one move
   that was already the pattern for slo and interop.
5. **#2701 slice 1** (M): documentSymbol and references, reference-only, held
   by the agreement corpus.
6. **#3459** (M): `SessionListener` extracted from `OperatorListener`; then
   the harness consumer in revl-harness.
7. **#2202 stages 1 and 2** (M, many small PRs), **#2701 slices 2 and 3**,
   then **#2202 stages 4 to 7**.
