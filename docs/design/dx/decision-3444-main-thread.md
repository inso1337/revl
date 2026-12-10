# Decision: may a component declare that it owns the main thread? (#3444, item 2)

Status: recommendation for the owner. Read-only analysis of origin/main plus
the group 3 design (`3-host-and-runtime.md`, section "#3444" and D2).

## The question

Acceptance item 2 of #3444 asks for a way for one component to declare that it
owns the process main thread (the host example is `tk.Tk().mainloop()`), with
calls into it marshalled onto that thread and a boot refusal when two
components ask. The design keeps the session loop on the main thread with one
call in flight (D2, `3-host-and-runtime.md:175-187`) and records two shapes
without choosing (`:718-731`). Should the declaration exist?

## The options

**(a) No declaration.** The toolkit is pumped from the session loop: the
activation hands the toolkit the running asyncio loop and schedules a
repeating pump (`root.update()` on a `call_later`), or an `async` extern body
awaits between pumps. Both compile today: `extern emission async fn ... = @py
{ ... }` is an existing form (`tests/test_async_arrow_polymorphism.py:44-46`),
the emitter awaits an async step's body in place (`backends/python/emit.py:3251`,
`:3323-3333`), and the py runtime's crossing gate awaits the coroutine body
after its E-stop check (`backends/python/runtime.py:3695-3699`). It depends on
#3444 landing as
designed: today a served session's loop runs only per request
(`src/revl/mcp/session.py:1927-1930`), so a `call_later` pump stalls between
calls; under D2 the loop idles in `run_forever` on the main thread
(`3-host-and-runtime.md:737-738`) and the pump keeps firing.

**(b) `component X owns main thread`.** The session loop moves to a worker
thread for that composition, X's activation runs on the main thread and never
returns while the toolkit runs, calls into X are marshalled through a queue the
toolkit drains, and a second declaration refuses the boot (`:725-730`). The
issue sizes nothing; the design calls it M on its own.

**(c) Defer (b), ship (a).** Document pattern (a) in the #3444 doc table
section, name the trigger that reopens (b), and record what (b) would have to
preserve so the design is not redone from scratch.

## Soundness

