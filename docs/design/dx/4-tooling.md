# Developer tooling designs: #3477, #3459, #2854, #2701, #2730, #2202

Code read against `origin/main` at `f529585c` (2026-11-29); line numbers below
are main's. Churn comes from `git rev-list --count origin/main -- <path>`, the
whole history of the branch (the repository's first commit is 2026-08-16).

Revised after an independent review (`4-tooling.review.md`). Each finding is
answered inline under "Review response".

## 0. State of play: two of the six are already landed

- **#2854 (`revl_brief`) is done.** PR #2881 (merged 2026-10-23) added
  `src/revl/mcp/brief.py` (`CAP = 1200`, `EMPTY = "empty"`, trims reported in
  `trimmed`, `project(session)` recomputes every field, `observe` indexes the
  last judged answer), registered `revl_brief` at `src/revl/mcp/server.py:7483`, hooked
  `_brief.observe` into `handle` at `src/revl/mcp/server.py:8354`, and shipped
  `tests/test_mcp_brief_2854.py`. Three of the four acceptance lines are met by
  construction and tested. The fourth ("one agent run uses it once per step
  with the same steps-to-green or fewer") is a measurement of the loop that
  runs in revl-harness. Section 4 names the follow-up to file there; #2854 is
  closed once that issue exists, with both links.
- **#2730 slices 1 and 2 are done.** PR #2786 (2026-10-21) added the attested
  run header (`why_runtime.run_header`, stamped on the first event by
  `_Driver._stamp_header`, `src/revl/run.py:1600`) and the three span attributes
  (`otel._header_attributes`, `src/revl/otel.py:250`). PR #2955 (2026-10-25) added the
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
(`src/revl/compiler.py:1425`) resolves any root path out of the `sources` map (keyed by
absolute path) before the disk. The MCP door `_compile_candidate`
(`src/revl/mcp/server.py:1052`) already uses exactly that shape for the co-root case: it
inserts `<candidate>.rvl` into a virtual filesystem and prepends it to `paths`
(`:1080-1092`). So #3477 is a schema key plus routing, not a compiler change,
and it stays behind `compile_under_authoring` (the one compiler door for
transport-carried source, guarded by `tests/test_mcp_authority_gate.py`). The
new key reuses the existing origin vocabulary (`files` + `files_content`,
`src/revl/mcp/persist.py:50-52`, `edit._files_source` at `src/revl/mcp/edit.py:116-150`) so the
snapshot, restore and WAL paths already know how to carry it.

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
`admission` event kind, written by the two places that refuse at a gate that
changes state (`revl run` before boot, and the session's state-changing verbs),
counted by `revl metrics` and exported as a span. No approval-log coupling: the
approval log records tickets, which are a different question.

**D5. The #2202 refactors are output-identical and ratcheted.** Every stage is
a pure code move or extraction with no IR or emitted-text change, gated by the
oracles that already exist (the self-host differential suites
`tests/test_selfhost_*.py`, the census artifact, backend emit tests) plus one
new ratchet test so the hot spots cannot regrow between stages. Measured on
main, every function the audit named has grown 5 to 25 percent in seven weeks
and none of the "smallest refactor" rows has landed, so the ratchet comes
first.

**D6. Every new refusal follows the plain-sentence contract of
`2-language-surface.md` D3.** A refusal an author or operator can meet carries
a `plain` sentence (one, two at most, naming the author's own identifier, no
code, no issue number, no compiler file name) beside its code, and every new
code has a `diagnostics.OTHER_CODES` row (`category`, `guarantee`, `meaning`,
`fix`) so `revl explain <code>` answers. `tests/test_explain_coverage_2028.py`
derives its roster from every `code="..."` string in the tree; a `refusal_code`
on a session refusal is not in that scan, but the row is added anyway so the
operator can ask `revl explain` about it. The MCP server attaches the sentence
with `_plain_field` (`src/revl/mcp/server.py:1303`). The new codes in this document:
`FILES_CONTENT_WITHOUT_FILES`, `FILES_CONTENT_KEY_NOT_IN_FILES` (#3477),
`HOST_NO_FORK` (#3459), `POLICY` and `ATTESTATION` (#2730 trace events, which
are `code=` strings the roster scans). The LSP rename refusal (#2701) is an
LSP `ResponseError` whose message is written to the same plain rule; it has no
diagnostic code because the LSP wire carries none, and `revl explain` is not
involved.

## 2. #3477: `revl_check` over several in-memory files compiled together

**Problem.** `_SOURCE_INPUT` (`src/revl/mcp/server.py:5835`) offers `source` (one file),
`files` (disk) and `modules` (only consulted for `use`). Two files that share
one namespace without `use`, as `revl compile a.rvl b.rvl` compiles them,
cannot be checked without writing them to disk, and their order matters.

**Surface.** One new key in `_SOURCE_INPUT`, inherited by every verb that
spreads it (`revl_check`, `revl_plan`, `revl_admit`, `revl_load`, `revl_swap`,
`revl_gauntlet`): `files_content`, the in-memory text of entries in `files`.

```json
"files_content": {
  "type": "object",
  "description": "in-memory text for entries of `files`, keyed by the path as written in `files` (relative paths resolve against the sanctioned root, as `files` do). A `files` entry with text here is compiled from it and never read from disk; the others are read from disk as before. `files` keeps the order. Files listed here are compiled TOGETHER as one program (no `use` between them); `modules` stays the map for `use` imports."
}
```

Rules: `files` carries the order and the names, `files_content` the text, so
nothing new has to be ordered. `files_content` without `files` is a usage
refusal (`FILES_CONTENT_WITHOUT_FILES`, the `MODULES_WITHOUT_CANDIDATE` shape)
and a key not listed in `files` is a usage refusal naming it
(`FILES_CONTENT_KEY_NOT_IN_FILES`). Both carry a `plain` sentence and a
`revl explain` row (D6). `source` + `files` + `files_content` compiles
`<candidate>.rvl` first, then `files` in order. A `files` entry is jailed
exactly as today (`_PATH_ARGUMENTS`, relative against the sanctioned root,
absolute outside every root refused), whether or not its text is in memory, so
an agent cannot name `/etc/anything` as a diagnostic path. A key that names a
file on disk shadows it for this compile, which is what
`compile_files(..., sources=)` already does for `modules`.

**Keys resolve against the sanctioned roots, at the jail, like `files`.**
Before any handler runs, the path jail rewrites every relative `files` entry
in place to the absolute path it names inside a sanctioned root
(`_absolutise_path_arguments`, `src/revl/mcp/server.py:339`, through `_root_resolved`,
`:313`, which joins the spelling to each root in the operator's order and
never consults the process cwd; issue #2038). `files_content` is a dict, not a
path argument, so its keys would otherwise reach the handler as the caller
wrote them, and an `os.path.abspath(key)` there would resolve against the cwd:
under `--root` a relative key would never equal its rewritten `files` entry,
the match would fail or be refused, and the disk file would be read. So the
jail step at `:612` gains one more rewrite, right after
`_absolutise_path_arguments`: `_absolutise_source_map_keys(arguments, roots,
unadmitted)` rewrites each top-level `files_content` key through
`_root_resolved` (an absolute key gets `_within_roots`'s realpath rule, a
relative key the root join) and appends a key no root admits to `unadmitted`,
so it is refused with the caller's own spelling by the same message `files`
gets. From that point on both `files` entries and `files_content` keys are
root-resolved absolute paths, "the same spelling" is plain equality, and every
later reader (`_compile_candidate`'s `in_memory` map, `_collect_module_keys` at
`:491`, whose `os.path.abspath` on an already absolute key is the identity,
and `_files_source`) sees the one resolved form. The rewrite applies at the top
level of a tool call only (the depth rule of `_collect_path_arguments`, #2033):
a snapshot's nested `sources.files_content` is already keyed by the absolute
paths `persist._materialize` wrote and is left as it is.

**Review response (final review, point 1).** Fixed: the keys are rewritten by
the same `_root_resolved` rule at the same place as `files`, and the handler
never calls `os.path.abspath` on a caller key. Test 9 runs the server with a
cwd that is not the root.

**Why this name.** The review found that `sources`, the first draft's choice,
is the top-level key of a `revl_restore` snapshot (`snap.get("sources")`,
`src/revl/mcp/server.py:4233`; `src/revl/mcp/persist.py:168`) and of the WAL turn bundles
(`src/revl/mcp/session.py:6506`, `:6850`, `:11721`), and that `_collect_sources`
(`src/revl/mcp/server.py:673-686`) and `_collect_module_keys` (`:491-502`) match a key name
at any depth and stop descending at it. Adding `sources` to
`_SOURCE_MAP_ARGUMENTS` would therefore have made the pre-dispatch authoring
check and the `_escaping_use` scan skip every text inside a snapshot. The
candidates `roots` (an `AuthoringTrust` field, `src/revl/mcp/server.py:230`) and
`co_sources` (new vocabulary) were considered. `files_content` is already in
`_SOURCE_MAP_ARGUMENTS` (`:669`), already means "path to source text" at every
depth where it appears (origin records, snapshots, WAL bundles,
`_files_source`), and is never declared by any tool today (the only top-level
uses at `:1551`, `:1733`, `:2593`, `:2681`, `:3017` are server-built origins).
So the walkers classify the new argument correctly with no code change, and
there is no second vocabulary to keep in step (`tools/check_vocabulary_mirrors.py`
already covers these names).

**Review response (finding 1).** Fixed by the rename above; the walkers stay
name-based and the test list below adds the restore-with-extern regression
test.

**Implementation.**

- `src/revl/mcp/server.py`
  - `_SOURCE_INPUT`: add `files_content`. `_SOURCE_MAP_ARGUMENTS` is
    unchanged. The `_unknownargs.check` schema list picks the key up from the
    schema automatically.
  - `_carries_candidate` (`:4723`): unchanged (`files` already counts).
    `_load_shape` (`:2415`): mention `files_content` when present. A new
    `_refuse_files_content_shape(arguments)` in the usage-refusal family
    (`:4563` onward) for the two usage cases above, run from `_tool_check`,
    `_tool_plan`, `_tool_admit`, `_tool_swap` and the load path before
    `compile_under_authoring`. Each refusal is a `_session_error(...,
    category="usage", refusal_code=..., **_plain_field(...))` (the helper at
    `:1303`) with these sentences: `FILES_CONTENT_WITHOUT_FILES`: "`files_content`
    gives text for entries of `files`; list the files, in order, in `files`
    too." `FILES_CONTENT_KEY_NOT_IN_FILES`: "`<key>` has text in
    `files_content` but is not listed in `files`; add it to `files` or drop
    it." Both codes get a `diagnostics.OTHER_CODES` row (`category: "usage"`,
    `guarantee`, `meaning`, `fix`), so `revl explain FILES_CONTENT_WITHOUT_FILES`
    answers (D6).
  - The jail (`:612`): `_absolutise_source_map_keys` as described above,
    beside `_absolutise_path_arguments`; `_SOURCE_MAP_ARGUMENTS` itself is
    unchanged.
  - `compile_under_authoring(source, files, ..., files_content=None)` (`:790`)
    and `_compile_candidate(...)` (`:1052`): merge `files_content` into
    `in_memory` beside the providers and `modules`, keyed by the already
    root-resolved keys the jail wrote (no `os.path.abspath` on a caller key),
    after `_refuse_provider_displacement` (`:991`) has checked the new keys
    against operator providers as it checks `modules` keys. In
    `_compile_once` (`:1080`) the co-root branch becomes additive: `paths =
    ([candidate] if source) + list(files) + co_root_paths` (the `files`
    entries are absolute by then), replacing today's `if source ... elif
    files` (`:1084-1091`). Both arms of the two-compile
    shape (the decision compile under `profile` and the composition compile
    with providers as co-roots, `:1111-1115`) go through `_compile_once`, so
    both see the in-memory roots. The single-`source` case with no `files`
    keeps calling `compile_source`, so existing answers stay byte-identical
    (`tests/test_mcp_check_compile_cost_2194.py` relies on that path).
  - `operator_sources` (issue #1715): the `files` branch already passes
    `_operator_text_of(in_memory, providers)` (`:505`), which returns the
    operator's disk text only for in-memory paths inside the sanctioned roots
    that exist on disk and are not export-directory files. A caller-written
    key for a file that does not exist on disk gets no operator text and is
    wholly the author's; a key that shadows an operator file gets the diff
    rule, exactly as `modules` do today. No change; this is the stated choice.
  - `disk_relative_use` (issue #3152): stays at its default `True`, the same
    as `modules` compile through this door today. `False` is the bridge
    gate's rule for a door whose keys are all caller-written; here the
    `providers` in the same `in_memory` map are the operator's files keyed by
    their real paths, and a relative `use` inside one is the operator's
    layout. Tightening `modules` and `files_content` together is a separate
    issue and is named as such in the PR.
  - The origin record (`:837-842`, `:1551`, `:1733`) already has the
    `files` + `files_content` shape, so `revl_source`, `revl_export`,
    `brief.source`, `persist._materialize` (`src/revl/mcp/persist.py:168`), the snapshot
    `_recompile` (`src/revl/mcp/persist.py:272`) and the WAL bundles need no new key. The
    one behaviour change: `_files_source` (`src/revl/mcp/edit.py:116`) reads disk for a
    `files` entry whose text is not held; with `files_content` the held text
    wins, so `_files_source` takes the caller map as `held` before it reads.
    `revl_edit` on such a composition then works through `compile_virtual`
    (`src/revl/mcp/edit.py:745`) with no second slice.
- `docs/mcp-reference.md:48-60`: a bullet for `files_content` under `files`,
  and the sentence "you pass exactly one form" becomes "`source` and `files`
  may be combined; `files_content` is text for `files`; `modules` is only for
  `use`".
- `tests/test_mcp_authority_gate.py` needs no change: no new compiler call
  site is added. Run it to prove that.

**Tests** (`tests/test_mcp_check_files_content_3477.py`, through
`server.handle` as `tests/test_mcp_check_disk_state_2241.py` does):

1. `a.rvl` declares `fn base() -> Int`, `b.rvl` calls it with no `use`.
   `revl_check {"files": ["a.rvl", "b.rvl"], "files_content": {...}}` returns
   `ok: true` and both in the composition summary. On base this fails with
   the issue #2532 usage refusal: `ok: false`, `category: "usage"`, message
   naming `` `files_content` `` as a key `revl_check` does not declare (the
   `_unknownargs.check` text at `src/revl/mcp/unknownargs.py:118-125`); the test asserts
   that exact shape on base and the green verdict after.
2. Order is honoured: with `files` reversed the verdict equals, byte for
   byte, `compile_files([b, a])` over the same texts written to a tmp dir
   (diagnostic text compared after normalising the paths).
3. No disk read: the tmp cwd holds `a.rvl` with different content; the
   in-memory text wins (the #3395 shape, here for roots).
4. A `files` entry `../escape.rvl`, or an absolute path outside the root,
   with text in `files_content`, is refused with the refusal `files` gets.
5. `files_content` without `files`, and a key not in `files`, are usage
   refusals. `source` + `files` + `files_content` compiles the inline text
   first; `files_content` + `modules` resolves a `use` from `modules`.
6. `revl_load` with `files_content`, then `revl_snapshot`, `revl_unload`,
   `revl_restore`: the restored composition's IR equals the loaded one and
   `revl_source {}` lists the file names in order. The same round trip
   through the WAL turn bundle (`tests/test_mcp_session.py`'s recovery shape).
7. Regression for the walker: a `revl_restore` snapshot whose
   `sources.files_content` declares an `extern` is refused by the authoring
   gate before dispatch, as today (`tests/test_mcp_restore_admission.py`
   gains the case); `revl_check` with a `files_content` text that declares an
   `extern` under the default trust is refused G8 the same way `source` is.
8. Two-compile shape: with an operator `--provider`, a `files_content` root
   that `use`s its own `modules` entry compiles in both arms (the issue #316
   shape).
9. The cwd is not the root: `set_authoring_trust(roots=(root,))` with
   `monkeypatch.chdir(elsewhere)`; `elsewhere/a.rvl` and `root/a.rvl` both
   exist on disk with texts that would each fail differently; `revl_check
   {"files": ["a.rvl", "b.rvl"], "files_content": {"a.rvl": ..., "b.rvl": ...}}`
   compiles the in-memory text (green), the answer's file names are
   `root/a.rvl` and `root/b.rvl`, and a second call with `files_content`
   holding only `a.rvl` reads `root/b.rvl`, never `elsewhere/b.rvl`. Fails on a
   design that used `os.path.abspath` on the keys: the match misses and the
   disk text is compiled.
10. D6: the two usage refusals carry `plain` and `refusal_code`;
    `revl explain FILES_CONTENT_WITHOUT_FILES` and `revl explain
    FILES_CONTENT_KEY_NOT_IN_FILES` answer with the catalogue rows;
    `tests/test_explain_coverage_2028.py` passes.

**Review response (finding 7).** Fixed: the origin vocabulary is reused so
snapshot, restore and WAL round-trip without new keys (test 6), the co-root
branch is made additive for both compile arms (test 8), the `operator_sources`
and `disk_relative_use` choices are stated, and test 1 names the on-base
output. Resized to M.

**Open questions and risks.** Diagnostics now carry agent-chosen file names
for text that never existed on disk; they are jailed, and a name that mimics
an operator file (`./app.rvl`) shadows it for this compile only, which is
already true for `modules`. `_files_source` is shared with `revl_edit`'s
held-set path; the change there must keep `require_all` semantics for the
disk case, covered by `tests/test_mcp_check_disk_state_2241.py`.

**Size M. No dependencies.**

## 3. #3459: a host process exposes its running session to the MCP verbs

**Problem.** `SESSION = Session()` (`src/revl/mcp/server.py:1256`) is the only session the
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

**Authoring trust is the host's, set once, and shared.** `AUTHORING` is one
module global (`src/revl/mcp/server.py:221`); `set_authoring_trust` replaces the whole
value (`:224-245`), and the host's own in-process `_tool_check`/`_tool_admit`
calls compile under it too. The listener therefore does not take an
`authoring` argument and never writes `AUTHORING`: the host calls
`set_authoring_trust(...)` once at start-up, as `revl mcp serve` does from its
flags (`src/revl/cli/interop.py:351`), and the docs say plainly that the value is shared
by the host's own calls and every remote operator. The default
(`AuthoringTrust()`, untrusted author, no grants) is also `revl mcp serve`'s.
There is no verb that reaches `set_authoring_trust`, so an attached client
cannot widen it; the test below pins that.

**Review response (finding 6).** Fixed: the listener does not own
`AUTHORING`; the first draft's save/restore is dropped. `OperatorListener`
does not touch it either, so this matches the existing class.

**Lock order.** There is one lock, `transport.binding.lock` (the
`DispatchLock` from `CallerBinding`). `host_turn()` acquires it and runs the
host's code inside it; `HostDispatcher.handle` is called by the transport
already holding it, and calls `around_dispatch(fn)` inside it. So the order is
always: dispatch lock first, then whatever the host's `around_dispatch` takes.
A host whose `around_dispatch` waits on a thread that itself calls
`host_turn()` would deadlock; the rule in the docs is that `around_dispatch`
must not wait on any code path that takes `host_turn()`, and the harness's
`_with_loop_paused` satisfies it (it stops the loop runner, runs the callable
on a loop-free worker, and restarts the runner; nothing in that path takes
the session lock).

**Implementation.**

- `src/revl/mcp/operator_listener.py`: `OperatorListener.__init__` already
  accepts `face=None`, but `start()` raises on it (`:108-109`). Split: move
  the transport construction, `SESSION` swap/restore, `_latched`, `describe`,
  `start` and `stop` into a base `SessionListener(session, ...)` in a new
  `src/revl/mcp/host_listener.py`; `OperatorListener(face, ...)` subclasses
  it, passing `face.session`, and keeps only `check_operator_exposure` and
  `face.attach_operator`/`detach_operator`. The 1553 and 3430 test suites
  prove nothing moved.
- `host_turn()`: a context manager over `self.transport.binding.lock`.
- `HostDispatcher(ServerDispatcher)` in the new module: `handle(message)`
  first reads `params.name` of a `tools/call` and refuses `revl_fork` and
  `revl_fork_confirm` with the server's refusal payload (`_session_error(...,
  category="session", refusal_code="HOST_NO_FORK", **_plain_field("this
  session belongs to a host process that holds it directly, so it cannot be
  forked here; change it in place with `revl_swap`, or ask the host to fork"))`,
  plus an `OTHER_CODES` row for `HOST_NO_FORK`, per D6); then returns `around(lambda: server.handle(message))` when
  `around_dispatch` was given, else `server.handle(message)`. The refusal is
  by tool name, not through `before=`: `CallerBinding.as_caller`
  (`src/revl/mcp/http_transport.py:245-256`) passes `before(session)` only, with no verb.
  Both names map to the `fork` grant (`src/revl/mcp/operator.py:181-182`), so the test
  covers both. Nothing in `http_transport.py` changes.
- Docs: a section "Embedding: a host exposes its session" in
  `docs/mcp-http-transport.md` after "Beside `revl serve --http`", stating
  the shared `AUTHORING`, the lock order and the fork refusal; a line in
  `docs/mcp-reference.md` under the session verbs.
- Consumer: `revl-harness/tools/harness_evolve_bridge.py:225-233` and
  `tools/server/app.py:825` replace the `srv.SESSION =` dance with a
  `SessionListener(self.session, around_dispatch=self._with_loop_paused, ...)`
  (revl-harness#1591), a separate PR there.

**Review response (finding 5).** Fixed: the fork refusal moves into
`HostDispatcher.handle` keyed on the tool name, and both fork verbs are
tested.

**Tests** (`tests/test_host_session_listener_3459.py`, gated `@needs_runtime`
like `tests/test_mcp_serve.py`; HTTP client helpers copied from
`tests/test_serve_http_operator_listener_1553.py:122-160`):

1. A `Session()` loads a two-component composition in-process with no face.
   `SessionListener.start()` on port 0 with a profile granting operator `ops`
   `swap` and `undo` (`operator.TOOL_VERB` at `src/revl/mcp/operator.py:52` maps
   `revl_swap` to `swap`, `revl_undo` to `undo`, `revl_load` to `load`;
   `revl_check`, `revl_plan` and `revl_admit` have no entry and are not
   grant-gated, which is defensible because `_tool_admit` (`src/revl/mcp/server.py:5044`)
   is a stateless compile against a caller-supplied manifest). Over
   `tools/call`: `revl_check` of a candidate, `revl_plan`, `revl_admit`,
   `revl_swap` of a changed component body, then `revl_undo`. Assert
   `session.generation` moved 1 to 2 to 1 and that a host-side call on the
   swapped component observed the new behaviour between the two. Fails today:
   nothing in `src/revl/mcp` can be pointed at a host-owned session without a
   face.
2. No credential is 401 before dispatch; a wrong key is 401; an operator whose
   profile lacks `swap` is refused by name (the 3430 shape).
3. Trust cannot widen: `tools/list` on the listener names no verb that
   touches `AUTHORING`; a `revl_check` of a candidate declaring an `extern`
   under the default trust is refused G8 for an authenticated operator;
   `asToken` naming another operator is refused before dispatch; after
   `stop()`, `AUTHORING` is the same object as before `start()` (the listener
   never wrote it).
4. `revl_fork` and `revl_fork_confirm` are refused by `HostDispatcher` for an
   operator who holds the `fork` grant; `server.SESSION` is unchanged after.
5. `host_turn()` and a concurrent request serialise (the 1553 "one lock"
   test shape); with `around_dispatch` set, the request runs inside it (a
   counter in the fake pause function), and `stop()` restores
   `server.SESSION`.
6. A host that constructs no listener: `server.SESSION` is untouched and no
   socket exists (a smoke assertion, so "off by default" is on the record).

**Open questions and risks.** The one-lock model means a long host turn
blocks operator requests, which `docs/mcp-http-transport.md` already names as
a known limit; `revl_estop` still does not queue because the latch path is
unchanged. The host's event loop: `Session.swap` drives the loop with
`run_until_complete`, which is why the harness pauses; `around_dispatch` is
the host's responsibility and the docs say so rather than pausing an
arbitrary loop from inside revl. Whether `revl_admit` should gain a
`TOOL_VERB` entry is a question for the review of the PR, not a blocker.

**Size M.** No revl dependencies. The harness follow-up depends on it.

## 4. #2854: `revl_brief`

Landed in PR #2881; see section 0. Nothing to design in revl.

**Review response (finding 9).** The follow-up is named here so it can be
filed before #2854 is closed; filing issues is outside this document's remit.

Follow-up to file on revl-harness, then close #2854 linking both:

- Title: "Use `revl_brief` once per loop step and measure steps-to-green"
- Body: the evolve loop (`tools/server/app.py`, `tools/harness_evolve_bridge.py`)
  re-reads `revl_state` and artifacts between steps. revl's `revl_brief`
  (inso1337/revl#2854, PR #2881) is a bounded projection of the same state
  (cap 1200 characters). Replace the per-step state read with one
  `revl_brief` call and compare steps-to-green on the existing evolution
  fixtures (`tools/test_evolution_bridge.py`, `tools/test_evolution_native.py`)
  before and after; the acceptance line from #2854 is "the same steps-to-green
  as before or fewer". Report the two counts in the PR.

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
| 2 | `"completionProvider": {"resolveProvider": false, "triggerCharacters": []}` | `textDocument/completion` | `CompletionItem[]`: names visible at the cursor (globals plus the enclosing fn/component locals bound at or before the cursor line) with the hover `detail`, then the keyword set of the lexer |
| 3 | `"renameProvider": {"prepareProvider": true}` | `textDocument/prepareRename`, `textDocument/rename` | the identifier range if the rename is safe (below); a `WorkspaceEdit` with one `TextEdit` per reference and the declaration; `null` with an error message otherwise |

Worker ops (`crates/revl-lsp/reference/worker.py`), one per request, same
envelope as the existing four: `documentSymbol {text, filename, uri}`,
`references {text, filename, uri, line, character, includeDeclaration}`,
`completion {text, filename, line, character}`, `prepareRename` and `rename
{..., newName}`.

**Binding positions.** The AST carries lines but no columns
(`analysis._walk_lets` says so, `src/revl/lsp/analysis.py:313`; `src/revl/parser.py:1844`). The
lexer does carry a half-open source span per token (`Token.start`/`end`,
`src/revl/lexer.py:357-365`, since issue #3499), so every column this feature needs
comes from the lexer, not the parser:

- `Symbol` (`src/revl/lsp/analysis.py:198`) gains `bind_line` (the line the name becomes
  visible: the declaration line for globals and parameters, the `let` line
  for locals) and `column` (zero-based, from the first `ident` token with
  that name on `bind_line`, found through the lexer; `find_symbol_column` in
  `src/revl/lsp/document.py:71` stays as the fallback). `end_line` (next top-level
  declaration minus one) gives `DocumentSymbol.range`; `column` gives
  `selectionRange` and the declaration `TextEdit`.
- `SymbolTable.resolve(name, at_line)` (`:222`) changes from "the scope
  contains the line" to "the scope contains the line and `bind_line <=
  at_line`": a local shadows the module name only from its `let` onward. A
  call to the module `pick` on a line before `let pick` in the same component
  then resolves to the module `pick`, which is the language's own rule and
  what hover and definition should have said already. `_add_lets` (`:298`)
  keeps first-binding-wins for the same name within one scope.
- `compute_references` tokenises with `lexer.lex`, keeps `ident` tokens (so
  string, template and comment contents are excluded), resolves each at its
  own line with the rule above, and keeps those that resolve to the same
  `Symbol` (same kind, `bind_line` and `column`). Columns of the hits come
  from the token spans.

**Rename is conservative.** `prepareRename` and `rename` refuse (null plus a
message) when any of these holds: the symbol is `extern`, `service` or a `pub`
declaration (names a host, a cross-file contract or an importer's name); the
symbol is not declared in this document; any `ident` token with the same name
anywhere in the document resolves to a different symbol whose scope overlaps
the renamed symbol's scope (the shadowing case: renaming either side would
change what the other side's tokens mean); or `newName` is already visible at
any reference site (capture). The refusal is an LSP `ResponseError` whose
message follows D6's plain rule: one sentence naming the identifier and the
line that blocks it, for example "`pick` is also bound by `let pick` on line
14, so renaming it would change what that line means; rename the `let` first."
No diagnostic code, since the LSP wire carries none. What remains is the set
of renames whose edit is the full reference set plus the declaration, and
nothing else in the file can be affected.

**Review response (finding 4).** Fixed: binding lines and columns are
recorded (from the lexer's token spans, since the parser has none), resolution
honours the binding line, the fixture adds the call-before-`let` case, and
rename refuses every overlapping-scope and capture case.

**Implementation.**

- `src/revl/lsp/analysis.py`: `Symbol.bind_line`, `Symbol.column`,
  `Symbol.end_line`; the `resolve` rule; `compute_document_symbols`,
  `compute_references`, `compute_completions` (`SymbolTable.visible(at_line)`
  returns globals plus the innermost scope's locals with `bind_line <=
  at_line`; keywords from the lexer's keyword table), `compute_prepare_rename`,
  `compute_rename`. Hover and definition pick up the binding rule for free.
- `src/revl/lsp/server.py`: four method arms in `handle`, wrappers in the
  `_locate` shape, the capability lines in `_initialize_result`.
- `crates/revl-lsp/reference/worker.py`: the ops, each calling the analysis
  function by name.
- `crates/revl-lsp/src/engine.rs`: forwarding methods beside
  `hover`/`definition`. `crates/revl-lsp/src/server.rs`: arms at `:104-113`,
  capability lines at `:344-355`, the unit test at `:411` extended.
  `native.rs` is untouched in slice 1 (D2), but its `definition` must agree
  with the new binding rule; the agreement test will show whether
  `revl_gate::symbols` already resolves by binding line, and if not the
  native path falls back to the reference for a name a local shadows (which
  `native.rs` already does for "one a local might shadow").
- `crates/revl-lsp/tests/reference_agreement.rs`: add the four requests to
  the per-document request stream in `binary_matches_the_reference_byte_for_byte`.
- Fixture: `tests/fixtures/lsp/navigation.rvl` with a `fn pick`, a service, a
  type, an extern, a `pub fn`, and a component whose body calls the module
  `pick` first, then binds `let pick`, then uses the local; shared by
  `tests/test_lsp.py` and the Rust corpus (the corpus is inline strings today;
  add the file's text as one more entry).
- Docs: a new `docs/lsp.md` ("Editor support") listing the capabilities per
  slice, the rename refusal rules and the setup for the two servers;
  `crates/revl-lsp/README.md` section "What is native, and what is not" gains
  the four reference-only verbs.

**Tests that fail before and pass after** (slice 1): in `tests/test_lsp.py`,
`test_initialize_advertises_the_slice_one_capabilities` (`:136`) updated to
the new set; `test_document_symbol_lists_declarations_in_source_order`;
`test_references_for_a_function_exclude_shadowing_locals` (the module call
sites, including the one before the `let`, and not the local's uses);
`test_a_call_before_the_let_resolves_to_the_module_name` (definition, fails
today because `resolve` ignores the binding line);
`test_references_without_declaration_omits_the_declaration_site`;
`test_unknown_request_is_a_method_not_found_error` (`:188`) currently uses
`textDocument/rename` as its unknown method and must switch to another name
by slice 3. Slice 3 adds `test_rename_refuses_when_a_local_shadows_the_name`
and `test_rename_refuses_a_pub_declaration`. In Rust,
`initialize_advertises_the_reference_capabilities` and the agreement corpus
run.

**Open questions and risks.** Scope ends are still line-granular (a scope
runs to the next top-level declaration), so two sibling blocks inside one
function that each bind the same name are one scope; first-binding-wins then
applies and rename refuses them under the overlap rule, which is safe but
coarse. Completion of keywords needs a stable keyword list from `lexer.py`;
if the lexer derives it from a dict, export it as a tuple.

**Size:** slice 1 M, slice 2 S, slice 3 M. No dependencies on the other
issues.

## 6. #2730 slice 3: admission rejections

**Problem.** Slices 1 and 2 are landed (section 0). The gate refuses before a
trace exists, so `revl metrics` cannot count rejections by cause.

**Surface.**

- Trace: a new event kind `ADMISSION = "admission"` in `why_runtime.py` (v3
  stays v3, additive like `residue`), built by
  `make_admission_event(seq, gen, code, category, door)`:

  ```json
  {"schema": 3, "seq": 0, "gen": 0, "event": "admission", "verdict": "refused",
   "code": "T3", "category": "admission", "door": "run", "ts": 0.0}
  ```

  `door` is `run`, `swap`, `load` or `update`. No message text, no file name:
  a refusal message can quote source. `component` and `transition` are
  absent, as on `residue`. An admission event never carries the attested
  `run` header: in `revl run` every admission refusal happens before the
  attestation is loaded (`src/revl/run.py:3434`, after the refusals at `:3378`,
  `:3405`, `:3420`), and the fourth refusal (`:3436`) is the attestation
  itself failing to bind, so there is never a bound header to write.
- Metrics: `compute_metrics` gains `"admission_rejections": {"total": n,
  "by_code": {...}, "by_door": {...}}`; `render` prints a fourth block; a
  trace without the kind reports `total: 0` (documented as "not recorded", as
  the residue section already says).
- Spans: `build_spans` maps the event to an error span named `admission` with
  `revl.admission.code` and `revl.admission.door`, beside the `residue` span.

**Review response (finding 2).** Fixed: the header parameter and the former
test 2 are dropped; the design states that an admission event never carries
the header. The former test 1 alternative (an `extern` refused by the
manifest) fails at `lifecycle.COMPILE` (`src/revl/run.py:3398`) and is replaced by the
open-hole case only.

**What is counted.** An admission rejection is a refusal by a gate that
would have changed state had it admitted:

- `revl run`: the `_fail(..., lifecycle.ADMISSION)` returns for
  `refuse_admission` (`src/revl/run.py:3405`; code `T3`, category `admission`,
  `holes.py`) and the two `--policy` refusals (`:3378`, `:3420`; recorded as
  code `POLICY`, category `policy`, since `_policy_refusal` returns text with
  no diagnostic code). The attestation-bind failure at `:3436` is also an
  ADMISSION-stage failure and is recorded as code `ATTESTATION`.
- The session: `revl_swap`, `revl_load` and `revl_update_apply` (the verbs
  `operator.TOOL_VERB` maps to `swap`/`load`; `revl_update_apply` answers to
  `swap`). `revl_check` and `revl_admit` are questions: `_tool_admit`
  (`src/revl/mcp/server.py:5044`) compiles against a manifest the caller supplies and
  changes nothing, so counting it would let any caller add rejections to the
  running composition's trace by sending junk manifests. `revl_restore` is
  out of scope here (it replaces the session from a snapshot; adding it later
  is one name in the set).
- The filter is "the verb's answer is `ok: false` and carries a diagnostic
  `code`", with these exclusions: `category` in `usage`, `session`,
  `internal` (the server's own refusal families, `server.py`
  `_session_error` callers), and operator denials from `_operator.decide`
  (`src/revl/mcp/server.py:8486`), which carry a `refusal_code` and no diagnostic `code`.
  Everything else with a `code` is a gate refusal of the candidate: the
  compiler's G1 to G9 (categories `admission`, `linking`, `binding`,
  `requirement`, `ordering` as `diagnostics.classify` assigns them,
  `src/revl/diagnostics.py:630-645`), A1 to A6, T1 to T3, `PRELUDE`, and the swap
  gate's own refusals with a code (`blast-radius`, the served-surface change
  of #3430). The filter is on the presence of a diagnostic code, not on
  `category == "admission"`, precisely because a G2 provision conflict is
  classified `linking` and a dependency cycle `linking`, and both are
  rejections of the candidate at the swap gate.

**Review response (finding 3).** Fixed: `revl_admit` is treated as a
question like `revl_check`; the counted verbs are the state-changing ones;
the filter is defined by code presence with the named exclusions, and the
codes it covers are listed; a G2 swap refusal is tested.

**Implementation.**

- `src/revl/why_runtime.py`: the constant, the builder, the docstring list of
  kinds at `:40-50`.
- `src/revl/run.py`: the four `_fail(..., lifecycle.ADMISSION)` returns go
  through a new `_fail_admission(args, code, category, door="run")` that,
  when `args.trace` is set, writes a one-event trace with
  `why_runtime.write_trace`, then calls `_fail`. The code is `exc.code` for
  the `RevlError` from `refuse_admission`, `POLICY` for the policy refusals,
  `ATTESTATION` for the bind failure. `POLICY` and `ATTESTATION` are new
  `code=` strings, so each gets a `diagnostics.OTHER_CODES` row (`category:
  "admission"`, the guarantee being the `--policy` gate and the attestation
  binding rule respectively, with `meaning` and `fix`), and
  `tests/test_explain_coverage_2028.py` stays green (D6). They are counts in a
  trace, not refusals an author reads, so they carry no `plain` sentence; the
  refusal the operator sees is the existing `_fail` text, unchanged.
- MCP session: one hook beside `_brief.observe` in `server.handle`
  (`src/revl/mcp/server.py:8354`): `_gate_record.observe(SESSION, verb, payload)` in a new
  `src/revl/mcp/gate_record.py`, which applies the filter above for `verb in
  {"revl_swap", "revl_load", "revl_update_apply"}` (the hatch resolves to the
  real verb name before this point, `:8382`) and appends an `admission` event
  through the driver when `SESSION._driver is not None and
  SESSION._driver.tracing`. `_Driver` gains `record_admission(code, category,
  door)` next to `_record` (`src/revl/run.py:1609`), stamping the header the same way
  `_record` does (for a live session with an attested boot that is the
  correct header: the composition that refused the candidate is the attested
  one).
- `src/revl/metrics.py`: `_admission_metrics(events)` in the shape of
  `_residue_metrics` (`:120`); `compute_metrics` (`:215`) and `render`
  (`:251`).
- `src/revl/otel.py`: the span mapping in `build_spans` (`:267`).
- `docs/revl-metrics.md`: an "Admission rejections (counter)" section after
  residue, listing the doors, the codes and the exclusions, and the sentence
  at `:143` ("Not counted here: admission rejections") removed.
  `docs/why-runtime.md`: the event, and the note that `revl run --trace` now
  writes the file on an admission refusal as well as on boot.

**Tests** (`tests/test_admission_event_2730.py`):

1. `revl run --trace t.jsonl` on a program with an open typed hole exits
   nonzero, and `t.jsonl` holds exactly one `admission` event with code `T3`,
   `door: "run"` and no `run` header. Fails today: no trace file is written
   on an admission failure.
2. `revl metrics --json t.jsonl` reports `admission_rejections.total == 1`
   and `by_code.T3 == 1`; a slice-2 trace reports `0`.
3. MCP: load a composition with tracing on (`Session._slo_arm_trace` or the
   driver flag), `revl_swap` a candidate that provides a key the running
   composition already provides (G2, `provision conflict`, category
   `linking`): one `admission` event, `door: "swap"`, `code: "G2"`. Then a
   refused `revl_check`, a refused `revl_admit` against a junk manifest, and
   a `revl_swap` usage refusal (`DRAFT_HELD` shape) each add none.
4. `build_spans` yields one error span named `admission` with the two
   attributes.

**Open questions and risks.** Writing a trace on refusal changes `revl run
--trace`'s file side effect from "only on boot" to "also on refusal"; the
file is the one the operator named, so this is expected, and
`docs/why-runtime.md` says it. A `POLICY` code is a new code outside the
diagnostic families; if the review prefers, the policy refusals can be left
uncounted in slice 3 and the doc says so.

**Size S.** Depends on nothing; the MCP half reads the hook shape PR #2881
established.

## 7. #2202: complexity hot spots, staged

**Re-measured on main** (function lengths and branch counts from an AST walk
of main's files, counting `if`/`for`/`while`/`try`/`with`/`match`/`IfExp`/
`BoolOp`/`except` nodes; "commits" is `git rev-list --count origin/main --
<path>`, the branch's whole history, which begins 2026-08-16):

| file | lines | commits on main (all history) | largest functions now (audit figure in brackets) |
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

**Review response (finding 8, column label).** Relabelled. The counts are
all-time for the branch: the repository's history begins 2026-08-16 (first
commit on `origin/main`), so "since 2026-08-16" and "all history" are the same
set; the review's own `git rev-list --count origin/main -- <path>` figures
match the table.

Every row grew. `src/revl/cli/audit.py` does not exist; `_run_audit` is still
in `__main__.py` (`:514`), dispatched at `:1877`. The two pure-expression
lowerers still exist side by side (`_lower_pure_expr_node` at `src/revl/lower.py:8023`,
`_lower_component_pure_expr_node` at `:10877`), and their `ExprBin`/`ExprUn`
arms (`:8115-8160` and `:11420-11475`) are the same decision written twice:
the only differences are the recursive call and the type oracle (`infer_ast`
on the AST versus `infer_ir` on the lowered children), plus one error message.

**Stage 0 (S): the ratchet.** `tools/function_sizes.py` (the AST walk above,
30 lines) and `tests/test_function_size_budget.py` reading
`tests/fixtures/function_size_budget.json`: for each file in the table, the
recorded length of each function over 150 lines is a ceiling, and a function
not in the file may not exceed 150 lines. The test fails on growth. Raising a
ceiling is allowed, with a rule: the JSON entry carries a `"raised"` list of
`{"to": N, "why": "<one line>", "pr": <number>}` records, the test fails when a
ceiling rose without a new record, and the PR that raises one says so in its
title. So a feature that genuinely has to grow `_lower_provide` can land, on
the record, and a quiet raise cannot. Without this the measured regrowth
continues between stages. Lands first, alone.

**Review response (finding 8, ratchet).** Fixed: the raise-with-reason rule
above.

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
backend lifecycle tests, the census artifact).

**Stage 2b (S, its own PR): rust `_snake` as the one name authority
(QUAL-03).** Publishing `_snake` (`backends/rust/emit.py:1836`) and routing
the other spellings through it can change emitted identifiers wherever two
spellings disagreed today, so it is not output-identical and does not belong
in a Stage 2 extraction PR. It lands alone, with a diff of the emitted corpus
attached and every changed identifier explained.

**Review response (finding 8, `_snake`).** Fixed: separated into Stage 2b.

**Stage 3 (S): `_run_audit` out of `__main__.py`.** Move `_run_audit`
(`:514`, 502 lines) and `_print_table` to `src/revl/cli/audit.py`, registered
through the `_deferred(".cli.audit", "_run_audit")` pattern already used for
`change.py` (`src/revl/__main__.py:57-64`); then split it by output section (the audit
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
(`src/revl/placement.py:4368`, 1870 lines, 325 branches) gets one adapter object per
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

**Size L overall; stages 0, 2b and 3 are S, 1, 2, 4, 5, 6 are M, 7 is L.** No
dependencies on the other issues; stage 0 before everything else in this
group.

## 8. Recommended landing order

1. **#2854**: file the revl-harness follow-up named in section 4, then close
   (landed in PR #2881).
2. **#3477** (M): `files_content` beside `files`, routed through the existing
   door; the walkers need no change because the name is already theirs. It
   does not land under any other name without the walker regression test.
3. **#2730 slice 3** (S): one event kind, two record points, one metric;
   closes the issue.
4. **#2202 stage 0** (S) then **stage 3** (S): the ratchet, and the one move
   that was already the pattern for slo and interop.
5. **#2701 slice 1** (M): documentSymbol and references, reference-only, with
   binding-line resolution, held by the agreement corpus.
6. **#3459** (M): `SessionListener` extracted from `OperatorListener`; then
   the harness consumer in revl-harness.
7. **#2202 stages 1, 2 and 2b** (small PRs), **#2701 slices 2 and 3**, then
   **#2202 stages 4 to 7**.
