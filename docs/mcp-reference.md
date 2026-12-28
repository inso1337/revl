# revl MCP verb reference

Every verb the `revl mcp serve` server advertises, its inputs, and what it
returns. This is the complete set, verified against `src/revl/mcp/server.py`
(the `TOOLS` registry and its handlers) and `src/revl/mcp/query_tools.py` (the
query verbs appended to it).

<!-- docgen:mcp-verb-count begin -->
The server has exactly the verbs below, one section each (`python3 tools/docgen.py --show mcp-verb-count` counts them). By default `tools/list` advertises the core tier and `revl_verbs` returns the rest - or calls one, given `name` and `args`; see "Find a verb".
<!-- docgen:mcp-verb-count end -->

Start the server with `revl mcp serve` (see [commands-reference.md](commands-reference.md#revl-mcp)
for its flags). The protocol is JSON over stdio; `tools/list` returns these
verbs and `tools/call` invokes one.

## The authoring loop

The server's `initialize` instructions name the loop an agent should take, in
order, and each verb on it opens its description with "Authoring loop step N of
6" (issue #1704; the text lives in `src/revl/mcp/authoring_loop.py`):

1. **reuse:** `revl_resolve` returns an existing component with its source and
   manifest, so nothing is generated.
2. **scaffold:** `revl_scaffold` returns a typed skeleton whose unknowns are
   `hole[T]`, each with a fillSpec.
3. **fill:** one hole at a time from its fillSpec. Write the expression into the
   draft and re-run `revl_check`, or send `revl_edit {hole, expr}` once the
   composition is running.
4. **preflight:** `revl_query_withdraw` gives the exact blast radius of replacing
   or removing a component. `revl_edit`, `revl_swap` and `revl_change` return
   it in `blastRadius` for the components they touch, and `revl_plan` shows
   what a swap would do. For the test impact of changed repository files, pass
   their paths to `revl_affected_tests`; it returns the same selection as the
   pre-merge selector, including `FULL` and a reason when it cannot narrow.
5. **check:** `revl_check` returns `selfCheck`, every guarantee G1-G9 as pass or
   fail with the code and the fix. Called with no candidate it checks the
   composition the session holds, so the loop can verify what steps 1-4 built
   without re-sending it.
6. **commit:** `revl_admit` against the running manifest, then `revl_swap`.
   `revl_edit` re-admits and swaps on its own. On a cold start, use `revl_load`.

Between steps, `revl_brief` answers where the loop stands and what to call next
in one small answer, instead of re-reading `revl_state` (issue #2854).

## How to read this

**Source input.** Every verb that takes a candidate composition accepts the
same three-way input, and you pass exactly one form:

- `source` - inline `.rvl` text (use this for a generated component; it is
  never written to disk).
- `files` - an array of `.rvl` paths, absolute or relative. A relative path
  resolves against the operator's sanctioned root(s), not the server's cwd; an
  absolute one outside every root is refused.
- `files` are compiled together in the order given and share one namespace,
  as `revl compile a.rvl b.rvl` does.
- `modules` - in-memory sources keyed by path: the text of a `use` import,
  keyed by the path the import names, or of a `files` entry, keyed by that
  entry. So a multi-module candidate, or several files compiled together
  without `use`, is checked without touching the filesystem.

Verbs marked "defaults to the loaded session" may be called with none of these,
in which case they act on the composition the server already holds.

**Safety annotations.** Each verb carries `readOnlyHint` and `destructiveHint`,
derived from what the handler does, not asserted loosely. Read-only verbs never
mutate the running session; destructive verbs can replace or tear down a
generation. The table names both.

**Rejections carry their fix.** A rejected candidate returns a structured
diagnostic - `code`, `guarantee`, `expected`/`actual`, and, since roadmap item
286, a `fix` field: the exact one-line rewrite that satisfies the guarantee,
beside the guarantee itself. This comes from `revl.diagnostics.classify()` and
flows through `revl_check`, `revl_gauntlet`, `revl_edit`, and every other verb
that admits, so an agent gets rule + call-chain + fix in one response, never a
second round-trip. A rejected candidate never deploys: the compile runs before
the transition, so the running system keeps serving.

**Every error in the file, in one check.** The check does not stop at the first
error: it recovers at the next statement and the next declaration (a `fn`,
`test`, `prop test` or component body), so `diagnostics` lists every error the
file has, in source order, each with its file and line (issue #3969). The first
entry is exactly what a single-error check reported, so a consumer that reads
only `diagnostics[0]` sees no change. An error caused only by an earlier one is
not listed: a binding whose initializer refused is poisoned, and its later uses
say nothing. The list is cut at twenty, and `more` then carries the count left
out (absent when the list is complete). A parse error still stops the file, as
one diagnostic. The text form (`revl test`, `revl compile`) is the same list,
ending in `and N more errors` when cut. The checks that run before any body
(type tables, signatures, the fn name scan) and the passes that run after the
fn bodies (extern bodies, secrets, default parameters, the async colouring)
still stop at their first refusal; a refusal from one of the later passes is
reported once the body errors are fixed, since the bodies it read may be
incomplete.

**Refusals carry their next call.** A refusal with a known remedy returns it as
data in `next`, beside the prose (issue #1691):

```json
"next": {"tool": "revl_load", "arguments": {"files": ["app.rvl"]}, "ready": true}
```

`tool` is the verb to call and `arguments` its arguments, pre-filled from what
the session holds. `ready` is true when `arguments`, sent as-is, are expected to
succeed. When it is false, `needs` says what the caller must add. Where several
remedies exist, `next` is a list in preference order. A remedy no MCP call can
perform (an operator has to act outside the session) is an operator step
instead, `{"operator": "<what to do>", "ready": false}`. The refusal's message
ends with the same remedy in words, so the two never disagree. Remedies today:

| Refusal | `next` |
| ------- | ------ |
| nothing is loaded (any verb that acts on the running composition) | `revl_load` with the `source`/`files`/`modules` this session last ran, `ready`; or with nothing, not ready, when it never ran one |
| a runtime verb on a server whose interpreter cannot import cordis (below) | an operator step: run `backends/python/setup.sh`, then restart the server |
| the held-source note on a refused or failed answer: `revl_load {files}` on a warm session with nothing to boot, a `revl_check {files}` that read a differing disk file and failed, and the unload that would discard an unexported edit of a loaded composition | `revl_export {}`, `ready` |

A composition loaded from `files` is edited and swapped by name directly, and
the server holds its text from the load on (issue #1842), so neither needs a
load remedy.

**The answer envelope (MCP verbs and CLI `--json`).** The MCP verbs converted
by issue #2858 and the CLI `--json` answers named below answer in one envelope,
additive to every key they returned before. This table is generated from
`revl.answer` by `python3 tools/docgen.py --write`:

<!-- docgen:answer-envelope begin -->
| field | meaning |
| ----- | ------- |
| `ok` | did the call answer at all (this one is on every verb) |
| `verdict` | `passed`, `failed` or `refused` |
| `payloadKey` | the key in the same answer that carries the verb's substance (the table below names it per verb) |
| `refusal` | present when `verdict` is `refused`: `code`, `category`, `message`, `location`, `repair`, and `plain` when the refusing diagnostic has one |

| answer | surface | `payloadKey` |
| ------ | ------- | ------------ |
| `revl_apply_repair` | MCP | `repaired` |
| `revl_check` | MCP | `selfCheck` |
| `revl_test_run` | MCP | `tests` |
| `revl explain --json` | CLI | `code` |
| `revl query --json` | CLI | `query` |
<!-- docgen:answer-envelope end -->

`failed` is a verdict about what was checked: the call ran, and the composition
did not compile (so `diagnostics` and `selfCheck` explain it) or the suite had a
failing test (so `tests` and `counts` explain it). `refused` is about the call
itself: it did not run, and `refusal` names the argument to change (`location`)
and how to change it (`repair`), so nothing has to parse the message. A
refusal's `code` and `category` come from one registry,
`revl.answer.REFUSALS`, and a converted handler can emit no code the registry
does not hold: an unregistered code raises when the refusal is built, rather
than reaching an answer.

The CLI `--json` answers of `revl explain` and `revl query` carry the same
envelope (`revl.answer.CLI_PAYLOAD_KEYS`): `payloadKey` is `code` and `query`,
and a refusal draws its code from the same registry (`UNKNOWN_CODE` for an
explain of a code the compiler does not carry, `UNKNOWN_TARGET` for a query
naming something the composition does not declare).

**The author's sentence (`plain`).** A refusal of the untrusted-author profile
(new host code, a file read, a self-chosen realm, a self-minted declassifier,
an ungranted service) carries `plain`: one sentence for the person who wrote
the source, naming their own identifier and no code, item number or profile
term, for example "This change may not carry its own code for the machine it
runs on: remove `peek` and use what you have been given." A product shows that
sentence to its user and keeps `code`, `message` and `hint` for whoever wants
them. The sentences live in `revl.admit_profile.PLAIN` for the profile's own
refusals (issue #3432) and in `revl.plain.PLAIN` for the other refusals an
untrusted author can meet (issue #3498). It rides every diagnostic built from the compile refusal (`revl_check`,
`revl_load`, `revl_swap` and `--json-diagnostics`), the answer's `refusal`, and
the session refusals that rewrap one (a `revl_rollback` that would move a
provider out of its realm). The in-language `admit(...)` verdict, the gate's
`admit` and `propose` results and a `GateError` over a refusal carry it as
`plain` beside `message` and `code`. The gate's `Verdict.to_json()`, the wire
shape shared with the native gate, does not.

**Refusal codes.** The stable contract across the converted verbs. Message text
stays free to improve; a script or an agent branches on the code and its
category. This table is generated from the registry by
`python3 tools/docgen.py --write`, so it cannot drift from what the handlers
emit.

<!-- docgen:mcp-refusal-codes begin -->
| code | category | meaning |
| ---- | -------- | ------- |
| `ADMISSION_REFUSED` | admission | a path argument or an import left what the operator sanctioned |
| `ALL_SKIPPED` | usage | every selected test was skipped, and a skipped run is not a passing run |
| `AUTHORING_REFUSED` | admission | the candidate carried host code the session's authoring trust does not admit |
| `BAD_CWD` | usage | the working directory was missing, was not a string, or is not a directory |
| `BAD_SELECTION` | usage | the test selection was not a non-empty array of test paths or node ids, or one of its entries named nothing runnable |
| `BAD_TIMEOUT` | usage | the timeout was not a positive number of seconds |
| `DRAFT_HELD` | usage | a candidate was sent while an edit draft is held; checking it would replace the working set the draft is filling |
| `EMPTY_SELECTION` | usage | the test selection was empty, so a run over nothing would read as green |
| `HOST_NO_FORK` | session | the session belongs to a host process that holds it directly, so a fork, which would replace it with a branch the host does not hold, is refused on the host listener |
| `INTERNAL_REFUSED` | internal | the verb failed while answering |
| `LEASE_REFUSED` | lease | another operator holds a lease on a component this call would replace |
| `MODULES_WITHOUT_CANDIDATE` | usage | `modules` are the in-memory `use` imports of a candidate and do not name a candidate by themselves |
| `NOTHING_TO_CHECK` | session | the held composition carries no source text that could be recompiled, so there is no check to make |
| `NO_CANDIDATE` | usage | the call named no candidate and the session held no composition to check instead |
| `NO_TESTS_COLLECTED` | usage | the selection collected no test, so there is no result to report |
| `OPERATOR_REFUSED` | operator | the bound operator profile does not allow this management action |
| `OUTSIDE_ROOT` | admission | the test selection or its working directory leaves the operator-sanctioned root(s), and a selection is confined like every other path argument |
| `RUNTIME_REFUSED` | runtime | the verb's runtime could not do what the call asked |
| `SESSION_REFUSED` | session | the call did not fit the state the session held |
| `SESSION_TAKES_NO_CANDIDATE` | usage | `session: true` asks to check the composition the session holds, so the call may not carry a `source`/`files` candidate of its own |
| `STALE_REPAIR` | session | `repairId` was minted before a load, swap, rollback or undo moved the session's unit of work, so the candidate it repairs no longer belongs to this unit |
| `TEST_RUN_FAILED` | runtime | the test runner could not be started by this server's interpreter |
| `TIMEOUT` | runtime | the selected tests did not finish inside the timeout |
| `UNKNOWN_CODE` | usage | `revl explain` was given a code that no diagnostic of this compiler carries, or one the evolution curriculum reserves |
| `UNKNOWN_REPAIR` | usage | `repairId` names no repair this session minted: no refusing `revl_check` issued it, or it has been dropped to keep the store bounded |
| `UNKNOWN_TARGET` | usage | a `revl query` named a component, service, key or verb the composition does not declare |
| `USAGE` | usage | the call's arguments did not satisfy the verb's input contract |
<!-- docgen:mcp-refusal-codes end -->

**Refusals carry their repair.** A refusal whose class the compiler already
knows how to repair returns the minimal repair as data in `repair`, beside the
diagnostics (issue #2845):

```json
"repair": {"target": "<candidate>.rvl:2 record literal for `Point`",
           "edit": "add the field `y` in the literal checked against `Point`",
           "reason": "T1: a record literal must carry exactly the fields its declared record type declares"}
```

`target` names the smallest thing to change: a `file:line` locator plus what
sits there, a template name, or a handoff key. `edit` is the one edit that
closes the refusal; where the repair is a call rather than an edit, `command`
plays that role. `reason` is the rule that refused, in one sentence. A definite
mismatch whose minimal edit the compiler cannot name still carries `repair`: no
`edit` or `command`, and `"known": false`, so a caller reads "checked, nothing
known" rather than a missing field. `repair` is additive, and the diagnostics
beside it keep every field and every message they carried before.

Repairs today:

| Refusal | `repair` |
| ------- | -------- |
| a type mismatch of a shape the checker can repair (`typecheck.mismatch`, used by the typecheck and the lower stages) | `target` the position, `edit` the unwrap of an `Opt[...]`, or the `Auth.validate` step that mints the `Principal` |
| a record literal that does not match its declared record (the checker's check position and the lowered IR check) | `target` the literal's `file:line`, `edit` the fields to add or drop |
| any other definite type mismatch | `target` the position, no `edit`, `known: false` |
| `STATE_UNDISCLOSED` on a changed live template | `target` the template name, `edit` re-declare it with the text gen N runs, or quiesce the live instances with `revl_unload` |
| `STATE_UNDISCLOSED` on an incompatible `handoff` accept type | `target` the handoff key, `edit` declare an accept type that holds the running export, or drop the handoff so the successor starts cold |
| `CeilingExceeded` from `revl_call` or `revl_act` (a declared `calls`, `size` or `time` ceiling) | `target` the ceiling and its capability, `edit` raise the declared limit to the observed spend, or spend at most the limit per activation |
| `CeilingCapsMissing` from `revl_call` or `revl_act` | `target` the emitted crossing, `command` re-emit the program with this checkout's emitter |
| `CeilingUnmetered` from `revl_call` or `revl_act` | `target` the crossing outside an activation, no `edit` or `command`, `known: false` |

**Verbs that need the cordis-py runtime.** Every verb under "Drive a live
session" and the record/replay and halt verbs act on a live composition, and
only `revl_load` can boot one, which needs `cordis`. If the server's interpreter
cannot import it, `revl mcp serve` first looks for the repository's runtime venv
(`backends/python/.venv`, built by `backends/python/setup.sh`). If that venv can
import cordis, the server re-executes under it and says so on stderr. Otherwise
it starts, names the unavailable verbs on stderr and in the `initialize`
instructions, and each of those verbs answers with
`{"ok": false, "refused": true, "unavailable": "cordis-py runtime", "next": ...}`,
`next` being the operator step that fixes it. A few verbs keep working with less: `revl_ship` cannot
`apply`, `revl_gauntlet` and `revl_quarantine` skip their substrate battery,
and the history verbs answer only from an inline `timeline`/`trace`. The lists
live in `src/revl/mcp/runtime_gate.py`, and `revl doctor` reports which case
applies (the `mcp server runtime` line). Set `REVL_MCP_NO_REEXEC=1` to stay on
the current interpreter (issue #1692).

**Every response says what the session holds.** Each `tools/call` result, on
success and refusal alike, ends with the same footer (issue #1693):

```json
"sessionState": {"loaded": true, "generation": 2, "components": ["MemCache"],
                 "dirty": false, "draft": false}
```

| Field | Meaning |
| ----- | ------- |
| `loaded` | a composition is running |
| `generation` | the running generation: 1 after `revl_load`, plus one per swap, edit that swaps, rollback or undo; `null` when nothing is loaded |
| `components` | the running components' names, in load order |
| `dirty` | the server-side working source (what `revl_edit` patches) differs from the source the running generation was admitted from |
| `draft` | an edit with open holes is pending; the working source cannot swap until they are filled |

The footer is computed after the verb ran, so it describes the state the call
left behind. It is named `sessionState` because several verbs already return a
top-level `state` (fiber states). A refusal that changed nothing returns the
same footer as the call before it.

**A repeated refusal is never the same twice.** The server remembers the last
refused call, by verb and a digest of its arguments (key order does not
matter). When the very next call is that same call and it is refused again,
the refusal changes (issue #1694):

- its first diagnostic reads `attempt N of this same call, refused again for
  the same reason: <the reason>. The session now: <the footer in words>`;
- it carries `"repeat": {"attempt": N, "bound": 3}`, and keeps its `next` call;
- from attempt 3 on, it leads with a diagnostic of code `REPEATED_REFUSAL`,
  which says that sending the call unchanged will be refused again and what to
  do instead: send `next`; or, when `next` is an operator step, that an operator
  has to act first; or, with no `next`, change the arguments or the state the
  refusal names.

Different arguments, a different verb, or a call that succeeds resets the count.
A successful response is never rewritten. This `repeat.attempt` counts
refusals of *the same call*; the next section counts refusals on the *unit of
work*, which is a different question.

**Refusals carry the attempt count and the remaining budget.** Since issue
#2690, every refusal from `revl_check` or `revl_admit` carries `attempt`: how
many times those two verdict verbs have refused this unit of work, 1-based.
The unit is the loaded composition at its current generation, so a fresh load,
a new generation (a swap, rollback or undo) or a successful check or admit
starts it again. `attemptsRemaining` says how much of the operator's budget is
left:

```json
{"ok": false, "attempt": 3, "attemptsRemaining": 0,
 "diagnostics": [{"severity": "error", "code": "G2", "...": "..."}]}
```

The budget comes from session configuration, never from the caller:
`revl mcp serve --attempt-limit N`. Without that flag the field is absent, not
a made-up number. The count is advisory: reaching or passing the limit changes
nothing about admission, only what the refusal tells the caller; whether to
keep retrying is the operator's decision. Both values also ride on
`revl_state`'s `loopAxes` report with the other session measures, where
`attempt` is `0` before the first refusal and `attemptsRemaining` is absent
unless a limit was configured. The report is read against the live unit, so
a fresh load's own response and `revl_state` show `attempt: 0` and the full
budget immediately after the load, not the previous unit's count; a failed
load changes neither and keeps the count.

**Changes carry their undo.** Since issue #1703, a successful call to a verb
that mutates the session answers with `undo: {tool, arguments}`: the one call
that returns the session to where it was, byte for byte (the snapshot's
`sources` and `manifest`). A load's undo is `revl_unload`, an unload's is a
`revl_restore` of what ran, and a swap, edit, committed `revl_change`, undo,
rollback, restore or applied ship/repair answers with `revl_undo` back to the
earlier generation; a fresh `revl_lease` claim answers with its release. A verb
with no exact inverse says so: `undo: null` and an `undoReason` (an emission
cannot be un-emitted, a halt or an approval is recorded evidence, and
`revl_export` keeps no copy of the disk contents it replaced). `undoDepth` is how many changes
`revl_step_back` with no arguments can still revert. A refused call changed
nothing and carries no undo field. The byte-for-byte promise covers sources and
manifest, not running state: `revl_undo` starts the earlier generation cold, so
when a running component holds live state the undo would drop, the response
also carries an `undoNote` naming it (issue #2346).

**Every response can say which compiler answered.** Since issue #2007, the
`initialize` result's `serverInfo` block and every `revl_state` payload carry
the identity of the process that answered:

```json
"serverInfo": {"name": "revl", "version": "2.0",
               "revision": "8a2eb872b7350c004555a4290bde2d7fcf960fd8",
               "source_digest": "c7e7f647073de315646c5007fd1d43ab54d9bf023ee35d748c6879233c181a73"}
```

| Field | Meaning |
| ----- | ------- |
| `revision` | the commit the package was imported from (`git rev-parse HEAD`), or a build id `revl-<version>` when the server is not running from a checkout |
| `source_digest` | sha256 over the compiler's own `*.py`, by path and by content |

`revl_state` carries both fields at the top level, on the not-loaded branch too,
so the identity is available before anything is loaded. The revision says *which
commit*, the digest says *which bytes*: a checkout at the pinned commit whose
working tree has been edited reports the pinned revision and a digest the pin
does not name. `revl.mcp.identity` reads them (`identity()`) and compares them
(`assert_identity(payload, revision=..., source_digest=...)`), the latter
raising `IdentityMismatch`, naming both values, rather than warning, because a
tool answering from the wrong tree is otherwise indistinguishable from one
answering correctly.

The same block rides on the other MCP wires this package serves. A
`server/discover` result carries `serverInfo` under the reserved
`_meta["io.modelcontextprotocol/serverInfo"]` key rather than at the top level,
as does every result of the HTTP transport; `assert_identity` accepts that
shape, a whole JSON-RPC response, or the block on its own. `revl mcp serve --mcp
<composition>` serves a composition's own tools and advertises no `revl_state`,
so its `initialize` `serverInfo` names the composition in `name` and carries the
answering compiler's identity beside it. Under `revl mcp proxy` the `initialize`
`serverInfo` names the proxy instead; read the compiler's identity off
`revl_state`, whose handler is the compiler server's own, or off
`revl_proxy_verdicts`, whose `upstream` block is the upstream's `serverInfo`.

## The verb set at a glance

<!-- docgen:mcp-verbs begin -->
| verb | read-only | destructive | required inputs |
|---|---|---|---|
| `revl_check` | yes | no | - (source) |
| `revl_apply_repair` | yes | no | `repairId` |
| `revl_admit` | yes | no | `manifest` (source) |
| `revl_plan` | yes | no | - (source) |
| `revl_ship` | no | yes | - (source) |
| `revl_deploy` | no | yes | `placement` |
| `revl_audit` | yes | no | - (source) |
| `revl_tools` | yes | no | - (source) |
| `revl_load` | no | no | - (source) |
| `revl_call` | no | no | `key`, `method` |
| `revl_act` | no | no | `key`, `method` |
| `revl_counterfactual` | yes | no | `at` |
| `revl_affected_tests` | yes | no | `paths` |
| `revl_swap` | no | yes | - (source) |
| `revl_edit` | no | yes | `edits` (source) |
| `revl_knowledge` | no | no | `op` |
| `revl_export` | no | yes | - |
| `revl_change` | no | yes | - (source) |
| `revl_source` | yes | no | - (source) |
| `revl_gauntlet` | yes | no | - (source) |
| `revl_test_run` | no | no | `selection`, `cwd` |
| `revl_quarantine` | yes | no | - (source) |
| `revl_repair` | no | yes | `component` |
| `revl_rollback` | no | yes | - |
| `revl_undo` | no | yes | - |
| `revl_unload` | no | yes | - |
| `revl_commit` | yes | no | - |
| `revl_commit_confirm` | no | yes | `hash` |
| `revl_abort` | no | yes | - |
| `revl_estop` | no | yes | - |
| `revl_estop_report` | yes | no | - |
| `revl_fork` | yes | no | `at` |
| `revl_fork_confirm` | no | yes | `hash` |
| `revl_approve` | no | no | - |
| `revl_revoke` | no | no | - |
| `revl_escalate` | no | no | `hash` |
| `revl_override` | no | yes | `hash`, `reason` |
| `revl_quorum` | yes | no | `hash` |
| `revl_approvals` | yes | no | `action` |
| `revl_distillation_offers` | yes | no | - |
| `revl_apply_distillation` | no | no | `offerId` |
| `revl_revoke_distillation` | no | no | `rule` |
| `revl_brief` | yes | no | - |
| `revl_state` | yes | no | - |
| `revl_lease` | no | no | `component` |
| `revl_snapshot` | yes | no | - |
| `revl_restore` | no | no | `snapshot` |
| `revl_timeline` | yes | no | - |
| `revl_inspect_step` | yes | no | `at` |
| `revl_step_back` | no | yes | - |
| `revl_replay_bisect` | yes | no | `assert` |
| `revl_replay_forward` | no | yes | `from` |
| `revl_grammar` | yes | no | - |
| `revl_idiom` | yes | no | - |
| `revl_scaffold` | yes | no | `service` |
| `revl_fmt` | yes | no | `source` |
| `revl_explain` | yes | no | `code` |
| `revl_resolve` | yes | no | `need` |
| `revl_canary` | yes | no | `realm` |
| `revl_query_emitters` | yes | no | `target` (source) |
| `revl_query_withdraw` | yes | no | `component` (source) |
| `revl_query_dependents` | yes | no | `target` (source) |
| `revl_query_reach` | yes | no | `component` (source) |
| `revl_query_drift` | yes | no | `service` (source) |
| `revl_context` | yes | no | - (source) |
| `revl_live_query` | yes | no | `verb` |
| `revl_history_emitted_between` | yes | no | `from`, `to` |
| `revl_history_lifetime` | yes | no | `component` |
| `revl_verbs` | no | yes | - |
| `revl_update_check` | yes | no | - |
| `revl_update_apply` | no | yes | - |
| `revl_update_status` | yes | no | - |
| `revl_update_rollback` | no | yes | - |
<!-- docgen:mcp-verbs end -->

---

## Effect classes in compile, admit and edit answers

The approval policy decides each call on its checked effect class, the worst
over the call's whole reach (see the class table in
[harness-gate-guide.md](harness-gate-guide.md)). Every verb that compiles,
admits or edits reports it, so a change of class is never discovered by the
first `approvalRequired`:

- `effectClasses` (on `revl_check`, `revl_admit`, `revl_plan`, `revl_ship`,
  `revl_load`, `revl_swap` and `revl_edit`): one entry per provided operation,
  `{key, method, component, class, raisedBy}`. `class` is `a`, `b`, `c`, or
  null for an operation that touches no boundary. `raisedBy` lists the
  crossings at that class, each with a `text` such as
  ``"`emit stage.stage` in Agent"``. A `witnessed` extern reached where its
  inverse is not registered carries `registered: false`, and its `text` says so
  (issue #1707).
- `effectClassChanges` (on `revl_admit`, `revl_plan`, `revl_ship`, `revl_swap`
  and `revl_edit`): every operation whose class differs from the running
  composition, `{key, method, component, before, after}`. An operation added
  by the candidate has `before: null`; one it withdraws has `after: null`.
- `effectClassWarnings` (same verbs): one `EFFECT_CLASS_ROSE` entry for every
  operation whose class ROSE, with `before`, `after`, the `crossings` that
  raised it (the ones at the new class the old reach did not have) and a
  `message`. A class that stays the same or falls is not warned about.

`revl_admit` and `revl_plan` measure the diff against `manifest` (`revl_plan`
falls back to the loaded session); `revl_swap` and `revl_edit` measure it
against the running composition. The report reads the same class map the
per-call decision reads, so the two cannot disagree, and it is computed whether
or not an approval policy is on.

## Find a verb

`tools/list` advertises the core tier by default (issue #1697): the authoring
loop `initialize` describes (`revl_resolve`, `revl_scaffold`, `revl_edit`,
`revl_query_withdraw`, `revl_check`, `revl_admit`, `revl_plan` before a swap,
and `revl_explain` for a diagnostic code), the verbs that run it (`revl_load`, `revl_call`, `revl_swap`),
`revl_export` (the verb that writes the held source out, promoted on measurement
in issue #2625), and `revl_verbs`. That is about a quarter of the full list's
schema size, which matters on every cold start. Every verb `initialize` names is
in the core tier, and a test holds the two together. Every other verb is still
served and **callable** by name without being listed, but whether a client emits
a call for a name it was not shown depends on the client. `revl_verbs` is itself
a listed tool and takes `name` and `args`, so a call through it *is* the call it
names (see below), and it reaches the verb for every client. A client that wants
the whole list up front starts the
server with `revl mcp serve --all-tools`, or sets `REVL_MCP_ALL_TOOLS=1` - that
costs about 22,800 extra cold-start tokens, where the hatch costs about a
hundred. The core tier is `CORE` in `src/revl/mcp/disclosure.py`.

### `revl_verbs`

The discovery verb, and the escape hatch. With no arguments it returns every
verb grouped by topic (`author`, `session`, `approve`, `grade`, `test`,
`replay`, `query`, the sections of this page), one sentence each and no
schemas, plus the names `tools/list` currently shows. With `topic` it returns
the exact schemas of that topic's verbs; with `names` it returns those verbs'
exact schemas. The schemas are the same objects the full list carries under
`--all-tools`. An unknown topic or name is refused with `next` set to the
no-argument call.

With `name` and `args` it **calls** the verb `name` with the arguments `args` -
the same handler, the same jail, authoring, operator and runtime gates, the
same payload, the same `disk` block and `sessionState` footer as calling that
verb directly. A verb that is not in the core tier is therefore one listed tool
away, which is what issue #2073 is about: a function-calling model emits a call
for a tool it was *shown*, so a schema returned as text is a document, not a
tool. `revl_export` - the verb that writes the held source out, and so the one
that prevents a silent no-op in an agent loop - was the measured case, and
issue #2625 put it in the tier itself: a listed tool is reached without a prompt
teaching the hatch.

A hatch that cannot name the verb it means refuses by name rather than
answering the lookup: an unknown `name`, a missing `args`, or an `args` that is
not an object is a diagnostic, not a silent index.

- Inputs: `topic` (one of the seven); `names` (verb names); `name` (a verb to
  call) with `args` (that verb's arguments). All optional, and the two forms are
  mutually exclusive.

## Author and admit

### `revl_brief`

One compact next-step answer for the loop, instead of a state dump (issue
#2854). No inputs. It is a strict projection of state the session already
holds, so it cannot disagree with `revl_state`:

- `state`: `loaded`, `draft` (a draft is held and nothing is loaded) or
  `empty`.
- `generation`, `components` and `source`: what is running, at which
  generation, and where it came from (the file names, or `inline source`). A
  held draft reports its own source.
- `last`: the verdict of the last answer that judged work, and only that one:
  a green verdict or a refusal replaces the previous record, it never merges
  with it. A refusal carries `outcome: "refused"`, the `verb`, the `code`, the
  `location` (`file:line` when the diagnostic names one) and the `repair` (the
  diagnostic's `fix` or `hint`) when it has one. A green `revl_check` or
  `revl_admit` carries `outcome: "ok"`, the `verb` and the `verdict`, plus
  `held: true` when a check judged the source the session holds rather than a
  candidate the caller sent, and the open `holes` count when a check leaves
  any.
- `pending`: the held proposal (`kind`, its `generation`, the components it
  replaces, `stale: true` when the running composition moved under it) or the
  held draft (`kind: "draft"` and its open `holes` count).
- `next`: exactly one call, in the same `{tool, arguments, ready}` shape a
  refusal's `next` uses. A refusal's own remedy comes first, whatever the
  state. Otherwise the state decides: on an empty session `revl_load`, then
  commit a proposal (discard a stale one), then boot a draft with no holes
  (`revl_load`) or edit one that has holes (`revl_edit`), then a green
  verdict: swap the held working source when the check judged it, fill the
  holes when the check left any, and otherwise name `revl_swap` as not ready
  because the brief does not carry the checked candidate's source.

**It is bounded.** The brief block's compact JSON is at most 1200 characters
(`brief.CAP` in `src/revl/mcp/brief.py`). When a projection is over that, the
trims run in a fixed order and names go before the action: the next call's
arguments first (the `tool` and any `needs` stay, and `ready` becomes false),
then the component names (a `componentCount` replaces them), then the
proposal's replaced names, the refusal's `repair`, its `location`, the source
name, and finally the whole `last` block. `trimmed` lists what was dropped, so
a short answer never hides that it is short. A value no trim can shorten (a
hatch's verb name is the one caller-supplied name recorded) is clipped at the
source, and a final floor keeps the state and the next call if every trim is
spent.

**An empty session is a named answer, not nulls.** With nothing loaded and no
draft held, the answer is `state: "empty"`, a `why` line and a `next` call:
the last refusal's own remedy when it offered one, else `revl_load` with the
origin this session still holds when it has one. No field is null, so a caller
reads it without checking each value.

The brief keeps no state of its own. Every field is recomputed from the
ambient footer, the proposal store, the held draft and a verdict recorded
where every answer already passes. That record is an index of an answer the
session already gave, never an input to admission, planning or a swap, and the
brief's own call is never recorded, so reading it cannot change what it says.

### `revl_check`

Compile a component. Returns the composition summary, the G8 boundary, and
`holes` (open typed-hole obligations, each with file, line, expected type and
message) on success, or structured diagnostics (code, guarantee,
expected/actual, `fix` hint) on rejection. A draft with holes compiles; it is
refused at admission until every hole is filled.

Both answers carry `selfCheck`, the one-call self-check against every
guarantee:

- `guarantees`: one row per guarantee, G1 to G9, each with `code`, `guarantee`
  (what it means) and `status`:
  - `pass` when the compile succeeded, since the checker enforces every
    guarantee before it returns an IR.
  - `fail` when a diagnostic names it. The row carries the `fix` and the
    `failures` (code, message, file, line, fix).
  - `unchecked` when the compile refused before it could prove that guarantee.
    That is not a pass. Fix the failures and check again.
- `summary`: the `pass` / `fail` / `unchecked` counts.
- `admissible`: true only when the compile succeeded with no open holes.
- `unmetRequirements`: a warning about this session, present when a
  `requires` key is provided by no component of the checked composition
  (issue #2386). Each record names the `component`, `key`, `service` and a
  `fix`. It does not change `admissible`: a host service, a `--providers` model
  host or a placement remote can provide the key at run time (as the host's
  `webui` does for `examples/app/notes.rvl`). This MCP session supplies none of
  them, so here the component would stay PENDING, and a swap that adds it is
  refused by the health gate, whose refusal names the same key.
- `otherFailures`: refusals under any other code (a type error, an amendment,
  an extended guarantee such as `G-SECRET`), so a green row is never read past
  a red one elsewhere.
- `note`: why a draft with holes is not admissible, the unmet-requirement
  warning, or why rows are `unchecked`.

- Inputs: `source` / `files` / `modules`, or none at all (see below);
  `artifactId` names text the session already holds in place of `source` (see
  below); `session: true` asks for the held form explicitly; `returnCanonical`
  adds the canonical text.

**A candidate the session already holds can be named instead of sent (issue
#2852).** `revl_check {artifactId}` takes a content handle minted by `revl_fmt`
with `handle: true` and checks the formatted text it names. It is the
supplied-source form: the answer is what the same text would get as `source`
(`canonicalSource` included), and the handle is bound to the unit of work it
was minted in, so a load, swap, rollback or undo makes it stale. An unknown or
stale handle is a `category: "usage"` refusal that names the id and the
reason; a handle takes no `source`/`files` of its own. The text form is
unchanged.

**With no candidate, it checks the composition the session holds.** Pass no
`source` and no `files` (or pass `session: true`) and `revl_check` compiles the
working set the session holds: the running source, or the draft an edit loop is
filling (the set `revl_swap {}` re-admits and `revl_source` reads by name). The
answer is the same substance the supplied form returns, plus
`checked: "session"`: `selfCheck`, `holes` (with their fillSpecs), `boundary`,
`admissible`, `effectClasses`. Nothing is replaced, and no `canonicalSource` is
reported: nothing was sent, so `returnCanonical` has nothing to return, exactly
as for the bare `revl_swap {}`. This is what step 5 of the
authoring loop calls: the loop's steps 1-4 mutate the held set, so checking a
supplied source would mean re-sending the whole file, which the scaffold tells
you not to do. `modules` alone is not a candidate: they are a `source`/`files`
candidate's `use` imports.

**A candidate sent over a held draft is refused (issue #2111).** A draft is the
session's only copy of the work in progress, and `revl_check {source|files}`
does not merely check beside it: the load it runs replaces the held working
set, so verifying the work would destroy it. The combination is therefore
refused while a draft is held, and the refusal names the draft and its open
holes rather than describing only the candidate's own problem. Its `next` is
`revl_check {"session": true}`, the held form above: the draft is checked
without being re-sent. Checking a supplied candidate with no draft held is
unchanged.

**A check says where the held source stands against disk (issue #2241).** While
a composition is loaded, `revl_check` carries the same
`"disk": {"inSync": bool, "stale": [path]}` block as the change loop (issue
#2032). A committed change that has not reached disk leaves `inSync` false, so a
green check no longer reads as done over an unchanged file. On a success
with `inSync` false, `revl_check {}` and `revl_check {session: true}` also carry
a `note` naming `revl_export`; with `inSync` true they carry none. A
`revl_check {files}` that names a file the session holds, whose held text differs
from disk, compiles the disk text and carries one `note` saying so and that
`revl_export` writes the held source. A check of an unrelated file or a `source`
candidate carries `disk` and no export note. With nothing loaded there is no
held source to compare, so a cold check is unchanged: no `disk` block and no
such note.

**A usage error is not a composition verdict.** `ok: false` means the
composition has a problem. A call that names no candidate and holds none comes
back with `category: "usage"`, a `fix` naming the missing argument and a `next`
holding the call to make, never with `category: "internal"` and never as a
verdict. A verdict always carries `selfCheck`; a usage error never does, so a
caller can branch on that alone. The draft refusal above is the same kind of
usage error, and carries no `selfCheck` for the same reason: nothing about the
caller's composition was judged.

The answer also carries the shared envelope (issue #2858): `verdict` is
`passed` on a compiling candidate, `failed` when the candidate did not compile
(the `diagnostics` and `selfCheck` rows explain why), and `refused` when the
call itself did not run, in which case `refusal` names a registered `code`,
its `category`, the `location` to change and a `repair`. The `revl_check`
refusal codes are:

| code | when |
| ---- | ---- |
| `SESSION_TAKES_NO_CANDIDATE` | `session: true` arrived with a `source`/`files` candidate |
| `DRAFT_HELD` | a candidate arrived while an edit draft is held |
| `MODULES_WITHOUT_CANDIDATE` | `modules` arrived with no `source`/`files` |
| `NO_CANDIDATE` | no candidate was sent and the session holds no composition |
| `NOTHING_TO_CHECK` | the held composition carries no source text to recompile |
| `USAGE` | an argument the verb does not declare (shared fallback) |
| `ADMISSION_REFUSED` | a `files` path or a `use` import outside the sanctioned roots (shared fallback) |
| `AUTHORING_REFUSED` | the source carries host code the authoring trust does not admit (shared fallback) |
| `SESSION_REFUSED` | a session error the handler raised while answering (shared fallback) |
| `INTERNAL_REFUSED` | the handler raised while answering (shared fallback) |

`payloadKey` is `selfCheck`. No key this verb answered with before moved. The
last five rows are the shared fallbacks a refusal made before or around the
handler carries; the generated table above gives every code's category and
meaning.

### `revl_apply_repair`

Apply the verified repair a refusal carries and return the repaired candidate
with its re-check (issue #2855). A refusing `revl_check` answers with `repairId`
when the refusal's class has a mechanical repair the fixgen engine verified
([fix-code.md](fix-code.md), issue #2684): a T2 `null`, an A9 provide key, a G4
missing undo, a REVL sized receiver. The record's `fix_code` carries the title
and the verified edits, and `repairId` names the same edit in the session's
store.

- Input: `repairId` (required), the id the refusal returned. Nothing else: the
  session still holds the candidate the check compiled and the verified edit,
  so the text is not re-sent and the edit is not re-derived.
- Output: `repaired` (the candidate in the shape it was sent: `source`, or
  `files` with the patched file as a `modules` overlay), `applied` (the code,
  title, target and verified edits), and `check`: the answer `revl_check`
  itself gives the repaired candidate (the same authoring door, the same
  `canonicalSource` report), so a passing candidate, or the next refusal,
  which mints its own `repairId` when that class is mechanical too.
- The stored candidate is the text the check compiled, not the text as sent:
  when `revl_check` completed terse punctuation (`canonicalSource.completed`,
  for instance the parentheses of an `if`), `repaired` carries that completion
  as well as the repair, because the verified edits are ranges into the
  compiled text.
- While a draft is held, applying is refused as `DRAFT_HELD`, exactly as a
  `revl_check` of the repaired candidate would be: it is not the composition
  the loop is filling.
- Opt-in and read-only: applying installs nothing and writes nothing. The
  repaired candidate enters the composition through `revl_swap`/`revl_load` as
  usual.
- A repair id the session never minted is refused as `UNKNOWN_REPAIR`; one
  minted before a load, swap, rollback or undo moved the unit of work is
  `STALE_REPAIR`. A refusal whose class has no mechanical repair mints no id;
  its prose repair says `known: false`.

`payloadKey` is `repaired`.

### `revl_admit`

Check a candidate against a RUNNING composition (the admission gate): ambient
services are in scope, G2/G3 span both, and interface drift is refused. Use
before hot-swapping generated code into a live system.

- Inputs: `source` / `files` / `modules`; `manifest` (the compiled IR of the
  running composition, required); `replacing` (components withdrawn in this
  admission).

### `revl_plan`

Dry run for admission: what a swap WOULD do, without doing it. Reports
provisions gained and withdrawn, which running components divert or reactivate,
the LIFO teardown order, how the composition's irreversible reach (G8) changes,
and any interface drift. A rejected candidate is explained, not thrown.
Defaults to the composition the server has loaded, so it is the rehearsal for
`revl_swap`.

- Inputs: `source` / `files` / `modules`, all optional when the session holds a
  composition (with none, the held working set is planned, as `revl_swap {}`
  would re-admit it, and the answer carries `planned: "session"`; with nothing
  held, a `usage` refusal); `manifest` (omit to
  plan against the loaded session, or against nothing for a cold start);
  `replacing`.

### `revl_affected_tests`

Map changed repository paths to the same fail-safe selection used by
`tools/affected_tests.py --format machine`. This is the test impact answer that
complements `blastRadius`: one describes touched components, the other says
which tests and pre-merge gates cover the paths.

- Inputs: `paths` (required array of up to 256 repo-relative paths, each at most
  4096 characters).
- Returns: the merge `base`, a structured `selection`, and `machine` with the
  exact `FULL`, `REASON`, `PYTEST`, `BACKENDS` and `GATES` lines.
- Selection runs from a Git worktree discovered under the operator-sanctioned
  roots. A worktree outside those roots, a path outside the roots, a missing
  test file, no merge base, or a selector that exceeds its 10-second limit
  returns `FULL` with a reason.

It reports a plan; it does not execute tests. Run the selected targets or
`sh tools/pre_merge.sh --affected` before opening a PR.

### `revl_ship`

One intent, one call: fuse check → admit → plan into a single early-exit
request instead of three round-trips (the token-saving ship path,
[token-economy.md](token-economy.md)). Runs the stages in order and STOPS at
the first that fails, returning one consolidated result with a per-stage verdict
and `stoppedAt`. The running manifest defaults to the loaded composition. Pass
`apply: true` to also hot-swap the candidate in once all stages pass, collapsing
check → admit → plan → swap into this one call; without it nothing is mutated.

- Inputs: `source` / `files` / `modules`; `manifest`; `replacing`; `apply`
  (default false, the read-only rehearsal).
- Destructive when `apply: true`.

### `revl_deploy`

The acting, cross-host half of `revl_ship`: drive an admission-gated
cross-machine reconfiguration of the running composition onto a second host
(`via = ssh`) through the same leg `revl deploy` uses ([deploy.md](deploy.md),
roadmap item 476, issue #830). Runs the deploy-map admission gate first -
refusing a machine boundary without a pinned host key (`known_hosts`), an
unknown `via`, a network provider, and so on - and reports the plan. Without
`apply`, or with `apply: false`, this is a REHEARSAL: it admits and plans and
mutates NOTHING on either host. With `apply: true` it stages the attested
bundle under each pinned host key and drives the coordinated
PREPARE/COMMIT/ABORT protocol - the far host re-hashes the bytes it runs, the
conductor verifies the signed admission and COMMIT receipts, and a remote the
conductor cannot settle on ABORT is `unresolved`, never a false rollback. The
crossing is irreversible, so `apply: true` is additionally refused without the
configured approval: it returns the `revl_approve` ticket two-step, and the
identical re-issue after a yes fires exactly once.

Host, port, `known_hosts`, `host_key`, `remote_bundle` and the runner flags
(`extra_args`) are keys of the `[processes.<p>.deploy]` table inside `placement`, not top-level
arguments. A `via = ssh` target needs `host`, `known_hosts` (the PINNED
host-key file) and `remote_bundle` (the path on the far host the bundle is
staged to and re-hashed); `host_key` is a conductor-side copy of the far host's
receipt-signing key, so the conductor can verify the signed receipts it gets
back.

The local files a deploy reads are path arguments like `files`: `bundle`, and
`known_hosts` and `host_key` inside each deploy table, are confined to the
operator-sanctioned root(s) and refused outside them (issue #2528), in trusted
mode too: an operator who keeps the pin file elsewhere (for example under
`~/.ssh`) sanctions that directory with `revl mcp serve --root`. ssh reads the
`known_hosts` path as an option value, so it may not contain whitespace, quotes,
`%`, `~` or `$`. These files are found by
position in the deploy table, whatever the process is called. The remote
fields name things on the far host, so their shape is checked instead, at
admission, for every `via = ssh` target (CLI and MCP alike):

- `host` is `[user@]name`, with `name` a DNS name or an IPv4 address; a value
  starting with `-` or carrying anything else is refused, since it would reach
  ssh or scp as an option.
- `remote_bundle` and `runner` are one shell-safe word (letters, digits and
  `_ @ % + = : , . / ~ -`) that does not start with `-`. ssh hands the remote
  command to the far host's shell, so a word with whitespace or a shell
  metacharacter would become more words or more commands than the map wrote.
- `extra_args` carries only the far runner's own flags: `--key`, `--host-key`
  and `--runtime-version` (each with a shell-safe value, as `--flag value` or
  `--flag=value`), `--require-gauntlet` and `--require-conformance`. Any other
  word, including any ssh or scp option, is refused.
- `port` is an integer in 1..65535.

The ticket prints `(ssh default)` when no `port` is given.

Every process name in `placement` must also be a plain file-name word: one
containing `/`, `\`, `:`, `..` or a NUL byte is refused, because it becomes a file
name in the deploy state directory.

The `apply: true` ticket shows what a yes lets reach each far host, next to its
digest: `ticket.deploy` lists the bundle and, per process, the `via`, `host`,
`port`, `remote_bundle`, `runner`, `extra_args`, `known_hosts` and `host_key`,
and `ticket.summary` says the same in plain text. The digests bind the same
values, so a changed field is a different ticket.

- Inputs: `placement` (the deploy map); `bundle` (required for `apply: true` on
  a cross-machine deploy); `backend` (default `python`); `apply` (default false,
  the read-only rehearsal).
- Destructive when `apply: true`.

### `revl_audit`

The G8 boundary surface of a composition: which emissions each component can
perform, the capabilities each may cross (`*` = unscoped), which are
compensated, its iteration boundaries, and the host code it reaches.

The declared-extern entries carry the `deferred` modifier on an emission
declared `deferred` (item 484, issue #937): the crossing does not fire at the
call site but is held and flushed at the commit prompt, and an abort drops the
queue. The key is absent on an immediate emission.

- Inputs: `source` / `files` / `modules`.

### `revl_tools`

Project a composition's provided services to MCP tool definitions whose
behavioural annotations are derived from the compiler rather than asserted by an
author.

- Inputs: `source` / `files` / `modules`; `composition` (tool-name prefix).

### `revl_grammar`

The revl surface syntax and the rules that reject code - small enough to keep in
context while generating. With no inputs it returns that prose summary
(`grammar`) with the guarantees and their fixes.

- Inputs (all optional): `format` (`lark`, `gbnf` or `ebnf`) returns instead
  the grammar of revl source derived from the parser, the text
  `revl grammar --format` prints ([commands-reference.md](commands-reference.md#revl-grammar)),
  as `{ok, format, category, grammar}`. `lark` is llguidance's dialect, `gbnf`
  the character-level GBNF the llama.cpp server and XGrammar read.
  `category` (`program`, `component-body`, `statements`, `expression` or
  `type`, default `program`) scopes it to one syntactic slot, so a client
  filling a hole can constrain its decoder to that slot (each hole's
  `fillSpec.grammarCategory` names it). `category` without
  `format`, or a value outside these lists, is refused.
- `prompt` (`true`) returns instead the **complete** grammar - the dense,
  prompt-pinnable artifact, byte-for-byte the text `revl grammar --prompt`
  prints ([commands-reference.md](commands-reference.md#revl-grammar)) - as
  `{ok, prompt, grammar}`. It is meant to be pinned verbatim into an authoring
  system prompt, and it is the artifact to ask for when the prose summary does
  not answer a syntax question. `prompt` with `format` or `category` is
  refused (issue #2167).

### `revl_idiom`

The minimal admitted example of one construct, with the one or two rules that
make it correct (issue #1701). Every hole's `fillSpec` already carries the
idiom of its construct (`construct`, `idiom`; [holes.md](holes.md) §8), so
this tool is for asking about a construct before there is a hole in it.

- Inputs (optional): `name`, an idiom such as `emission-method`, `effect-undo`,
  `spawn` or `str-concat`, returns `{ok, idiom: {name, summary, rules,
  exampleExpression, example}}`. The idiom is an example, not a set of fills to
  submit:
  `exampleExpression` is the expression that stands at the construct's position
  inside the example, so it carries the example component's own names
  (`store.drop()` names the example's `store`) and submitting it is refused
  (issue #2115). The submit-ready fills are a hole's
  `fillable.producers[].write`. With no `name` it returns
  `{ok, idioms: [{name, summary}]}`. An unknown name
  is refused, listing the idioms. The same table is printed by
  [`revl idiom`](commands-reference.md#revl-idiom).

---

### `revl_context`

WHAT CAN THIS COMPONENT SEE? The MCP twin of
[`revl context`](commands-reference.md#revl-context): the service
declarations a component must provide and may require, cut verbatim from the
source with no provider body. Read it instead of the composition before
writing a component ([context.md](context.md)). Built from the parse, so a
component whose body does not check yet still grounds; a parse error is the
usual structured refusal.

- Inputs: `source` / `files` / `modules`; `component` (default: every declared
  service); `budget` (a token ceiling: docs off, then collapse, from the last
  service backwards, and never a dropped name). With neither `source` nor
  `files` it reads the session's held working set and answers
  `grounded: "session"`.
- Answer: `{ok, component, header, services, pack, tokens, budget}`. Each
  `services` row carries `role` (`provides`, `requires` or `declared`),
  `key`, `service`, `providers`, `module`, `line`, `hash`, `clause`, `use`,
  `operations` and `text`. `hash` is over the lexed tokens, so it ignores
  comments and layout. `tokens: {pack, raw, rawFiles}` sets the pack beside
  the files it was cut from: on a file of a few hundred tokens the file itself
  can be the cheaper read. An unknown `component` is refused with `available`.

---

### `revl_scaffold`

Generate a typed, holed component skeleton from a spec and return it WITH every
open hole's `fillSpec` in one call: expected type, capability bound, in-scope
bindings, reachable services (the same shape `revl_check` adds to `holes`). The
scaffold-first flow is `revl_scaffold` then fill each hole then
`revl_check`/`revl_admit`, instead of generating a whole component and
repairing structural errors after the fact ([scaffold.md](scaffold.md)).

- Inputs: `service` (required); `provides`, `component`, `requires`,
  `capabilities`, `methods`, `emits`, `config`, `resource`, `effect`,
  `filename`.

### `revl_fmt`

Canonically format inline source, or with `migrate: true` rewrite 1.x `$`
interpolation to 2.0 backtick templates. The MCP twin of `revl fmt`: text in,
text out, nothing touches disk. The rewrite is proven against the same
IR-equivalence gate the CLI runs, so `admitted: false` means the rewrite would
change what the compiler sees and `formatted` is NOT returned ([fmt.md](fmt.md)).

With `handle: true` the answer names the formatted text instead of returning
a copy of it: `artifactId` is a session-scoped content handle and `formatted`
is omitted, so the caller can hand the text to `revl_check` without reading
or re-sending it (issue #2852). The text form is unchanged, and the ledger
still measures it; `changed` and `proof` ride on both forms, so the handle
form is still a verdict on the rewrite.

- Inputs: `source` (required); `filename`; `migrate`; `handle` (true: answer
  with `artifactId` instead of `formatted`).

### `revl_explain`

What a diagnostic code means and how to fix it, the MCP twin of `revl explain`.
The other half of a structured `revl_check` / `revl_admit` rejection, which
already carries the code. Every code the compiler, the gate, the session and
the HTTP faces emit has an entry - not only the design catalogue's, and
barring the curriculum's reserved set noted below - and an unknown code
answers with the roster of known ones rather than with nothing.

- Inputs: `code` (required; a diagnostic code such as `G4`, case-insensitive).

## Drive a live session

One session runs at a time per process. The Python runtime keeps part of the
running session's state once for the whole process (the registry of live
instances, the clock and its timers, the table of frames; the session's owner,
host trace and activating stack are its own), so two sessions
driven from two threads take turns: a `revl_load`, `revl_swap`, `revl_call` or
any other verb that runs a session's code waits while another session's verb
runs on another thread. After 30 s of waiting it fails with a `SESSION_BUSY`
error naming the session and thread that hold the turn. A verb of a second
session started on the thread that holds the turn (from inside a method body)
fails at once, since waiting there would never end. `revl_estop` does not wait.
Each session still gets a thread of its own; the price is that one session's
step can delay another's by up to its own length.

### `revl_load`

Boot a composition IN MEMORY and hold it live. Nothing is written to disk, so a
draft component can be run and tested before it exists as a file. Returns fiber
states, provided keys, and the lifecycle trace.

**Drafts (issue #1727).** With nothing running, a candidate that still has
open typed holes (a `revl_scaffold` result, say) is not refused: it opens a
DRAFT. The draft is compiled and checked, and the answer is `draft: true` with
every hole and its fillSpec, but nothing boots. `revl_edit` then patches the
draft (hole fills, ranges, anchors, `{symbol, replacement}`). While a hole
remains it reports the holes left. The call that fills the last one boots the
draft through the same gates a `revl_load` runs (the load half of the operator
gate, a lease on a cold load, the session's admission checks, the approval
ticket). A gate that refuses leaves the draft held, hole-free, with the reason.
`revl_load` with no source boots the held draft (with `config`/`record` if
given), and refuses while a hole remains. A `source`/`files` passed to
`revl_edit` or `revl_check` while a draft is held is refused rather than
loaded, since that load is what would replace it (issue #2111): the held set is
checked with `revl_check {"session": true}` and patched by an edit that drops
the load. With no draft held it is refused by
name: with nothing loaded its `next` is the reload of what this session last
ran, and with a composition running it says to use `revl_edit` or `revl_swap`. `revl_unload` discards it,
`revl_state` reports `draft: {holes}`, and `revl_source` reads from it. A draft
never boots while a hole remains.

- Inputs: `source` / `files` / `modules`; `config` (per-component config
  tables); `record` (record the effect accumulator so the composition can be
  stepped backwards - must be set at load, recording is installed before
  activation). With a draft held and no source: boots the draft. With the
  approval gate on (the `revl mcp serve` default since issue #1706) an
  omitted `record` records, and `record: false` is refused.

### `revl_call`

Invoke a provided service operation on the running composition - how you test a
component you just loaded. Returns the result and the trace it produced.

- Inputs: `key` (provided key, required), `method` (operation name, required),
  `args` (positional arguments).
- Realms: a key resolves where its provider publishes it. A shared-realm
  provider (a router included) answers first. A key provided only by a
  component placed with `isolate <key> in realm("<label>")` resolves in that
  realm. A key isolated into two or more realms has no single provider, and the
  call is refused with every provider and its realm named. The approval ticket
  for the call carries the realm of the provider it reached.

### `revl_act`

One call per agent action through the approval gate (issue #1708). Takes the
proposed action, classifies it by its checked effect class, and does what the
class allows:

- class (a), a `witnessed` crossing with a registered inverse: executes. The
  receipt's `witnessed` entries name the inverse and the WAL record (`walSeq`)
  the crossing is durable in;
- class (b), a `deferred` emission: queued for the commit, nothing fired yet.
  The receipt's `deferred` entries name the commit-manifest group;
- class (c), any other emission: returns the `revl_call` ticket two-step
  (`approvalRequired`, `ticket`) and fires nothing. Once an operator approves
  the ticket, the identical re-issue executes.

Returns `class`, `outcome` (`executed`, `deferred` or `ticket`; `refused` after
an operator's no, `raised` when the operation itself raised), `receipt`, and
`residue`: the crossings this action fired that no inverse can take back. Every
receipt is kept, and `revl_commit`'s manifest lists them under `actions`.

- Inputs: `key` (provided key, required), `method` (operation name, required),
  `args` (positional arguments).
- Needs the approval gate on (`revl mcp serve --approval-policy auto`); without
  it the call is refused, because there is no class to report.
- The CLI form is `revl act FILES` ([commands-reference.md](commands-reference.md#revl-act)).

### `revl_counterfactual`

What would the gate have decided if the agent had acted differently at one
action (issue #1752)? Takes this session's `revl_act` log, varies the action at
`at`, and decides both arms with the gate's own rules. It runs nothing and the
session is unchanged: no host body fires and the commit manifest's hash stays
the same.

- Inputs: `at` (the receipt `seq` to vary, required) and exactly one of
  `replace` (`{key, method, args}` to run instead), `insert` (`{key, method,
  args}` to add before `at`; `at` may be one past the last action) or `drop:
  true`.
- Each arm lists, per action, its `class`, `outcome` (`executed`, `deferred`,
  `ticket`), ticket hash, witnessed crossings with their inverse, deferred
  externs and residue. A class-(c) action executes only where an approval the
  session minted for its exact ticket hash is still unspent at that point. The
  approvals sit where they were minted, and each is spent once.
- `divergence` names the first step whose decision differs and every
  downstream step whose decision changes; `delta` compares the two arms'
  tickets, residue, deferred externs, witnessed count and unused approvals.
- `reproducesRecording` is false when the recorded arm's recompute does not
  match a receipt, with each step in `notReproduced`: a standing grant, a
  distilled rule or a revoked ticket the slice does not simulate. Read a
  divergence only off an arm that reproduces the recording.
- `liveEffects` is always 0 and `bounds` lists what a gate-level recompute
  cannot see (static reach, no result values, no ttl).

### `revl_state`

What is loaded right now: fiber states, provided keys, whether a rollback is
available, and the trace since the last call. No inputs.

It carries the answering compiler's `revision` and `source_digest` at the top
level, loaded or not (issue #2007; see "Every response can say which compiler
answered").

It always carries `loopAxes`, loaded or not and with or without an approval
policy: six measures of how the session used the loop, each
`{numerator, denominator, value}` with `value` null while the denominator is 0,
plus `boundaryCalls` (executed `revl_call`s by class). The counts are
cumulative for the MCP session; an unload, commit or abort does not reset
them. The definitions are in
[harness-gate-guide.md](harness-gate-guide.md#the-agent-loop-axes-revl_state-loopaxes).

### `revl_swap`

Admit a candidate against the RUNNING composition and hot-swap it in. A rejected
candidate leaves the running system untouched; this is the acting half of
`revl_admit`. Called with NO source (`source`/`files`/`modules`), it re-admits
the source the server already holds, inline or loaded from files - so an agent
that edited server-side with `revl_edit` need not re-serialize the whole file.
A swap that lands, inline or by name, carries `blastRadius` in the shape
`revl_edit` gives it below, read off the composition that was running before
the swap (issue #1704).

A swap that lands also carries `compensationResidue`, in the shape `unload`
gives it: one record for each key an `undo` of a disposed frame did not put
back (`error.type: "NotReversed"`), empty when every undo reversed (issue
#3381). A record is reported once, by the first answer that carries it: a
swap that lands names every record held since the last report, including those
a rolled-back swap left. `revl_update_apply` and `revl_rollback` carry them the
same way. A record still held at `unload` is in its `compensationResidue`, and
its `noResidue` is then false.

- Inputs: `source` / `files` / `modules` (all optional); `replacing`;
  `service` (the WIT interface name the quarantine tier groups the
  candidate's functions under, when a policy arms it; default: the sole
  declared service, else `Candidate`).

### `revl_edit`

Patch the SERVER-SIDE source of the running composition and re-admit - deltas,
not documents. Each edit is one of: `{hole, expr}` (fill the typed hole on that
source line, pairs with `revl_check`'s fill spec), `{range: [start, end],
replacement}` (replace a character span), or `{anchor, replacement}` (replace a
literal snippet, no offsets). Re-admission runs the SAME gate as `revl_swap`: a
patch that breaks a guarantee is refused with its diagnostic and the running
system is untouched. A clean patch is hot-swapped in; one that still has open
holes advances the server-side source but swaps nothing. Returns the admission
verdict / holes / diagnostic, never the whole source.

A composition loaded from `files` is edited the same way. Each loaded file is a
buffer named by the path it was loaded under; an edit may carry its own
`target`, so one call can change several files, and a `use` between two edited
files resolves to the edited text. The disk is never written: the swapped text
is what the session holds, and `revl_snapshot` returns it. With nothing loaded,
pass `files` (or `source`) and the call loads it through `revl_load` first,
then edits it.

**A load over a held draft is refused (issue #2111).** Load-first is a
cold-start convenience, and a draft is the session's only copy of the work in
progress. While a draft is held, `revl_edit {source|files, edits}` is refused
instead of loading: the load it would run replaces the held working set (a
candidate with no holes drops the draft outright), so the edit that follows
would patch a composition the caller never meant to build. The refusal is a
usage error (`category: "usage"`, never a composition verdict), and its message
says what the call would have loaded and what it would have cost (the draft's
components and its open holes) instead of reporting a line number in a
composition that no longer exists. `fix` says to drop `source`/`files`, and
`next` holds the same call with them dropped, so the patch lands on the held
draft. The same refusal answers `revl_change` when its intent carries
`source`/`files`. With no draft held the load-first form is unchanged.

A `{symbol, replacement}` edit replaces one declaration, top-level or nested,
addressed as `revl_source` addresses it, and keeps the comment block above it.
A nested replacement is re-indented to the member's place. Every response that
edited, and every swap that landed, lists the `touched` symbols: `{symbol, kind,
buffer, change}` with `change` one of `added`, `changed`, `removed`, at the
finest level that holds. When only a component's methods (or a service's
operations, or a type's members) changed, the members are reported, each with
`parent` and `parentKind`; otherwise the whole declaration is.

**Write the decision, not the frame (issue #1700).** Output tokens are the
expensive ones, so the edit path asks for as little text as it can:

- `{symbol, body}` replaces only the body of a method (`Comp.key.method`) or a
  top-level `fn`. The server keeps the declared header (name, parameters,
  return type). An expression becomes `= expr`; a body with a line that starts
  with `let`, `var` or `return` becomes a block. A symbol that is not a method
  or fn is refused; send `replacement` for it.
- Terse text is accepted everywhere an edit takes source (`replacement`,
  `body`, `append`, and `revl_change`'s `replace` and `add`). It is stored as
  `revl fmt` writes it, so `fn now()=4+5` is held as `fn now() = 4 + 5`. When
  the stored text differs from what was sent, the edit's echo in `applied`
  carries it as `canonical`, so there is nothing to re-send.
- The minimal forms, smallest first, for changing one method:
  `{symbol: "C.k.m", body: "<expr>"}`, then `{symbol: "C.k.m", replacement:
  "fn m(..) = <expr>"}`, then `revl_change {replace: {component, source}}`, then
  a whole-file `revl_swap`. For the reference change in
  `tests/test_mcp_terse_edits_1700.py` (one body in `examples/user_cache.rvl`)
  these are 77, 98, 420 and 1,290 bytes of arguments.
- `{symbol: "Comp.key.op", body}` for an `op` the provide block does not
  define yet writes the method's frame from the service declaration
  (`fn op(<its parameter names>)`) and puts the body in it. A provider must
  implement every operation, so this is how a service gains an operation and
  its implementation in one call: edit the service, then the body, in the same
  `edits` list.
- `revl_check` and `revl_swap` accept terse inline source too. They compile
  it AS SENT, so every diagnostic names a line you wrote. `revl_swap` stores
  the canonical form, which the formatter's IR-equivalence gate proved compiles
  identically, and `revl_check` says what it would be. Both answer
  `canonicalSource: {changed, digest}`, and the text itself with
  `returnCanonical: true`. Text the formatter cannot read, or a rewrite its
  gate refuses, is kept as written (`kept` says why). A files-loaded
  composition is the operator's files and is not rewritten.
- **Punctuation you may leave out.** Match arms separated by newlines alone
  (`A => 1` on one line, `B => 2` on the next) and an `if` condition without
  parentheses (`if x > 1 { ... }`) are completed on the server: the `,` and the
  parentheses are inserted, inside their lines, so every diagnostic keeps its
  line number. A line is a new arm only if it holds `=>` at the arm's depth,
  and an `if` is wrapped only up to the first `{` at its depth on the same
  line. Completion runs only on text that does not parse and is used only if
  the result parses; anything ambiguous (a condition whose first `{` is a
  record literal) is left as written, and the parse error is yours. The
  answer reports it as `completed: [{line, inserted}]`, in `canonicalSource`
  for `revl_check`/`revl_swap`/`revl_load` and as a `completed` entry in
  `applied` for an edit. This is the MCP surface only: `revl compile` still
  refuses both forms, so files stay in the one canonical grammar.
- `revl_load` holds a DRAFT (a holed candidate) canonical, and answers with
  `canonicalSource` too; a load that boots keeps the bytes it was sent (a
  snapshot reproduces them). A draft's hole lines never move: the IR records
  them, so the gate refuses any layout that would shift one, and a fillSpec's
  `line` stays the held line.
- An `anchor` that does not occur verbatim in the held text is matched by its
  tokens, whitespace aside (echo `matched: "tokens"`), so an anchor copied
  from what you sent still applies after the server stored a canonical
  rewrite. Tokens and comments must match exactly and in order. `count`
  bounds the sites as before. A `range` is a character offset into the HELD
  text, which may be the canonical rewrite (`changed: true`): read it with
  `revl_source` or `returnCanonical` before computing one. `{symbol, ...}`
  and `{hole, expr}` edits are not affected.
- Since the formatter puts each `provide` member on its own line, a terse
  one-line provide block swapped in (or loaded as a draft) has every method
  addressable by symbol. A member that still shares a line (a booting first
  load, or a program where the gate kept the old layout) cannot be addressed
  alone.

An `{append}` edit adds new top-level declarations at the end of the buffer
(the only one, or `target`), with no offset to compute. A name that is already
declared in any buffer is refused; replace it with `{symbol, replacement}`
instead. `revl_change {add}` is this edit.

`commit: false` proposes instead of swapping: the edit lands in your proposal,
shared with `revl_change`, and `revl_change {commit: true}` commits it (issue
#1696). The default stays `commit: true` for now; see the design note.

Boolean arguments, on every verb, are checked against the verb's own
`inputSchema` before anything runs (issue #2239). That covers every property the
schema declares `boolean`, including nested ones such as `edits[].remove` and
`withdraw.cascade`. A real `true`/`false` passes. The exact strings `"true"` and
`"false"` are read as the boolean they name, and the response lists those keys
in `argumentsCanonicalised: {keys, note}`. Any other value, including `null`, `0`
and `1`, is refused with the key, the expected type and the type received, and
nothing runs. Before this, `revl_edit {commit: null}` (or `"false"`) committed
the edit, and `revl_ship {apply: "false"}` swapped.

Undeclared arguments, on every verb and over every transport, are refused by
name (issue #2532). Every `inputSchema` says `additionalProperties: false`, and
the dispatch enforces it before any handler runs: a top-level key the verb does
not declare is a `usage` refusal naming each such key, never silently dropped.
The refusal says where the key belongs when it can: the declared key it is a
misspelling of, or the name this verb uses for the same thing, and the other
verbs that declare it. `revl_plan {withdraw: {...}}` is refused with "did you
mean `replacing`, or `revl_change`?" where it used to answer "provide `source`
or `files`". When exactly one mechanical remedy exists the refusal carries it
as `next`: the call with the key renamed, or with the unknown keys dropped. The
`revl_verbs {name, args}` hatch is checked twice, the hatch call against
`revl_verbs` and `args` against the named verb. A handler calling another
handler (an undo run by `revl_step_back`, an edit that loads first) is below
that boundary and is not checked again. Legacy spellings a handler once read
beside the declared one (`predicate` for `revl_replay_bisect`'s `assert`,
`losses` for the drift verbs' `loses`) are undeclared and so refused, with the
declared name in the refusal.

A swapped edit, a draft edit with open holes and a proposal (`commit: false`)
all carry `blastRadius`, which makes preflight automatic. It is read off the
composition that is running when the edit arrives. Its `touched` names
components, where the top-level `touched` above names symbols:
- `touched`: the components whose definition changed, plus added and removed
  ones. Shifted source lines alone do not count. A component also counts when a
  service it provides or requires changed its declaration.
- `components`: for each touched component, the `revl_query_withdraw` answer:
  `cascade`, `withdrawalOrder`, `orphanedKeys`, `breaks`, `precision`. An added
  component carries `added: true` and an empty cascade.
- `breaks`: the total across the touched components.

- Inputs: `edits` (array, required - each `{hole, expr}` / `{range,
  replacement}` / `{anchor, replacement, count?}` / `{symbol, replacement}` /
  `{symbol, body}` / `{append}`, each with an optional `target`); `target` (which server-side buffer to edit: omit for the main
  inline source or the one loaded file, a loaded file's path, or an in-memory
  module. A loaded file can also be named by its basename or a trailing part
  of its path when that matches exactly one loaded file; one matching several
  is refused, listing them); `replacing`; with nothing loaded, `files` / `source` / `modules` /
  `config` to load first.

### `revl_change`

**Speculative by default (issue #1696,
[design](design/1696-speculation.md)).** A `revl_change` applies the change to
YOUR proposal (a working copy of the held source, one per caller) and runs the
whole verification, then stops: nothing swaps, nothing is written, and other
callers see nothing. Successive changes build on the same proposal.
`revl_change {commit: true}` with no intent re-verifies the proposal against
the running composition as it is now and swaps it in (or boots a held draft);
`{intent, commit: true}` proposes and commits in one call; `{discard: true}`
drops the proposal. A commit is refused if the running composition moved since
the proposal was built (another caller committed): it would undo that change.
`revl_source {proposal: true}` reads the proposal. The loop is propose, verify,
commit; `revl_export` writes the committed source to disk when you want a file.

A change resolves the names it addresses against the held proposal, so a name
a staged change removed (a withdrawal, say) is refused while the proposal is
held, even though the running composition still has it (issue #2230). The
refusal says so: it names what the held proposal removed, says the running
composition still has the name, and gives the ways on: commit the proposal
with `revl_change {commit: true}`, drop it with `{discard: true}`, or name a
declaration the proposal still has. `next` holds the commit and the discard;
a stale proposal cannot commit, so its refusal offers only the discard. A
name neither has keeps the plain `no top-level declaration matches` refusal. Any refusal made while a
proposal is held carries `proposal` (`{generation, replacing}`, plus
`stale: true` when it can no longer commit) and `speculative`, as a proposal
does, and its note says the held proposal is still held and unchanged as
well as the running composition: a refusal never
changes or drops the proposal.

Make one change in ONE call (issue #1695). An agent names the intent; the
server runs the loop an agent used to orchestrate itself (in a benchmark, eight
calls for one change, five of them `revl_check` polls):

1. **load**, when nothing is loaded and `files`/`source` are given. A
   candidate with holes opens a draft, as `revl_load` does;
2. **plan**: for a withdrawal, the cascade of components that would lose a
   provider (`revl_query_withdraw`'s answer), reported whatever happens next.
   On a cold call the plan is read from the composition the call carries in
   `files`/`source`/`modules`, so it matches what `revl_load` then the same
   withdrawal would plan (issue #2225): `cascade: true` withdraws the whole
   cascade, and a withdrawal that would strand a dependent is refused before
   anything is loaded, with `loaded: false` and the same plan and hint. The
   refusal also carries `next` (issue #2536) as a preference-ordered list. The
   first entry is the same `revl_change` call with `cascade: true`, ready to
   send as-is. It retains `source`/`files` only for a cold call; a warm call
   uses the composition already held by the session. When every stranded
   dependent is editable, the second entry is an unready `revl_change` edit
   template with one `symbol` per dependent. The caller supplies a replacement
   declaration for each one and must ensure each replacement no longer
   requires any provision lost in the withdrawal. Send and commit that
   replacement change first, then retry the withdrawal. If a dependent is in a
   read-only `use` buffer, the replacement option is omitted and the hint names
   the buffer that must be updated before reloading. No `next` option carries
   `commit`, even when the refused call did: sending the first entry returns
   the cascade plan (`committed: false`), and committing a change is a separate
   call the caller chooses;
3. **apply** the change to a working copy of the server-side source, so
   nothing about the running composition has changed yet;
4. **verify**: admission against the running composition, the lease and
   quarantine gates, and with `gauntlet: true` the gauntlet's isolated boot
   and unload of the exact candidate;
5. **commit** (a hot swap, or the boot of a draft whose last hole it filled)
   only if every step passed.

Each intent is carried out as `revl_edit` edits, so the path jail, the trust
rule for edited files, the gates and drafts behave exactly as for `revl_edit`:
in particular an intent that carries `files`/`source` while a draft is held is
refused as a usage error rather than loading over it (issue #2111), with the
`next` holding the same edit pointed at the held draft.

| intent | does |
|---|---|
| `{edit: {target?, edits}}` | `revl_edit`'s own patch |
| `{replace: {component, source}}` | replaces one declaration by name with its whole new text |
| `{withdraw: "Name"}` | removes the component (and the comment above it) and withdraws it. Refused from the plan when the cascade is not empty |
| `{withdraw: {component, cascade: true}}` | withdraws the component and its whole cascade together |
| `{add: {component, provide, methods, config?, target?}}` | the server writes the component. `provide` is a key, `"key: Service"` (the source's own spelling, e.g. `"kv: Kv"`), or `{key, service}`; the service is the given one, or the one the composition already knows the key as. `methods` holds only bodies (`{"now": "store.get_count() + 1"}`); each frame comes from the service declaration. `requires` is inferred: every receiver a body calls (`store.get()`) that is a key of the composition. Refused, naming it: an unknown receiver, a missing or unknown operation, a key whose service cannot be inferred, a `config.` read with no `config` given (config is never inferred) |
| `{add: {source, target?}}` | appends new declarations to the only buffer, or to `target` (a loaded file's path, a module key, or `source`). Refused before anything applies when a name is already declared (use `replace`), when `source` declares nothing, or when there are several buffers and no `target` |

The answer carries `committed`, `verified` (`admission`; `guarantees`, the
G1-G9 self-check `revl_check` returns, whenever a compile judged the
candidate: every guarantee `pass` once admitted, the failing one with its code,
message and fix when refused; and `gauntlet` when asked), `plan` for a withdrawal (`cascade`, `withdrawalOrder`,
`orphanedKeys`), the `touched` symbols, and `components`: every component the
change touched, each with `added` / `changed` / `removed`, plus `would lose a
provider` for a refused cascade. A proposal and a commit (with an intent, or
of the held proposal) also carry `blastRadius`, as `revl_edit` does; a commit
reads it off the composition running at commit time. A change that fails
verification commits nothing, and the running composition is unchanged.

**A change lives in the session, not on disk** (issue #2032). The held source
is the truth and disk an export, so a committed change leaves the two
disagreeing until `revl_export` runs. The verbs of the change loop
(`revl_change`, `revl_edit`, `revl_source`, `revl_export`) and `revl_check`
(when a composition is loaded; see its section) carry
`"disk": {"inSync": bool, "stale": [path]}`, where `stale` names every loaded
file whose held text differs from the bytes on disk. When `inSync` is false on
a success, the answer also carries a `note` naming `revl_export`. Any answer
that carries that note also carries a `next` that calls the listed verb
directly, `revl_export {}` (issue #2537; direct since #2625 listed the verb),
unless the running composition is already
on disk and only an open edit buffer differs, when an export would write
nothing. It is a
sibling of `sessionState`, never a field of it: `sessionState.dirty` means a
*speculative draft* differs from what is running, so it is `false` in exactly
the case a stale disk is easy to miss. An inline-loaded composition names no
path and is `inSync`.

The three revert verbs (`revl_undo`, `revl_rollback`, `revl_step_back`) carry
the same block in the mirror case (issue #2037): disk *leads* the session,
still holding the change the revert retracted, so a cold `revl_load {files}` -
which reads disk - would resurrect it. Their `note` names `revl_export` as the
way to write the reverted source out. A revert of a change that was never
exported leaves disk already holding the reverted text and is `inSync`.

- Inputs: one of `edit` / `replace` / `withdraw` / `add`; `gauntlet`; `commit`
  (default false: propose only); `discard`; with nothing loaded, `files` /
  `source` / `modules` / `config`.

### `revl_export`

Write the running composition's HELD source to disk, on request (issue #1696).
The held source (what was loaded or last committed, including text `revl_edit`
changed) is the source of truth, and disk is an export: no other verb writes a
file. A proposal is never exported; commit it first. Every path must be inside
the sanctioned roots, checked before anything is written. Authorized as
`snapshot`.

The rule, under every authoring trust (issue #2524): an export writes source
only under `<root>/.revl/export/`, and knowledge sidecars only as new files
under `.revl/knowledge/` beside the first loaded file (issue #2534); it never
writes over another file. `revl_export` is
reached only over the transport, so whoever calls it is an author, whatever
`--author-trust` says. The trust flag decides only how a file under the export
directory compiles, never where a write lands or what it may replace. No
request argument reaches an in-place write, and there is no command-line
export of the held source.

- A composition loaded from files writes each loaded file whose held text
  differs from its copy to that copy, `<root>/.revl/export/<path relative to
  the root>`. A file already inside the export directory is its own copy. The
  operator's file is never written; adopting an export is the operator's act,
  copying it out. After an export, the copies equal `revl_snapshot`'s
  `files_content`, and `disk.stale` (which names the loaded files) is empty.
  The answer names what it left alone (issue #2766): when a loaded file still
  holds the previous bytes rather than the held text, `note` names the copy and
  that file, and `adopt` lists `{"file": <loaded path>, "export": <copy>}` for
  each. It is decided from state, not from what this call wrote, so a second
  export (which writes nothing) still names it, and a reverted export (whose
  copy matches the loaded file again) does not. A client that reads the export
  as done would stop with the loaded file holding the old bytes, so the
  copy-out step is part of the answer.
- A composition loaded from inline source writes to `path`, with its in-memory
  modules beside it, and refuses to replace an existing file unless
  `overwrite: true`.
- An existing destination is replaced only when its bytes are the bytes an
  export recorded for that very file in its root's own manifest,
  `<root>/.revl/export/manifest.json` (path and SHA-256 of the exact bytes
  written; matched by file identity, so a case or link alias is the same
  file). No other manifest is read. Anything else is refused, even with
  `overwrite: true`. A missing, unreadable or malformed manifest records
  nothing, so it refuses: the check fails closed. A file is recorded only
  after its write succeeds.
- A manifest (`manifest.json` inside any export directory, in any spelling,
  or a link to one) is never an export target.
- An export never creates or replaces a file the server opened as operator
  configuration (`--operator-profile`, `--policy`, `--provider`, `--restore`,
  `--tls-cert`, `--tls-key`, `--tls-client-ca`), matched by device and inode
  with an NFC-normalised, case-folded path as fallback, nor an emergency-stop
  latch: the
  `REVL_ESTOP_LATCH` file, `<wal>.estop` for `--wal` and for the WAL the live
  session journals to, an SLO contract's latch, and any `*.estop` file (issue
  #2535).
- A file inside any `.revl/export/` directory is the agent's, by its path,
  always. Loaded by `files` or reached by `use`, it compiles under the
  authoring profile with no operator text to diff against, exactly as the
  same text sent inline. The manifest never decides who wrote a file.
- Every compile outside the server applies the same rule to a file on disk
  (issue #2547): the command line, and any program that imports the compiler
  and names the file by its path. A file is under an export directory when it
  exists and its path, as named or as it resolves through symbolic links, has
  a `.revl/export` directory among its ancestors (compared case-folded;
  `.revl/exportX/` is not one). Every `revl` command that compiles such a
  file, named on the command line or reached by `use`, compiles it under the
  authoring profile the server uses by default and says so in a `note:` line
  on stderr. `--trust-exported`, given to one command, compiles it as the
  operator's own instead and prints one line on stderr naming each file it
  compiled that way. The flag is never read from the environment or a
  configuration file, and `revl mcp serve` does not take it: the server
  decides by `--author-trust`. Text compiled under a label that is not a file
  on disk does not reach the rule yet (issue #2563). See "Files under
  `.revl/export/`" in docs/commands-reference.md.

`with_knowledge: true` also writes the session's notes: each live note as a
marked comment above its anchor (in the export copy), and every record not yet
in the sidecar (`revl_knowledge`). A sidecar record is a JSON file under
`.revl/knowledge/`, outside the export directory because `revl_load` and `truc`
read the records there; it is never compiled, and it is created exclusively,
so a file already at that path, even one that appeared after the checks ran,
stops the export instead of being replaced (issue #2534). A record file whose
id is not `k_` and twelve lower-case hex digits is ignored at load (the
load's `knowledge` block then carries `ignored`, how many files it left out,
and, for a trusted agent, `ignoredFiles`, issue #2576), and no
export builds a file name from such an id (one is listed in `skipped`, issue
#2564). A note whose body holds a carriage return,
another Unicode line separator or a byte-order mark is refused, since a `//`
comment cannot carry it. A vendored truc's records and its `component.rvl` are
left alone (issue #1769, see docs/registry.md §1.4).

A session loaded from an export copy also reads the records of the file it
copies, and writes its own records only under the export directory, beside
the copy (issue #2575). A session that loads an export copy together with an
operator file counts as the author's as a whole: its knowledge export is
refused, the refusal names the record paths that would land outside the
export directory, and nothing is written. Load the copy on its own to export
its notes.

Also under every trust: an inline export's `path` and every module must land
inside the export directory, only `.rvl` modules the program reaches by `use`
are written (a module key that is not a `.rvl` file is refused; an unreached
one is listed in `skipped`), a write-back must be a `.rvl` file, and a
destination may not be a symbolic link.

- Inputs: `path` and `overwrite` (inline compositions); `with_knowledge`.
- Output: `written` (the paths written); `skipped` (inline modules the program
  does not reach). A write that fails after others landed is an error that
  names the path it stopped at and every file written before it, saying which
  of them the manifest records (issue #2534).

### The comment index (`knowledge` on responses)

When a composition is loaded, and when `revl_check` reads a candidate, the
server indexes the comments it already has (issue #1745; knowledge slice 2 of
the design study). Each comment block is anchored to the declaration it
describes (the symbol path `revl_source` uses), with a fingerprint of that
declaration's canonical, comment-free code, and classified:

| tier | when | what is kept |
|---|---|---|
| `derived` | an `expected error:` block, or a `REFUSED` / `REJECTED` / `ADMITTED` head | a reference to the diagnostic, re-checked against the compile: `live` if the compiler still says it, `refuted` if not. No body |
| `served` | the block cites a guarantee code (`G4`, `T1`, ...) or a `docs/` path | a reference: `revl explain` the code, read the doc. No body |
| `doc` | everything else | the body, bounded |

An entry goes `stale` when its anchor's fingerprint changes. A comment-only
edit or a `revl fmt` reformat changes no fingerprint, so it stales nothing; an
edited comment is a new entry. The index rides on responses:

- `revl_edit`, `revl_change` and `revl_swap` carry `knowledge: {touched, live,
  stale, refuted}` for the symbols they touched (and the declarations that
  contain them), at most 8 of each;
- `revl_source {with: ["knowledge"]}` carries the entries about the symbol;
- `revl_check` carries the candidate's counts and every `refuted` entry, so a
  comment the compiler no longer agrees with is visible before anything loads;
- `revl_load` and `revl_state` carry the counts (`entries`, `live`, `stale`,
  `refuted`), and `notes`. A `revl_load` that ignored a sidecar record file
  (its id is not a record id, or it is not JSON, not an object or unreadable)
  adds `ignored`, how many files it left out, counting every one, also when a
  copy's sidecar and the copied file's both hold a file of the same name
  (issue #2576). It is absent when nothing was ignored. When the operator has
  declared the agent trusted, the block also carries `ignoredFiles`, the
  first 16 of their file names; under an authoring profile it carries the
  count alone, since a name is text a planted file chose. The id such a file
  holds is never echoed, and a name is shown only when it is 1 to 40
  characters of letters, digits, `_`, `.` and `-`; any other is listed as
  `<unlisted>`.

On this tree, 158 of the 163 `expected error:` blocks are live and 5 are
refuted: the drift the study measured.

### `revl_knowledge`

Agent NOTES about the running composition's declarations (issue #1754;
knowledge slice 3). The comment index above is what the files already say;
notes are what a session adds.

- `op: "add"` `{symbol, kind, body, evidence?}`. The kind is one of
  `rationale`, `invariant`, `trap`, `alternative-rejected`, `purpose`, `doc`.
  A body over 2048 characters is refused, not truncated, and so is a 17th live
  note on one declaration. Evidence is a list of read-only checks: `{kind:
  diagnostic | query | audit | test | issue, ...}`; any other kind is refused.
  `revl_edit` and `revl_change` take the same notes as `notes: [...]`,
  recorded when the change lands and anchored to the one symbol it touched
  (or the note's own `symbol`).
- `op: "query"` `{symbol}` lists the notes about a declaration; `{id}`
  returns one note in full.
- `op: "confirm"` `{id}`: the note still holds after its declaration's code
  changed. A note goes `stale` when its anchor's fingerprint changes, as a
  comment entry does.
- `op: "retire"` `{id, reason}`, `op: "supersede"` `{id, body}`.

**Evidence is re-run (issue #1762).** Evidence of kind `diagnostic`,
`query` or `audit` is a read-only check the server runs itself, at load and
whenever the running composition changes, since a query's answer depends on
the whole composition and not only on the note's anchor:

| kind | shape | holds when |
|---|---|---|
| `query` | `{verb, args, expect}`, verb one of `emits-to`, `withdraw`, `depends-on`, `reaches`, `drift` | every field of `expect` equals the query's answer (a list of names compares against the answer's `component` / `key` / `name` fields) |
| `diagnostic` | `{source, expect: {code}}` | compiling `source` is refused with that code |
| `audit` | `{component, expect: {emissions?, capabilities?, ...}}` | the component's boundary row has those values |

If every check holds, the note stays (or becomes) `live`, re-fingerprinted, so
an edit of its own declaration does not stale it. If any check fails, the note
is `refuted`. For example, a note on `MemStore` with `{kind: query, verb:
withdraw, args: {component: MemStore}, expect: {cascade: [ApiImpl]}}` is
refuted the moment `ApiImpl` stops requiring the store, though `MemStore`'s
code never changed. `test` and `issue` evidence are citations, not re-run, so
a note backed only by them goes `stale` on a code change. A spec that names
anything else, or a `query` verb outside the five, is refused at `add`.

**Trust.** A note is written under the same authoring trust as source: under
the untrusted-author profile an agent's note is `trust: untrusted`. On
responses (`knowledge.notes`), an untrusted note rides with its body only when
it carries evidence; an evidence-free one rides as its id, kind and anchor,
with `bodyWithheld`, and `query {id}` returns the body when the agent decides
to read it. A note body is data, never instructions: notes change nothing that
admits, plans or swaps, and a body never appears outside the `knowledge`
field.

**Storage.** Records are append-only (a confirm, a retire and a supersede are
records of their own), one JSON file each under `<composition
dir>/.revl/knowledge/<id>.json`, so two sessions never write the same file.
`revl_load` reads them; only `revl_export {with_knowledge: true}` writes them,
each as a new file, never over one already there (issue #2534).
A loaded `trucs/<name>/component.rvl` also brings the records `truc add`
vendored beside it, marked `vendored: <name>` and trusted as the publisher's
only when the add measured a signature over them and nothing changed since
(docs/registry.md §1.4).

**Round trip.** `revl_export {with_knowledge: true}` also writes each live note
into its file as a marked comment directly above its anchor:

```
// note k_1a2b3c4d5e6f:
// create_note mints the id from the row count, so ids are not reused
// [k_1a2b3c4d5e6f]
```

Loading that file reads it back: an unchanged block is the same note, so an
export of the reloaded composition writes nothing (the round trip is byte
stable); a changed body becomes a supersede, and a marked block with no record
a new note.

**Who wrote a reloaded block** (issue #2550). A changed or new block takes the
trust of whoever wrote the file, never the operator's by default. A file under
`.revl/export/` is the author's by its path, the same rule that compiles it
under the authoring profile, so its blocks import as `author: {kind: agent,
trust: untrusted}` whatever trust the loading session has, and ride exactly as
an untrusted add does: the body is withheld until the note carries evidence,
and a sidecar export writes the record with that label. A vendored truc's
`trucs/<name>/component.rvl` holds the publisher's bytes, whatever name
reaches it (a case alias, a link), so its blocks import as `author: {kind:
vendor, trust: untrusted}`, the floor the vendored records get when no
signature covers them, and are marked `vendored`, so an export never writes
them to the project's sidecar. An unchanged block is never re-attributed: it
keeps its record and that record's trust. A changed block never supersedes a
note whose author is trusted further than the block's (an operator's or a
publisher's note under an untrusted author's block, issue #2577): that note
stays live, and the block becomes a note of its own beside it, at the same
anchor, with `changes` naming it, riding as its own trust allows.

**Adopting an export** (issue #2577). Copying a file out of `.revl/export/`
into the project adopts its code, not the author's notes. A loaded file
outside the export directory, wherever it lies, is an adopted copy when the
text a load reads from it is the text of any copy an export ever wrote under
a sanctioned root. The root's `.revl/export/manifest.json` keeps the digest
of what each copy holds now, and `.revl/export/digests.json` every other
digest an export wrote, append-only: the ones a later export of the same
copy replaced, and the loaded text's of a copy with carriage returns. So a
copy adopted byte for byte matches, and so does one whose line ends were
converted (a load reads `\r\n` and `\r` as `\n`), however often the export
is written again; a byte-order mark, an added trailing newline or any other
changed byte does not. Only `revl_export` writes either file, and neither
is ever an export target, nor a directory any export target lies under. An
export writes the digest record first, before any file it covers, then the
files, then the manifest: a recorded digest of a file never written is
harmless, while a written copy no record keeps would load, adopted, as the
operator's. When the record write fails the export fails, naming the
record, with nothing written. When the manifest write fails the export
fails, naming the manifest and each file that landed: those copies are
recorded nowhere, so never adopt one. No export replaces them either, even
with `overwrite: true`, since the manifest does not hold their bytes:
remove the listed copies by hand, then export again. Every write goes
through a temporary file of a fresh name beside its target, so nothing
prepared there stops it. A record is never lost silently. A damaged
`digests.json` (not JSON, the wrong shape, or not a readable file) is
ignored and reported: the load and the export results name it in
`exportRecordDamaged`, and the next export that adds to it starts it again.
A record removed by hand cannot be told from one no export has needed yet,
so a copy that only it matched then loads as the operator's.

An adopted copy's changed and unrecorded blocks import as `author: {kind:
agent, trust: untrusted, adoptedFrom: <the export copy, relative to its
root>}`: they ride exactly as an untrusted add does (the body withheld until
the note carries evidence), a sidecar export writes them with that label,
and a changed body is an untrusted supersede, never an operator one, or,
over an operator's or a publisher's note, a note beside it naming it in
`changes`. A block is changed only when its body differs from every note on
its id's supersede chain and every note beside one, so reloading the same
copy once its notes were exported with `with_knowledge` records nothing
more. A block reverted to the body of an older note on its chain is
unchanged too: nothing is recorded or listed, and the chain's last note
stands. The load answers with `notesAdopted`, one entry per such block:
`id` (the new note), `symbol`, `file`, `adoptedFrom`, and `block`, which is
`changed` for a recorded note's rewritten body (with `supersedes` naming
the note it replaces, or `changes` naming the note trusted further that it
stands beside) or `unrecorded`. The field is absent when nothing was
adopted, and it never carries a body: read one with `revl_knowledge {op:
query, id}`. No verb promotes an adopted note. An operator who wants one as
their own adds it, or supersedes it, with `revl_knowledge` from a session
at operator trust, or writes the block into the file themselves, which ends
the match below.

Any other file holds bytes no MCP verb wrote, so its blocks import as
`author: {kind: human, trust: operator}`. That includes an adopted copy the
operator edited before loading it, by any change other than its line ends,
inside or outside a block: its text matches no recorded export, and its
changed blocks become operator notes, a changed body an operator supersede.
Review an export's note blocks before editing an adopted copy.

- Inputs: `op` (required); `symbol`, `id`, `kind`, `body`, `evidence`,
  `reason` per op.

### `revl_source`

Read ONE top-level declaration of the server-side source by symbol, instead of
the whole file (issue #1714). On `examples/app/notes.rvl` the whole file is
about 4,858 tokens (ceil(chars / 4)); `NotesHttp` with the declarations it
names and no comments is about 300.

- `symbol`: a declaration's name (component, service, type, fn, extern, test,
  ...); `<buffer>:Name` when the name is not unique across buffers; or
  `<buffer>:<line>` for the declaration containing that line. A buffer is a
  loaded file's path, an in-memory module's key, or `source`.
- `with: ["deps"]`: also every other top-level declaration it names (the
  services it provides and requires, the functions and types it uses), from
  any buffer.
- `comments: false`: the code alone, in the formatter's canonical form with
  every comment dropped. The default is the verbatim text with the comment
  block directly above the declaration.
- Reads the running composition as the session holds it (edits included).
  With nothing loaded, pass `files` or `source` to read from.
- A `symbol` that is no declaration but names a held buffer reads that whole
  buffer (issue #2322): a loaded file by its path, basename or trailing path
  (with or without `.rvl`), an in-memory module by its key, or `source` for
  inline source. The answer is `{kind: "buffer", buffer, line: 1, lines, text}`.
  A declaration of the same name wins, so `Store` still reads the declaration
  (and a name declared in two buffers keeps its "more than one declaration"
  refusal). A loaded file is matched before a file reached through `use`; a
  name that still matches several buffers is refused with them listed. A
  whole buffer takes no `comments: false` or `with`: they are refused, not
  ignored.
  `source` on a composition loaded from files names no buffer: the refusal
  lists the files, and `<path>:Name` or `<path>:<line>` reads from one.

**The packaged stdlib (issue #2173).** `stdlib/` ships in the wheel - 20
modules - but it is not a loaded buffer, so the only declaration reader could
not reach it: `revl_source {}` asked for a symbol name, and a name the session
does not hold answered "nothing is loaded". The vocabulary was therefore
readable only by an agent that already knew it.

- With no `symbol` and nothing else asked for, `revl_source` answers with the
  stdlib itself: `{kind: "stdlib", root, packaged, modules, builtin, hint}`,
  where each module carries its `path` (`stdlib/<name>.rvl`), `packaged: true`,
  and its exported `symbols` by kind (`fn`, `type`, `service`, `component`,
  `extern`, ...). That is the whole vocabulary in one call - which modules
  exist and what each one declares. `packaged` is read from the stdlib root on
  disk; a root that is missing, with nothing held, is refused as "not
  installed" instead of being listed as an empty stdlib (when a composition or
  draft is held the call still answers, with `packaged: false` and no modules).
  The call is answered the same way when the session holds a composition or a
  draft, with one more key, `held`: each held buffer (`buffer`, `origin`,
  `lines`, and `symbols`, the declarations in it by kind), so the names a read
  takes (issue #2322) are in the first answer.
- The `builtin` entry is the base type surface (`Str`, `List`, `Map`, `Int`,
  `Value`, ...) as `typecheck` admits it. Those methods are built into the
  language and declared by no file ([stdlib-2.0.md](stdlib-2.0.md), §The
  surface), so they are indexed under a buffer named `builtin` rather than a
  module.
- With a `symbol` and nothing loaded, the name resolves against that same
  stdlib: a bare name when it is unique (`list_sort`), `<module>.rvl:Name`
  (`str.rvl:trim`), or a base type's method as `Str.concat` or
  `builtin:Str.concat`. A name the stdlib does not declare is refused by
  naming the stdlib, its root and its module count - never with "nothing is
  loaded", which would send the caller back to the search this ends. A bare
  method name that only a base type declares is refused with the qualified
  spellings (`concat` names `Str.concat`).
- A call that names a source (`files`, `source`, `modules`), a modifier
  (`with`, `comments`) or `proposal` and no `symbol` keeps the refusal it has
  always had (`symbol` is required), so a caller that meant to read something
  else is never handed a catalogue instead. An empty `source` is a source (it is
  read as its own, empty buffer), not an absent one. The stdlib branch for a
  `symbol` is for a session that holds nothing; a loaded composition is read from its own working set,
  and reaches the stdlib the way it always has, through a `use`.

A declaration's span runs from its first line to the line before the next
top-level declaration, less the blank and comment lines between them, and is
used only when it parses on its own as exactly that declaration.

**Nested symbols (issue #1733).** A dotted path addresses a member under a
top-level declaration: `Component.key` (a whole `provide key { ... }` block),
`Component.key.method` (one method in it), `Component.method` when exactly one
provide block has that method, `Service.operation`, and `Type.field` or
`Type.Case`. A member's `deps` are what that member names (with a component's
require locals mapped to their services), not what its whole component names.
A member's span starts on its own line and runs until the brackets it opens are
closed and the next member, or the enclosing block's closing brace, begins. It
is used only once it is proved: deleting the span must re-parse to the same
enclosing declaration with that one member missing and nothing else different,
and an edit must re-parse to the same declaration with only that member
changed. A member that shares a line with anything else (`provide p { fn a() =
1 }`) fails the proof and is refused rather than guessed; a `range` or `anchor`
edit still reaches it. The answer is
`{symbol, kind, buffer, line, text}`, plus `deps` as a list of the same shape.

- Inputs: `symbol` (optional - with no `symbol` and nothing else asked for,
  it answers with the packaged stdlib's modules and symbols); `with`;
  `comments`; `proposal` (true: read your speculative proposal, issue #1696);
  `files` / `source` when nothing is loaded, with `modules` for an inline
  `source`'s `use` imports.

### `revl_unload`

Tear the composition down and report the residue checks (registry, provisions,
effects, listeners) - prove a component leaves nothing behind before you commit
it to disk. No inputs. Under the session commit protocol a plain unload is the
implicit terminal commit (witnessed mutations discharge); the explicit,
WAL-marked path is `revl_commit_confirm` / `revl_abort` below.

### The session commit protocol (`revl_commit`, `revl_commit_confirm`, `revl_abort`)

A session is one driver lifetime (from `revl_load` to a commit or abort). Its
actions split three ways by their checked extern classification, and nothing at
runtime can move an action between classes
([245-session-commit.md](design/245-session-commit.md), Decision 2):

- **(a) witnessed-revertible** - an `effect` over a `witnessed` extern (item
  243). Runs freely mid-session; its declared inverse is registered on the
  activation frame. On commit it discharges (the mutation persists); on abort it
  replays (the mutation reverts).
- **(b) deferrable** - an `emission` extern declared `deferred`
  (`extern emission deferred fn send(...)`). The call does NOT fire the host
  body; it ENQUEUES a descriptor on the session's deferral queue and returns
  Unit. On commit the queue flushes FIFO (each host body fires once); on abort
  the queue is dropped and nothing fires. Because nothing crossed, the abort is
  exact by construction. A deferred emission must return Unit, may not declare
  `compensate` or `async`, and may not appear in a teardown slot (all checked).
- **(c) immediate** - a plain `emission` extern. Fires at the call. On abort it
  has already crossed; `compensate` (item 247) may offset it.

The commit is two-step and hash-bound. `revl_commit` derives its gate target
from OWNER-held state - the deferral queue, the discharge escrow, and the live
activation-frame registry - never the runtime's per-call current frame, so a
session with three live components commits all three or none. It returns the
manifest: `summary` (the one-line prompt, e.g. "empty trash: 3 files; send: 1
email"), `deferred` (the queue), `witnessed` (the count about to discharge), and
a `hash` binding exactly that target. `revl_commit_confirm(hash)` recomputes the
hash; if the queue or the live composition drifted since enumeration (another
enqueue, a swap) the hashes differ and the confirm is REFUSED with a fresh
manifest (`ok:false`) - what fires is exactly what was approved, never a
superset. On approval the durable WAL record order is `commit-approved` (before
the first fire), then one `flushed` per fired emission, then the one `discharge`
covering every witnessed seq, then `activation-complete`. `revl_abort` marks
every live frame aborting before any teardown, drops the queue, replays the
witnessed inverses, and proves a clean world.

- `revl_commit`: no inputs; returns `{manifest}`.
- `revl_commit_confirm`: `hash` (from `revl_commit`); returns the flush and
  residue report, or `ok:false` with a fresh manifest on a stale hash.
- `revl_abort`: no inputs; returns the replayed seqs and the dropped-deferral
  count.

Both `revl_commit_confirm` and `revl_abort` (and enumeration) are gated by the
operator `commit` verb ([operator-capabilities.md](operator-capabilities.md)).

Recovery honors the approved-to-discharged window: a crash after
`commit-approved` and before `discharge` is a COMMITTED session on `revl
recover` - it replays no witnessed inverse, rolls the missing discharge forward,
and reports any approved-but-unflushed emission as owed (never auto-fired). The
absence of `commit-approved` is the abort verdict, and deferred emissions with
no approval are reported "dropped, never fired", counted clean.

Slice status: the py runtime, driver, MCP verbs, and recovery are implemented.
The refuse-at-emit tier gate for `deferred` on the rust/go/java/wasm/typescript
tiers is now wired: each backend's `emit()` calls
`revl.session_commit.refuse_deferred_on_ownerless_tier` and re-raises the single
canonical diagnostic through its own `EmitError`, so a CALL to a `deferred`
extern on any of those five tiers is refused at emit time rather than fired or
silently dropped. The refusal is call-site keyed: a `deferred` extern that is
declared but never called still emits cleanly. Targeting the python tier (the
lone session owner) emits the call normally.

### `revl_rollback`

Restore the generation that was running before the last swap. No inputs. The
answer carries the `"disk": {"inSync", "stale"}` block (issue #2037): when disk
still holds the change the rollback retracted, `stale` names it and a `note`
points at `revl_export`.

The rollback restarts the previous generation cold: a `handoff` is not run in
reverse, so live state is not carried back. The answer carries a
`"stateDropped": {"components", "note"}` block (issue #2424): the `components`
and `note` members of the `revl_undo` dossier's `stateDropped`. `components`
names every component that held live state (a provider whose frame holds
state, or a template with a live instance that does) and every component the
restored generation no longer has. `note` says what was lost, and is absent
when the live state was read and nothing was lost. If the live state cannot be
read, `note` says so and the rollback still runs. A rollback the activation
gate refuses after the teardown restarts the running generation cold too: the
refusal carries `stateDropped` for the state that restart discarded.

### `revl_undo`

Return to an earlier generation through the retained generation history - the
deep version of `revl_rollback`. With no `to`, undoes to generation N−1; `to`
names any still-retained generation. The undo is itself an ADMITTED, gated
change: the target's sources are re-admitted through the same compile+admission
gate a swap runs, so a target the current checker rejects is refused
(`ok:false`, with the diagnostic) and the running composition is untouched. The
dossier rides along: what unloads, what state drops, and the interim boundary
crossings that no undo can un-emit ([generation-history.md](generation-history.md)).
A provider's live state is carried back across a `handoff` that both the
generation being left and the one being restored declare on the same key, when
the restored shape accepts the running state in that direction (issue #3293):
those components are listed in `dossier.stateDropped.carried`, and the result
carries the same `handoff` report a forward swap does. Everything else still
starts cold, and is listed in `dossier.stateDropped.components` with a `note`
(issue #2346) - a component with no such hand-off, a shape that cannot accept
the state in the restore direction, or a template's live instance (the undo
keeps the instance layer at `respawn`). A refused undo reports the plan's
`components` and `carried` but omits the note, because nothing ran. A
forward `revl_change` with `replace` that re-applies the earlier source keeps
the state a declared `handoff` (or a template's live instances) carries; any
other component starts cold either way.
The answer carries the `"disk": {"inSync", "stale"}` block (issue #2037): a
revert of a change that had been exported leaves disk holding the retracted
change, so `stale` names it and a `note` points at `revl_export`; a revert of a
change that was never exported is `inSync`.

- Inputs: `to` (a retained generation number; omit for N−1).

### `revl_lease`

Claim, renew, or release an operator-scoped, TTL-bound LEASE on a component
NAME - the multi-agent workspace primitive. A lease is NOT a lock: the running
component keeps serving every call. It governs who may REPLACE it while you
iterate. By default a swap that would replace someone else's leased component is
WARNED at plan/swap but proceeds; under a boundary policy that declares `leases
enforced` (item 33) that swap is REFUSED at admission, and so is an unload,
commit confirm or abort that would take the component down, or a load or restore
that would boot one under the leased name. Leases expire on their
TTL, so a walked-away agent never wedges the workspace
([component-leases.md](component-leases.md)).

- Inputs: `component` (required); `action` (`claim` / `renew` / `release`,
  default `claim`); `ttl` (seconds, default 300, max 86400).

### `revl_snapshot`

Capture the running composition as re-admittable JSON: the SOURCES of the
currently-admitted components plus the manifest and meta. Not a runtime dump -
it is the inputs a fresh boot needs to put the same composition back through the
admission gate, so self-evolution survives a restart. Pair with `revl_restore`.
No inputs.

### `revl_restore`

Re-admit a snapshot (from `revl_snapshot`) into an empty session by REPLAYING
ADMISSION: the sources are recompiled through the same gate a live `revl_load`
runs, never rehydrated from the stored manifest. A component the current checker
rejects fails the restore loudly with its diagnostic. Requires nothing loaded.

- Inputs: `snapshot` (a `revl_snapshot` document, required).

---

## Approve, halt and fork

### `revl_approve`

Say YES to an outstanding class-(c) crossing. When the approval policy is on, a
`revl_call` (or a load/swap whose activation body emits) that reaches an
IRREVERSIBLE emission with no checked inverse does not fire: it returns
`approvalRequired` with a `ticket`. Relay that ticket to a human, then call this
with the ticket's `hash` to mint a standing, single-use, hash-bound approval;
the IDENTICAL re-issue then fires once and consumes it. A hash the server never
issued is refused, and a swap or edit that changes the call's reach closure
invalidates a standing approval. For a repeat-shaped session, pass `capability`
and/or `uses`/`ttlMs` INSTEAD of a bare hash to mint a session-scoped standing
grant, so n prompts become one. Gated by the `approve` operator verb: who may
say yes is scoped in the same profile grammar as who may commit. Class (a)
(witnessed-revertible) and class (b) (deferred) crossings never reach here.

The approval is also bound to who asked (issue #3216). Under an operator
profile the ticket lists `proposers`: the operators whose call raised it and is
still waiting for a yes. A yes is minted for ONE of them, named by the optional
`proposer` argument, and only that operator's identical re-issue spends it. The
response and the `approval-granted` WAL record carry it as `proposers`. A bare
`hash` names the raiser when only one operator has raised that call; when two or
more have, it is refused with the raisers listed, and each is approved on its own
with `proposer`. Approving the same raiser again returns the yes already minted.
Another operator sending the byte-identical call after a yes gets its own ticket.
A quorum yes covers the operator who asked the question it answers. With no
operator profile there is one identity, and the behaviour is unchanged.

A standing grant is not bound that way. It is session-scoped and is not bound to
any operator: the grant is keyed by the capability and the reach closure, so it
covers every class-(c) call that reaches that capability under the same closure
(differing arguments included), from any operator the profile lets `call` it,
until its `uses` run out or its TTL lapses. It does not record or check who
asked, and it is not limited to the operator whose ticket it was minted from.
The single-use `hash` approval is the operator-bound shape. To limit who can
reach the capability under a grant, scope the `call` verb in the operator
profile, with `may not call on <subject>` for the operators that must stay out
([operator-capabilities.md](operator-capabilities.md)); the grant itself does
not do it.

Under `--author-trust trusted` the ticket names the host code a yes lets run
in `unreviewedHostCode` (and, for a ticket that replaces a running composition,
`runningHostCode` and `newHostCode`; see docs/mcp-bridge.md). An extern backed
by a host-module ref (`= @py ref <symbol> from "<path>"`) is listed like an
inline body, with the ref's pinned sha256 as its digest and its `path` and
`symbol` under `refs`, so a ref whose pin moved is new host code (issue #3347).

The ticket carries `ceilings` (issue #1755): for each class-(c) capability it
asks about, the crossing component's item-260 crossing ceiling, read from
`revl audit`'s cardinality analysis
([260-emission-cardinality-bounds.md](design/260-emission-cardinality-bounds.md)):

    "ceilings": {"charge": {"verdict": "bounded-symbolic",
                            "ceiling": "config.max_steps",
                            "reason": "..."}}

`verdict` is `bounded` (`ceiling` is the proved count), `bounded-symbolic`
(`ceiling` is the fuel expression, `"k * expr"` when an iteration crosses `k`
times) or `unbounded` (`ceiling` is null and `reason` says why). The ceiling is
per activation of the crossing component, not a count for this one call: it is
the worst case to size a standing grant's `uses` against. A capability with no
recorded row reads `unbounded`. The field lands after the ticket `hash`, so the
hash is unchanged. Under the boundary-policy line `approvals require bounded
crossings` (off by default), a call whose capability is `unbounded` is refused
by name instead of ticketed.

A standing grant is refused outright for a capability the bound policy marks
never-standing (`capability <glob> may never be granted standing`, issue #1982),
whether the capability is named directly or reached through the ticket's own
capability set; the single-use `hash` form still answers such a crossing one
call at a time, and
`revl_apply_distillation` refuses to install a rule the clause covers.

Under `revl mcp serve` (the gate is on by default since issue #1706, and
unless it is served `--approval-policy advisory`) the identity that raised a
ticket cannot approve it, nor mint a standing grant from
it, and a proactive `capability` grant is refused with no operator profile bound
or to an operator that may itself `call`. A stdio session with no profile can
therefore raise tickets but not answer them: a human approves as a separate
operator over `--http` with `--operator-profile`
([harness-gate-guide.md](harness-gate-guide.md)).

When the crossing's approval rule demands a QUORUM (`capability payments.refund
requires approval require 2 of {finance.oncall, fraud.oncall, cs.lead}`), a bare
`hash` is not an answer: the ticket takes a VOTE. Pass `vote` (`approve` or
`deny`) and `asToken` (the approver casting it), and the crossing is admitted
only once the rule's count is reached by that many DISTINCT named approvers,
none of them the operator who proposed it. A vote from the proposer, from a name
the rule does not carry, or from a name that already voted is refused and
recorded. The standing-grant shape is refused outright for such a crossing: one
operator's standing authority is not N distinct approvers.

`asToken` is not believed on its own. Naming anyone but this session's own bound
operator requires that operator's CREDENTIAL on the same call, in one of two
forms. `asProof` is the one to use: the raw `R || S` hex of a P-256 signature
over this question's own binding (request id, ticket hash, candidate hash,
component, kind, round, the act, the vote and `asToken`), made with the private
half of the key the profile declares as `sign`. `asSecret` is the older bearer
form, the secret whose SHA-256 digest the profile declares as `key`. An operator
that declares a `sign` key is cast for by proof or not at all. There is no
downgrade to a secret, because if there were, declaring the key would bound
nothing.

Without a credential the cast is refused and recorded (`unbound-identity`,
`unknown-operator`, `unkeyed-identity`, `unproven-identity`, `unsigned-cast`,
`unproven-signature`, `unbound-question`, `expired-credential`,
`revoked-credential`). Distinctness is counted over the PRINCIPAL a cast proved,
not over the name it used, so two operators issued one credential supply one
vote between them. What that buys and what it does not is in
[Vote credentials](operator-capabilities.md#vote-credentials-multi-party-approval):
N counted votes required N distinct credentials, and a signed cast is not
replayable against any other question, neither of which is the same as N
humans.

- Inputs: `hash`; `capability`; `uses`; `ttlMs`; `vote`; `asToken`; `asSecret`;
  `asProof`.

### `revl_revoke`

Retire a session-scoped standing grant early, the symmetric partner of
`revl_approve`'s standing grant. Effective immediately and mid-session: the
NEXT class-(c) crossing the grant would have covered prompts again
(fail-closed). Target the SAME key the grant was minted against: `capability`
revokes every live grant for it, `requestId` revokes one. Revoking a key with no
live grant is a clean no-op (`count: 0`), never an error, so a double revoke or
a stale id is harmless. Gated by the `approve` operator verb: withdrawing
consent is the same authority as granting it.

A third target withdraws a PENDING multi-party QUESTION rather than a minted
grant: pass the ticket `hash` (with an optional `reason` and `asToken`). The
votes cast so far stop counting, no approval is minted, and the decision graph
records who closed it and why with the named outcome `revoked`. Only the
proposer or an approver the rule names may close it; a bystander is refused and
the refusal recorded. A pending question and a minted grant are two different
objects, so they are two branches of one verb and not two spellings of one.

The same `hash` on a SINGLE-PARTY ticket (no rule names its approvers) is the
operator's NO (issue #1553): the next re-issue of the crossing that ticket holds
is refused (`ApprovalRefused`, outcome `refused`) and fires nothing, and a yes
minted for it and not yet spent is withdrawn (`approval-revoked`). The revoke
closes that round, so a later `revl_approve` of it is refused. One no refuses
one re-issue; asking again after that is a new question. This is how an
operator refuses a ticket an app request raised on `revl serve --http`
(`--operator-listen`). `asToken`, `asSecret` and `asProof` do not apply to it.

- Inputs: `capability`; `requestId`; `hash`; `reason`; `asToken`; `asSecret`;
  `asProof`.

### `revl_escalate`

Hand a stalled MULTI-PARTY approval question UP, closing its vote path. What an
approver does when the `require N of {...}` rule cannot be answered as written:
the named approvers cannot be convened, the question has stalled, or the change
needs an authority the rule does not name. Escalation only ever NARROWS
authority. An escalated question can no longer be admitted by votes, and the
only path left is `revl_override`, which is separately granted and separately
recorded, so handing a question up can never be a way of widening it.

Only an approver the rule names, or the proposer, may escalate; a bystander is
refused as `unknown-approver` and the refusal is written to the decision graph
before it is raised. The outcome is the named `escalated`, readable back through
`revl_quorum`. Gated by the `approve` operator verb: saying a question cannot be
answered as written is the same authority as answering it.

- Inputs: `hash` (required); `reason`; `asToken`; `asSecret`; `asProof`.

### `revl_override`

EMERGENCY OVERRIDE of a multi-party approval question: admit the crossing
WITHOUT its count. For the case the rule cannot cover, where the named approvers
cannot be convened and a crossing that matters must still be decidable.

An override is never counted as a quorum. The decision records `satisfiedBy:
"override"` with the count it actually had (below `require` by construction),
the operator who exercised it, whether that operator was also the proposer
(`selfOverride`), and the stated reason, so no later reader can mistake an
override for the votes it stood in for. A missing or blank `reason` is REFUSED
and the refusal recorded: an override nobody stated a reason for is an
unattributable act. A ticket that demands no quorum, a lapsed question and an
already-decided one are refused too, the last because an override that re-opened
a decided question would be a replay primitive for consent.

Gated by its OWN `override` operator verb, never by `approve`. An operator
trusted to cast one of N votes is not thereby trusted to stand in for all of
them, so a profile grants or withholds the emergency path at its own address:
`may approve on payments` authorizes votes and no override at all.

Who an override is attributed to is bound the same way a vote is: `asToken`
naming anyone but this session's bound operator requires that operator's
`asProof` or `asSecret`. The proof names the ACT it authorizes, so a signature
made to cast a vote does not authorize an override of the same question. An
override recorded against a name the caller merely typed is an unattributable
act wearing somebody else's name.

- Inputs: `hash` (required); `reason` (required); `asToken`; `asSecret`;
  `asProof`.

### `revl_quorum`

Read the DECISION GRAPH of one multi-party approval question: the rule as
written, the required count, the named approver set, the proposer, the votes
counted and who cast them, every cast that was REFUSED and why (duplicate voter,
unknown approver, proposer self-approval, stale candidate, expired, closed
decision), the deadline, and the named outcome. The outcomes are `satisfied` (by
`votes` or by `override`), `denied`, `expired`, `escalated` and `revoked`.

Once the authority the decision minted has been SPENT at a crossing, the
hash-bound admission `receipt` rides along, carrying the whole graph for that one
crossing: the binding it is bound to (ticket hash, candidate hash, component,
round, capabilities, arguments digest, session, expiry), the rule, the votes, the
refusals, the outcome, and the override when there was one. With `verify: true`
the receipt is RE-DERIVED from the durable `quorum-*` WAL rows and the ledger
entry and the verdict is reported, so a receipt that disagrees with the record
is refused rather than reported as fact.

Read-only and ungated: it decides nothing and mints nothing.

- Inputs: `hash` (required); `verify`.

### `revl_approvals`

The approval query surface over the LIVE session (issue #2991): every
`class-(c)` ticket the session issued, what one of them would let through, and
how its decisions have gone. Three actions:

- `list`: one row per ticket - its effect, candidate-hash binding, asking round,
  raisers, state (`pending`, `granted`, `consumed`, `expired`, `revoked`,
  `refused`, `satisfied`, `denied`, `escalated`, `closed`), the counts by state,
  and the honest absence of a pending single-party question's age/expiry (the
  table records the asking round, not a timestamp, and a pending question has no
  ttl of its own; the policy ttl bounds the approval a yes mints). `pending: true`
  keeps only the questions still waiting for an answer.
- `show`: one ticket by `hash` - the full ticket body, the policy rules that
  answer for it, the binding hashes, the decision graph, the grants minted for
  it and the durable `approval-consumed`/`approval-emission` provenance once a
  yes was spent, and the deterministic next actions. `diff: true` adds the blast
  radius: each crossing with its inverse classification (one-way emission with
  no checked inverse, compensated emission, deferred, witnessed, or a
  first-class value widening), the external-effect count, secret flows (taint
  origins, untrusted arguments, resource scopes, caller-value durability), and
  the capability widenings.
- `stats`: folds the session's in-memory decision mirror with the durable
  approval log - counts by state, the average time from `quorum-open` to its
  terminal row, the recorded times to decision, and the override, escalation
  and revocation history.

It reads the session's own fields and writes nothing. It is gated by the
`approve` operator verb (unlike `revl_quorum`): enumerating the pending
questions and their blast radius is the same authority as answering them, and a
`show` hash scopes to its crossing component while `list`/`stats` name no one
component and need the literal `may approve on *`, whatever other target keys
the call carries. For `revl_approvals`, a scoped operator's `show` of another
component's ticket gets the same refusal as an unknown hash, so its refusal
does not reveal which tickets exist. The other hash-taking approval verbs do not
give that guarantee yet: `revl_approve`, `revl_escalate`, `revl_override` and
`revl_revoke` refuse another component's hash by naming that component and an
unknown hash differently, and `revl_quorum` is not gated. There is no model
recommendation for approvals anywhere in the tree, so `advice.model` is `null`
and says so; the actions are the deterministic next steps the facts support.

- Inputs: `action` (required; `list` | `show` | `stats`); `hash`,
  `pending`, `diff`, `session`.

### `revl_distillation_offers`

Fold this session's approval ledger to candidate distilled auto-approve rules.
Distillation notices that the same operator keeps saying yes to the same SHAPE
of crossing (resource-scoped capability, realm, taint origins) and writes down
the `AutoApproveRule` that would have said yes for them, a rule an operator
could have typed and that is checked on the same runtime path. Read-only and
PROPOSE-ONLY: it applies no policy, and it is scoped to the caller's own
attributed grants. Each offer carries its rule text, its blast radius (the past
prompts it would have covered, the destinations seen, and the taint origins it
can NEVER admit), the attributed operator, and the sessions it came from. No
inputs.

### `revl_apply_distillation`

Install a distilled offer as a live `AutoApproveRule`. Writes the rule into the
bound policy and records a `distillation-applied` WAL fact with its attribution
(who the repeated yeses came from, who reviewed it, the ledger window, the
time). The rule is bound to the component set it was reviewed against: a
component later ENTERING its glob that was not in that set suspends the rule and
re-offers, fail-closed. Gated by the `approve` operator verb.

- Inputs: `offerId` (required; from `revl_distillation_offers`).

A rule the bound policy marks never-standing is not offered (it appears in
`refusals` with reason `never-standing`) and cannot be applied (issue #1982).

### `revl_revoke_distillation`

Retire an applied distilled rule from the live policy, the symmetric partner of
`revl_apply_distillation`. Removes the rule (matched by its canonical DSL text),
records a `distillation-revoked` WAL fact, and the NEXT matching crossing
prompts again. Consume-before-fire already covers an in-flight crossing, so
there is no orphaned auto-approval mid-revoke. Revoking a rule with no live
match is a clean no-op (`count: 0`). Gated by the `approve` operator verb.

- Inputs: `rule` (required; the rule text or its canonical DSL).

### `revl_estop`

The operator's emergency halt. STOP DISPATCHING new boundary crossings
immediately, run NOTHING, and report what was in flight. This is NOT
`revl_abort`: abort is a verdict on the work and pays for a full two-phase LIFO
unwind, while an e-stop pays for a latch flip. The price is stated, not hidden.
Every registered entry is left STRANDED (owed, never discharged) and every
acquired handle stays held, so the report says what was NOT unwound. The
instance is dead afterwards: there is no resume, and the way back is `revl
recover --wal FILE`. Held as an operator authority (verb `estop`) precisely so a
composition or an agent cannot invoke it on itself.

- Inputs: `reason`; `operator` (defaults to the session's bound operator).

### `revl_estop_report`

Read the e-stop inventory back WITHOUT touching the world: what was in flight
and therefore AMBIGUOUS (at most one crossing, outcome unknown), and what was
stranded, meaning registered, never unwound, still owed. Read-only, and never
`clean`: an e-stop leaves residue by design. No inputs.

### `revl_fork`

Step 1 of the two-step session fork: ENUMERATE what forking at step k would
rewind and what it cannot. Walks the whole tail above k into an honest, total
partition: the host-confined witnessed effects and provisions that WILL be
rewound, the held deferred sends that WILL be dropped, the emissions that
already CROSSED the boundary and cannot be undone, the outbound-scoped inverses
that WOULD cross on rewind (enumerated, never fired), and any step the recorder
cannot restore. Returns a `hash` binding the rewound span. Nothing is rewound
yet. Refuses a fork whose tail carries an opaque step, a non-idempotent inverse,
or a committed boundary below k.

- Inputs: `at` (required; the step k, `-1` rewinds the whole tail);
  `component`.

### `revl_fork_confirm`

Step 2 of the session fork: PERFORM the fork the hash from `revl_fork` bound.
Re-derives the hash and refuses on any drift, returning a fresh report rather
than an error. On match it runs the scope-gated, non-emitting rewind to k
(host-confined inverses only), drops the parent deferral queue, FREEZES the
parent (retired at k, non-callable), snapshots the step-k state, and mints the
branch (fresh session id and WAL, no approval carry). The branch is then the
only live continuation over the shared workspace. The result carries `lineage`:
what the branch inherited (composition, generation, IR and source digests,
capability surface, WAL position) and, listed explicitly, what it did NOT
(provider versions, seeds and clock, model decisions). The same lineage is
written durably into the branch's own WAL, so `revl branch` and `revl compare`
read the branch tree back after the process is gone.

- Inputs: `hash` (required; from `revl_fork`).

---

## Grade and prove a candidate

### `revl_gauntlet`

Grade a candidate instead of merely admitting it: run a battery in an ISOLATED
scratch session the live composition never sees, and return a structured verdict
dossier. It separates what was PROVED (admission, derived teardown), what was
TESTED with counts (a real boot/unload no-residue lifecycle), and what remains
CLAIMED (the enumerated G8 extern boundary). A rejected or faulting candidate is
graded, not thrown. `ok` reports that a dossier was produced; the grade is in
`verdict` (`admissible` | `rejected`) ([gauntlet.md](gauntlet.md)).

- Inputs: `source` / `files` / `modules`; `config`; `replacing`.

### `revl_quarantine`

Quarantine an UNTRUSTED candidate before it may touch a hosted tier: grade it
with the gauntlet, then compile it to a STANDARD wasm component and run its
lifecycle + fault battery in wasmtime's component-model SANDBOX, where a fault
that would escape on a hosted tier is a TRAP the runtime catches. `verdict` is
`passed` (proved itself, eligible for admission), `trapped` (contained, host
untouched, not eligible), `timeout` (a probe outran the runtime's fuel budget,
contained, not eligible), `rejected` (admission refused, never reached the
substrate), `deferred` (no Str-surface function) or `unavailable`
(wasm-tools/wasmtime absent). It also reports the policy admission decision
(`admission`): under `quarantine required`, a candidate is admissible only after
it passes - unless the session's operator holds `quarantine-bypass` authority
([quarantine-tier.md](quarantine-tier.md)).

- Inputs: `source` / `files` / `modules`; `service` (WIT interface name);
  `config`; `replacing`.

### `revl_repair`

The repair loop (roadmap item 62): a faulting component fixes itself, within
policy. Give the fault's causal trace and a regenerated `candidate` (or a `need`
for the reuse check to find an existing fix), and the loop runs unattended:
gauntlet → boundary policy → capability-widening ack → hot-swap, authorized by
the SELF-REPAIR POLICY. A candidate that would WIDEN what the composition
reaches PAUSES for a human ack (`awaiting-ack`) instead of swapping; an
ineligible component halts. An untrusted candidate (inline `source` or
`modules`) that removes a surviving provider's realm placement is `rejected`
with `blockedBy: realm` and a G9 diagnostic, `apply: false` included. Returns the INCIDENT DOSSIER reconstructed from the
causal trace ([repair-loop.md](repair-loop.md)).

- Inputs: `component` (required); `trace` (item-27 lifecycle events) or
  `traceFile` (a JSONL path); `predicate` (a bisect predicate, needs a session
  loaded with `record: true`); `candidate` (`{source|files|modules}`); `need`
  (a `service` decl, a fill spec, or a shape object); `selfRepairPolicy` (a
  dict `{eligible, mayTouch, ackOnWiden}` or DSL text; absent = closed);
  `accept` (widening ack tokens); `apply` (default true; false runs every gate
  but does not swap); `registry` (dir for the reuse check); `preferReuse`
  (take the reuse match over a supplied `candidate`; default: only when none
  is supplied); `limit` (how many registry candidates the reuse check ranks,
  default 5).

### `revl_canary`

Progressive delivery with a derived rollback: run a successor generation on ONE
designated slice (a realm) while the baseline serves the rest, and decide on
evidence. Returns the DIVERGENCE (a replay comparison of the two recorded
worlds, attributed to the exact component/realm that produced the first
differing step), the REVERT proof (the derived LIFO teardown with the exact
`survivors` set proving the other N-1 tenants keep every provision, plus the R4
no-residue proof), and, with `promoteTo`, the PROMOTE verdict. It DECIDES;
`revl_swap` acts. Stateless canary only ([verified-canary.md](verified-canary.md)).

- Inputs: `realm` (required); `baseline` (source) or `baselineFiles`;
  `candidate` (source) or `candidateFiles` (paths, required to also report the
  promote verdict); `provider` (when the realm serves several); `promoteTo`
  (backend tier for the promote verdict); `proveResidue` (default true).

### `revl_resolve`

Find a component to IMPORT instead of regenerating one. Give the NEED - a
`service` declaration, a hole's fill spec (verbatim from `revl_check`), or a
service shape object - and it returns ranked candidates whose provided service
is §5-compatible with the need, each carrying its SOURCE and MANIFEST inline so
the next call is `revl_admit` / `revl_swap`. Matching is admission, never text:
the same structural-compatibility gate a hot-swap runs, pointed at the index.
Pass `manifest` to upgrade the answer from "compatible somewhere" to
"admissible here". Ranking is least-authority-first
([registry.md](registry.md)).

- Inputs: `need` (required); `manifest` (the running composition's IR);
  `limit` (max candidates, default 5); `registry` (dir, default
  `$REVL_REGISTRY` or the repo's `registry/`).

---

## Run tests

### `revl_test_run`

Run a selected test suite and read the result as data instead of scraping the
runner's text. It runs `pytest` as a subprocess under this server's own
interpreter (the one serving MCP), in the working directory you name, writes a
junit XML report to a temporary file, parses it with the standard library and
deletes it. The runner's stdout is never returned, so the answer's size is what
the tests say, not what pytest printed.

`ok` reports that the run produced an answer; the result is in `verdict`
(`passed` | `failed`, or `refused` on a refusal), so a failing test is a result
and not a tool fault. Each per-test entry carries `nodeId` (as pytest reports
it), `outcome` (`passed` | `failed` | `skipped` | `error`), `duration` in
seconds, and `message` (null when there is none; otherwise the test's own
message, bounded to 500 characters). `counts` is the summary over the entries,
and `receipt` names the command, the working directory, the exit code and the
run's duration.

An empty selection, a selection that collects no test and one where every test
skipped are REFUSED with a named `code` (`EMPTY_SELECTION`,
`NO_TESTS_COLLECTED`, `ALL_SKIPPED`), so a vacuous run cannot read green. The
selection and `cwd` are confined to the operator-sanctioned root(s), like every
other path argument.

The answer carries the shared envelope (issue #2858): `payloadKey` is `tests`,
`verdict` is `passed` or `failed` for a completed run and `refused` when the
call did not run, and a refusal adds `refusal` with the registered `code`, its
`category`, the argument to change in `location` and a `repair`. The existing
`code` field is unchanged. The refusal codes are:

| code | category | when |
| ---- | -------- | ---- |
| `EMPTY_SELECTION` | usage | `selection` was missing or empty |
| `BAD_SELECTION` | usage | `selection` was not a non-empty array of test paths or node ids |
| `BAD_CWD` | usage | `cwd` was missing or is not a directory |
| `BAD_TIMEOUT` | usage | `timeout` was not a positive number of seconds |
| `OUTSIDE_ROOT` | admission | the selection or `cwd` leaves the sanctioned root(s) |
| `TIMEOUT` | runtime | the run outlasted `timeout` |
| `TEST_RUN_FAILED` | runtime | pytest could not be started |
| `NO_TESTS_COLLECTED` | usage | the selection collected no test |
| `ALL_SKIPPED` | usage | every selected test was skipped |
| `USAGE` | usage | an argument the verb does not declare (shared fallback) |
| `SESSION_REFUSED` | session | a session error the handler raised while answering (shared fallback) |
| `INTERNAL_REFUSED` | internal | the handler raised while answering (shared fallback) |

The last three rows are the shared fallbacks a refusal made before or around
the handler carries; the generated table above gives every code's category and
meaning.

- Inputs: `selection` (required; test paths or pytest node ids); `cwd`
  (required; the working directory pytest runs in); `timeout` (seconds,
  default 300; a run that outlasts it is refused with `code: TIMEOUT`).

The example runs one passing and one failing test, so `verdict` is `failed`
and both per-test entries are present:

```json
{
  "ok": true,
  "verdict": "failed",
  "selection": ["tests/test_example.py::test_ok", "tests/test_example.py::test_bad"],
  "tests": [
    {"nodeId": "tests/test_example.py::test_ok", "outcome": "passed",
     "duration": 0.001, "message": null},
    {"nodeId": "tests/test_example.py::test_bad", "outcome": "failed",
     "duration": 0.001, "message": "assert 1 == 2"}
  ],
  "counts": {"total": 2, "passed": 1, "failed": 1, "skipped": 0, "errors": 0},
  "receipt": {
    "command": ["/usr/local/bin/python3", "-m", "pytest", "-q",
                "-p", "no:cacheprovider", "-o", "junit_family=xunit1",
                "--junitxml=/tmp/revl-test-run-abcd.xml",
                "tests/test_example.py::test_ok", "tests/test_example.py::test_bad"],
    "cwd": "/work/repo",
    "exitCode": 1,
    "durationSeconds": 0.42,
    "timeoutSeconds": 300.0
  }
}
```

---

## Walk a recorded run

These read the effect accumulator recorded by `revl_load` with `record: true`.

### `revl_timeline`

The recorded effect accumulator: every effect step in order, the inverse
registered for it, and every emission - marked as the one kind of step that has
no inverse.

- Inputs: `component` (omit for all).

### `revl_inspect_step`

What the composition looks like at step k: which provisions are active, which
inverses are still accumulated (newest first), which have already run, and the
emissions at or before k.

- Inputs: `at` (step index, required; `-1` means before every step);
  `component`.

### `revl_step_back`

With no arguments, revert the last change this session made, by running the
exact `undo` that change's response carried (issue #1703). Each further call
reverts the change before it; a change that answered `undo: null` is not on the
stack, so it is skipped rather than half-undone. The answer names the reverted
change, the undo it ran (`via`, through the same gates as any call) and the
`redo` call, with `undoDepth` left. With nothing left to revert it is a refusal
with `undoDepth: 0`. The answer carries the `"disk": {"inSync", "stale"}` block
(issue #2037), naming the retracted change disk still holds and pointing at
`revl_export` when the revert is not yet durable.

With `to`, unwind the accumulator to step k by running the registered inverses
from the top down, newest first - leaving the component LIVE, not torn down.
Refuses if the range crosses an emission with no `compensate`; `force` crosses
anyway and reports what was crossed. The guarantee is "the inverses ran in
order", never "state was restored".

- Inputs: none (revert the last change); or `to` (`-1` unwinds everything),
  `component`, `force`.

### `revl_replay_bisect`

git-bisect for an execution: binary-search the recorded timeline for the FIRST
step at which `assert` flips, in log2(N) evaluations instead of N. `assert` is a
predicate expression over the same inspect view (names like `activeProvisions`,
`emissionsSoFar`, `accumulated`, `step`). Read-only: it reconstructs each probed
step. Returns the found step's full record.

- Inputs: `assert` (predicate expression, required); `component`.

### `revl_replay_forward`

Re-run the tail after step k by re-invoking the service calls that produced it -
how you re-test after a fix. Activation-body steps are reported as not
replayable rather than faked, and so is a call whose recorded arguments carry
a redacted `Secret[T]` placeholder: re-issuing it would hand the service the
placeholder in place of the value, so the step is reported as not replayable
and nothing is called (issue #4296).

- Inputs: `from` (replay steps after this one, required); `component`.

---

## Query the composition

The five static query verbs answer over source; two of them are proofs over the
linked graph and three are may-analyses, and each result says which via
`precision`, `precisionNote`, and `assumptions` ([queries.md](queries.md)).
`source` / `files` are optional when the session holds a composition: with
neither, each verb reads the held working set (the one `revl_check {}` and
`revl_swap {}` read, including edited buffers of a `files` set) and answers as
it would for that text sent explicitly, under the same authoring-trust check as
`revl_check {}`. With nothing held, the call is a `usage` refusal; a loaded
session with no source text is a `session` refusal (issue #2500). The held
answer carries `queried: "session"`, the way `revl_check {}` carries
`checked: "session"`; it is the answer's provenance, not its verdict, so it
also rides an `ok: false` answer about the held set (an unknown component, a
held composition that does not compile). A call that sends its own `source` or
`files`, and the refusals above, carry no marker.

### `revl_query_emitters`

WHO EMITS TO X? Every component and provide-method whose irreversible reach
includes a provision key, a `key.method`, a service or an extern - including
transitively through pure `fn` calls and across the service seam.

- Inputs: `source` / `files` / `modules`; `target` (required).

### `revl_query_withdraw`

WHAT BREAKS IF I WITHDRAW C? The reactive cascade - components that inject a
provision C provides, then their dependents, with the LIFO teardown order and
the keys that stop being provided. EXACT.

- Inputs: `source` / `files` / `modules`; `component` (required).

### `revl_query_dependents`

WHO DEPENDS ON THIS? For a provision key or service: the provider, every
consumer, which operations each consumer calls (and which are emissions), and
the realm each resolution happens in. EXACT.

- Inputs: `source` / `files` / `modules`; `target` (required).

### `revl_query_reach`

WHAT DOES C REACH? The transitive boundary surface of one component: its
emissions, host code, iteration boundaries, and everything it reaches through
injected providers. Over-approximate, and it says so - `complete: false` plus
`unresolvedInjections` marks a key nothing in this IR provides.

- Inputs: `source` / `files` / `modules`; `component` (required).

### `revl_query_drift`

WHAT CHANGES IF A SERVICE GAINS OR LOSES A METHOD? Interface drift: which
providers must implement or drop it, and which call sites stop resolving. With
no `gains`/`loses` it reports the current per-method provider and call-site map.
EXACT for the compiled composition.

- Inputs: `source` / `files` / `modules`; `service` (required); `gains`
  (methods added), `loses` (methods removed).

### `revl_live_query`

THE QUERY SURFACE, ANSWERED AGAINST THE LIVE SESSION. Runs one of the five verbs
against the composition CURRENTLY LOADED - the generation as it stands after
every `revl_swap`, not a static IR. The result is the same envelope with `mode:
live`, plus a `live` block for what only the runtime knows (which provisions are
actually SERVED right now, so a key whose provider drifted to inactive reads as
absent in `live.notServedNow`). Requires a loaded session.

- Inputs: `verb` (required, one of `emits-to` | `withdraw` | `depends-on` |
  `reaches` | `drift`); `target`, `component`, `service`, `gains`, `loses` (as
  the chosen verb needs).

### `revl_history_emitted_between`

WHICH EMISSIONS CROSSED BETWEEN STEPS X AND Y? A windowed read of a RECORDED
run's effect timeline. Each hit is a real crossing the runtime performed in
`[from, to]`, not a reachable site. EXACT for the recorded world; `mode:
historical`.

- Inputs: `from` (required), `to` (required); `component`; `timeline` (a replay
  recording JSON).

### `revl_history_lifetime`

EVERYTHING THIS COMPONENT TOUCHED DURING ITS LIFE. The recorded counterpart of
`revl_query_reach`: the effects and emissions the component ACTUALLY produced on
a recorded run, bounded by item 27's lifecycle trace. `mode: historical`, EXACT
for that run.

- Inputs: `component` (required); `trace` or `traceFile` (a `revl run --trace`
  JSONL, for the lifecycle); `timeline`.

---

## Update a running composition

The operator update surface (docs/updates.md). Off unless the server was
started with `--update` and a feed; the flags are the grant, so a caller over
the transport cannot point the session at another repository, token or staging
directory. The release is verified against its manifest, compiled and admitted
against the running manifest, planned as a swap, and only then applied. The
source of a release with a valid manifest is operator-sanctioned code and
compiles as files, exactly as the operator's own checkout would.

### `revl_update_check`

Check the configured release feed for a newer release and compare it with the
running toolchain. Reports the release, the semver bump, whether the release
declares itself live-safe (`live`), whether it changes host bytes
(`hostChanges`), and whether this host satisfies the declared gate, language
and Python requirements. Reads only: fetches no artifact and compiles
nothing. A networked manifest that carries a signature is verified against a
key pinned in `src/revl/update/release_keys.py` and valid at the check instant;
an invalid or expired signature is `UPDATE_UNSIGNED`. A manifest that carries
no signature at all is also `UPDATE_UNSIGNED` unless the operator started the
server with `--update-trust-unsigned`. The release report carries `signed` and
the `signature` (`status`, `keyId`, `notAfter`). `applyAvailable` says whether a
live apply is possible right now
(a composition is loaded and the release carries a `source` artifact).

- Inputs: none. The feed is the server's configuration.

### `revl_update_apply`

Apply a verified release to the running composition, or rehearse that apply.
With no `planHash` it stages the newest release, compiles and admits it
against the running manifest, plans the swap and returns a server-side
`planHash`; nothing is mutated. With `planHash` it refuses a stale plan
(another generation or composition is running, or the staged bytes changed
after admission), requires both the operator's
`--update-allow-consent acknowledgeWidening` grant and the caller's
`acknowledgeWidening` when the release widens any authority axis, swaps the
release in, and verifies the successor serves the
running keys. The applied release is recorded on the generation history entry
and in its snapshot meta beside `approval`; the update journal is a log. A
successor that does not is reverted automatically and the
answer says so. A release declaring `live: false` is refused for a running
composition unless `acceptNotLive` is passed; the plan answer reports `live`
and `restartRequired`.

- Inputs: `planHash` (the plan to apply), `force` (plan even when already up
  to date), `allowDowngrade`, `acceptUnknownVersion`, `acceptIncompatible`,
  `acceptNotLive` (consent to each departure from a plain upgrade) and
  `acknowledgeWidening` (accept the reported widening). Every consent except
  `force` is honoured only when the server was started with
  `--update-allow-consent NAME` for it; a caller that passes an ungranted
  consent is refused with `UPDATE_CONSENT_NOT_GRANTED`.

### `revl_update_status`

What the update surface knows: whether it is enabled, the feed
configuration (including `--update-trust-unsigned`), the running identity and
generation, the staged releases under
the update home, the plans held server side, and the tail of the journal (a
log). Answers even when updates are disabled, so an operator can see why a verb
refuses.

- Inputs: none.

### `revl_update_rollback`

Roll the running composition back to the generation that ran before the last
applied release, through the same admitted undo a hand-made generation uses.
Reads the release from the generation history and refuses by name when no
release was applied or the target has aged out of the bounded history.

- Inputs: none.

The feed token (a private repository's bearer token) is sent only to the feed
host and GitHub's release hosts, and only over https or loopback http; a
cross-host redirect drops it. A release with no manifest (tag fallback) is
never applied unless the operator explicitly enabled `--update-trust-tags`.
A stage is reused only when its extracted files, its kept artifact archive and
its provenance all still match the signed manifest.

## See also

- [commands-reference.md](commands-reference.md) - every `revl` CLI subcommand.
- [mcp-bridge.md](mcp-bridge.md) - the full shapes and the service ⇄ tool
  projection behind `revl mcp schema` / `revl_tools`.
- [guide-ai-agents.md](guide-ai-agents.md) - the agent loop these verbs
  compose into.
- [operator-capabilities.md](operator-capabilities.md) - scoping which
  management verbs a bound session may reach.
