# Which revl compiler is fastest

revl has one reference compiler (Python, `src/revl` and `backends/*/emit.py`)
and one self-hosted compiler (`selfhost/*.rvl`), which runs wherever revl
emits it. This page measures them side by side, per stage and end to end, so
the default compile path and the bootstrap seed tier are chosen on numbers.
The driver is `bench/compilers.rvl`.

## The answer

Measured 2026-12-22 with the driver as committed in 407198d2f (the run was
made from that tree before it was committed, so the report's `commit` line
reads its parent, 434df1295; the compiler is unchanged from 72070fec9), 5
interleaved runs per cell, at a host load
average of 9 to 55. Every table in this section is pasted from the driver's
report (`results.md`), not worked out by hand.

**The reference compiler is the fastest end to end on every input except
the smallest ones, and it is the only one whose output is the oracle.** The
other three:

- **Self-host on CPython (py):** correct, and 5 to 12 times slower. Its py
  output is byte-identical to the reference on all six inputs. It costs 0.47 to
  2.9 s of CPU per compile, against 0.07 to 0.24 s for the reference, and
  started 0.3 s slower before #4136 (see the notes below).
- **Self-host on node (ts):** 1 to 6 times slower than the reference, and its
  py output is not byte-identical on any input (#4113), so it does not count.
- **Self-host in rust:** starts in 3 ms against 475 ms for the reference.
  - Its front end grows much faster than linearly with input size, because
    the token list is copied on every call (#2907).
  - On the 17-line input a whole compile to rust takes 33 ms of CPU, 3.6
    times faster than the reference's 118 ms, and more again counting start.
  - On 31 to 210 lines it is 5 to 15 times slower than the reference.
  - On selfhost/lexer.rvl (877 lines) it takes 111 s against 0.25 s.
  - Its rust output matches the reference on 1 of the 5 inputs the reference
    emits to rust. The same 4 inputs differ on every tier, so that gap is in
    selfhost/emit_rust.rvl (#4092).
- **go, java, wasm:** not built (see Caveats).

By stage, the rust self-host is the fastest at `lex` (0.2 to 11 ms) and at
`emit_rust` (1 to 15 ms on the small and mid inputs, against 93 to 114 ms for
the reference). The reference is the fastest at `check` and `lower` on
everything past the smallest inputs.

For the rewrite: rust is the right seed tier for start time and for the
emitter, but not the default compile path until #2907 is fixed. Today the py
tier is the only self-host path that is both correct and fast enough on a
real source file.

### End to end

CPU less start, summed over the six workloads (ms). The reference refuses to
emit records.rvl to rust, so no compiler has an `e2e_rust` total.

| compiler | start cpu ms | e2e_py cpu less start, total ms | e2e_rust cpu less start, total ms | 
|---|---:|---:|---:|
| ref | 475.2 | 666.1 | - | 
| py | 769.9 | 5677.0 | 5339.0 | 
| ts | 728.1 | 2333.3 | 2357.4 | 
| rust | 2.6 | - | 114285.5 |

### CPU less start, per stage (median of 5, ms)

A configuration's start is the median CPU of its `none` runs. A stage's
number is its median CPU less that start, floored at 0, so the small inputs of
the reference and of the py tier often read 0. "failed" is a run with a
nonzero exit. The reference cannot emit records.rvl to rust.

| stage | compiler | arith | records | services_body | retention | model_store | selfhost_lexer |
|---|---|---:|---:|---:|---:|---:|---:|
| lex | ref | 10.5 | 0.0 | 2.0 | 0.0 | 52.0 | 23.0 |
| lex | py | 22.8 | 21.2 | 4.8 | 0.0 | 15.1 | 60.1 |
| lex | ts | 8.0 | 0.0 | 0.0 | 42.3 | 10.2 | 99.0 |
| lex | rust | 0.9 | 0.3 | 0.2 | 1.1 | 1.7 | 10.7 |
| check | ref | 0.0 | 17.4 | 0.0 | 3.1 | 12.6 | 127.7 |
| check | py | 42.3 | 22.4 | 0.0 | 46.6 | 44.5 | 986.2 |
| check | ts | 84.2 | 36.0 | 29.5 | 129.9 | 168.2 | 877.4 |
| check | rust | 224.0 | 20.1 | 14.3 | 784.2 | 509.7 | 45788.7 |
| lower | ref | 36.1 | 25.5 | 0.0 | 28.8 | 26.2 | 54.8 |
| lower | py | 69.9 | 2.7 | 0.0 | 62.0 | 55.8 | 904.9 |
| lower | ts | 158.0 | 36.7 | 14.0 | 79.0 | 103.2 | 472.0 |
| lower | rust | 328.7 | 25.7 | 17.5 | 1067.0 | 596.6 | 72011.8 |
| emit_py | ref | 129.1 | 80.5 | 57.9 | 82.6 | 58.4 | 116.3 |
| emit_py | py | 86.7 | 4.0 | 0.0 | 0.0 | 24.8 | 408.0 |
| emit_py | ts | 65.1 | 16.8 | 0.0 | 0.0 | 31.9 | 16.0 |
| emit_py | rust | - | - | - | - | - | - |
| emit_rust | ref | 114.2 | failed | 92.8 | 109.2 | 98.0 | 158.5 |
| emit_rust | py | 21.9 | 19.5 | 0.0 | 3.8 | 5.7 | 83.8 |
| emit_rust | ts | 8.5 | 0.0 | 16.4 | 78.4 | 6.0 | 90.0 |
| emit_rust | rust | 10.4 | 1.8 | 0.8 | 15.3 | 9.4 | 392.3 |
| e2e_py | ref | 103.7 | 71.6 | 69.7 | 98.9 | 86.8 | 235.3 |
| e2e_py | py | 564.0 | 472.4 | 470.9 | 612.0 | 669.1 | 2888.6 |
| e2e_py | ts | 153.9 | 77.8 | 69.7 | 249.5 | 373.3 | 1409.0 |
| e2e_py | rust | - | - | - | - | - | - |
| e2e_rust | ref | 121.4 | failed | 117.7 | 124.4 | 114.4 | 250.4 |
| e2e_rust | py | 564.0 | 496.0 | 478.4 | 604.7 | 609.6 | 2586.3 |
| e2e_rust | ts | 159.5 | 79.7 | 85.6 | 238.6 | 358.1 | 1436.0 |
| e2e_rust | rust | 578.2 | 47.5 | 32.8 | 1835.3 | 1168.6 | 110623.1 |

### Output identity against the reference

From the "output vs ref" column of the full table below.

| stage | py | ts | rust |
|---|---|---|---|
| lex (token count) | same on 6 | same on 6 | same on 6 |
| check (verdict) | same on 6 | same on 6 | same on 6 |
| lower (IR) | differs on 6 | differs on 6 | differs on 6 |
| emit_py | same on 6 | differs on 6 | - |
| emit_rust | same on 1 of 5 | same on 1 of 5 | same on 1 of 5 |
| e2e_py | same on 6 | differs on 6 | - |
| e2e_rust | same on 1 of 5 | same on 1 of 5 | same on 1 of 5 |

The self-host's IR leaves out keys that the reference's IR document carries,
so `lower` never equals the reference's bytes. The driver therefore also
compares `lower` across the self-host tiers:

| workload | compared | result |
|---|---|---|
| arith | ts vs py | same |
| arith | rust vs py | same |
| records | ts vs py | same |
| records | rust vs py | same |
| services_body | ts vs py | same |
| services_body | rust vs py | same |
| retention | ts vs py | same |
| retention | rust vs py | same |
| model_store | ts vs py | same |
| model_store | rust vs py | same |
| selfhost_lexer | ts vs py | same |
| selfhost_lexer | rust vs py | same |

## How to rerun

From the repository root, with node on PATH and cargo for the rust worker:

    REVL_BENCH=1 revl test bench/compilers.rvl

It builds every worker, runs every cell, prints the report and writes it to
`build/bench-compilers/results.md`. The numbers in this page came from:

    REVL_BENCH=1 REVL_BENCH_TIMEOUT=600 REVL_BENCH_REUSE=rust \
    REVL_BENCH_STAGES=none,lex,check,lower,emit_py,emit_rust,e2e_py,e2e_rust \
    revl test bench/compilers.rvl

`REVL_BENCH_REUSE=rust` took the rust worker an earlier run had built from
the same sources: its cargo build takes 20 minutes or more on a loaded host.
The py and ts workers were built in this run.

`REVL_BENCH_RUNS`, `REVL_BENCH_CONFIGS`, `REVL_BENCH_STAGES`,
`REVL_BENCH_TIMEOUT`, `REVL_BENCH_OUT` and `REVL_BENCH_REUSE` are described at
the top of `bench/compilers.rvl`. Without `REVL_BENCH=1` the file runs only its
unit tests, so it is safe in a test sweep.

## What is compared

| name | compiler | runs on |
|---|---|---|
| ref | the reference, `src/revl` + `backends/*/emit.py` | CPython |
| py | `bench/compilers/worker.rvl` (selfhost/compile.rvl and its stages) emitted to py | CPython |
| ts | the same worker emitted to ts | node (type stripping) |
| rust | `bench/compilers/worker_native.rvl` (lexer, lower, emit_rust) emitted to rust, `--release` | native |
| go, java, wasm | the native worker | not built, see below |

`selfhost/compile.rvl` emits to py and ts only
(`tools/selfhost_compile_matrix.json`), so the rust worker composes the stages
that do emit to rust: `lex_src`, `admit_src` and `lower_to_ir_at` from
`selfhost/lower.rvl`, and `emit_rust_src`. Its `e2e_rust` is `compile_to` for
the rust tier spelled out. It has no py or ts emitter (emit_py.rvl and
emit_ts.rvl do not emit to rust), so those cells are absent for rust.

Every worker is the same command line: `<worker> <stage> <input> <path>`, its
output on stdout. The stages:

| stage | input | output | identity check against ref |
|---|---|---|---|
| none | source | nothing | (the process start) |
| lex | source | token count | equal count |
| check | source | admission verdict, "" admits | equal verdict |
| lower | source | the IR as JSON | equal bytes, or equal as JSON |
| emit_py, emit_rust | the reference IR | target source | equal bytes |
| e2e_py, e2e_rust | source | target source | equal bytes |

The reference checks while it lowers, so its `check` and `lower` cells both do
the whole front end; its `check` is not a separate pass the self-host could
skip. `none` is the cost of starting that compiler: the interpreter and the
import of the compiler for ref and py, node and the module for ts, the binary
for rust. "less start" subtracts the configuration's median `none`.

Workloads, all single files (the self-host does not link a `use` of a module
with functions or types yet):

| name | file | lines | size |
|---|---|---:|---|
| arith | tests/fixtures/emit_py_corpus/arith.rvl | 31 | small |
| records | tests/fixtures/emit_py_corpus/records.rvl | 11 | small |
| services_body | tests/fixtures/emit_py_corpus/services_body.rvl | 17 | small |
| retention | tests/fixtures/emit_py_corpus/retention.rvl | 130 | mid |
| model_store | examples/model_store.rvl | 210 | mid |
| selfhost_lexer | selfhost/lexer.rvl | 877 | big |

## Method

- One process per run, timed by the driver: wall time with a monotonic clock,
  CPU time (user + system) and peak RSS from `wait4` rusage, and the host's
  1-minute load average just before the run.
- Interleaved: for each run, each workload, each stage, every configuration
  runs once before any runs again, so load drift falls on all of them alike.
- 5 runs per cell; the tables give the median, and the full table the wall
  min..max.
- The derived numbers are CPU: a configuration's start is the median CPU of
  its `none` runs over every workload, and a stage's cost is its median CPU
  less that start, floored at 0.
- A run over the timeout is killed and its cell is not run again.
- Output identity is judged on the first run, against the reference's output
  for the same cell. A fast compiler with a different output does not count.

## Caveats

- The host is shared. This run started at a load average of 9 to 55 (the
  driver records the load before every run). The derived numbers are CPU time
  because wall time spreads several times within a cell on a busy host. At a
  load of 300 or more the rust compile of selfhost/lexer.rvl ran for more than
  8 hours without finishing, in a run outside the driver (recorded on #2907:
  https://github.com/inso1337/revl/issues/2907#issuecomment-7950630180).
- The py worker's emitted module is imported by a small entry script, from a
  bytecode cache the build writes (#4136). The numbers on this page predate
  that: their py worker ran the module as the script, which CPython compiles
  from source on every start, and that compile was most of its start CPU.
- The ts worker is built with two edits to the emitted module: the local
  `public` in selfhost/compile.rvl is renamed (the ts emitter does not escape
  it, #4085), and the vitest import that test blocks bring is stubbed. Each
  edit has a bound on its match count, and the build fails when an edit
  matches nothing or more than its bound, so a change in the emitter cannot
  turn it into a silent no-op. The counts in this run are listed below.
- go, java and wasm are not measured: the reference does not emit the worker
  to them (go and java: the extern `sc_sha256` has no body for the tier, #4103;
  wasm: `json_parse` has none).
- Building the workers is not in the tables: py and ts take about 20 s to
  emit at a low load and minutes at a high one; rust takes 20 minutes or more
  of cargo.

The driver's own notes for this run:

- ts: built with edits to the emitted module: rename the local `public`, a reserved word in a module (#4085): 20 matches; stub the vitest import that test blocks bring: 1 matches
- rust: reused the worker built by an earlier run
- go: not measured. the reference does not emit the worker to go: EmitError: extern `sc_sha256` has no @go body — not portable to this backend (available: py, rs, ts)
- java: not measured. the reference does not emit the worker to java: EmitError: extern `sc_sha256` has no @java body — not portable to this backend (available: py, rs, ts)
- wasm: not measured. the reference does not emit the worker to wasm: EmitError: drive: extern `json_parse` has no @wasm body — not portable to this backend (available: go, py, rs, ts)

## Where the rust worker spends its time

A 60 s `sample` of the rust worker compiling selfhost/lexer.rvl to rust (taken
by hand with macOS `sample`; the attribution is on #2907, linked above): self
time is almost all malloc, free, `String::clone`, `Vec::to_vec` and dropping
`Token`, attributed to:

| share | function | source |
|---:|---|---|
| 24% | expr_at | selfhost/parser.rvl:1309 |
| 16% | p_stmts | selfhost/lower.rvl:2203 |
| 8% | sg_sub | selfhost/lower.rvl:23809 |
| 7% | sg_fbody | selfhost/lower.rvl:24204 |
| 6% | tot_expr | selfhost/lower.rvl:3269 |

Each takes `ts: List[Token]`, which the rust emitter passes by value as
`Vec<Token>` and clones on every call, so each expression parse copies the
whole token list. This is #2907; the profile and the suggested fix (borrow the
list as a slice, or share one list and pass an index) are on that issue.

## Full results

The driver's report, as written (its `commit` line is the parent of the tree it ran from, 407198d2f; see above):

```
machine: macOS-26.2-arm64-arm-64bit, 10 cpus, load average at start 9 12 55
python: Python 3.12.12
node: v26.7.0
rustc: rustc 1.85.1 (4eb161250 2025-03-15) (Homebrew)
commit: 434df1295
```

| stage | workload | compiler | wall ms (median) | wall min..max | cpu ms | cpu less start | peak RSS MB | vs ref (cpu less start) | output vs ref |
|---|---|---|---:|---|---:|---:|---:|---:|---|
| none | arith | ref | 475.9 | 395.6..520.4 | 470.9 | 0.0 | 79 | 1.0x | reference |
| none | arith | py | 781.1 | 665.4..848.2 | 769.9 | 0.0 | 451 | 1.6x | same |
| none | arith | ts | 561.2 | 460.2..600.0 | 726.6 | 0.0 | 245 | 1.5x | same |
| none | arith | rust | 5.9 | 5.3..6.3 | 2.5 | 0.0 | 1 | 0.0x | same |
| none | records | ref | 482.6 | 405.3..557.1 | 477.0 | 1.8 | 79 | 1.0x | reference |
| none | records | py | 776.0 | 660.8..846.6 | 771.6 | 1.7 | 451 | 1.6x | same |
| none | records | ts | 591.8 | 452.9..623.1 | 770.1 | 42.1 | 245 | 1.6x | same |
| none | records | rust | 6.0 | 5.4..6.7 | 2.6 | 0.1 | 1 | 0.0x | same |
| none | services_body | ref | 488.7 | 407.1..548.7 | 483.7 | 8.5 | 79 | 1.0x | reference |
| none | services_body | py | 763.2 | 670.2..834.9 | 758.3 | 0.0 | 451 | 1.6x | same |
| none | services_body | ts | 553.5 | 456.6..646.8 | 716.3 | 0.0 | 245 | 1.5x | same |
| none | services_body | rust | 5.7 | 5.2..7.2 | 2.4 | 0.0 | 1 | 0.0x | same |
| none | retention | ref | 473.7 | 388.5..585.5 | 469.2 | 0.0 | 81 | 1.0x | reference |
| none | retention | py | 763.3 | 661.9..915.0 | 759.4 | 0.0 | 451 | 1.6x | same |
| none | retention | ts | 565.3 | 455.0..681.9 | 730.8 | 2.7 | 246 | 1.6x | same |
| none | retention | rust | 5.9 | 5.1..9.1 | 2.6 | 0.0 | 1 | 0.0x | same |
| none | model_store | ref | 515.0 | 428.9..565.9 | 509.6 | 34.4 | 80 | 1.0x | reference |
| none | model_store | py | 830.6 | 711.5..920.2 | 821.9 | 52.1 | 450 | 1.6x | same |
| none | model_store | ts | 556.0 | 509.7..667.5 | 730.9 | 2.9 | 244 | 1.4x | same |
| none | model_store | rust | 5.8 | 5.4..6.5 | 2.6 | 0.0 | 1 | 0.0x | same |
| none | selfhost_lexer | ref | 499.5 | 392.6..617.0 | 493.6 | 18.4 | 81 | 1.0x | reference |
| none | selfhost_lexer | py | 814.3 | 672.0..978.9 | 808.6 | 38.8 | 451 | 1.6x | same |
| none | selfhost_lexer | ts | 601.4 | 453.0..695.5 | 789.5 | 61.5 | 245 | 1.6x | same |
| none | selfhost_lexer | rust | 6.1 | 5.3..6.9 | 2.6 | 0.1 | 1 | 0.0x | same |
| lex | arith | ref | 490.1 | 386.6..527.6 | 485.7 | 10.5 | 80 | 1.0x | reference |
| lex | arith | py | 799.9 | 711.3..869.0 | 792.7 | 22.8 | 451 | 2.2x | same |
| lex | arith | ts | 564.2 | 503.3..642.4 | 736.1 | 8.0 | 246 | 0.8x | same |
| lex | arith | rust | 6.8 | 6.2..7.4 | 3.4 | 0.9 | 2 | 0.1x | same |
| lex | records | ref | 469.8 | 390.1..541.6 | 465.5 | 0.0 | 82 | - | reference |
| lex | records | py | 799.8 | 672.1..854.5 | 791.1 | 21.2 | 451 | - | same |
| lex | records | ts | 563.7 | 512.4..594.0 | 726.7 | 0.0 | 244 | - | same |
| lex | records | rust | 6.3 | 5.7..6.7 | 2.9 | 0.3 | 1 | - | same |
| lex | services_body | ref | 481.5 | 403.1..573.8 | 477.3 | 2.0 | 80 | 1.0x | reference |
| lex | services_body | py | 782.5 | 668.9..894.4 | 774.6 | 4.8 | 451 | 2.3x | same |
| lex | services_body | ts | 558.2 | 457.5..635.5 | 722.7 | 0.0 | 245 | - | same |
| lex | services_body | rust | 6.1 | 5.2..6.4 | 2.8 | 0.2 | 1 | 0.1x | same |
| lex | retention | ref | 476.9 | 390.2..598.4 | 472.3 | 0.0 | 80 | - | reference |
| lex | retention | py | 769.5 | 694.3..910.5 | 763.6 | 0.0 | 451 | - | same |
| lex | retention | ts | 579.3 | 503.4..649.9 | 770.3 | 42.3 | 248 | - | same |
| lex | retention | rust | 6.9 | 6.5..9.3 | 3.7 | 1.1 | 2 | - | same |
| lex | model_store | ref | 533.4 | 422.3..575.4 | 527.2 | 52.0 | 80 | 1.0x | reference |
| lex | model_store | py | 796.1 | 720.7..933.2 | 784.9 | 15.1 | 451 | 0.3x | same |
| lex | model_store | ts | 560.7 | 510.1..683.9 | 738.3 | 10.2 | 251 | 0.2x | same |
| lex | model_store | rust | 7.6 | 6.6..8.5 | 4.3 | 1.7 | 2 | 0.0x | same |
| lex | selfhost_lexer | ref | 502.8 | 396.7..620.9 | 498.2 | 23.0 | 80 | 1.0x | reference |
| lex | selfhost_lexer | py | 837.9 | 684.2..1020.8 | 830.0 | 60.1 | 451 | 2.6x | same |
| lex | selfhost_lexer | ts | 616.6 | 471.5..747.8 | 827.1 | 99.0 | 264 | 4.3x | same |
| lex | selfhost_lexer | rust | 16.8 | 13.2..19.0 | 13.3 | 10.7 | 3 | 0.5x | same |
| check | arith | ref | 470.9 | 432.0..548.1 | 464.3 | 0.0 | 81 | - | reference |
| check | arith | py | 823.0 | 707.6..900.9 | 812.1 | 42.3 | 451 | - | same |
| check | arith | ts | 602.6 | 524.9..683.3 | 812.3 | 84.2 | 265 | - | same |
| check | arith | rust | 230.6 | 211.7..280.4 | 226.5 | 224.0 | 8 | - | same |
| check | records | ref | 498.6 | 398.3..537.2 | 492.7 | 17.4 | 81 | 1.0x | reference |
| check | records | py | 797.1 | 675.0..847.0 | 792.3 | 22.4 | 451 | 1.3x | same |
| check | records | ts | 586.4 | 516.4..641.8 | 764.1 | 36.0 | 254 | 2.1x | same |
| check | records | rust | 25.9 | 22.3..28.8 | 22.7 | 20.1 | 4 | 1.2x | same |
| check | services_body | ref | 478.0 | 415.5..548.9 | 474.0 | 0.0 | 81 | - | reference |
| check | services_body | py | 756.3 | 672.1..866.9 | 750.1 | 0.0 | 451 | - | same |
| check | services_body | ts | 586.5 | 488.6..669.0 | 757.5 | 29.5 | 248 | - | same |
| check | services_body | rust | 20.2 | 16.7..23.4 | 16.9 | 14.3 | 4 | - | same |
| check | retention | ref | 481.7 | 435.1..600.0 | 478.4 | 3.1 | 81 | 1.0x | reference |
| check | retention | py | 821.0 | 779.5..1015.1 | 816.5 | 46.6 | 451 | 14.9x | same |
| check | retention | ts | 631.2 | 570.0..779.5 | 858.0 | 129.9 | 267 | 41.4x | same |
| check | retention | rust | 790.8 | 708.0..977.6 | 786.8 | 784.2 | 10 | 250.1x | same |
| check | model_store | ref | 491.5 | 458.8..593.7 | 487.8 | 12.6 | 80 | 1.0x | reference |
| check | model_store | py | 820.3 | 774.5..1003.6 | 814.4 | 44.5 | 451 | 3.5x | same |
| check | model_store | ts | 638.5 | 588.3..727.0 | 896.2 | 168.2 | 266 | 13.4x | same |
| check | model_store | rust | 516.4 | 459.7..572.3 | 512.3 | 509.7 | 22 | 40.6x | same |
| check | selfhost_lexer | ref | 612.2 | 466.2..735.3 | 602.9 | 127.7 | 80 | 1.0x | reference |
| check | selfhost_lexer | py | 1764.1 | 1384.3..2183.4 | 1756.0 | 986.2 | 451 | 7.7x | same |
| check | selfhost_lexer | ts | 887.3 | 676.2..1139.0 | 1605.5 | 877.4 | 267 | 6.9x | same |
| check | selfhost_lexer | rust | 45855.7 | 41733.4..57427.2 | 45791.3 | 45788.7 | 126 | 358.6x | same |
| lower | arith | ref | 529.9 | 441.6..550.4 | 511.3 | 36.1 | 82 | 1.0x | reference |
| lower | arith | py | 856.7 | 743.7..900.9 | 839.8 | 69.9 | 451 | 1.9x | differs |
| lower | arith | ts | 654.4 | 560.3..688.9 | 886.1 | 158.0 | 263 | 4.4x | differs |
| lower | arith | rust | 338.8 | 298.3..378.9 | 331.2 | 328.7 | 7 | 9.1x | differs |
| lower | records | ref | 505.5 | 422.6..549.2 | 500.7 | 25.5 | 79 | 1.0x | reference |
| lower | records | py | 777.1 | 670.5..877.6 | 772.6 | 2.7 | 451 | 0.1x | differs |
| lower | records | ts | 585.7 | 477.3..635.7 | 764.7 | 36.7 | 252 | 1.4x | differs |
| lower | records | rust | 31.8 | 26.1..35.2 | 28.3 | 25.7 | 4 | 1.0x | differs |
| lower | services_body | ref | 468.8 | 403.4..549.0 | 464.0 | 0.0 | 79 | - | reference |
| lower | services_body | py | 759.9 | 665.2..860.1 | 749.7 | 0.0 | 451 | - | differs |
| lower | services_body | ts | 572.9 | 473.9..650.2 | 742.0 | 14.0 | 249 | - | differs |
| lower | services_body | rust | 23.4 | 19.4..25.6 | 20.0 | 17.5 | 3 | - | differs |
| lower | retention | ref | 509.1 | 441.6..602.5 | 504.0 | 28.8 | 81 | 1.0x | reference |
| lower | retention | py | 839.4 | 781.7..993.2 | 831.9 | 62.0 | 451 | 2.2x | differs |
| lower | retention | ts | 601.7 | 588.0..736.5 | 807.1 | 79.0 | 267 | 2.7x | differs |
| lower | retention | rust | 1073.7 | 905.9..1303.0 | 1069.6 | 1067.0 | 11 | 37.1x | differs |
| lower | model_store | ref | 507.5 | 453.2..556.9 | 501.5 | 26.2 | 81 | 1.0x | reference |
| lower | model_store | py | 831.7 | 760.8..930.1 | 825.7 | 55.8 | 451 | 2.1x | differs |
| lower | model_store | ts | 602.5 | 557.8..697.5 | 831.3 | 103.2 | 265 | 3.9x | differs |
| lower | model_store | rust | 603.5 | 564.7..707.1 | 599.2 | 596.6 | 21 | 22.7x | differs |
| lower | selfhost_lexer | ref | 534.7 | 505.6..730.6 | 530.0 | 54.8 | 81 | 1.0x | reference |
| lower | selfhost_lexer | py | 1685.7 | 1579.1..2109.4 | 1674.7 | 904.9 | 451 | 16.5x | differs |
| lower | selfhost_lexer | ts | 752.1 | 712.8..952.0 | 1200.0 | 472.0 | 269 | 8.6x | differs |
| lower | selfhost_lexer | rust | 72074.6 | 66365.9..80069.8 | 72014.3 | 72011.8 | 176 | 1314.8x | differs |
| emit_py | arith | ref | 617.6 | 552.6..630.4 | 604.4 | 129.1 | 82 | 1.0x | reference |
| emit_py | arith | py | 863.6 | 781.7..914.9 | 856.6 | 86.7 | 451 | 0.7x | same |
| emit_py | arith | ts | 610.9 | 544.6..640.9 | 793.2 | 65.1 | 245 | 0.5x | differs |
| emit_py | records | ref | 560.1 | 456.6..593.2 | 555.8 | 80.5 | 79 | 1.0x | reference |
| emit_py | records | py | 778.9 | 669.0..822.3 | 773.9 | 4.0 | 451 | 0.1x | same |
| emit_py | records | ts | 575.0 | 463.7..628.5 | 744.8 | 16.8 | 247 | 0.2x | differs |
| emit_py | services_body | ref | 536.3 | 454.3..621.9 | 533.1 | 57.9 | 80 | 1.0x | reference |
| emit_py | services_body | py | 767.8 | 674.4..859.0 | 761.4 | 0.0 | 451 | - | same |
| emit_py | services_body | ts | 552.7 | 466.8..667.8 | 724.3 | 0.0 | 246 | - | differs |
| emit_py | retention | ref | 562.7 | 459.8..680.2 | 557.8 | 82.6 | 80 | 1.0x | reference |
| emit_py | retention | py | 777.6 | 683.4..943.3 | 767.7 | 0.0 | 451 | - | same |
| emit_py | retention | ts | 553.1 | 493.7..635.6 | 716.0 | 0.0 | 244 | - | differs |
| emit_py | model_store | ref | 538.6 | 507.1..670.3 | 533.6 | 58.4 | 79 | 1.0x | reference |
| emit_py | model_store | py | 799.9 | 728.8..923.9 | 794.6 | 24.8 | 451 | 0.4x | same |
| emit_py | model_store | ts | 573.8 | 526.7..716.4 | 760.0 | 31.9 | 257 | 0.5x | differs |
| emit_py | selfhost_lexer | ref | 596.7 | 539.2..681.6 | 591.5 | 116.3 | 82 | 1.0x | reference |
| emit_py | selfhost_lexer | py | 1186.9 | 1054.8..1340.5 | 1177.8 | 408.0 | 451 | 3.5x | same |
| emit_py | selfhost_lexer | ts | 569.1 | 507.1..687.3 | 744.1 | 16.0 | 257 | 0.1x | differs |
| emit_rust | arith | ref | 596.6 | 568.0..659.7 | 589.4 | 114.2 | 80 | 1.0x | reference |
| emit_rust | arith | py | 795.7 | 686.1..878.9 | 791.8 | 21.9 | 450 | 0.2x | differs |
| emit_rust | arith | ts | 565.4 | 485.6..622.7 | 736.6 | 8.5 | 247 | 0.1x | differs |
| emit_rust | arith | rust | 16.2 | 14.0..18.0 | 12.9 | 10.4 | 3 | 0.1x | differs |
| emit_rust | records | ref | - (5 failed) | -..- | - | - | - | - | failed |
| emit_rust | records | py | 796.4 | 670.6..823.7 | 789.4 | 19.5 | 451 | - | differs |
| emit_rust | records | ts | 559.0 | 485.1..576.4 | 722.4 | 0.0 | 248 | - | differs |
| emit_rust | records | rust | 7.6 | 6.9..7.8 | 4.4 | 1.8 | 2 | - | differs |
| emit_rust | services_body | ref | 573.1 | 491.4..695.6 | 568.0 | 92.8 | 81 | 1.0x | reference |
| emit_rust | services_body | py | 766.1 | 660.0..911.3 | 762.1 | 0.0 | 451 | - | same |
| emit_rust | services_body | ts | 578.4 | 460.6..692.4 | 744.5 | 16.4 | 248 | 0.2x | same |
| emit_rust | services_body | rust | 6.5 | 5.9..7.2 | 3.3 | 0.8 | 2 | 0.0x | same |
| emit_rust | retention | ref | 589.5 | 499.9..658.6 | 584.4 | 109.2 | 80 | 1.0x | reference |
| emit_rust | retention | py | 779.1 | 676.1..902.6 | 773.7 | 3.8 | 452 | 0.0x | differs |
| emit_rust | retention | ts | 601.3 | 464.5..646.3 | 806.5 | 78.4 | 249 | 0.7x | differs |
| emit_rust | retention | rust | 21.3 | 17.7..23.5 | 17.9 | 15.3 | 3 | 0.1x | differs |
| emit_rust | model_store | ref | 578.6 | 576.1..701.4 | 573.2 | 98.0 | 83 | 1.0x | reference |
| emit_rust | model_store | py | 790.3 | 722.3..964.0 | 775.6 | 5.7 | 451 | 0.1x | differs |
| emit_rust | model_store | ts | 567.5 | 526.2..729.9 | 734.1 | 6.0 | 247 | 0.1x | differs |
| emit_rust | model_store | rust | 15.3 | 15.0..19.2 | 11.9 | 9.4 | 4 | 0.1x | differs |
| emit_rust | selfhost_lexer | ref | 639.3 | 581.3..744.5 | 633.8 | 158.5 | 79 | 1.0x | reference |
| emit_rust | selfhost_lexer | py | 864.9 | 796.3..1027.9 | 853.7 | 83.8 | 451 | 0.5x | differs |
| emit_rust | selfhost_lexer | ts | 601.4 | 547.2..715.4 | 818.1 | 90.0 | 266 | 0.6x | differs |
| emit_rust | selfhost_lexer | rust | 399.1 | 363.7..483.9 | 394.8 | 392.3 | 13 | 2.5x | differs |
| e2e_py | arith | ref | 583.4 | 498.2..654.8 | 579.0 | 103.7 | 81 | 1.0x | reference |
| e2e_py | arith | py | 1347.9 | 1220.7..1505.5 | 1333.9 | 564.0 | 479 | 5.4x | same |
| e2e_py | arith | ts | 643.5 | 568.6..724.7 | 882.0 | 153.9 | 268 | 1.5x | differs |
| e2e_py | records | ref | 552.2 | 462.3..590.2 | 546.9 | 71.6 | 80 | 1.0x | reference |
| e2e_py | records | py | 1250.8 | 1083.6..1331.2 | 1242.3 | 472.4 | 477 | 6.6x | same |
| e2e_py | records | ts | 614.3 | 523.5..675.4 | 805.9 | 77.8 | 262 | 1.1x | differs |
| e2e_py | services_body | ref | 553.2 | 460.2..669.1 | 544.9 | 69.7 | 80 | 1.0x | reference |
| e2e_py | services_body | py | 1260.1 | 1056.3..1531.7 | 1240.7 | 470.9 | 477 | 6.8x | same |
| e2e_py | services_body | ts | 612.4 | 543.5..745.9 | 797.8 | 69.7 | 259 | 1.0x | differs |
| e2e_py | retention | ref | 578.5 | 467.0..639.3 | 574.1 | 98.9 | 79 | 1.0x | reference |
| e2e_py | retention | py | 1387.4 | 1205.5..1571.6 | 1381.8 | 612.0 | 478 | 6.2x | same |
| e2e_py | retention | ts | 697.1 | 595.1..766.9 | 977.6 | 249.5 | 267 | 2.5x | differs |
| e2e_py | model_store | ref | 566.6 | 530.4..743.8 | 562.0 | 86.8 | 80 | 1.0x | reference |
| e2e_py | model_store | py | 1456.9 | 1297.8..1849.2 | 1439.0 | 669.1 | 476 | 7.7x | same |
| e2e_py | model_store | ts | 727.5 | 641.6..897.9 | 1101.4 | 373.3 | 268 | 4.3x | differs |
| e2e_py | selfhost_lexer | ref | 721.5 | 608.5..798.9 | 710.5 | 235.3 | 79 | 1.0x | reference |
| e2e_py | selfhost_lexer | py | 3667.7 | 3365.0..4410.3 | 3658.4 | 2888.6 | 479 | 12.3x | same |
| e2e_py | selfhost_lexer | ts | 1141.9 | 1105.6..1343.4 | 2137.1 | 1409.0 | 282 | 6.0x | differs |
| e2e_rust | arith | ref | 601.6 | 526.7..660.1 | 596.6 | 121.4 | 79 | 1.0x | reference |
| e2e_rust | arith | py | 1340.0 | 1126.3..1432.3 | 1333.8 | 564.0 | 478 | 4.6x | differs |
| e2e_rust | arith | ts | 645.5 | 560.9..717.1 | 887.6 | 159.5 | 268 | 1.3x | differs |
| e2e_rust | arith | rust | 585.6 | 482.5..647.7 | 580.8 | 578.2 | 10 | 4.8x | differs |
| e2e_rust | records | ref | - (5 failed) | -..- | - | - | - | - | failed |
| e2e_rust | records | py | 1276.2 | 1068.9..1351.1 | 1265.9 | 496.0 | 476 | - | differs |
| e2e_rust | records | ts | 618.4 | 543.5..736.3 | 807.7 | 79.7 | 261 | - | differs |
| e2e_rust | records | rust | 53.3 | 45.2..61.4 | 50.0 | 47.5 | 5 | - | differs |
| e2e_rust | services_body | ref | 596.8 | 500.3..726.4 | 592.9 | 117.7 | 82 | 1.0x | reference |
| e2e_rust | services_body | py | 1257.8 | 1052.6..1482.4 | 1248.2 | 478.4 | 476 | 4.1x | same |
| e2e_rust | services_body | ts | 622.2 | 512.2..754.8 | 813.6 | 85.6 | 257 | 0.7x | same |
| e2e_rust | services_body | rust | 38.8 | 31.9..44.9 | 35.4 | 32.8 | 5 | 0.3x | same |
| e2e_rust | retention | ref | 604.7 | 497.9..671.3 | 599.7 | 124.4 | 80 | 1.0x | reference |
| e2e_rust | retention | py | 1380.9 | 1196.8..1559.2 | 1374.6 | 604.7 | 476 | 4.9x | differs |
| e2e_rust | retention | ts | 679.2 | 591.6..764.3 | 966.6 | 238.6 | 268 | 1.9x | differs |
| e2e_rust | retention | rust | 1842.2 | 1683.1..2177.6 | 1837.9 | 1835.3 | 14 | 14.7x | differs |
| e2e_rust | model_store | ref | 593.6 | 555.9..769.6 | 589.6 | 114.4 | 80 | 1.0x | reference |
| e2e_rust | model_store | py | 1388.2 | 1274.7..1739.9 | 1379.4 | 609.6 | 477 | 5.3x | differs |
| e2e_rust | model_store | ts | 722.6 | 643.1..951.5 | 1086.1 | 358.1 | 267 | 3.1x | differs |
| e2e_rust | model_store | rust | 1176.9 | 916.6..1468.1 | 1171.2 | 1168.6 | 26 | 10.2x | differs |
| e2e_rust | selfhost_lexer | ref | 731.4 | 694.4..871.1 | 725.6 | 250.4 | 82 | 1.0x | reference |
| e2e_rust | selfhost_lexer | py | 3367.8 | 3093.5..3913.9 | 3356.2 | 2586.3 | 477 | 10.3x | differs |
| e2e_rust | selfhost_lexer | ts | 1165.6 | 1081.0..1362.5 | 2164.1 | 1436.0 | 282 | 5.7x | differs |
| e2e_rust | selfhost_lexer | rust | 110713.0 | 107834.0..138798.8 | 110625.6 | 110623.1 | 189 | 441.8x | differs |
