# Review of the three dx decision documents (PR #3798)

Read against origin/main plus the docs branch. Compile checks ran on a
`git archive` copy of `src`, `stdlib`, `backends` and `tests/fixtures/wit`.

## Verdicts

- decision-2707-wit-destructor.md: sound. Two wording fixes.
- decision-3444-main-thread.md: sound. One factual fix and one missing rule.
- decision-3444-session-turn.md: needs changes. Option A is the right answer,
  but the supporting argument assumes fork_confirm still works under D2, and
  two of the "what changes" items would add bugs.

## Findings, most severe first

1. High. session-turn. Claim: under A, fork_confirm keeps working, and
   operator verbs "that move onto the owner thread" keep their `_one_turn`
   scope (items 3 and test d). Evidence: fork_confirm is not `_one_turn`. It
   drives through `self._run` (src/revl/mcp/session.py:6095), which calls
   `run_until_complete`. Under D2 the session loop is in `run_forever` on the
   main thread. From the operator listener thread (src/revl/mcp/server.py:3466, reached via
   `dispatching()` src/revl/mcp/http_face.py:475-492), that raises "This event loop is
   already running". On the owner thread, `_run` is refused as re-entry, and
   item 2 keeps that refusal. The existing async forms (`aclose`, `aabort`,
   `acommit_confirm`) call `_require_distinct_loop` (src/revl/mcp/session.py:5025-5042),
   which refuses exactly when the session loop is the caller's running loop.
   That is the D2 shape. `branch.load` also cannot start a second loop on the
   owner thread. So under D2, fork_confirm breaks under A as well as B until
   operator verbs get an owner-loop form. Fix: say that A only separates from
   B once operator verbs are submitted to the owner loop as coroutines and the
   branch boots on a worker under `_lend_turn` (or on its own thread). List
   that as a prerequisite, and make test (d) depend on it. The same gap is in
   3-host-and-runtime.md D2, which never says where operator listener verbs
   run.

2. High. session-turn, Fairness section. Claim: `loop.run_in_executor(None,
   _TURN_LOCK.acquire, True, _TURN_TIMEOUT)` is a safe refinement. Evidence:
   a scratch run where a sibling holds the lock, the awaiting task is
   cancelled, and then the sibling releases. Output: "coroutine cancelled /
   lock held after cancel: True". The executor thread gets the lock after its
   waiter is gone, nobody ever releases it, and from then on every session in
   the process gets SESSION_BUSY. The holder fields also stay empty until the
   coroutine resumes. The pending executor thread can keep shutdown waiting
   up to `_TURN_TIMEOUT`, which would break the grace period in the design's
   SIGTERM test. Fix: drop the refinement, or add a done callback that
   releases the lock whenever the acquire returned True and the waiter was
   cancelled, and bound the shutdown join.

3. Medium. session-turn item 2. Claim: move the `loop.is_running()` check
   from `__enter__` into `_run`. Evidence: `_one_turn` (src/revl/mcp/session.py:221-230)
   exists so that "a refusal leaves that state as it was". With the check
   gone, a same-session `_one_turn` verb reached from inside a running call is
   admitted as nested. It can then change state before its first `_run`
   refuses it. Fix: keep the refusal in `__enter__`, keyed on "inside this
   session's call" (a contextvar that `acall` sets) rather than on
   `loop.is_running()`.

4. Medium. main-thread, Soundness. Claim: SIGTERM propagates into
   `serve_http`'s `finally` and "LIFO undo runs". Evidence: that `finally`
   (src/revl/mcp/http_face.py:1608-1614) only stops the wall clock, stops the listener and
   closes the server. Nothing in serve_http or its caller
   (src/revl/cli/interop.py:679-693) unloads the session. The design repeats the claim
   ("exactly as the run_until_complete path does today",
   3-host-and-runtime.md:767-775). Fix: present the unload in that `finally`
   as part of the #3444 slice rather than existing behaviour, in both files.

5. Medium. main-thread, pattern (a). Missing rule: toolkit callbacks that
   `root.update()` fires on the owner loop between calls run outside
   `dispatch_one`'s lock, the caller binding and the turn. While an embedded
   sibling holds the turn, they would touch the per-process runtime slots,
   the same gap the session-turn decision notes for `WallClockPump`. Fix:
   document that a pumped callback may only submit a call through the face
   (an `acall` under single flight) and never run component code directly.
   Say the same in the doc-table example.

