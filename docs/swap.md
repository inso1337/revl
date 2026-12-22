# swap: verified live migration across tiers

**Status:** implemented (2026-08-23) · companion to
[interop-bridge.md](interop-bridge.md) and [service-compat.md](service-compat.md)

`swap` is **not a `revl` subcommand**. It is a verb of the REPL that
`revl run --placement` drops you into once every process is up:

```
revl run app.rvl --placement topology.toml
swap> swap <component> --to <backend>
swap> :keys
swap> :q
```

Typing `revl swap` at a shell is an invalid choice. The same verbs can be piped
in on stdin instead of typed, which is how the exit test drives it (see
"Scripted (non-interactive) swaps" below). Source: `swap_repl` in
`src/revl/placement.py`.

Placement (`revl run --placement`) brought the six runtime tiers into one
lifecycle: a component provided in one process, on one tier, consumed in
another, over the canonical wire encoding. That made tier membership something
you can change *while the composition runs*. `revl swap` is that operation:

    swap <component> --to <backend>

It moves one running component to another tier — re-hosting its provider in a
fresh process on the target backend — without stopping the composition and
without a gap in the service it provides. Consumers keep calling across the
cutover.

## What it does, in four steps

1. **Boot** the candidate provider in its own process on the target tier
   (`--to py|node|rust|java|go`), serving the swapped component's keys on a new
   socket. Same source, re-placed; the candidate already speaks the protocol
   because the wire encoding is canonical across tiers.
2. **Admit** it against the *running* manifest ([admission gate](service-compat.md)):
   the candidate is recompiled with `manifest=<running>, replacing=<component>`,
   so every running consumer's call site is re-checked against the candidate's
   interface, and the swapped service must be **transport-safe** (async,
   value-typed) — a tier swap re-points it across a process seam, and only a
   transport-safe service crosses cleanly (interop-bridge.md §4). If admission
   fails, the swap **refuses** with the guarantee-naming diagnostic and the
   running composition is untouched — nothing was re-pointed, no blip.
3. **Re-point** each consumer's proxy from the old provider's socket to the
   new one. This is the one genuinely new mechanism (below).
4. **Drain and tear down** the old provider, LIFO, and prove no residue: the
   old process disposes consumers-before-providers and prints a per-process
   residue proof (`[name] residue no residue | ...`) before it exits.

Swap back at any time by swapping the same component `--to` its original tier.

## What the successor's spec carries

The successor is a new placement process, so it gets a new spec rather than a
copy of the predecessor's. The rule for what goes in it:

> **A spec key that carries a security property must either be carried across
> the swap, or the swap must refuse.**

A swap is ordinary use, not an edge case. A property that holds at boot and
stops holding at the first swap is not a property, and the failure is silent:
the swap reports success either way. Both halves of the rule are in use today.

*Carried.* The successor's spec is key-for-key the per-process boot spec, built
for the one component the successor hosts:

- the **correlation guard** (`serve.correlation`), so the seam stays guarded
  after the cutover rather than admitting anybody. Carried only onto a tier
  that can run the guard, which is the same rule the boot path applies;
- the **host-module pins** (`refs`, `refRoot`, `stdlibRefRoot`), so the node
  runner's `@ts ref` deploy-contract hash check still runs before the
  successor imports any host code. The pins are scoped to the successor's own
  slice and read off the running composition's IR, which is the same document
  the successor's tier artifact is emitted from, so they describe the bytes the
  process is about to load;
- the **operator E-Stop latch** (`estopLatch`), so the button that armed the
  predecessor still halts the successor. A composition that were haltable only
  until its first swap would not be haltable: an operator would press the
  button, read a report, and still have a live process running. Carried only
  onto a tier that has an E-Stop seam, the same rule the boot path applies —
  a successor on a seamless tier is not silently un-haltable, it simply joins
  the population the conductor SIGKILLs outright and the halt report names as
  residue UNKNOWN, exactly as it would had the placement booted it there;
- the **§46 intra-process dependency edges** (`depends`), computed for the
  successor's component set;
- the **model provider configuration** (`providers`), when the predecessor
  served model keys in-process under `revl run --placement --providers`. The
  boot path builds no proxy for such a key, so without it nothing would serve
  the key after the cutover. Carried only onto the py tier, the one tier that
  binds a model host, the same rule the boot path applies.

