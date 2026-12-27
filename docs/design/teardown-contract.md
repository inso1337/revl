# Design: the unified teardown and audit contract

Status: design locked (decisions approved 2026-08-26). This is the single
contract the shared Slice-2 runtime seam implements on all six tiers.

## Why this doc exists

Three work streams restructure the same six-tier teardown accumulator:

- item 243 (docs/design/243-witnessed-externs.md) adds the `transactional`
  entry kind, abort-only replay with commit-time discharge;
- item 247 (docs/design/247-compensate.md) adds the `compensation` entry kind
  and the two-phase abort;
- the existing acquire bracket already owns clean-unload replay.

Each of those docs specifies its own delta to the loop. Nobody owned the
combined loop, and a quiet disagreement between the deltas becomes six
divergent runtimes the moment Slice 2b fans out. This doc IS the combined
loop: the entry kinds, the abort algorithm, the failure and bound rules, the
commit path, the merged residue schema (which item 246 freezes against), and
the WAL descriptor. 243 Slice 2a proved the seam on the py reference tier
(backends/python/runtime.py, `Frame` / `_Transactional` / `drain`); a
Slice-2b agent builds the remaining five tiers' loops from this document
without reopening a decision.

Sequencing note: 243's slice plan gated the rust part of Slice 2 behind item
278. Item 278 is landed, so rust Slice 2b proceeds alongside the other four
tiers; nothing waits on it any more.

What this doc does NOT own, with pointers:

- the `witnessed` surface, classification, and checker rules: 243;
- the `compensate` type surface and checker obligations: 247;
- confinement: item 244 is a separate slice; the teardown loop neither
  depends on it nor changes under it, cross-referenced only;
- taint/provenance interaction with classification: 249;
- the 246 approval-policy spec: 246 consumes the residue schema defined here
  (see "Downstream consumer" below), the policy itself is 246's item;
- the attended `:back` firing policy: py replay/REPL layer, see "The `:back`
  split" below.

## The three entry kinds, one stack

One LIFO disposer stack per activation. Every entry is one of three kinds;
they interleave freely in registration order, and both teardown phases walk
the same stack. There is no second list (243 Slice 2a decision 2: the
distinction lives in the entry, not in a separate structure).

| | `bracket` (acquire) | `transactional` (witnessed, 243) | `compensation` (247) |
|---|---|---|---|
| surface | proof (G4/G7) | proof (reversible crossing) | audit (G8 intent) |
| replays on clean unload | **yes** (release the handle) | **no** (discharge + witness GC) | **no** (discharge, never run) |
| replays on abort | yes, Phase 1 | yes, Phase 1 | yes, Phase 2, best-effort |
| **on an E-Stop (443)** | **stranded** | **stranded** | **stranded** |
| may emit in teardown | no (G5) | no (host-local inverse) | yes (that is the point) |
| may fail | no (G5-infallible by contract) | yes, anticipated (243 rule 6) | yes, best-effort |
| failure severity on abort | `bracket-fault` (contract-grade) | `restore-residue` (anticipated) | `compensation-residue` (anticipated) |
| registration | at acquisition | on the `Ok` branch only (243) | at the `emit` |
| args/witness | captured at acquisition | witness captured at `Ok`, WAL-serializable | args captured at registration, WAL-serializable |

A step that registers a bracket or a witnessed or result-guarded acquisition
may sit under `if` in a provide-method body (issue #3339;
`docs/design/3339-registration-under-control-flow.md`). It registers each time
it executes, in execution order, on this stack; an untaken arm registers
nothing. No branch scope exists on the frame: `break`, `continue` and the end
of an arm run no teardown (`379-break-continue.md`, Decision 1), and the drain
stays `reverse(stack)`. A `while` or `for` body still refuses a registering
step until its slice lands, and `verified effect`, `await`, timer and approval
stay refused under control flow. A compensated `emit` under control flow waits
for #3340.

## The teardown algorithm

Abort-vs-commit discrimination is the tier's own concern; the py reference
uses "did `drain` run" (`Frame._committed`, flipped synchronously at drain
entry, 243 Slice 2a decision 1). The contract below is what every tier must
observably do given that bit.

```
teardown(stack, committed, budget):

  if committed:                    # clean unload; implicit commit until 245
      for e in reverse(stack):     # LIFO, one pass
          bracket:        run e.inverse()          # release; still runs
          transactional:  discharge(e)             # drop inverse, GC witness,
                                                   # WAL discharge record
          compensation:   discharge(e)             # never runs; the forward
                                                   # emission was the deliverable
      return CLEAN

  # ---- abort ----
  residue = []

  # Phase 1: proof replay. LIFO over the whole stack, compensations skipped.
  # Runs to completion no matter what fails.
  for e in reverse(stack):
      bracket:
          try e.inverse()
          catch err: residue.add(record(kind=bracket-fault, e, err))      # CONTINUE
      transactional:
          try e.undo(e.witness)
          catch err: residue.add(record(kind=restore-residue, e, err))    # CONTINUE
      compensation:
          skip                       # deferred to Phase 2

  # Phase 2: intent. LIFO over the same stack, compensations only.
  # Best-effort, bounded, guarded; the abort never fails and never blocks
  # on this phase beyond the budget (see the bound rule for tier honesty).
  deadline = now() + budget
  for e in reverse(stack) where e.kind == compensation:
      if now() >= deadline:
          residue.add(record(kind=compensation-residue, e,
                             error=deadline-expired,      # the reason, in `error`
                             attempted=false))            # attempted.call is null
          continue                   # record every skipped one; run none of them
      try run_bounded(e.emit, e.args, min(per_call_bound, deadline - now()))
      catch err | timeout:
          residue.add(record(kind=compensation-residue, e, err))          # CONTINUE

  surface(residue)                   # merged schema below; the abort SUCCEEDS
  return ABORTED(residue)
```

### The third column: E-Stop (item 443)

