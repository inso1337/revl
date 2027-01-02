# Item 118: unwinding a committed ssh host (design note)

## The problem

A multi-host `revl deploy` that fails COMMIT on a later participant must unwind
every participant that already committed. Local participants (`via = local`,
`via = container`) already answer ABORT over their stdio control channel and run
their own newest-first teardown. A `RemoteParticipant` (`via = ssh`) could not:
the runner protocol carried PREPARE and COMMIT only, so `RemoteParticipant.abort`
raised `Unreachable` and every committed ssh host was reported `unresolved`,
even when it was reachable and had nothing left to undo.

## Candidates

1. **ABORT over the runner protocol.** The conductor sends an abort-request on
   the same `send` contract as PREPARE and COMMIT; the far `revl deploy-admit`
   runs its own teardown and answers with a signed settlement.
2. **Settle from the host's WAL on next contact.** The host keeps its committed
   state and, the next time the conductor reaches it, settles by the
   record-present rule `settle_stranded` uses against the durable decision.

## Choice: candidate 1

* It needs no new state on the far host. The runner transport spawns one
  `revl deploy-admit` per exchange (`StdioRunnerTransport._exchange`), and the
  runner's COMMIT is a signed load-time measurement of the staged bytes; it
  loads nothing that outlives the exchange and writes no WAL. Candidate 2 would
  first need a host-side WAL and a host-side copy of the decision record, which
  is the replicated-WAL work this issue keeps out of scope.
* It reuses the conductor's existing ABORT path unchanged. `run_deploy` already
  writes `federation-abort-decided` before any ABORT goes out, sends ABORT in
  reverse commit order and maps `Unreachable` to `unresolved`. Only the
  participant's `abort` and the runner's dispatch change.
* It keeps the verdict honest. The host answers with an `ABORTED` receipt in the
  same receipt envelope as ACCEPT and COMMITTED, MAC'd with its own key and
  bound to the conductor's challenge (`serve_abort_request`). The conductor
  (`request_abort`) reports `rolled-back-clean` only for a receipt that echoes
  the challenge, carries the `abort-unload` phase and verifies against the
  host's key. A transport failure, an unreadable or unsigned reply, or a REFUSE
  raises `Unreachable`, so the host stays `unresolved`, never `rolled-back`.

## Limits

* The settlement is the host's signed statement, attributable but not
  independently checked, the same trust boundary as the COMMIT receipt (§4.2).
* The staged bundle stays on the far host; staging is not activation and is not
  part of the unwind.
* When a runner grows state that outlives its exchange (a long-lived loaded
  slice), `serve_abort_request` must run that slice's own teardown and report its
  residue instead of a constant clean settlement; candidate 2 then becomes the
  path for a host the conductor could not reach.
* A replicated WAL, a quorum-durable decision and a partition-safe coordinator
  remain out of scope.