*Refused instead.* Where carrying a key correctly is not possible, the swap
refuses up front and leaves the running composition untouched. A **sandboxed
component** is the standing example: moving it across an isolation boundary
changes the running system's security posture, so `revl swap` names the gap and
declines (item 411) rather than booting a successor whose sandbox envelope it
would have to invent.
A component whose process loads a **managed model role** (one revl loads and
unloads itself, docs/model-providers.md) is refused too. A provision belongs to
one process, so the successor would load the member and the predecessor's
teardown would then unload it from under the successor. Restart the placement
to move such a component.

One key is neither carried nor refused, and that is deliberate: `probe`. A
process runs the probes its own `[processes.<name>]` entry declares, and the
successor is a synthesized process the placement file does not name, so its
probe list is empty by the same rule the boot path applies. Probes are one-shot
boot smoke calls that invoke real service methods; re-firing the predecessor's
on a cutover would perform operator-authored side effects at a moment no
operator asked for, and the swap already carries its own verification (the
admission gate, the repoint acknowledgement, and the drain plus residue proof).

`tests/test_swap_ref_pins.py` holds the guard for the rule: it reads both spec
literals out of `src/revl/placement.py` and fails when a key exists in one and
not the other, so the next key added to the per-process spec cannot go missing
from the successor.

## The re-point: reconnect-to-successor, not withdraw

The per-proxy monitor thread (`backends/python/bridge.py`, `_Client.watch`)
already knew one thing: when the provider process dies, its idle monitor
connection hits EOF, and the proxy **withdraws** — disposes its own fiber, the
provision is withdrawn, dependents deactivate with ordered teardown (R2/R3).
That is the right behaviour for an *unplanned* death.

A swap is a *planned* cutover, and it must not read as a death.
`_Client.repoint(new_socket)` teaches the same client to carry the seam to a
**successor** instead:

- it dials the successor **before** taking any lock, so a successor that never
  came up raises there and leaves the live seam untouched (the swap refuses);
- it swaps the RPC and monitor connections over **under a lock** that any
  in-flight call already holds — so a call mid-flight at cutover **drains**
  against the old provider first, then subsequent calls go to the successor;
- it bumps a **generation** counter. Each monitor thread is bound to the
  generation it started on. When the old provider is then torn down, its
  monitor connection's EOF is recognised as the expected end of a *superseded*
  generation and does **not** fire the withdrawal. The current generation's
  monitor still withdraws on a real death — the unplanned path is unchanged.

So: unplanned death still withdraws; a planned cutover re-points. That
distinction is the whole point of the item.

## Drain semantics (v1)

In-flight calls at cutover are **drained against the old provider (v1)**: the
client lock serialises an in-flight call ahead of the re-point, so it completes
against the old provider before the switch. A **mid-stream handoff** — moving a
call that is already in flight onto the successor — is a later refinement, not
part of this pass.

## Scope (v1)

- The swapped component must be **alone in its process** (its process is the
  provider being replaced). A component sharing a process with others is
  refused with a diagnostic; split it into its own placement process first.
- The swapped component's process must **not be a network provider**. A process
  that declares `[processes.<p>].address` serves its seam over TCP + mutual TLS
  (`docs/network-placement.md`), and that address is part of the placement
  contract consumers on other machines hold — an item-56 network consumer in
  another process, or an item-151 `[remotes]` consumer in a wholly separate
  composition. The conductor cannot enumerate those consumers, let alone
  re-point them, and the successor is booted on a fresh local Unix socket, so a
  swap here would cut every remote caller off the seam while reporting success.
  It is refused with a diagnostic naming the process and its endpoint. To
  re-tier a network provider, bring the composition down and re-place it with
  `[processes.<p>] backend = "<tier>"`, which keeps the address (and its TLS
  material) declared in one place. Serving the successor on the *same* endpoint
  is a real feature — an address handover, with the cert material carried across
  and a story for the window where both processes bind the port — not a gap this
  pass papers over with a fresh socket.
- The swap is driven as a **command inside the running `revl run --placement`
  session** (a `swap>` prompt interactively, or a script on stdin — see
  "Scripted swaps" below), not a separate `revl swap` OS process. Re-pointing a
  live proxy mutates in-memory client state inside the already-running consumer
  process; the conductor already owns every child's control channel (its stdin),
  so the operation lives where that ownership lives. A fresh CLI process would
  have no handle on the running seam and would need a whole separate control
  plane to reach it.