Signals and teardown. Python delivers signals to the main thread only, and a
handler can be installed nowhere else (`src/revl/cli/interop.py:706-714`, the
docstring's own words: "off the main thread, where no handler can be
installed"). The design relies on that: SIGTERM becomes a `KeyboardInterrupt`
raised inside the blocked body's frame, which propagates out of `run_forever`
into `serve_http`'s `finally`. Today that `finally`
(`src/revl/mcp/http_face.py:1608-1614`) stops the wall clock, the listener and
the server and does not unload the session, and neither does its caller
(`src/revl/cli/interop.py:679-693`); the unload, and with it the LIFO undo, is
work the #3444 slice adds there and pins with its fourth test
(`3-host-and-runtime.md:802-806`). Under (b) the main thread is inside the toolkit's C loop and the
session loop is on a worker. A SIGTERM then lands in the toolkit frame, never
in a body blocked on the worker, so a stuck sync body ignores SIGTERM: the
exact failure the design rejected a loop signal handler for. Teardown also
changes shape: `Session._run` drives the loop with `run_until_complete`
(`src/revl/mcp/session.py:1847-1869`), which the main thread cannot call while
the worker is running the loop, so (b) needs a stop handshake (ask the worker
loop to stop, join with a bound, then unload) and a stranding rule when the
join times out. That is the E-stop trade (`src/revl/mcp/session.py:5471-5490`) applied to
an ordinary shutdown, and it weakens a guarantee the slice is otherwise adding.

The turn. `_SessionTurn` is per thread (`src/revl/mcp/session.py:55-130`); activation is a
drive of the loop and takes it. (b) splits activation between two threads (X on
main, everything else on the worker), which needs `_lend_turn`
(`src/revl/mcp/session.py:163-175`) or a new lending shape. Not large, but it is a third
place where the turn's meaning is stretched, on top of the "drive means one
call" decision the slice already asks the owner to confirm (`:749-766`).

E-stop. Neutral. `estop` takes no turn (`src/revl/mcp/session.py:68`) and the latch is a
file read at every crossing seam (`src/revl/mcp/http_transport.py:280-306`,
`src/revl/estop.py:8-10`), so it reaches the runtime whichever thread holds
main. A toolkit loop is not a crossing seam under either option: the halt bites
at the next crossing, as for any sync body.

Two components. A boolean refuses two owners at boot, the easy case. The
issue's harder sentence, "others must not block it", is not expressible by the
same boolean and nothing in (b) addresses it.

Undo. Under (a) nothing changes. Under (b) undo runs only after the toolkit
loop exits and the worker loop is reachable again (a closed window ends
`mainloop()` and returns from X's activation, and teardown must still be
driven). Definable, but all new code on the one path that proves a clean world.

Toolkit callbacks under (a). A button handler that `root.update()` fires runs
on the owner thread between calls, outside `dispatch_one`'s lock, the caller
binding (`src/revl/mcp/http_face.py:489`, `as_caller`) and the turn, and while an embedded
sibling holds the turn it would touch the per-process runtime slots. The rule:
a callback may only submit a call through the face (an HTTP request, or
`dispatch_one` scheduled as a task on the loop), never call an operation or a
host object directly. Enforcement today is partial: a synchronous
`session.call` from a callback goes through `_run`, which cannot nest a loop
("Cannot run the event loop while another loop is running",
`src/revl/mcp/session.py:4818-4822`), so it fails, but with asyncio's text, and a direct
host-object call is not gated at all. The slice documents the rule next to
pattern (a) and turns the nested-drive failure into the named `SESSION_BUSY`
refusal `_run` already gives a drive from inside its own running loop
(`3-host-and-runtime.md:764-765`); the direct host-object case stays a
documented rule, as every other host-thread envelope is today.

## Demand

None today. No `tkinter`, `mainloop`, `QApplication`, `NSApplication`, `glfw`
or "main thread" hit in `examples/`, in revl-sp (`ROADMAP.md`, `docs/`,
`src/`, `prototype/`), or in `docs/v2.0-roadmap.md`. The issue has no comments
and is `p3`. The one measured gap (a routed call on `Thread-2`) is closed by
D2 without the declaration. Every toolkit the issue's class names can be
pumped: Tk `update()`, Qt `processEvents()`, GLFW `pollEvents()`, SDL
`PollEvent`, AppKit `nextEventMatchingMask`.

## Cost per backend

py: M (loop relocation, stop handshake, turn lending, marshalling queue, doc
and four new tests). ts: the tier runs on node's single JS thread
(`3-host-and-runtime.md:715`, `backends/typescript/estop.ts:119`); "owns the
main thread" means "owns the event loop", which is every body already, so the
declaration is either a no-op or needs `worker_threads` for the session.
rust, go, java, wasm: each tier process has its own main thread and its own
dispatcher (cordis4j already hands calls to main because it is single
threaded, `docs/interop-bridge.md:151-152`; go has no thread affinity without
`LockOSThread`). A language-level declaration therefore becomes a per-tier
support matrix with mostly "refused" cells, for a feature nobody uses.

## Recommendation: (c)

Do not add the declaration now. Ship (a) as the documented pattern in the
#3444 doc table section, keep item 2 open with a named trigger, and record the
constraints below so (b), if it ever lands, is designed against them rather
than against a fresh page. The reasons, in order: (b) breaks the SIGTERM into
blocked body guarantee this very slice adds; it stretches the turn a third
way; it buys nothing for the ts tier and a support matrix for the bridge
tiers; and there is no user to tell us which toolkit shape matters.

Constraints to record for a future (b): the main thread stays the signal
target, so the toolkit loop must observe the `KeyboardInterrupt` and forward a
stop to the worker loop; the join is bounded and a timeout strands, reported
with the E-stop vocabulary; X's activation borrows the turn; py tier only,
other tiers refuse the declaration at compile time with a named code.

## What changes in the #3444 design

- `:718-731`: replace "open question for the owner" by this decision; keep the
  two shapes as a one-line history and point here.
- Add pattern (a) to the doc table section with a compiled example: an
  activation that takes `asyncio.get_running_loop()` and schedules a repeating
  `call_later` pump; note that a sync body freezes the window for its duration
  and that the slow-call watchdog (`:778-787`) is the signal for that. State
  the callback rule beside it: a callback submits through the face only.
- `:767-775`: "exactly as the `run_until_complete` path does today" overstates
  today: `serve_http`'s `finally` does not unload. Write the unload into the
  implementation list as new work in that `finally`, which the fourth test
  (`:802-806`) already assumes.
- Implementation list: `_run`'s nested-drive refusal answers with the named
  `SESSION_BUSY` instead of asyncio's text.
- Landing order step 5 (`:1335-1336`) and the closures paragraph (`:1349`):
  "item 2 deferred, see decision-3444-main-thread.md" instead of "stays open".
- Nothing in D2, the turn decision, `acall`, the watchdog or the four tests
  changes.

## A test that pins it

In `tests/test_3444_host_body_thread.py`, py tier, subprocess: a composition
whose activation hands a fake toolkit (a py object counting `update()` calls)
to a `call_later` pump of 10 ms on the running loop, served with `serve
--http`. After 300 ms a routed GET reports `is_main=True` and `updates > 0`;
after another 300 ms a second GET reports a larger count (the pump runs
between calls, which fails on today's per-request loop and passes under D2).
A second case pins the callback rule: a pump callback that calls
`session.call` directly gets `SESSION_BUSY` (fails today with asyncio's
"Cannot run the event loop" text), and one that schedules `dispatch_one` on
the loop completes under the app caller binding.

## What would change my mind

- A composition in revl-sp or `examples/` that needs a native window, audio
  or GPU library on the py tier under `revl serve`, with its toolkit named.
- A toolkit in that class that cannot be pumped and must own the dispatcher,
  so (a) is not available.
- The owner dropping the SIGTERM into blocked body guarantee (for instance if
  design C makes bodies interruptible another way); then the main objection to
  (b) falls and it is an M py-tier feature.
- A bridge tier whose runtime has its own main-thread affinity rule, which
  would make the declaration a cross-tier contract rather than a py detail.
