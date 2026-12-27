# Kernel class: pinned, import-free wasm kernels for hot pure functions

## Problem

Hot pure functions (parsing, hashing, scoring, policy evaluation) run on the
same tiers as everything else. `extern pure fn` (DESIGN.md §3.6) is the place
for host code that does no effect, but it is a claim by the author. The
compiler does not check that the host body is pure, deterministic or
memory-bounded.

Constraint: an extern is an unverifiable claim unless it is sandboxed or
hash-pinned. A kernel is both.

## The kernel class

A kernel is a pure function whose implementation is a pinned wasm core module
that runs under the restricted profile below. It is the one shape of the
`extern pure fn` claim that can be checked before any of its bytes run.
Compiling all of revl to native code is not proposed: it would need the
runtime, ABI, effect log, recovery, hot-swap and sandboxing that capability
enforcement relies on, and it would weaken that enforcement.

The loader is `src/revl/wasm_kernel.py` (`load_kernel`,
`instantiate_kernel`). Only a `Kernel` value returned by `load_kernel` is
meant to be run.

## Pin format

The pin reuses the `body_files` shape the IR already records for a spliced
host body (item 396, `docs/design/396-host-code-file-reference.md`):

```json
{"path": "score.wasm", "sha256": "<64 lowercase hex>", "memory_max_bytes": 131072}
```

- `path`: the artifact, as `body_files` records it.
- `sha256`: the sha256 of the exact artifact bytes.
- `memory_max_bytes`: the linear-memory ceiling, a positive whole number of
  64 KiB wasm pages.

A malformed pin (not 64 lowercase hex digits, a ceiling that is not a
positive multiple of a page) is refused when it is built (`KernelPin`).

## The restricted profile

| property | how it is enforced |
|---|---|
| no effects, no secrets, no network, no dynamic loading, no clock | the import section must be empty; the instance is linked with nothing |
| bounded memory | every memory declares a maximum within the pin; the store carries the same ceiling, so `memory.grow` past it returns -1 and the memory stays its size, and an access past it traps |
| bounded tables | every table declares a maximum |
| bounded work | the store runs with fuel (`DEFAULT_KERNEL_FUEL`) |
| deterministic | NaN canonicalization is on; shared (threads) memory is refused |

An import of any kind (function, memory, table, global, tag) is refused,
whatever module it names: a kernel's reach is its own module and nothing else.

## Refusals

Each refusal is a `KernelRefused` with a stable `reason` code
(`REFUSAL_REASONS`):

| reason | refused when |
|---|---|
| `hash` | the bytes' sha256 differs from the pin. Checked FIRST, so an unreviewed artifact is never parsed |
| `format` | the bytes are not a wasm core module, or are truncated or malformed |
| `import` | the import section declares any import |
| `memory-unbounded` | a memory declares no maximum |
| `memory-over` | a memory's declared maximum exceeds the pinned ceiling |
| `memory-shape` | a memory is shared (threads) or 64-bit |
| `table-unbounded` | a table declares no maximum |

## Producer

Rust compiled to `wasm32-unknown-unknown` with no imports is the practical
producer. No dependency on a young third-party toolchain is taken: the loader
reads the bytes itself and runs them on the wasmtime the wasm tier already
pins.

## Decision: a restricted native (LLVM) profile stays closed

A restricted LLVM profile (a pure subset, no raw pointers, no unchecked
extern) is opened only if the call-overhead benchmark shows a 5x to 10x gain
after call overhead; under 20% it is not pursued (`bench/README.md`).

The numbers it rests on:

- `bench/results/cross-tier-kernels.md` (issue #2709): the wasm tier's
  emitted code runs at a median 18.3x the handwritten native Rust floor
  (range 1.3x to 117.5x) across seven kernel shapes. Most of that gap is
  emitter cost (the table itself names a quadratic string scan as an emitter
  defect), not a property of native code: a kernel handwritten in Rust and
  compiled to wasm closes it without a native tier.
- `bench/results/extern-call-cost.md`: a pure extern call costs 17 ns over
  its body on the Python tier, so the crossing itself is cheap.

No committed run compares native code against Rust compiled to a wasm
kernel, which is the comparison this decision needs. Until one shows a 5x to
10x gain for native over a wasm kernel after call overhead, the native
profile is not built. Recorded as: **closed, pending that measurement**.

## What this does not do

- It does not wire kernels into the `extern` surface syntax or the emitters;
  the loader is the enforcement seam a later surface change calls.
- It does not prove the kernel's function is correct, only that it is the
  reviewed artifact and can reach nothing outside its sandbox.
