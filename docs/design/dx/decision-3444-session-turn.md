# Decision for #3444: the session turn is taken once per call

Read against the worktree at origin/main plus the design docs. Read-only;
nothing here was run. Paths are in `src/revl/mcp/session.py` unless named.

## The question

Under D2 (3-host-and-runtime.md:175-193) the session loop is owned by the
process main thread and runs `run_forever`; HTTP handler threads submit one
call at a time. The #3380 turn (:55-68, `_TURN_LOCK` :69, `_SessionTurn` :91)
is taken today by every drive of a session loop (`_run` :1847-1869,
`run_until_complete` per call). With no `run_until_complete` left, where does
the turn go: around each `acall` (the design's proposal, :748-766), or around
`run_forever` for the life of the serve?

## What the turn protects, and what it does not

The turn exists because some runtime state is still one per process:
`_LIVE_INSTANCES` (`backends/python/runtime.py:2088`), `_FRAME_BY_CTX` (:2048)
and `Clock` (:8205). The owner (:3315) and `_ACTIVATING` (:2035) are already
context-local (#3380 slice 2). The turn serialises the windows in which a
session's code runs over those slots. It does not make the slots per session:
A's instances stay in the registry between A's calls, and B's `Clock.advance`
fires A's timers, whichever way the turn is scoped. Those are #3380 slices 3
and 4. (`WallClockPump._run` calls `Clock.advance` from a daemon thread with
no turn today; a gap for design C, not for this decision.)

Per-session state is per `Session` object and not the turn's business: the
accumulator (:11360 `timeline`, :11387 `step_back`), `_fork_pending` (:6067),
the operator attributes written by `CallerBinding._apply`
(`src/revl/mcp/http_transport.py:216-219`) and bound in `dispatching()`
(`src/revl/mcp/http_face.py:475-490`). Another session's turn cannot touch
them. Only a second call on the same session can, and D2 keeps that single
flight with an `asyncio.Lock` on the owner loop (design :744-747), the job
`DispatchLock` (`src/revl/mcp/http_guard.py:322-368`) does today.

## A prerequisite the design does not state: where operator verbs run

D2 says where routed calls run and never says where the operator listener's
verbs run. Today `revl_fork_confirm` (`src/revl/mcp/server.py:3466`) runs
`SESSION.fork_confirm` on the listener's handler thread, and `fork_confirm`
drives through `self._run(...)` (:6095), that is `run_until_complete`. Under
D2 the session loop is in `run_forever` on the main thread, so from the
listener thread that raises "This event loop is already running", and on the
owner thread `_run` is re-entry. `branch.load` (reached from `branch.restore`
:6142 through `persist.restore` `src/revl/mcp/persist.py:404`, `load` at :495)
cannot start the branch's loop on the owner thread either: asyncio refuses
"Cannot run the event loop while another loop is running". The existing async
forms `aclose`, `aabort` and `acommit_confirm` refuse this shape up front with
`_require_distinct_loop` (:5025-5042, called at :4951 and :5016).

So before the turn question is reachable, #3444 (or the operator-listener
parity part the design sizes L) must give operator verbs an owner-loop
coroutine form, submitted like `dispatch_one`, and boot a forked branch on a
worker thread under `_lend_turn` (:162-217), joined inside the lend. This
holds for both options below; the question is what the turn does once it is
met.

## Options

**A. Per call.** `acall` enters the turn before the call and leaves it after,
as `_run` does around `run_until_complete`. This is what `revl serve` does
today: each request's `dispatching()` leads to one `_run`, so the turn is
already released between requests. Verbs that must not be split stay whole
under `_one_turn` (:221-230): `load` :1963, `_cut_over` :2860, `_abort_swap`
:3195, `unload` :4766, `commit_confirm` :5305, `abort` :5337, `_reset` :6296,
`_wire_turn` :6515, `check_args` :6883. `call` sets the owner and drives in
one window (:7012-7016).

**B. Held for the serve.** The owner thread enters the turn before
`run_forever` and leaves it at teardown. Every other `_SessionTurn` in the
process waits `_TURN_TIMEOUT` and gets `SESSION_BUSY` (:127-132) for as long
as the serve lives.

**C. Per call plus an explicit multi-call turn** for operations that span
calls (fork then fork_confirm, commit then commit_confirm).

## Soundness

Under A another session can run between two calls of one logical operation.
That is fine: operations spanning calls defend themselves at the session
level. `fork_confirm` re-derives the hash and refuses on drift (:6069-6075);
`commit_confirm` does the same with the manifest hash (:5305). The one window
of a swap that must not interleave is teardown and boot, and that is
`_cut_over` under `_one_turn`; the admission drives before it (`swap` :2631,
`_cut_over` called at :2700) already take and release per drive under serve.
No process-wide slot is left half-written between two drives of one session:
a drive ends with the owner cleared and frames registered, not mid-mutation.

With the prerequisite met, the fork works under both: the confirm coroutine
holds the parent's turn and lends it to the branch's boot worker. They part
afterwards. The face `_follow`s the branch (src/revl/mcp/http_face.py:475-490), and the
branch's next call enters the turn on the owner thread. Under A that is a
fresh entry. Under B the holder record still names the parent, and the nested
rule (:104-111) passes only the same session, so the branch is refused at
once ("holds the process's session turn on this same thread") until the
holder is handed over at `_follow`, a special case the turn was built to
avoid.

B also starves by construction. Every other thread that takes the turn gets
`SESSION_BUSY` after 30 s for the whole serve: an embedder's second session
(the thread-per-session shape #3380 was opened for; "each session still gets
a thread of its own", docs/mcp-reference.md:977-987), the offloaded teardown
worker (:5083-5088), the `_close_loop` drain (:1908-1910). Today's serve
releases between requests, so B regresses the documented contract. No
deadlock: the owner thread waits on nobody, but everybody waits on it.

C is not needed and adds a hazard. Nothing spanning calls needs the process
turn, and it would hand an HTTP client a process-wide lock to hold from the
network, denying the embedder's siblings for as long as it likes.

## Fairness, latency, SESSION_BUSY

Under A the owner loop competes with embedded siblings. `threading.Lock` is
not fair, and the 50 ms poller (design :757-759) loses to a sibling blocked in
`acquire(timeout=)`, which the OS wakes on release. A busy sibling can delay
served calls up to `_TURN_TIMEOUT`, after which the HTTP caller gets
`SESSION_BUSY` naming the holder, once per call, same code and text as today.
That is the documented trade ("one session's step can delay another's by up
to its own length", docs/mcp-reference.md:986-987). Keep the poller: a blocking
acquire moved onto an executor thread leaks the lock when the awaiting task is
cancelled before the thread acquires (nobody releases it, and every session
then gets `SESSION_BUSY`), and the pending thread can hold shutdown for up to
`_TURN_TIMEOUT`, which breaks the design's SIGTERM grace test. `estop` stays
turn-free (:68) so a stuck served call is still reachable. Under B the serve
never sees `SESSION_BUSY` and everyone else always does: priority with no
bound, not fairness.

## Recommendation

Take A: one turn per `acall`, entered on the owner thread before the call and
left after it. "Every drive of a session's loop" (:62) means one call, which
is what `run_until_complete` meant and what `revl serve` does today. Hold the
turn for the life of the serve nowhere.

## What changes in the #3444 design if taken

1. State the prerequisite above in D2: operator listener verbs are submitted
   to the owner loop as coroutines, and a forked branch boots on a worker
   under `_lend_turn`. Then confirm :748-766 as written, with the guarantee
   that the turn is never held across two drives, so an embedder's session,
   the teardown worker and a forked branch can take it between served calls.
2. Re-key the re-entry refusal, in place. `__enter__` refuses the same
   session on the same thread when `loop.is_running()` (:106-107). Under D2
   the owner loop runs during every call, so a `_one_turn` verb reached
   legitimately on the owner thread (`_cut_over` from the swap coroutine)
   would be refused. Keep the refusal in `__enter__`, so a refused verb
   changes no state, but key it on a contextvar `acall` sets around the user
   body: inside the body, a same-session entry is re-entry and is refused at
   once with today's text; outside it, a same-session entry is nested.
   `test_a_second_session_on_the_holding_thread_is_refused_at_once` holds
   unchanged.
3. Operator verbs keep their `_one_turn` scope per verb inside their
   coroutine form, and release before the next verb.
4. Design C item (3) (:829-830) is answered: per call; an embedder with a
   second session sees bounded waiting, then `SESSION_BUSY`, as today.

## A test that pins it

`tests/test_3444_session_turn_per_call.py`, one process, no subprocess. Serve
a session on an owner loop in a thread (the `acall` path) and load a second
`Session` on the test thread, both from the #3380 probe source
(`tests/test_session_process_turn_3380.py:28`, `HOOK`).

- (a) Face idle: the second session's `call` returns within 1 s and sees its
  own owner. Under B it raises `SESSION_BUSY`; with the injected 0.3 s timeout
  that file already uses (:195) it fails fast.
- (b) A routed call blocks on an `Event`; the second session's `call` is
  pending; set the event; the second call completes within 1 s of the first
  returning. Pins "released at the end of each call".
- (c) 200 routed calls interleaved with 200 sibling calls from one more
  thread; both sides count `(200, 0, 0, 0)`, the #3380 probe shape.
- (d) Once the operator verbs have their coroutine form: `fork(at)` on the
  served session, one sibling call, `fork_confirm(hash)`, then a routed call
  answered by the branch. Under B the branch's call raises `SESSION_BUSY` at
  once. Skipped, naming the prerequisite, until it lands.

## What would change my mind

- #3380 slice 5 lands (the lock per session): the question dissolves, and
  holding costs nothing and buys nothing.
- Evidence that a process-wide slot is left half-written between two drives
  of one session, say a live-instance migration split across the admission
  drive and `_cut_over`. Then the verb needs one turn: verb-scoped
  `_one_turn`, still not a serve-long hold.
- An embedder that needs served calls to never see `SESSION_BUSY` while
  siblings run. The answer is a fair queue in front of `_TURN_LOCK` (FIFO
  tickets), not a held turn.
- The operator verbs staying synchronous on a thread of their own with a
  loop of their own. Then the serve has two loops over one session and the
  turn question is part of design C, not #3444.