6. Low. 2707. Claim: a bare `effect descriptor_drop(ctx)` is refused by O1 as
   a double-close. Evidence: the bare form is refused by the no-site-undo
   rule ("effect has no site `undo`: `descriptor_drop` declares `undo
   descriptor_settled(...)`"). O1 ("is a declared inverse (a close) of a
   resource") fires only once `undo descriptor_settled()` is added. Fix: name
   both refusals.

7. Low. 2707 sketch and audit line. The importer's default backend is wasm,
   so the output is `= @wasm { ;; ... }`, not `@py`. `descriptor_settled`'s
   body has to follow `self.backend`, and the audit shows `(acquire, wasm)`
   by default. Fix: write the sketch with `@{backend}`, or state that it uses
   `--backend py`.

8. Low. 2707. `r_settled` can collide with a resource method named `settled`,
   which maps to the service op `r_settled`. Fix: the importer refuses that
   collision by name, or picks a reserved suffix.

9. Low. Citations. In session-turn, `src/revl/http_guard.py` is really
   `src/revl/mcp/http_guard.py`. In main-thread, `backends/python/runtime.py:2431` points into
   a secret-result wrapper, not the general await of a coroutine body. Main
   thread's parser test pins an "ordinary unexpected-token error", which sits
   oddly with the D5 refusal contract. Pin a code, or drop that half.

## Verified as claimed

- 2707: with the acquire/settled spelling the acquiring component compiles.
  `fn leak` is refused with "`acquire` extern `descriptor_drop` cannot be
  called in the body of fn `leak`; its declared `undo` teardown would be
  dropped". With `pure` and with `local`, both the component and `leak`
  compile. `emission` is refused by G5 ("a bracket inverse runs in teardown
  and may not cross"). src/revl/import_wit.py:907 emits the constructor as `acquire`
  and :914 the destructor as `emission`. `export_wit(ir,
  service="Filesystem")` is byte-identical across emission, pure and acquire
  (1504 bytes), because export keys on the constructor's acquire
  (src/revl/export_wit.py:95-102, :201). The precedents match: stdlib/socket.rvl:118-123 and
  :146, stdlib/channel.rvl:100-104 and :121. The proposed test fails on base.
- main thread: src/revl/cli/interop.py:706-714 says what is quoted.
  src/revl/mcp/session.py:1847-1869 is `_run` with `run_until_complete`, and :1927-1930 says
  the served loop runs only per request. No tkinter, mainloop, QApplication,
  NSApplication, glfw, pygame or "main thread" hit in examples/ or in revl-sp.
  The async extern form exists (tests/test_async_arrow_polymorphism.py:44-46).
- session turn: src/revl/mcp/persist.py:403 `restore` and :495 `session.load`; `load` is
  `_one_turn` (:1963). The nested rule (:101-111) passes only the same session
  with its loop not running, so under B the branch is refused at once on the
  holding thread. State that spans calls (`_fork_pending`, the operator
  attributes at src/revl/mcp/http_transport.py:216-219) is per Session. The teardown
  worker (:5083-5088) and the `_close_loop` drain (:1908-1910) take the turn
  as stated.

## Recommendations and the designs

- 2707: C beats A and B and is better than design 5's recommended Option A.
  5-examples-and-bench.md:262-300 needs the edit the decision lists (replace
  A and B with C, drop `@revl:pure-drop`, keep the export assertion).
- Main thread: deferring is right. 3-host-and-runtime.md needs :718-731
  replaced as the decision says, plus finding 4 at :767-775 and the
  pumped-callback rule.
- Session turn: per call is right. 3-host-and-runtime.md D2 and :748-766 need
  the operator-verb path under D2 (finding 1). Keep `enter_async` polling, or
  fix the executor form (finding 2). Keep the re-entry refusal in
  `__enter__` with a call-scoped key (finding 3).

## Text rules

No em-dashes, no tool, model, agent or lane names, and no Co-Authored-By in
the three files or in the commit messages. Every commit is authored and
committed by the same person. The only revl fence (2707) is importer output
in existing syntax that compiles, so a plain `revl` fence is acceptable. The
proposed `owns main thread` syntax only appears inline.