Amendment ([443-estop.md](443-estop.md)): an OPERATOR HALT is a third verdict,
`halted`, and the table's third row above is its whole content. It replays
nothing, discharges nothing, and STRANDS every registered entry: a third
disposition meaning registered, not run, and NOT dropped.

Stranded is not a synonym for discharged, and the difference is the point.
Discharge releases the inverse and the witness so no rollback state survives;
stranding KEEPS both, because `revl recover` is what reads them back. Since the
halt also writes no `discharge` record, the discharge descriptors with nothing
behind them are exactly the entries still owed, which is exactly what a crash
leaves. An E-Stop is deliberately shaped to look like a crash to the recovery
path.

The teardown algorithm below is therefore NOT run at all under `halted`. There
is no Phase 1, no Phase 2, no budget: the halt's cost is a latch flip, which is
the entire reason the verb exists. What it produces instead is the in-flight
inventory: two residue kinds, in the merged schema below.

Mechanism is free, observable order is not. A tier may implement the phase
split as two literal stack walks, or (natural on cordis tiers, where the
runtime unwinds disposers in stack position) by having the compensation
disposer enqueue itself when invoked during an abort unwind and draining the
queue in a post-unwind hook. Either way the observable contract is: all
Phase-1 inverses complete before any compensation starts, and each phase is
LIFO within itself.

