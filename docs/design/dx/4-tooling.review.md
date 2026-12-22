# Review: docs/design/dx/4-tooling.md

Read against origin/main f529585c2.
Line numbers cited by the design were spot-checked and match unless noted.

## Verified claims

- #2854: PR #2881 merged 2026-10-23 as 9920d7eb0. It adds src/revl/mcp/brief.py
  (CAP = 1200 at :59, EMPTY at :62, observe :92, project :200),
  tests/test_mcp_brief_2854.py, `revl_brief` at src/revl/mcp/server.py:7483 and the observe
  hook at src/revl/mcp/server.py:8354-8360. Issue #2854 is still OPEN. Correct.
- #2730: PR #2786 (63cff9e2f, 2026-10-21) is slice 1. Its body says "#2730
  slices 2 and 3 ... stay open". PR #2955 (edbe1986d, 2026-10-25) is slice 2.
  Both test files exist. Correct.
- #3477: compile_files(paths, ..., sources=) at src/revl/compiler.py:1425 is real, and
  _compile_candidate (src/revl/mcp/server.py:1052, not :1037) builds a virtual map and
  prepends <candidate>.rvl in its co-root branch (:1080-1092). Correct.
- #3459: OperatorListener.__init__ takes face=None and start() raises on it
  (src/revl/mcp/operator_listener.py:108-109). operator.TOOL_VERB (src/revl/mcp/operator.py:52) has no
  entry for revl_check, revl_plan or revl_admit. Correct. _tool_admit
  (src/revl/mcp/server.py:5044) is a stateless compile against a manifest the caller
  supplies, so leaving it ungated is defensible.
- #2202: AST walk on main gives _lower_provide 1019, _check_and_lower 829,
  _lower_component 745, _lower_component_pure_expr_node 737,
  _lower_pure_expr_node 468, build_parser 3097, run_placement 1870,
  Session.__init__ 459 at src/revl/mcp/session.py:1385, _mint_grant 317, _run_audit 502 at
  src/revl/__main__.py:514, _dispatch 264, stmt 371, extern_decl 315. File line counts
  match. Branch counts depend on which nodes you count (mine: run_placement
  312, _run_audit 129). Commit counts match `git rev-list --count origin/main
  -- <path>` (lower.py 412, placement.py 107, cli/parser.py 144).
  src/revl/cli/audit.py does not exist.

## Findings, most severe first

### 1. #3477 (high, security): the argument name `sources` collides with the snapshot document's `sources` key

Claim: add "sources" to _SOURCE_MAP_ARGUMENTS so the walkers at :496, :535,
:680 treat its keys as jailed paths and its values as source text.

Evidence: a revl_restore snapshot already has a `sources` key whose value is a
dict of maps: `snap.get("sources")` then `sources.get(ORIGIN_DEPENDENCIES)`
(src/revl/mcp/server.py:4233-4234). src/revl/mcp/persist.py:168 writes `"sources": _materialize(origin)`,
which holds `files_content` and `dependencies` (src/revl/mcp/persist.py:50, :57). The walkers
match a key name at any depth, and they stop descending once they hit a
source-map key. In _collect_sources (src/revl/mcp/server.py:673-686) the branch is
`elif key in _SOURCE_MAP_ARGUMENTS and isinstance(value, dict): out.extend(v
for v in value.values() if isinstance(v, str))`. With `sources` in the set,
a snapshot's `sources` dict gives no strings (its values are dicts) and the
walk never reaches the `files_content` and `dependencies` texts inside it. So
_authoring_refusal (the pre-dispatch extern and host-code check) and the
_escaping_use scan (src/revl/mcp/server.py:465-480) would silently skip every source a
restore carries. _collect_module_keys (:491-502) would also record
abspath("files_content") and abspath("dependencies") as module keys and miss
the real ones.