## Undo records and the cost of a swap

A swap disposes the predecessor's frame, which walks every undo record the
frame holds, so the cost grows with the number of records. A provide method that
writes a host `Map` keeps one record per distinct key, not one per call, on the
python and typescript tiers (`docs/replay.md` section 4.6 states which writes
qualify), so a component called every frame over a fixed set of keys costs the same to
swap after ten minutes as after one tick. A key that varies per call, or a
computed key, still holds one record per call.

## Scripted (non-interactive) swaps

The `swap>` prompt is for a human at a terminal. The same commands can be driven
from a **script**: when `revl run --placement` finds its stdin is not a tty, it
reads the swap script from stdin — one `swap <component> --to <backend>`,
`:keys`, or `:q` per line — through the same dispatch the prompt uses, and EOF
(a closed pipe, `< /dev/null`, or the last line) tears the placement down. That
is the same stdin-closed contract single-process `revl run` already follows, and
it is what lets the live migration run as a repeatable exit test rather than only
a hand-driven demo. Nothing about the swap itself changes: admission, re-point,
drain, and the no-residue proof are identical to the interactive path.

    printf 'swap MemCache --to py\n:q\n' \
      | revl run demo/live_systems/app.rvl --placement demo/live_systems/split.toml

## Running the live-systems demo (v3.0 gate E3)

The live-systems story — cross-tier live migration (`swap`), the runtime causal
oracle (`revl why`, [why-runtime.md](why-runtime.md)), and plan/apply with a
derived rollback (`revl apply`, [apply.md](apply.md)) — runs end to end from a
clean checkout as one scripted command:

    # once, to install the cordis-py runtime the live stages need:
    sh backends/python/setup.sh

    # the demo (also available as `make demo`):
    backends/python/.venv/bin/python demo/live_systems/run_demo.py

It shells out to the real `revl` CLI for each stage and asserts the observable
outcome: the swap boots a successor on the target tier, re-points every consumer,
and drains the old provider with a no-residue proof; `revl why` names the
migration in the cause chain and its oracle reports the runtime tore the
composition down in exactly the compiler's predicted set and LIFO order; and
`revl apply` lands a planned change, then rolls a forced mid-plan failure back by
derived LIFO inverses with no residue. All run artifacts go to a throwaway temp
dir, so the demo depends on no developer-machine state and passes on a second
run as cleanly as the first. The composition it operates on lives beside the
runner in `demo/live_systems/` (`app.rvl`, `split.toml`, `candidate.rvl`). CI
runs the same gate in the conformance job; `pytest tests/test_e3_demo.py` runs
it wherever the cordis-py runtime is present and skips loudly where it is not.

This demo uses a **py-to-py** swap: both processes are py, so the whole live
migration exercises the boot / admit / re-point / drain / no-residue mechanism on
the cordis-py runtime alone (roadmap item 23 runs on py). Swapping to a different
tier (`--to node|rust|java|go`) is the same operation over the same seam; it
additionally needs that tier's toolchain, which the placement smoke covers.

## Deferred: shadow verification

The next layer on top of `swap` is **replay-based shadow verification**: record
the provided-service timeline against the old provider, re-drive it against the
candidate, and compare *before* cutover — so a candidate that would answer
differently is caught before any consumer sees it. The recorder that makes this
possible already exists ([replay.md](replay.md)); wiring it into the swap as a
pre-cutover gate is a separable follow-up. `swap` ships the cutover first.

## Same-process differential evidence