The phase rule is scoped PER ACTIVATION. The stack is per-activation ("one
LIFO disposer stack per activation", above), so "all Phase-1 inverses
complete before any compensation starts" binds within one activation's
teardown, not across the process. In a cascading abort, a dependent
activation's Phase 2 may run before a provider activation's Phase 1 has
started: each activation tears down its own stack in its own two phases, in
whatever activation order the runtime unwinds the cascade. There is no
global phase barrier across activations and none is intended; a tier that
adds one is diverging, not being safe.

### Why two phases (the three load-bearing reasons)

1. **A best-effort failure must never interrupt proof recovery.** Interleaved
   in one pass (today's placeholder), a compensation that raises can leave
   later proof inverses un-run. Draining every `bracket` and `transactional`
   entry first guarantees the provable rollback always completes in full,
   regardless of what the best-effort tail does.
2. **Compensations offset only what proof replay could not reverse.** A
   witnessed effect is fully reversed in Phase 1, so it never needs a
   compensation (247 decision 4). Running compensations last means they act
   against the world after every reversible thing is already back: the
   smallest, most honest set of irreversible crossings left to offset.
3. **No data hazard.** Compensation arguments are captured at registration
   (and serialized for the WAL), never re-read at teardown. The phase split
   changes only when the offsetting emissions fire relative to the inverses,
   not what they compute, so reordering is sound.

### Phase-1 failure: continue-and-record, uniform, two severities

A failed inverse never skips the remaining Phase-1 inverses. Skipping
strictly increases residue: every un-run inverse downstream of a failure is
state that was recoverable and is now not. So the rule is uniform, one
mechanism: catch, record into the merged residue schema, continue. Phase 2
still runs afterward (its whole purpose is offsetting what Phase 1 left).

The two severities, same mechanism:

- **A failed `bracket` inverse is a CONTRACT-GRADE FAULT** (`bracket-fault`).
  A bracket inverse claimed G5 infallibility (host-local, non-emitting,
  cannot fail); a raise here means the program's own proof surface lied. The
  runtime still continues (stopping would only add residue), but the record
  is tagged contract-grade and 246 must treat it as such: nothing downstream
  may keep trusting the activation's "revertible" label.
- **A failed `witnessed` restore is the ANTICIPATED case**
  (`restore-residue`). 243 rule 6 says the inverse is fallible by design
  (TOCTOU, disk-full on restore) and its failure feeds 246's prompt. Same
  catch, same record shape, lower severity.

### Phase-2 bound: honest about synchronous tiers

Best-effort also means bounded: "never fail the abort" includes "never block
it". A hung `mail.recall` must not hold the teardown open indefinitely. But
the compensation seam is synchronous (247 decision 3, no `await`), and
several tiers cannot preempt a synchronous host call. The bound is therefore
specced at the strength every tier can actually deliver, no stronger:

- **Normative on all six tiers:** a Phase-2 deadline (the budget) checked
  BETWEEN compensations. Before starting each compensation the runtime checks
  the remaining budget; if expired, it starts no further compensation and
  records each un-started one as `compensation-residue` with
  `error: deadline-expired`, `attempted: false`. Every skip is recorded;
  nothing is silently dropped.
- **In-call preemption only where the tier supports it** (table below). Where
  supported, a compensation exceeding its per-call bound is cut off in flight
  and recorded as `compensation-residue` with the timeout as its error; where
  the cut-off is an abandonment (the call keeps running detached), the record
  additionally carries `outcome: unknown`, because the emission may still
  land after the abort completed.
- **The honest limitation, stated once:** on a tier with no in-call
  preemption, one hung synchronous compensation holds the abort until the
  host call returns. The deadline then cuts off everything after it. Hosts on
  those tiers should give compensation-bearing externs their own internal
  timeouts; the contract does not pretend the runtime can do it for them.

Per-tier in-call preemption, normative for Slice 2b:

| tier | in-call preemption of a sync compensation | notes |
|---|---|---|
| python | none | a sync host call cannot be safely interrupted (signals are main-thread-only and unsafe mid C call); between-compensation check only |
| typescript | none | single-threaded event loop; nothing runs to observe a deadline during a sync call |
| go | abandon-the-wait | run the call in a goroutine, select on a timer; on timeout stop waiting and proceed. The call keeps running detached: record `outcome: unknown` |
| rust | none | compensation closures are not guaranteed `Send`, so the runtime cannot hand one to a helper thread to wait on with a timeout; between-compensation check only |
| java | interruptible blocking points only | `Thread.interrupt` preempts interruptible IO/waits; arbitrary sync code is not preemptible (`Thread.stop` is forbidden) |
| wasm | guest code yes, host imports no | the first-party runtime may bound guest execution via its epoch/fuel interruption; a host import call in flight is not preemptible |

Per-tier loop obligations, normative for Slice 2b (these complete the table;
each is a sentence the tier's loop is built against, not a new decision):

- **go.** The guarded goroutine MUST `defer recover()` and route the
  recovered panic (or the call's error) over the result channel. An
  unrecovered panic in a detached goroutine kills the whole process, which
  turns a best-effort phase into a crash; the guard is what keeps "may fail"
  meaning a residue record. And abandonment relaxes seriality: after the
  loop abandons one compensation and starts the next, the abandoned call is
  still running, so two compensations may run CONCURRENTLY. "LIFO within
  itself" pins the START order of Phase-2 compensations only, not mutual
  exclusion; a compensation author on go cannot assume the previous
  compensation has finished.
- **java.** `Thread.interrupt` preempts only interruptible blocking points;
  arbitrary sync code ignores it. The loop runs each compensation as a task
  and bounds it with `Future.get(timeout)` + `cancel(true)`. When the
  interrupt is honored, the cut-off is a true in-call preemption. When it is
  NOT honored, that pattern is an ABANDONMENT: the task thread keeps running
  detached after `cancel(true)`, exactly go's shape, and the record carries
  `outcome: unknown`. So java may abandon go-style, and whenever it does,
  go's concurrency caveat applies on java too (start order pinned, mutual
  exclusion not).
- **rust.** The "none" needs its real reason, because "no cancellation of
  arbitrary sync code" also describes go (go never cancels the call either;
  it abandons the wait). The distinguishing reason is that compensation
  closures are not guaranteed `Send`: the runtime cannot move one onto a
  helper thread to run or wait on it under a timer at all, so even the
  abandon-the-wait shape is unavailable. Between-compensation check only.
- **wasm.** Two qualifications. First, the wasm accumulator is fixed at
  ACTIVATION TIME; a `compensate` SITE-SPELLED inside a method body is a hard
  `EmitError` on this tier today. Exit test 3's "mixed-entry LIFO in both
  phases" therefore reads, on wasm, over activation-registered entries, plus,
  since issue #1979 (item 564), the per-call entries a method body registers for
  an extern's DECLARED `compensate` (a runtime linked list, `mc_live`), which
  replay ahead of the activation chain in the same Phase 2. The method-time half
  of the contract is therefore owed for the declared shape only; a site-spelled
  clause stays refused until its own item lifts that, because the tier cannot
  see how many times the site ran. Second, the table's "guest code yes" is a wasmtime
  CAPABILITY, not an existing feature: the first-party runtime has no
  epoch/fuel wiring today. Slice 2b must WIRE it first-party (an epoch
  deadline or fuel meter armed around guest execution in Phase 2) before
  claiming guest-code preemption; until that wiring lands, wasm is in
  practice a between-compensation-check-only tier.

### wasm Slice 2b as implemented

Landed in `backends/wasm/emit.py` (the compiled accumulator) and
`backends/wasm/lifecycle.py` (the first-party wasmtime driver;
`test_witnessed_teardown.py` proves it against a live module).

1. **The abort-vs-commit discriminator is "did the body run to every
   segment."** `activate_step` flips a new `$__committed` global the moment
   the LAST segment completes without trapping: a mid-activation trap never
   reaches that line, so an abort leaves it at its default 0. A new
   `committed()` export reads it back, the wasm analogue of the py reference
   tier's `Frame._committed` ("did `drain` run").
2. **Additive: the whole scaffold is gated on actually needing it.** A
   component with no `witnessed` extern and no `emit ... compensate ...`
   step registers only `bracket` entries, which replay on commit AND abort
   alike, nothing for a commit/abort split to distinguish. `_module`
   computes `needs_teardown_scaffold` (any `transactional`/`compensation`
   entry present) and, when false, renders `deactivate` in the EXACT
   pre-Slice-2b single-pass shape (no `$__committed`/`$__dstep` globals, no
   `committed()`/`deactivate_step()` exports), byte-identical emission for
   every program that does not use the feature, mirroring the go tier's
   `_COMP_NEEDS_TEARDOWN` and the rust tier's `_body_has_witnessed`/
   `_body_has_compensate` gates. Verified against `origin/main`: Beacon,
   Auditor, Pulse and canonical_service's goldens are byte-identical.
3. **Three entry kinds, one LIFO stack, no second list**, carried exactly as
   the shared table above specifies. A witnessed acquisition's registration
   is genuinely Ok-conditional at RUNTIME (not just compile time): two
   globals per entry (`$g_wit_val_<n>`, `$g_wit_flag_<n>`) hold the extracted
   Ok payload and whether Ok was actually returned, since the wasm state
   machine has no other way to carry a value across the `activate_step`/
   `deactivate` call boundary (a wasm `local` does not survive between
   exported-function calls). `_witnessed_effect_step` (`emit.py`) is the
   codegen.
4. **The two-phase abort is a compiled dispatch chain, not a single pass.**
   `deactivate_step() -> i32` processes exactly one accumulator entry per
   call: the same per-call idiom `activate_step` already used for the
   forward path, with `$__dstep` advanced BEFORE the entry's own
   inverse/compensate runs, so a trap inside one entry leaves the cursor
   already past it. `deactivate()` keeps its old signature (a host like
   cordis-wasm's `Runtime.unplug` needs no changes) and is now a thin loop
   calling `deactivate_step` to completion in one call, same all-or-nothing
   trap behavior as before this slice for that path, since core wasm still
   has no catch/continue across an internal `call`; genuine per-entry
   continue-and-record needs the caller driving `deactivate_step` itself,
   which is exactly what `lifecycle.drive_teardown` does.
5. **Epoch/fuel is wired first-party, at the per-entry granularity the
   compiled dispatch makes possible**, closing the open capability gap the
   paragraph above named: `lifecycle.drive_teardown` arms a wasmtime epoch
   deadline around each Phase-2 (compensation) call individually, real
   in-call guest-code preemption, verified against a live spin-loop
   compensation (`test_epoch_deadline_bounds_a_hung_compensation`), not
   merely the between-compensation check. The honest limitation stands as
   specced: a compensation blocking entirely inside a host import (a `req`
   call) is not preemptible this way, because wasmtime only checks the
   deadline in guest code.
6. **The WAL descriptor is a static compile-time index, not a runtime log.**
   `_teardown_section` emits a `revl:teardown` custom section (seq, kind,
   `deactivate_step` dispatch position per transactional/compensation entry):
   the honest ceiling on a tier whose teardown loop is compiled state with
   zero host bookkeeping (backends/wasm/README.md): runtime witness/argument
   VALUES live in the component's own linear memory, and nothing here claims
   to persist them durably. A host wanting genuine crash recovery on this
   tier builds its own WAL against this section as a starting index; this
   slice does not claim recovery itself.
7. **Not done in this slice, scoped elsewhere:** the cross-tier a5
   respec/exit-test sweep (exit tests 1-2 above) is sequenced with the py
   tier and the other Slice-2b tiers, not owned by the wasm landing alone;
   method-time compensation stays refused unless it is the extern's DECLARED
   `compensate`, which issue #1979/item 564 now registers per call (a
   site-spelled method clause is still refused); the
   `revl:teardown` section carries no witness/argument VALUES, by design (6).

Budget values (Phase-2 total and per-call) are host configuration with
tier-uniform defaults; the contract fixes the check points and the residue
records, not the numbers. The config SURFACE is pinned now, so six tiers do
not invent six plumbings: two environment variables in the existing `REVL_*`
convention, read once at activation, identical spelling on every tier:

- `REVL_COMPENSATION_BUDGET_MS`: the Phase-2 total budget, milliseconds;
- `REVL_COMPENSATION_PER_CALL_MS`: the per-call bound, milliseconds.

Provisional defaults, standing until the first Slice-2b landing proposes the
final numbers and this doc pins them (open question 1): budget 5000 ms,
per-call 1000 ms. Unset means the default; `0` means no bound (the
between-compensation check still runs and records nothing expired). The
names and the read-at-activation rule are fixed here; only the two numbers
remain open.

## Commit path (clean unload)

Amendment (item 245, [245-session-commit.md](245-session-commit.md)): under a
registered session owner the commit MOVES from unload time to an explicit
SESSION commit point, and a mid-session withdrawal's `transactional`/
`compensation` entries are held in the session's discharge escrow rather than
discharged at drain. `revl recover` gains a superset skip for the session-owned
case: a durable `commit-approved` record is the commit proof even before the one
consolidated `discharge` record lands (the approved-to-discharged window), and a
new `flush-residue` residue kind reports a deferred emission whose flush the
crash interrupted. The clause below is the compatibility case - a bare `Frame`
with no owner keeps exactly this implicit-commit semantics.

Without a session owner (the compatibility clause), a clean successful unload IS
the commit (implicit). On it, in one LIFO pass:

- every `bracket` inverse RUNS, unchanged: releasing an acquired handle is
  always right, success or abort;
- every `transactional` entry is DISCHARGED: the inverse is dropped, the
  witness reference is dropped (witness GC), and a discharge record is
  WAL-logged (below). The mutation is the deliverable and persists;
- every `compensation` entry is DISCHARGED: it never runs. The forward
  emission (the insert, the sent mail) is the deliverable; best-effort
  cleanup on success is wrong.

The WAL discharge record is load-bearing: without it, `revl recover` after a
post-commit crash would find the logged inverse descriptors and replay a
committed transaction's rollback. Discharge must be durable before the
activation reports success.

## A scoped abort: the UI transaction unit (item 522, py tier only)

Amendment (issue #1369, [538-ui-transactions.md](538-ui-transactions.md)
§10). A provide method that crosses a computer-use verb runs inside
`Frame.ui_transaction`. When that call FAILS, the unit runs the abort above
over the entries this call registered, and over no others: Phase 1 replays
its `transactional` entries newest first, Phase 2 runs its `compensation`
entries newest first under the same bound and the same continue-and-record
rule, and the failure propagates. The entries are removed from the frame's
deferred lists before they run, so the activation's own later commit or abort
never reaches them again. A call that returns leaves its entries parked, and
the path above settles them as it settles any method-registered entry.
Brackets are not touched: releasing a handle stays the activation's business.
Under an E-Stop the unit runs nothing and the halt strands the entries.

Only the python tier implements it. The other five tiers keep a failed call's
entries parked until the activation settles.

### A declared compensation registers wherever it is crossed (py tier)

An extern may declare its own compensation (`extern emission fn put(..)
compensate undo_put()`, item 254). The activation body registered it at an
`emit put(..)` statement; a provide method registered it nowhere, so an abort
after a tool call could not undo a crossing the program declared undoable.
Every extern that declares `compensate` is now decorated with
`runtime.declared_crossing`, and every provide method that can reach one runs
in `Frame.call_scope`, inside which the decorator registers the compensation
through `Frame.compensation_method`, the call a site-spelled compensation
makes, after the host body returns. That holds in every position the frontend
admits: a statement, a `let`, a `return`, an argument, an `if` arm. A plain
call scope settles nothing on failure; the UI transaction unit above is the
scope that does.

When this landed, `revl test --sweep --backend all` over an activation-body
crossing showed go, rust and java never ran an extern-declared compensation,
and the sweep still reported the tiers as agreeing. Every compiled tier now
registers it at every emission site it supports: ts (#1548), go (#1615), rust
(#1629) and java (#1558). The sweep fails a tier that drops it (#1511).

### One compensation per crossing

A crossing registers exactly one compensation. A site-spelled
`emit put(..) compensate g()` **replaces** the extern's declared `compensate`
for that crossing, and the declared one is the default only when the site
spells none:

```
extern emission fn put(k: Str) -> Int compensate undo_put() = ...

emit put("a")                       // owes undo_put()
emit put("b") compensate refund()   // owes refund(), not undo_put()
```

Registering both would run two offsets for one emission on an abort (two
refunds for one charge). Every tier keeps this rule (py, ts, go, rust, java),
and so does the sweep's owed list (`fault._owed_compensations`). On the py
tier a computer-use crossing registers its own compensation through
`declared_crossing`, so a site-spelled one is handed to the decorator
(`runtime.site_compensation`) and registered in place of the declared one,
including 538 §10's registration on a raising step (issue #1902).

### An owed compensation that did not land is not a clean verdict

A session boundary report (`Session.abort`, `commit`, `unload`, `aclose`)
carries `noResidue`, the in-process R4 checks, beside `compensationResidue`.
When a compensation was owed and did not land, `noResidue` used to stay true:
a clean verdict for an undo that did not happen. When the residue is not
empty, a fifth check, `compensations`, is now present and false, and
`noResidue` is false with it. A boundary with no compensation residue reports
the four checks as before. `aclose`'s `settled` stays physical settlement and
reads the four R4 checks only.

A frame disposed at a swap is no longer in the owner's registry, so its
`NotReversed` records (below) are held by the driver until an answer reports
them. The next answer that carries `compensationResidue` reports them and
drains them: a swap that lands (with any a rolled-back swap left before it), or
the boundary report, where `noResidue` is false with them. A caller that does
not return a swap answer to its client hands the records back
(`Session.rehold_compensation_residue`), so none is lost (issue #3381).

## An inverse that ran is not an inverse that reverted (issue #1945)

The four R4 counters see a disposer RUN, and the host-resource pairing (#1859)
sees a handle RELEASED. Neither sees whether a provide-method effect's `undo`
put back what its forward write changed:
`effect store.insert(k, v) undo store.remove("not-the-key")` ran its undo,
the enclosing `store.drop()` released the map, and every check read clean
while the inserted key was never removed.

So every effect bracket, in an activation body or a provide method, journals
the host Map keys its forward write and its `undo` touch
(`Frame._journal_begin`, emitted as the first line of the bracket;
`Frame._guard` reopens the journal while the `undo` runs). The journal is a
stack of the frames whose brackets are running, so a write a provider makes
while serving a consumer's bracket belongs to both frames. Each frame records,
per key, the value from before that frame's first bracketed write to it.

Two judgments follow, and both are net: two brackets of one frame that
together restore a key are clean.

- **Per frame, when its teardown completes** (`Frame.begin`, disposed last):
  every key the frame's brackets touched, in a map that is still open, must
  hold its value from before the frame's first bracketed write. This is the
  case that matters most: a consumer unloaded while the provider's map lives
  on, whose `undo` wrote `kv.set("who", "")` where the key was absent. Nothing
  would ever release that key.
- **Per map, when it is released** (`drop`): every bracketed key must hold its
  value from before the first bracketed write to it at all. A key a frame
  already reported is not reported twice.

A miss is a `bracket-fault` record with `error.type` `NotReversed`, naming the
map and the key. So `revl test`'s `assert no_residue` fails, and the session's
`noResidue` is false. The `insert` over a value no bracket wrote, undone by
`remove`, lands here too: the value the insert replaced is gone, and the
record says what the key held.

Only bracketed writes are judged. A write no bracket opened a journal for,
such as a provider method writing its own handle on an operator call
(`fn put(k, v) = store.insert(k, v)`) or an `emit`, is the intended form: the
caller brackets the crossing, and the handle's release at unload is its end. The
journal observes host Maps only; a service's own host state is observed when
the service's provider writes a host Map, and otherwise stays the author's
word.

### Records a frame does not keep (issue #3304, python)

A provide method's bracket on the component's own host `Map` leaves one record
on the frame. The python tier lets go of three kinds without running them:

- **A later write to a key the frame already holds a record for.** Inverses
  replay last in, first out, so the older record has the last word on the key.
- **An `insert` and the `remove` that takes the key out again**, when the key was
  absent just before that `insert`. The two would take the key from absent to
  absent. Neither a record, a journal entry nor the removed value is kept, and
  from then on the frame behaves as if the two had never run.
- **A `remove` that found the key absent.** It wrote nothing. Running its `undo`
  would put a value where there was none, which was reported as `NotReversed`
  when nothing older reset the key.

This applies only to records whose `undo` sets one key to one fixed value: an
`insert` undone by `remove` or by the `match prev` restore, and a `remove`
undone by `insert(k, v)`, where the key is a literal or a name and `v` is a
literal, a name, or `a ?? b` over those. Any other method-body effect adopted
between two such records may read the map when it replays. It has to find what it
registered against, so nothing older than it is let go, and both records stay.
A key that held a value before the `insert` keeps the record that restores it;
only the `remove`'s own record is let go. Nothing is let go while a timeline is
recorded, because stepping back replays every step. A `remove` that found the key
absent is let go whatever its key and value are.

"As if the two had never run" also covers a key written without a bracket after
them. The frame's undos leave that value alone, where the `insert`'s `undo` used
to remove it. A later bracketed `insert` over it whose `undo` is a plain
`remove` does lose the value, and is reported as `NotReversed`, as it is without
the two. Under an E-Stop a released record is not listed as owed.

Two writes are recorded more exactly because an older record may be gone:

- **A `match prev` restore whose read is out of date.** The method read a value,
  and the key was taken out before the `insert` ran: the method awaited in
  between, or removed the key under another name. The `insert` found the key
  absent, so its `undo` removes the key instead of putting the old value back.
- **An `insert_if_absent`.** The claim is journaled, so a later bracket on the
  key is judged against the key being absent. Before, a claim and the `remove`
  that released it were reported as `NotReversed`. Its record is adopted
  plainly, and a `remove` does not let go of it.

Other out of date reads are not corrected. When a method awaits between its read
and its write, and the key changed in between, the `undo` still works from what
the method read: a restore over a different value, a `remove` of a different
value, and the undo of a list append. The older record that used to reset the
key may be gone, so the key can keep a wrong value. That is reported as
`NotReversed`.

The typescript tier keeps every record: one per `insert` and one per `remove`,
until the component unloads.

## The merged residue schema (246 freezes this)

One schema, one channel. 243 rule 6 (restore-residue feeds 246's prompt) and
247 decision 2 (compensation failure is enumerable on the audit surface,
surfaced through 246) both already point at "the same channel"; this section
makes it literal. The envelope is recovery.py's returned shape, extended, and
the per-crossing audit tag is 247's three-state.

Envelope (the shape `revl recover` and the abort path both return; see
src/revl/recovery.py, `residue` in the report):

```
"residue": {
  "clean":          bool,        # true iff outstanding is empty
  "outstanding":    [Record...], # the merged records, schema below
  "worldRemaining": [...],       # boundary state still out, by referent
  "proof":          str          # the honest one-paragraph verdict, in
                                 # recovery.py's voice: what ran, what is
                                 # still out, never claiming a dead
                                 # closure ran
}
```

Per-record (`Record`), minimal and closed. A field a consumer needs that is
not here is a change to THIS doc, not a tier-local addition:

```
{
  "kind":      "restore-residue"      # witnessed inverse failed on abort (anticipated, 243 rule 6)
             | "bracket-fault"        # bracket inverse failed on abort (CONTRACT-GRADE);
                                      # also an inverse that RAN and did not reverse its
                                      # effect's host Map write, error.type "NotReversed"
                                      # (issue #1945)
             | "compensation-residue" # compensation failed / timed out / not attempted
             | "unreconstructible"    # recovery only: WAL descriptor could not be rebuilt
             | "estop-stranded"       # item 443: registered, NEVER attempted, still owed.
                                      # outcome "not-attempted", attempted null,
                                      # error.type "estop"
             | "estop-ambiguous",     # item 443: dispatched and unconfirmed when the
                                      # operator halt landed, so it MAY have landed.
                                      # outcome "unknown" — item 440's ambiguous tier,
                                      # created deliberately. At most one per activation
  "crossing":  {                      # the ORIGINAL effect this entry belonged to
      "key":    str,                  # capability / service key
      "method": str,
      "args":   [...],               # as captured, serialized
      "site":   str                   # source site, file:line
  },
  "attempted": {                      # the reversal/offset that was tried
      "call":  str | null,            # named call (inverse or compensation); null iff not attempted
      "args":  [...],
      "phase": 1 | 2
  },
  "error":     {"type": str, "message": str} | null,   # the failure OR skip reason;
                                      # carries `deadline-expired`/`unreconstructible`
                                      # even when attempted.call is null. null only
                                      # when there is nothing to report (never for a
                                      # residue record — a record exists because
                                      # something failed, timed out, was not attempted,
                                      # or could not be rebuilt)
  "attemptedFlag": bool,              # false: skipped (deadline expired / unreconstructible)
  "outcome":   "failed" | "unknown" | "not-attempted",  # "unknown" only for abandoned in-flight calls
  "referent":  str,                   # what is still out in the world (row id, path, message id)
  "hint":      str                    # recovery hint for the operator (what to check, how to finish by hand)
}
```

Alongside the records, every emission crossing on the G8 audit surface
carries the 247 three-state tag, unchanged from 247 decision 2:

- `bare`: no compensation attached;
- `compensated`: attached and completed;
- `unresolved`: attached, attempted (or owed), did not land. Every
  `compensation-residue` record has exactly one `unresolved` crossing behind
  it and vice versa.

Both the abort path (six tiers) and `revl recover` (recovery.py) emit this
same schema. Recovery adds nothing except the `unreconstructible` kind: a
WAL entry whose descriptor cannot be re-issued (closure-only, args that did
not serialize) is residue, never reported as run (recovery.py,
`_residue_proof`).

### Downstream consumer (246), stated but not specified here

Item 246's approval-class assignment reads this schema and nothing else.
The intended shape, recorded so the schema provably carries enough: approval
class is a total function of the checked effect type; witnessed crossings
auto-approve silently but a `restore-residue` on abort prompts; a compensated
emission enters commit enumeration labeled "already sent, best-effort" when
attempted vs "will send" when deferred; `endorse` prompts. Policy escalates,
never de-escalates. The full 246 spec, including prompt wording and the
per-session accounting, is 246's item and is deliberately NOT fixed here.

## WAL descriptor

Every `transactional` inverse and every `compensation` is WAL-logged at
registration as a NAMED-CALL DESCRIPTOR with captured serializable
arguments, never a closure (243 rule 4, 247 decision 5; recovery.py's rule
that a closure after a crash is residue, not recovery):

```
{
  "record":   "discharge-descriptor",  # the discriminator recovery.py reads;
                                   # the reader keys records off `record`, so the
                                   # discharge-descriptor MUST carry it (an earlier
                                   # draft omitted it and the reader could not
                                   # distinguish it from a legacy `effect` record)
  "seq":      int,                 # registration order on the shared stack;
                                   # replay order is reverse-seq within phase
  "entry":    "transactional" | "compensation",
  "call":     {                    # what `revl recover` re-issues
      "receiver": str,             # capability / service key. NAMED `receiver`, not
                                   # `key`: recovery.py's `World.key`/`apply_inverse`
                                   # (and `record_boundary`'s reconstructible `op`)
                                   # already key off `receiver`; writer and reader
                                   # agree on this one spelling — no adapter shim
      "method":   str,             # the declared inverse, or the compensation emission
      "args":     [...]            # serialized; for transactional this includes
                                   # (or is) the witness payload
  },
  "origin":   {                    # the forward crossing it reverses/offsets;
                                   # audit-facing, keyed by capability `key`
      "key": str, "method": str, "args": [...], "site": str
  },
  "witness":  {...} | null,        # transactional only: durable data (paths,
                                   # refs), never a host handle
  "idempotency": str | null        # author-supplied key where present (item
                                   # 309 owns the typed mechanism)
}
```

And the discharge record (commit path), its own `record` discriminator:

```
{ "record": "discharge", "discharged": [seq...] }   # durable before success is
                                   # reported; recover SKIPS every seq named here
```

`revl recover` re-issues from the descriptor alone: Phase 1 reconstructs and
runs boundary inverses reverse-seq (bracket + transactional, skipping
discharged seqs), then Phase 2 re-issues compensation descriptors against the
`World` adapter through its DEDICATED `apply_compensation` path (recovery.py):
that path always records a compensation as a further crossing and never clears
its referent. The correction the review flagged: the GENERIC `World.apply_inverse`
(recovery.py, `DictWorld`) name-matches a `_REMOVE` verb set, and several
compensation verbs live in it (`delete`, `revoke`, `rollback`, `compensate`),
so routing a compensation through it would POP the forward referent and report a
best-effort offset as CLEAN. Phase 2 therefore uses `apply_compensation`, not
`apply_inverse`. Reporting is honest, in recovery.py's existing voice: a
rollback that owed a compensation it did not complete is `rolled-back` with
residue, never clean. Because recover can re-attempt what an abort already
attempted, inverses must be idempotent-on-replay (243 rule 5) and
compensations should be idempotent or carry the idempotency key.

### The named call, as the py tier writes it (issue #1369)

Until issue #1369 the py tier did not keep the `call` shape above. It guessed:
`receiver` was the component, `method` was the first global name the closure
loaded, and `args` was `[]` for a compensation and `[witness]` for an inverse,
so `compensate tickets.withdraw(t)` was recorded as receiver `Agent`, method
`tickets`, args `[]`. Nothing a fresh process could call.

The emitter now derives the named call at every registration site
(activation and method, transactional and compensation, and the compensation
an extern declares) and passes it as `call=`; the frame writes it verbatim.

- `receiver` is the required-service key for a call through one, and `null`
  for an extern or module fn, which the emitted module binds by `method`.
- `args` are evaluated at registration. An inverse's are evaluated against
  `result`, the `Ok` witness, so an `undo restore(result.path)` records the
  path and not the whole witness.
- A compensation whose argument is itself a call (`compensate a.y(a.q(t))`)
  records `"args": null`. Capturing it would run `a.q` at registration, on
  every successful call, instead of only when the compensation is owed; `null`
  says the arguments were not captured rather than recording a list that
  looks complete.

`runtime.replay_descriptors(module, wal_path, descriptors, services=...)`
re-issues open descriptors in a fresh process. It rebuilds each one as the
`_Transactional` or `_Compensation` it was, under its original `seq`, and runs
them through `Frame.drain` and `Frame._drain_phase2`, so the replay fences,
the E-Stop, the Phase-2 budget and the residue records are the in-process
ones. It writes an `aborted` record naming what ran, skips a seq a discharge
or `aborted` record already settles and a non-idempotent inverse a previous
attempt fenced, and reports a descriptor whose call names nothing it can
resolve (or whose `args` are `null`) as `unresolved`. A service-call
descriptor needs the live provider for its key, which the caller supplies.

### A compensation names the emission it offsets (py tier)

A compensation's discharge descriptor also carries `"offsets": <seq>`, the
seq of the `effect` record of the emission it offsets. The link lives on the
descriptor because the emission's `effect` record is written AHEAD of the host
body and the descriptor only after it returns, so the effect record cannot
know the descriptor's seq, and its `compensated` flag is written before the
compensation exists. The frame pairs the compensation with the recorded
emission when it registers it: by source adjacency, or, for a compensation an
extern declares, by the crossing's name. An emission the recorder never saw
(one in expression position) is left unpaired rather than paired with a
neighbour.

`revl recover` reads it three ways:

- an emission is `offset`, not residue, exactly when its compensation's
  descriptor seq is settled, meaning a `discharge` or `aborted` record names it;
- a compensation an `aborted` record names (an in-process abort, or
  `runtime.replay_descriptors`) is reported as settled and not re-issued;
- the timeline's own `compensation` record for a compensation that has a
  descriptor is reported through the descriptor, not a second time as
  closure-only.

An emission with no compensation is still out.

### Three more fresh-process entry points (py tier, issue #1477)

`replay_descriptors` covers the abort path. Three call families it does not
cover each have their own entry point in `backends/python/runtime.py`, and
`revl recover` keeps the policy for all of them (tiers, fences it spends,
what it reports):

- `reissue_deferred(module, wal_path, descriptors, services=...)` fires owed
  `deferred-emission`s a crashed session never flushed. They go through the
  session's own flush (`SessionOwner._flush`), in program order: the E-Stop
  check before each host body, continue-and-record, and a `flushed` or
  `flush-residue` record after each fire. A seq that already has either record
  is `settled` and is not fired again.
- `Stream.close(cursor)` is now a classmethod, so the `Stream.close(<cursor>)`
  a durable-cursor subscription's record names resolves. It closes any live
  subscription on that cursor and keeps the recorded position. In a fresh
  process nothing is live, so it has nothing to close and returns False.
- `reclaim_shared(module, wal_path, grants, services=...)` re-fires the inverse
  of a `shared` grant a crash left counted, once. It honours the shared book's
  records: `shared-complete` is `settled`, `shared-reclaim-fence` is `fenced`
  (outcome unknown, not re-fired). A counted grant is fenced durably before its
  inverse runs, and `shared-complete` is written only after it returns.

Each returns an outcome per seq or handle, and under an E-Stop each strands
everything and writes nothing.

### Owned deliverable: the recovery.py/replay.py WAL migration (py tier, landed)

The WAL discharge-descriptor, the discharge record, discharged-seq skipping, the
dedicated compensation apply path, and the merged residue records above are a
single OWNED migration on the py reference tier, not something each Slice-2b tier
re-derives. It is landed by the `agent/witnessed-wal-recover` slice in:

- `backends/python/replay.py`: the writer: `WriteAheadLog.record_discharge_descriptor`
  (a `transactional` inverse or a `compensation` as a named-call descriptor) and
  `WriteAheadLog.record_discharge` (`{"record":"discharge","discharged":[seq...]}`);
- `src/revl/recovery.py`: the reader: `_roll_back` walks the descriptors in two
  phases (Phase 1 transactional inverses reverse-seq, SKIPPING discharged seqs;
  Phase 2 owed compensations through `DictWorld.apply_compensation`), and emits
  the merged residue records (`restore-residue` / `bracket-fault` /
  `compensation-residue` / `unreconstructible`).

Three defects this migration fixed, each a divergence trap for Slice 2b if left
unowned: (1) the descriptor needed a `record` discriminator and the `receiver`
named-call spelling before recovery.py's reader could parse it; (2) the discharge
record was specified but recover had no discharged-seq skip, so a COMMITTED
transactional inverse would have been replayed on recover; (3) recover's
compensation apply used the generic `apply_inverse`, whose `_REMOVE` name-match
would clear a `revoke`/`delete`-named compensation's referent and report a
best-effort offset as CLEAN. Slice 2b builds the other five tiers' loops against
this contract and the landed py reader/writer, and does not reopen these.

## The `:back` split (separate decision, deferred)

The attended `:back` REPL path (backends/python/replay.py, `step_back`) is
NOT part of the six-tier teardown loop; it is the py replay layer. The entry
kinds are shared, the FIRING policy differs: an unattended abort auto-fires
Phase 2 (this doc); an attended `:back` enqueues compensations as OWED and
lets the operator decide, reporting them in `compensationsRan` /
crossed-vs-offset terms as replay.py already does. The full `:back` policy
(when owed compensations fire, how `force` interacts with bare emissions) is
a separate decision on the replay layer and is deferred; nothing in the
six-tier loop depends on it.

## Exit tests (the conformance gate for Slice 2b)

1. **TCK A5 respec.** `tck/spec.py` `a5_compensate_lifo` asserts the OLD
   single-interleaved-LIFO behavior (the compensation DELETE fires before the
   earlier bracket unlock, on every teardown). The two-phase contract changes
   it on two axes, ordering AND firing condition. Respec as two clauses,
   recorded as a dated amendment in docs/contract-errata.md ("TCK A5
   respec"):
   - **a5a (discharge on clean unload):** a clean successful unload
     DISCHARGES the compensation. It never runs; the forward emission (the
     insert) survives. Observable: no `DELETE` in the trace, row present.
   - **a5b (two-phase abort):** an abort runs Phase-1 proof inverses LIFO to
     completion, THEN Phase-2 compensations LIFO. Observable: every bracket /
     transactional inverse in the trace precedes the first compensation; the
     compensation DELETE now fires AFTER the earlier bracket unlock, the
     exact inversion of the old a5 assertion.
2. **Per-backend golden + adapter sweep, sequenced.** `pytest tests/` does
   NOT run the per-backend golden tests, so a green root suite proves nothing
   here. The respec must explicitly sweep `backends/*/golden`, the TCK
   adapters (`tck/adapters/`), AND the executed per-tier scenario suites,
   because that is where old-a5 behavior actually lives and executes: the go
   scenarios under `go test` (backends/go/scenarios), the typescript suite
   under `npm test` (backends/typescript), and the java scenario runner
   (backends/java/scenarios). Two facts about the adapter directory so
   nobody sweeps a phantom: there is exactly one adapter,
   `tck/adapters/py_adapter.py`; the other tiers exercise the spec through
   their own scenario harnesses above, not through per-tier adapters. And
   a5b needs a NEW fixture: the current adapter's a5 case only disposes a
   cleanly activated component; it has no abort-AFTER-the-compensated-emit
   path, and a5b's observable (proof inverses before the first compensation
   on abort) cannot be asserted without one. The sweep is SEQUENCED with the
   py tier: land the a5a/a5b spec change together with the py runtime flip
   and the py golden/adapter update first, then flip each remaining tier
   against the new assertion. At no point are the five non-py backends built against the old
   a5; a tier that has not flipped yet is a pinned divergence in tck/spec.py
   (the existing `Divergence` mechanism), not a silently red or silently
   stale golden.
3. **Loop conformance per tier.** Each tier's Slice-2b landing demonstrates,
   against this doc: mixed-entry LIFO in both phases (on wasm, over
   activation-registered entries only; see the per-tier obligations under
   the bound rule), continue-and-record on
   a Phase-1 failure (both severities), discharge of transactional and
   compensation entries on clean unload (bracket still runs), the
   between-compensation deadline check with skipped-not-silent records, the
   WAL descriptor + discharge records round-tripping through `revl recover`,
   and the residue envelope byte-shape above.
4. **Migration sweep before the behavior flip** (247 open question 2): the
   corpus check that no existing program relies on a compensation firing on a
   clean unload, done once, before the first tier flips.

## Open questions (left deliberately)

1. **Phase-2 budget defaults.** The check points, the records, and the
   config surface are fixed here (`REVL_COMPENSATION_BUDGET_MS` /
   `REVL_COMPENSATION_PER_CALL_MS`, with provisional defaults 5000/1000 ms,
   see the bound section); only the final NUMBERS are open, for the first
   Slice-2b landing to propose and this doc to then pin.
2. **`bracket-fault` escalation surface.** This doc fixes the record and its
   contract-grade severity; whether a bracket-fault should ALSO mark the
   session/fiber in a way distinct from 246's prompt (e.g. refusing further
   auto-approval for the whole session rather than the one activation) is a
   246 policy question, flagged there.
3. **Go abandonment residue.** `outcome: unknown` is specced for the
   abandoned in-flight call; whether recover should later reconcile an
   unknown outcome (query the referent to learn whether the emission landed)
   is open and touches the `World` adapter contract.
4. **Everything already deferred above:** the `:back` firing policy, the 246
   spec, the 245 explicit commit, the item-309 typed idempotency key.
