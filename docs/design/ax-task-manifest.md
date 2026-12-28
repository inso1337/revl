# Design: an experimental `revl emit --target ax` task manifest

Status: EXPERIMENTAL. `revl emit --target ax --experimental` (`src/revl/ax_manifest.py`) prints a Workspace and a Task for the pinned AX schema, with the authority record below carried as `.revl/authority.json` in the Workspace's `spec.files` (see Open question for why there). Without `--experimental` the target is refused; with it, a notice on stderr says the target follows an alpha schema. Tests: `tests/test_ax_manifest.py`.

## What the target is, and what it is not

AX (google/ax) runs agent tasks, each in its own sandbox. `examples/ax/` shows revl as the task's MCP gate. Its `ax.yaml` is hand-written against google/ax commit `9edb7b1b0ca55f71670da02674b5cd6adeb49b7e`, and AX is alpha. The target would generate the part of that description revl knows: the composition's authority and recovery.

revl must not become a scheduler. The manifest describes what the composition may reach, what it holds, and what `revl recover` can undo. It says nothing about placement, resources, replicas, retries or timing: those stay with AX. The target is pinned to the same AX commit as the example and is removed or updated when that schema changes. Every run prints a notice that the target follows an alpha schema.

## Field map

Each manifest field, the revl function that fills it, and what it reads. A field marked NO SOURCE has no function in the tree today.

- composition hash: `revl.attest.canonical_hash(ir)` (src/revl/attest.py:269). SHA-256 over the canonical bytes of the path-normalized IR, the same value `revl attest` binds a verdict to and `--verify` recomputes.

- capability set: `revl.audit_diff.audit_report(ir)` (src/revl/audit_diff.py:76), its `boundary` map, which is `revl.boundary._boundary(ir)` (src/revl/boundary.py:92). Per component, the tokens are read the way the policy gate reads them: `revl.policy.component_reach(audit, name)` (src/revl/policy.py), emission capabilities plus each reached extern's declared scope or, for an unscoped extern, its name. A `*` (unscoped emission or first-class dispatch) is carried through verbatim and never narrowed. This is the same set `revl audit --json` prints.

- secret flow: the names and capabilities come from `revl.audit_diff._secrets_table(ir)` (src/revl/audit_diff.py:241), name and capability only, never a value. Which crossings may carry each secret comes from the per-extern `secrets` list that lowering stamps on each bound extern (src/revl/lower.py, the pass documented at line 6507). Absent when the composition binds no secret, following the audit's conditional-presence rule.

- declared budgets: PARTIAL SOURCE. Budgets are ceiling parameters on declared capabilities (`emission[net(calls=1)]`). `revl.cap_order.split_ceilings(parse_stored_cap(token))` (src/revl/cap_order.py:353) splits one token into its resource cone and its ceiling map, and `revl.lower._declares_calls_ceiling` (src/revl/lower.py) walks the service methods with it, but returns only a bool. No function returns the collected ceilings per capability: the emitter would fold `split_ceilings` over every service-method and extern capability in the IR. The proved crossing counts the ceilings are checked against are `revl.cardinality.cardinality(ir)` (src/revl/cardinality.py:640), the audit's `cardinality` key.

- recovery surface: `revl.audit_diff._recovery_surface(ir)` (src/revl/audit_diff.py:497), the audit's `recovery_surface` key: every inverse, owed (deferred) emission and compensation, each with its idempotency register. The replay class each entry gets is the one `revl audit --recovery` prints (`_recovery_audit_view`, src/revl/cli/audit.py:599). An emission with no inverse is NOT in this list: recovery can only name it as residue, and the manifest must say so rather than imply it is undoable.

- receipt key: `revl.action_receipt.key_id(key)` (src/revl/action_receipt.py:277), the non-secret fingerprint `revl.attest.key_id` also records, over the key `revl.action_receipt.resolve_keys` (src/revl/action_receipt.py:1098) finds in `--key`, `REVL_RECEIPT_KEY_FILE` or `REVL_RECEIPT_KEY`. Only the fingerprint is ever written. With no key configured the field is absent, not invented.

- policy digest: NO SOURCE. `revl.policy.load_policy` (src/revl/policy.py:2205) parses a policy file but nothing digests it; the `policy_digest` fields in `pool_dispatch` and `model_evidence` are a pool charter's digest and a model-evidence record's, not a `revl audit --policy` file's. A source would be a SHA-256 over the canonical bytes of the parsed policy (as `revl.action_receipt.digest` does for any value), added beside `load_policy`. Until then the field is absent, or taken from the operator as an opaque value.

- AX placement of these fields: NO SOURCE in this repository. See below.

## Open question: where the fields go in AX's schema

AX's kinds (`Workspace`, `Task`, `ax.io/v1alpha1`) are protobuf messages decoded strictly through protojson, which rejects an unknown field; `examples/ax/validate.sh` relies on that and its control test proves it. None of the fields above is an AX field. A generated manifest that `validate.sh` accepts therefore needs a place in the pinned schema that carries free-form data, such as metadata annotations or labels, or a file under the Workspace's `spec.files`. Which of these exists at the pinned commit can only be read from `pkg/apis/v1alpha1/ax.proto` there; nothing in this repository records it (the README lists `metadata.name` and `metadata.atespace` only). A guessed field would fail the strict decoder or, worse, be carried where AX's own runner never reads it.

The emitter therefore uses the one place the example already proves: `spec.files`, which `examples/ax/ax.yaml` uses and `validate.sh` already round-trips through the controller-to-runner handoff. The record is written as `.revl/authority.json` inside the Workspace, and AX carries it without interpreting it. The composition's own `.rvl` files travel the same way, and the one MCP server is `revl mcp serve --provider <file>` over stdio, as in the example. If a later AX commit adds a typed field for any of this, the target moves to it then.

## Checking

`revl emit --target ax` output is checked with AX's own decoder by `examples/ax/validate.sh`. That script reads `examples/ax/ax.yaml` at a fixed path and asserts the example's own servers, so it needs an `AX_MANIFEST` override to check a generated document. It needs Go and network access and does not run in the pytest suite.