Fix: pick an argument name that is not used anywhere in a snapshot or WAL
bundle. src/revl/mcp/session.py:6506, :6850 and :11721 also write `"sources"` bundles. Use
something like `roots` or `co_sources`, or make the walkers depth-aware the
way _collect_path_arguments is (#2033). Add a test: a revl_restore snapshot
whose files_content declares an extern is still refused after the change.

### 2. #2730 slice 3 (high, correctness): the "header when the attestation bound" case cannot happen

Claim: _fail_admission writes the header "when the attestation loaded before
the refusal". Test 2 expects the event to carry the header when the
attestation bound.

Evidence: in run.py the attestation is loaded at :3434, after the three other
admission refusals: refuse_admission at :3405 and the policy refusals at
:3378 and :3420. The fourth refusal (:3436) is the attestation itself failing
to bind. No admission refusal ever follows a successful bind, so run_header is
always None at every call site. Putting a header from an attestation that did
not bind would also break the issue's rule that no placeholder or unbound
value is written.

Fix: drop the run_header parameter and test 2. Say plainly that an admission
event never carries the attested header. Also, test 1's alternative ("an
extern under a manifest that forbids it") fails as lifecycle.COMPILE at :3398,
not ADMISSION, so it writes no event. Use only the open-hole case
(refuse_admission).

### 3. #2730 slice 3 (medium): revl_admit is a question, the same as revl_check, and does not gate the session

Claim: the session's "admitting verbs" revl_admit, revl_swap and revl_load
record admission events. revl_check is excluded because it is "a question,
not a gate".

Evidence: _tool_admit (src/revl/mcp/server.py:5044-5075) compiles against a `manifest` the
caller passes and changes no session state. Counting it would let any caller
add rejection events to the running composition's trace by sending junk
manifests, and the count would not describe that composition. Also, filtering
on `category == "admission"` may miss G2/G3 link refusals on revl_swap, whose
category the design does not check. src/revl/diagnostics.py:638 maps only some G2 text
to "admission".

Fix: record from the verbs that change state (revl_swap, revl_load, and
revl_update_apply if it is in scope). Treat revl_admit like revl_check. Define
the filter as "the verb refused at its gate", and list which codes and
categories that covers, with a test for a G2 refusal on swap.

### 4. #2701 (medium, correctness): scopes start at the function, not at the `let`, so references and rename will be wrong

Claim: resolving each lexer token with SymbolTable.resolve keeps a shadowing
`let pick` out of `fn pick`'s references. Rename in slice 3 is built on the
same references.

Evidence: src/revl/lsp/analysis.py:222-233. `resolve` picks a local when `scope.start <=
at_line < scope.end and name in scope.locals`. scope.start is the start of the
fn or component, not the line of the `let`. So a call to the module `pick`
earlier in the same component, before `let pick`, resolves to the local and
drops out of the references. Rename would then leave that call site out of the
edit and break the program without any warning. Also, Symbol (:198-204) stores
only `line` and no column, so DocumentSymbol.selectionRange and the rename
TextEdit for the declaration have no name position. Adding `end_line` alone
does not cover this.

Fix: in slice 1, record a binding line (and a column) for each local and
resolve against it. Or make rename conservative: refuse when any same-name
token in an overlapping scope resolves to a different symbol. Add a fixture
where the module call comes before the `let` in the same component. Add
`column` to Symbol, taken from the parser token.

### 5. #3459 (medium): the fork refusal goes through a hook that cannot see the verb

Claim: slice 1 refuses revl_fork_confirm with a `before=` refusal in as_caller.

Evidence: src/revl/mcp/http_transport.py:245-256. `before(session)` gets the session only,
not the tool name. Today it is used for _complete_halt, which is not
per-verb. TOOL_VERB maps both revl_fork and revl_fork_confirm to "fork"
(src/revl/mcp/operator.py:181-182).

Fix: refuse in HostDispatcher.handle by looking at the tools/call name, or
force-deny `fork` for every operator on a faceless listener. Test both
revl_fork and revl_fork_confirm.

### 6. #3459 (medium, trust): swapping the module-global AUTHORING also changes the host's own in-process calls

Claim: start() calls set_authoring_trust(**authoring) and stop() restores it.

Evidence: AUTHORING is one module global (src/revl/mcp/server.py:221). set_authoring_trust
replaces the whole AuthoringTrust (:224-230), so it cannot "restore" without
writing the global directly. While the listener runs, the host's own
_tool_check and _tool_admit calls (the harness bridge pattern) compile under
the listener's authoring profile too. A host that passes a wider profile for
its own needs widens it for remote operators as well. OperatorListener does
not touch AUTHORING today.

Fix: do not let the listener own AUTHORING. Either require the host to set it
once, and document that it is shared, or refuse start() when `authoring` is
wider than the current value. Save and restore the AuthoringTrust object
itself. Also state the lock order between host_turn() and around_dispatch. A
host whose pause_loop waits on a loop thread that is blocked in host_turn()
would deadlock.

### 7. #3477 (medium, sizing and acceptance): snapshot, restore and the WAL bundle are not covered

Claim: Size S. The origin record and revl_source, revl_export and brief.source
learn the new key.

Evidence: the origin feeds persist._materialize (src/revl/mcp/persist.py:168) and the turn
bundles (src/revl/mcp/session.py:6506, :11483, :11721). A composition loaded from in-memory
roots has to round-trip through revl_snapshot, revl_restore and WAL recovery,
or a restore rebuilds a different program. The two-compile shape (decision
compile under `profile`, then composition compile with providers as co-roots,
src/revl/mcp/server.py:1111-1115) needs the new roots in both arms, and the co-root branch
today treats source and files as either-or (:1086-1091). The design also does
not say whether the new branch passes operator_sources (#1715) or
disk_relative_use=False (#3152, src/revl/compiler.py:1436-1443) for keys the caller
wrote.

Fix: size it M. Add a snapshot/restore round-trip test. State both choices
explicitly. disk_relative_use=False matches #3152's rule for keys the caller
wrote. Show test 1 failing on base with the actual output, since an unknown
argument may simply be ignored rather than refused.

### 8. #2202 (low): the ratchet has no way up, and stage 2 mixes in a name change

Stage 0 lets a ceiling move only down. Feature work in _lower_provide or
build_parser (both still growing) will then be blocked, or the budget will be
raised quietly. Fix: document a raise-with-reason rule, such as a comment in
the JSON reviewed with the PR. Stage 2's "publish `_snake` as the one name
authority (QUAL-03)" is not a pure output-identical extraction. Fix: give it
its own PR. Also, the "commits" column counts commits in this clone's history
(which starts 2026-08-16), not all-time totals. Fix: relabel it.

### 9. #2854 (low): recommending close while one acceptance line is unmet

The fourth acceptance line (steps-to-green) is not met. Closing is reasonable
only if the follow-up is filed first. Fix: file the revl-harness issue, then
close #2854 with links to both.

## Landing order

The order is sound once finding 1 is fixed. #3477 should not land before the
rename, because the collision is a pre-dispatch security regression. #2730
slice 3 stays S once the header path is removed.

## Verdicts

- #3477: needs changes (findings 1, 7)
- #3459: needs changes (findings 5, 6)
- #2854: sound (finding 9 is procedural)
- #2701: needs changes (finding 4)
- #2730: needs changes (findings 2, 3)
- #2202: sound, minor changes (finding 8)
