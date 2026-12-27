# Design: a verifier role for the pool, and a combine step that takes only approved outputs

Status: first slice. `src/revl/pool_verify.py`, with an optional `verify_key_ids` authority set in the pool charter.

Read first: [567-pool-dispatch.md](567-pool-dispatch.md) (the task envelope, the channel, the ledger) and [566-pool-execution-receipts.md](566-pool-execution-receipts.md) (what a receipt and its attestation prove).

## What was missing

A pool peer runs work and returns a signed receipt; an attestor signs the receipt digest. Both say WHO ran WHAT under WHICH authority. Neither says the result is right: a receipt over a wrong answer verifies perfectly. Nothing in the pool handed a result to an independent checker before it was used, and nothing refused to use a result nobody checked.

## Three roles, three keys

- **worker**: signs the execution receipt. It may not verify its own claim.
- **attestor**: signs the attestation over the receipt digest. Attesting that a receipt is authentic is not checking its claim, so an attesting key may not also verify.
- **verifier**: signs a claim verdict. It may not be the worker whose claim it checks, nor an attestor.

The verifier's authority is a separate charter key set, `verify_key_ids`, for the reason `admit_key_ids`, `revoke_key_ids` and `attest_key_ids` are separate: one compromised key must not be able to both produce and approve a result. A verdict signed by a key outside `verify_key_ids`, by the worker that made the claim, or by a key that is also an attesting key is refused. `verify_key_ids` is written into the charter body only when it is non-empty, so every charter signed before this change keeps its digest and every join that pinned it stays valid.

## What a verifier may check, and what it may not

A verifier checks only claims it can decide MECHANICALLY, by recomputation, with no judgement:

1. **digest**: the output's bytes (or canonical JSON) hash to the sha256 the claim names.
2. **schema**: a structured output matches a declared schema: an object with named required members, each of a named JSON type, and no other members.
3. **recompute**: the output equals what a named, registered, pure and idempotent function returns on the inputs the claim carries. The verifier runs the function itself, taken from its own registry and never from the claim.

Not covered, and refused rather than implied:

- **Free text** (research summaries, explanations, prose answers). Whether a summary is faithful is a judgement, not a recomputation. A claim of any other kind is refused on `claim-kind`; there is no best-effort kind.
- **Claims about effects** outside the output (a file written, a request made). The verifier sees the output and the evidence, not the world.
- **Non-deterministic results** (sampling, wall-clock time, randomness). A function the verifier cannot re-run to the same value cannot back a verdict.

## The worker brief

A worker is told exactly three things: `task` (what to do), `budget` (non-negative integer allowances) and `capability` (one scoped capability in the `cap_order` grammar, such as a `net.fetch` narrowed to one host). `build_brief` refuses any other member, an unparseable capability, and a capability or budget wider than the member's grant (`peer_authority.grant_widenings`, the same no-widening rule a delegation obeys). Secrets, credentials and unrelated context have no member to travel in.

## The order of operations

    worker output + claim -> verifier re-derives -> signed verdict
                          -> combine checks the verdict -> combine_fn(approved only)

`combine` calls the caller's combine function with approved outputs ONLY. An output with no verdict, a rejected verdict, a verdict whose signature or signer is refused, or a verdict bound to another task, claim or output digest never reaches it; each is returned in `refused` with its named link.

## What this does not close

- The verifier runs in-process with the operator here. Sending a verification task to a verifier PEER over the pool channel is the next slice; the verdict is already the signed, portable record that crossing needs.
- Free-text claims stay outside this design by decision, not by omission.