**The question** (issue #2277). A downstream merge gate usually takes as
evidence a named test that fails at base and passes at head, with a cold
compile and boot for each arm. Can one process instead run generation N, swap
to N+1 and run the same test again, and count that A/B as the evidence?

**The answer today: no.** A same-process A/B is not admissible evidence. Run
each arm in a fresh process. The reasons follow, so a downstream project can
check them against its own compositions.

### Which swap this is about

There are two swaps, and they differ on exactly this point.

- The placement swap this page describes moves one component into a *new
  process* and the old provider process prints its residue proof and exits.
  Nothing of the old provider stays in a process that keeps serving.
- The MCP verb `revl_swap` (`Session.swap` in `src/revl/mcp/session.py`)
  replaces the whole running generation *inside the same Python process*. This
  is the one a same-process A/B would use.

`Session.swap` runs `_plan_swap` (admission and every refusal that must come
before teardown, such as the lease-holding successor of issue #3584), then
`_cut_over`. `_cut_over` disposes the predecessor with
`driver._dispose_all(self.ir)`, re-points the same driver at the successor's
IR and loads it with `driver._load(ir, self._prepare_module(...))`. The emitted
module is fresh per generation; the process, the driver and the runtime module
are not.

Nothing between the dispose and the load checks what the predecessor left
behind. `unload` does: its answer carries `_teardown_report`
(`noResidue`, with the `registry`, `provisions`, `effects`, `listeners` and
host-resource checks). The swap answer does not carry that report.

### What the swap answer does cover

The swap answer carries `compensationResidue` (issue #3381), taken by
`_drain_driver_residue` after `_cut_over` returns. It lists the `NotReversed`
records of the frames disposed at this swap: an inverse that did not put its
key back, raised, or was not attempted. An empty list means no inverse that ran
at this swap failed or was skipped. It does not mean every inverse of the
disposed generation ran: inside a session the predecessor is disposed while its
session owner's verdict is still pending, so its transactional and compensation
inverses are escrowed (`_hold_for_session` in `backends/python/runtime.py`)
instead of run, and `_install_session_owner` carries that escrow and the
deferral queue into the successor's owner. Those inverses are state of
generation N that reaches N+1. The list also says nothing about state that no
`undo` declares.

### The channels, and which ones revl can enumerate

| Channel | Enumerated by revl today | Where |
|---|---|---|
| Declared inverses that ran at this swap | yes, on the swap answer | `compensationResidue` |
| Escrowed inverses and the deferral queue of the predecessor | no; carried into the successor's owner | `_install_session_owner` |
| Registry and reflect store (against empty), disposables and event hooks (against the boot baseline) | yes, but only at `unload`, not at swap | `_teardown_report` |
| Host resources paired open/close in the host trace | yes, but only at `unload`, not at swap | `_check_host_resources` |
| Process-global registers of the Python runtime | no; finite, so enumerable in principle | module-level state in `backends/python/runtime.py`, for example `_revl_grammars`, `_REALM_LABELS`, `_LIVE_INSTANCES`, `_observers`, `_revl_digest_nonce` |
| Driver-held runtime state | no | the driver object survives the swap, with its cordis `Context` (`driver.root`) and its ambient service objects |
| Threads and tasks a generation started | no | |
| `os.environ`, `sys.modules`, open file descriptors | no | |
| Host reach from a bare `@py` body (files, sockets, globals of other modules) | no, and not enumerable | |

The language can state that an undo exists, that teardown runs LIFO, and that
no declared inverse failed. It cannot yet state that the process after
generation N equals the process before N, and a test result in N+1 may depend
on any row marked "no" above. That is why the A/B is not admissible.

### What a downstream gate should do

- Keep the cold arm: each of base and head compiled and booted in its own
  process. Forking one process per arm is sound for the same reason, the
  operating system rather than the swap separating the arms, but only when the
  parent that forks has loaded no generation itself.
- Treat a same-process swap result as "not measured", never as a pass.
- Use `revl_swap` for what it is built for: changing a running system without a
  gap. Read `compensationResidue` on every swap answer, and call `unload` when a
  full residue report is needed.

### What would change the answer

Tracked in issue #2277: a proof obligation at the swap boundary, run inside
`_cut_over` after `_dispose_all` and before the successor loads, that checks
the rows above and refuses on any drift; then a differential test verb built on
it, on the Python tier only, that refuses rather than answer whenever a channel
cannot be checked. The refusal names planned for it are `RESIDUE_LEFT`,
`UNVERIFIED`, `HOST_RESOURCE_UNPAIRED`, `ESCROW_OPEN`, `TICKET_OPEN`,
`UNSCOPED_EXTERN`, `REGISTER_DRIFT`, `THREAD_LEFT`, `ENV_DRIFT`,
`FS_UNWITNESSED` and `TIER_UNSUPPORTED`. None of them is emitted by swap today. Until
that lands, this section's answer stands.
