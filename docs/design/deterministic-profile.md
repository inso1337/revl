# The `deterministic` audit profile (first slice)

Status: first slice shipped as `revl audit --profile deterministic FILE`.
This is not a commitment to a chain runtime, a verified wasm target or a
zero-knowledge target; those need this profile first and are later steps.

## What the profile checks

A component is in the deterministic profile when nothing reachable from it
reads an ambient source, so running it again on the same inputs gives the same
result. `revl audit --profile deterministic` reads the IR only
(`src/revl/deterministic.py`) and reports, per component:

- `ambient`: every host extern on the G8 boundary surface (`_boundary`), and
  every `every`/`after` timer step. Each is classified as `time`, `network`,
  `filesystem`, `randomness`, `environment` or `host`. The declared capability
  scope decides first (`net`, `http`, `socket`, `a2a` are network, `fs` is
  filesystem), then the extern name, then its host body text. Anything not
  recognised is `host`: `extern pure` is the author's claim about code the
  compiler cannot read, so it does not admit a host body. A first-class
  dispatch whose target cannot be named is `host` too.
- `unbounded`: every `while`/`for` loop and every recursion reachable from the
  component that `cardinality` cannot bound. A recursion counts as bounded only
  when `_certify_recursion` accepts it (a single-fn self-recursion whose fuel
  strictly decreases under a dominating base guard); the report carries the
  same reason `cardinality` gives.

The command exits 1 when any component has an ambient source and 0 otherwise.
Unbounded loops and recursions are reported, not refused, in this slice: the
step model below has to exist before a bound can be required.

Unordered iteration is not a separate source today: map iteration in revl is
the host map's insertion order on every tier, and any host-level unordered
source is reached through an extern, which the profile already lists.

Without `--profile` the audit and every compile are unchanged; the profile
cannot be combined with `--policy`, `--diff`, `--wal`, `--deploy-map` or
`--spec-results`.

## What a step model would count on the wasm tier

Nothing below is built. It is the note the proposal asks for before metering.

1. **Unit.** One step is one executed wasm instruction of the guest, the unit
   the runner's `fuel` argument (`backends/wasm/canonical.py`) already counts.
   Counting source-level operations instead would need a second, tier-specific
   cost table and would not agree with what the runner can enforce.
2. **Host imports.** A host import call costs a fixed number of steps plus a
   per-byte charge on the arguments and result copied across the boundary. The
   host's own work is not counted: in the profile only the structural imports
   (`coeffect:revl:wal`, provider routes between profile components) remain,
   and those must be priced by the runtime, not by the guest.
3. **Static bound.** A component's bound is the sum over its straight-line
   code, times the certified iteration count of each recursion `cardinality`
   bounds. Any loop or uncertified recursion makes the static bound absent; a
   caller then supplies a metered budget and a run that exhausts it fails with
   no partial effects (the activation is revertible by construction, since the
   profile admits no crossing).
4. **Same result.** Two runs agree when they agree on inputs, on the step
   budget and on the outcome of exhausting it. Wasm floating-point NaN bit
   patterns are the one known nondeterminism inside the guest; the model must
   either canonicalise NaNs or exclude `Float` from the profile before results
   are compared across engines.

## Later steps

- Refuse, rather than report, an unbounded loop or recursion once the step
  model has a metered fallback.
- Lower a profile component to wasm with the step meter wired in.
