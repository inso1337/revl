# Which revl compiler is fastest

revl has one reference compiler (Python, `src/revl` and `backends/*/emit.py`)
and one self-hosted compiler (`selfhost/*.rvl`), which runs wherever revl
emits it. This page measures them side by side, per stage and end to end, so
the default compile path and the bootstrap seed tier are chosen on numbers.
The driver is `bench/compilers.rvl`.

## The answer

Measured 2026-12-22 on commit 72070fec9, macOS 26.2 arm64 (10 cpus),
CPython 3.12.12, node 25.6.1, rustc 1.85.1, host load average 300 to 450.

**The reference compiler is the fastest end to end on every input except the
smallest, and it is the only one whose output is the oracle.** For the rest:

- **Self-host on CPython (py):** correct but 5 to 20 times slower. Its py
  output is byte-identical to the reference on all six inputs. It costs 0.7 to
  4.0 s of CPU per compile, against 0.1 to 0.2 s for the reference, plus 0.4 s
  more start.
- **Self-host on node (ts):** 2 to 10 times slower than the reference, and its
  py output is not byte-identical on any input (#4113), so it does not count.
- **Self-host in rust:** starts in 4 ms against 0.76 s for the reference. Its
  front end grows far faster than linearly with input size, because the token
  list is copied on every call (#2907):
  - On the two smallest inputs (11 and 17 lines) a whole compile to rust takes
    50 to 80 ms of CPU, 2 to 3 times faster than the reference's compile alone
    and 15 times faster counting start.
  - On 31 to 210 lines it is 4 to 13 times slower than the reference.
  - On selfhost/lexer.rvl (877 lines), `check` takes 68 s of CPU, `lower`
    106 s, and the whole compile did not finish in 10 minutes (one run, earlier,
    did not finish in 8 hours).
  - Its rust output matches the reference on 1 of the 5 inputs the reference
    compiles to rust.
- **go, java, wasm:** not built (see Caveats).

By stage, the rust self-host is fastest at `lex` (0 to 14 ms) and at
`emit_rust` (1 to 24 ms on the small and mid inputs, 0.56 s on the big one,
against 0.13 to 0.18 s of CPU for the reference). The reference is fastest at
`check` and `lower` on everything past the smallest inputs.

For the rewrite: rust is the right seed tier for start time and for the
emitter, but not as the default compile path until #2907 is fixed. Today the
py tier is the only self-host path that is both correct and finishes on a real
source file.

### CPU per compile, start excluded (median of 5, ms)

CPU time is the reliable number here: under a load of 300+ the wall times
spread up to 10 times between runs. Start is the median CPU of the `none`
stage: ref 757, py 1174, ts 1473, rust 4.

| stage | compiler | arith | records | services_body | retention | model_store | selfhost_lexer |
|---|---|---:|---:|---:|---:|---:|---:|
| check | ref | 0 | 0 | 0 | 40 | 11 | 128 |
| check | py | 42 | 0 | 80 | 124 | 75 | 1325 |
| check | ts | 179 | 110 | 112 | 272 | 304 | 1215 |
| check | rust | 379 | 30 | 24 | 1227 | 767 | 68138 |
| lower | ref | 10 | 0 | 0 | 51 | 44 | 97 |
| lower | py | 61 | 0 | 29 | 66 | 54 | 1517 |
| lower | ts | 152 | 99 | 90 | 151 | 196 | 817 |
| lower | rust | 502 | 42 | 26 | 1654 | 952 | 106121 |
| emit_rust | ref | 180 | failed | 166 | 176 | 135 | 166 |
| emit_rust | rust | 16 | 2 | 1 | 24 | 15 | 559 |
| e2e_py | ref | 145 | 96 | 102 | 170 | 146 | 197 |
| e2e_py | py | 868 | 724 | 781 | 1042 | 934 | 4017 |
| e2e_py | ts | 354 | 177 | 179 | 468 | 635 | 2068 |
| e2e_rust | ref | 206 | failed | 160 | 219 | 180 | 295 |
| e2e_rust | py | 920 | 765 | 798 | 925 | 862 | 3774 |
| e2e_rust | ts | 358 | 180 | 186 | 458 | 536 | 2112 |
| e2e_rust | rust | 909 | 73 | 50 | 2859 | 1692 | timed out |

The reference's `check` and `lower` include its start, and its small inputs
round to 0. The reference refuses to emit records.rvl to rust, so that row is
"failed" for every compiler that compares against it.

### Output identity against the reference

| stage | py | ts | rust |
|---|---|---|---|
| lex (token count) | same on 6 | same on 6 | same on 6 |
| check (verdict) | same on 6 | same on 6 | same on 6 |
| lower (IR) | differs on 6 | differs on 6 | differs on 6 |
| emit_py | same on 6 | differs on 6 | - |
| emit_rust | same on 1 of 5 | same on 1 of 5 | same on 1 of 5 |
| e2e_py | same on 6 | differs on 6 | - |
| e2e_rust | same on 1 of 5 | same on 1 of 5 | same on 1 of 5 |

`lower` is the self-host's IR, which leaves out keys the reference document
carries, so it never equals the reference's IR. It is the same bytes on py,
ts and rust for all six inputs, and the py tier's emitters turn it into the
reference's py output byte for byte. The rust emitter's own divergence from
the reference shows on the same 4 of 5 inputs on every tier, so it is in
`selfhost/emit_rust.rvl`, not in a tier.

## How to rerun

From the repository root, with node on PATH and cargo for the rust worker:

    REVL_BENCH=1 revl test bench/compilers.rvl

It builds every worker, runs every cell, prints the report and writes it to
`build/bench-compilers/results.md`. The numbers in this page came from:

    REVL_BENCH=1 REVL_BENCH_TIMEOUT=600 \
    REVL_BENCH_STAGES=none,lex,check,lower,emit_py,emit_rust,e2e_py,e2e_rust \
    revl test bench/compilers.rvl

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
- 5 runs per cell; the table gives the median and the min..max.
- A run over the timeout is killed and its cell is not run again.
- Output identity is judged on the first run, against the reference's output
  for the same cell. A fast compiler with a different output does not count.

## Caveats

- The host was shared and loaded (load average 300 to 450). Wall times
  spread up to 10 times within a cell, so the conclusions above are drawn from
  CPU time and from ratios; the wall medians are in the full table below.

- The ts worker is built with two edits to the emitted module, both because
  of one emitter gap: a local named `public` in selfhost/compile.rvl is not
  renamed by the ts emitter, and node refuses the module (#4085); the edit
  renames it where it is an identifier. The import of vitest that test blocks
  bring is replaced by a stub. Neither edit changes what a stage computes.
- go, java and wasm are not measured: the reference does not emit the worker
  to them (go and java: the extern `sc_sha256` has no body for the tier, #4103; wasm:
  `json_parse` has none). The compile matrix says the same for lower.rvl.
- Building the workers is not in the table: py and ts take minutes to emit,
  rust about 20 minutes of cargo on this host.

## Where the rust worker spends its time

A 60 s `sample` of the rust worker compiling selfhost/lexer.rvl to rust: self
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

### Every cell

| stage | workload | compiler | wall ms (median) | min..max | less start | cpu ms | peak RSS MB | vs ref (less start) | output vs ref |
|---|---|---|---:|---|---:|---:|---:|---:|---|
| none | arith | ref | 2157.3 | 656.8..8102.8 | 875.1 | 767.5 | 80 | 1.0x | reference |
| none | arith | py | 2947.5 | 1198.7..12829.1 | 634.7 | 1186.9 | 451 | 1.4x | same |
| none | arith | ts | 2695.9 | 1301.6..13707.7 | 774.0 | 1478.6 | 218 | 1.2x | same |
| none | arith | rust | 12.0 | 7.5..22.8 | - | 4.2 | 1 | 0.0x | same |
| none | records | ref | 1723.3 | 713.8..9089.2 | 441.1 | 799.4 | 82 | 1.0x | reference |
| none | records | py | 2727.5 | 1173.0..15332.4 | 414.8 | 1232.4 | 450 | 1.6x | same |
| none | records | ts | 2658.5 | 1103.1..16112.1 | 736.6 | 1502.5 | 218 | 1.5x | same |
| none | records | rust | 16.2 | 7.9..20.3 | 4.0 | 4.6 | 1 | 0.0x | same |
| none | services_body | ref | 1645.2 | 722.9..10886.4 | 363.0 | 778.6 | 81 | 1.0x | reference |
| none | services_body | py | 2332.1 | 1089.0..15942.9 | 19.3 | 1143.8 | 451 | 1.4x | same |
| none | services_body | ts | 2322.0 | 1046.6..15779.1 | 400.1 | 1477.0 | 218 | 1.4x | same |
| none | services_body | rust | 12.2 | 7.4..13.9 | 0.0 | 4.4 | 1 | 0.0x | same |
| none | retention | ref | 1282.2 | 693.8..9546.5 | 0.0 | 725.5 | 81 | 1.0x | reference |
| none | retention | py | 2312.8 | 1119.9..14517.4 | 0.0 | 1180.0 | 451 | 1.8x | same |
| none | retention | ts | 1921.9 | 1042.2..12018.9 | 0.0 | 1472.5 | 218 | 1.5x | same |
| none | retention | rust | 10.6 | 9.5..19.1 | - | 3.5 | 1 | 0.0x | same |
| none | model_store | ref | 1188.5 | 651.5..8551.8 | - | 742.0 | 82 | 1.0x | reference |
| none | model_store | py | 1946.3 | 1012.4..13889.1 | - | 1203.3 | 451 | 1.6x | same |
| none | model_store | ts | 1830.8 | 949.2..12661.9 | - | 1486.5 | 219 | 1.5x | same |
| none | model_store | rust | 12.1 | 6.8..20.6 | - | 3.9 | 1 | 0.0x | same |
| none | selfhost_lexer | ref | 991.6 | 652.7..9324.8 | - | 729.5 | 80 | 1.0x | reference |
| none | selfhost_lexer | py | 1514.1 | 1073.3..12157.3 | - | 1099.5 | 451 | 1.5x | same |
| none | selfhost_lexer | ts | 1656.2 | 992.6..11177.1 | - | 1421.0 | 221 | 1.7x | same |
| none | selfhost_lexer | rust | 17.5 | 8.5..18.0 | 5.3 | 4.1 | 1 | 0.0x | same |
| lex | arith | ref | 1796.1 | 856.5..8417.4 | 513.9 | 736.1 | 82 | 1.0x | reference |
| lex | arith | py | 2913.7 | 1151.8..13527.1 | 601.0 | 1203.4 | 451 | 1.2x | same |
| lex | arith | ts | 2327.7 | 1189.2..10214.7 | 405.8 | 1489.2 | 218 | 0.8x | same |
| lex | arith | rust | 15.7 | 12.1..26.3 | 3.5 | 5.6 | 2 | 0.0x | same |
| lex | records | ref | 1550.3 | 743.6..10730.2 | 268.2 | 756.1 | 81 | 1.0x | reference |
| lex | records | py | 2535.4 | 1221.3..16115.4 | 222.6 | 1204.3 | 450 | 0.8x | same |
| lex | records | ts | 2479.7 | 1145.3..15241.6 | 557.8 | 1473.6 | 218 | 2.1x | same |
| lex | records | rust | 11.7 | 8.0..40.8 | - | 4.4 | 1 | - | same |
| lex | services_body | ref | 1567.9 | 669.2..11500.4 | 285.8 | 765.0 | 83 | 1.0x | reference |
| lex | services_body | py | 2330.8 | 1072.8..16561.9 | 18.0 | 1197.2 | 450 | 0.1x | same |
| lex | services_body | ts | 2371.0 | 1092.5..15776.1 | 449.1 | 1511.5 | 218 | 1.6x | same |
| lex | services_body | rust | 12.9 | 8.4..19.9 | 0.7 | 4.9 | 1 | 0.0x | same |
| lex | retention | ref | 1305.6 | 673.5..8733.1 | 23.5 | 762.8 | 81 | 1.0x | reference |
| lex | retention | py | 2016.5 | 1138.2..14962.2 | - | 1185.2 | 451 | - | same |
| lex | retention | ts | 1826.1 | 1062.2..13444.4 | - | 1474.0 | 219 | - | same |
| lex | retention | rust | 19.0 | 9.2..24.1 | 6.9 | 5.4 | 2 | 0.3x | same |
| lex | model_store | ref | 1317.8 | 665.0..10187.4 | 35.6 | 755.5 | 80 | 1.0x | reference |
| lex | model_store | py | 2168.0 | 1038.4..14746.4 | - | 1180.5 | 451 | - | same |
| lex | model_store | ts | 1990.3 | 984.9..12732.7 | 68.4 | 1481.3 | 219 | 1.9x | same |
| lex | model_store | rust | 17.0 | 10.5..21.3 | 4.8 | 6.3 | 2 | 0.1x | same |
| lex | selfhost_lexer | ref | 1252.7 | 687.2..7277.0 | - | 726.0 | 82 | - | reference |
| lex | selfhost_lexer | py | 1896.5 | 1093.1..11005.0 | - | 1143.7 | 451 | - | same |
| lex | selfhost_lexer | ts | 1923.8 | 1018.1..9911.7 | 1.9 | 1412.9 | 231 | - | same |
| lex | selfhost_lexer | rust | 25.6 | 20.8..37.7 | 13.4 | 18.2 | 3 | - | same |
| check | arith | ref | 1732.8 | 755.1..7559.5 | 450.6 | 752.1 | 82 | 1.0x | reference |
| check | arith | py | 2809.1 | 1318.6..15213.0 | 496.3 | 1228.8 | 450 | 1.1x | same |
| check | arith | ts | 2699.3 | 1230.0..12812.1 | 777.4 | 1657.3 | 234 | 1.7x | same |
| check | arith | rust | 877.4 | 341.2..4596.7 | 865.2 | 382.8 | 8 | 1.9x | same |
| check | records | ref | 1736.6 | 741.3..11485.1 | 454.4 | 777.4 | 81 | 1.0x | reference |
| check | records | py | 2502.6 | 1193.8..16736.3 | 189.8 | 1177.6 | 451 | 0.4x | same |
| check | records | ts | 2805.9 | 1044.1..16280.3 | 884.0 | 1612.6 | 220 | 1.9x | same |
| check | records | rust | 41.8 | 40.9..296.9 | 29.6 | 34.9 | 4 | 0.1x | same |
| check | services_body | ref | 1474.9 | 688.3..10090.8 | 192.7 | 767.3 | 81 | 1.0x | reference |
| check | services_body | py | 2547.4 | 1087.9..16016.8 | 234.6 | 1223.4 | 451 | 1.2x | same |
| check | services_body | ts | 2409.9 | 1094.3..18103.1 | 488.0 | 1588.7 | 218 | 2.5x | same |
| check | services_body | rust | 35.8 | 28.8..163.6 | 23.6 | 28.8 | 4 | 0.1x | same |
| check | retention | ref | 1358.1 | 695.6..12479.1 | 75.9 | 765.7 | 80 | 1.0x | reference |
| check | retention | py | 2591.7 | 1198.1..22232.3 | 278.9 | 1303.8 | 451 | 3.7x | same |
| check | retention | ts | 1985.1 | 1072.0..14687.3 | 63.2 | 1744.5 | 248 | 0.8x | same |
| check | retention | rust | 1889.4 | 1119.5..14131.2 | 1877.2 | 1230.2 | 12 | 24.7x | same |
| check | model_store | ref | 1105.5 | 667.9..9000.8 | - | 753.3 | 82 | - | reference |
| check | model_store | py | 2057.2 | 1198.7..15827.9 | - | 1278.6 | 451 | - | same |
| check | model_store | ts | 2205.8 | 1131.7..13356.9 | 283.9 | 1790.1 | 240 | - | same |
| check | model_store | rust | 1148.5 | 695.6..8597.4 | 1136.3 | 770.7 | 24 | - | same |
| check | selfhost_lexer | ref | 1261.3 | 796.3..7744.4 | - | 857.7 | 82 | - | reference |
| check | selfhost_lexer | py | 3598.7 | 2311.4..24056.9 | 1285.9 | 2424.1 | 451 | - | same |
| check | selfhost_lexer | ts | 2424.6 | 1445.6..15402.9 | 502.7 | 2635.9 | 257 | - | same |
| check | selfhost_lexer | rust | 88752.2 | 59624.4..521386.0 | 88740.0 | 68141.9 | 147 | - | same |
| lower | arith | ref | 1685.1 | 732.7..10563.0 | 402.9 | 778.0 | 80 | 1.0x | reference |
| lower | arith | py | 2819.8 | 1246.4..13855.6 | 507.0 | 1248.3 | 451 | 1.3x | differs |
| lower | arith | ts | 2586.7 | 1242.6..14408.1 | 664.8 | 1630.1 | 231 | 1.7x | differs |
| lower | arith | rust | 930.6 | 448.0..6018.5 | 918.4 | 506.0 | 8 | 2.3x | differs |
| lower | records | ref | 1746.3 | 709.8..10634.5 | 464.1 | 766.9 | 81 | 1.0x | reference |
| lower | records | py | 2521.6 | 1082.7..17404.7 | 208.8 | 1206.5 | 451 | 0.4x | differs |
| lower | records | ts | 2187.5 | 1052.3..15532.1 | 265.6 | 1601.7 | 220 | 0.6x | differs |
| lower | records | rust | 65.8 | 46.1..393.2 | 53.6 | 46.9 | 4 | 0.1x | differs |
| lower | services_body | ref | 1601.6 | 690.4..11418.6 | 319.4 | 768.1 | 82 | 1.0x | reference |
| lower | services_body | py | 2229.7 | 1077.1..17861.6 | - | 1173.1 | 451 | - | differs |
| lower | services_body | ts | 2465.2 | 999.0..17208.1 | 543.3 | 1566.6 | 219 | 1.7x | differs |
| lower | services_body | rust | 51.2 | 42.1..155.6 | 39.0 | 30.6 | 3 | 0.1x | differs |
| lower | retention | ref | 1220.4 | 757.5..9873.2 | - | 776.3 | 81 | - | reference |
| lower | retention | py | 2079.9 | 1159.4..15742.0 | - | 1245.8 | 450 | - | differs |
| lower | retention | ts | 2027.4 | 1105.2..16509.8 | 105.5 | 1623.1 | 240 | - | differs |
| lower | retention | rust | 2709.8 | 1623.0..21856.4 | 2697.6 | 1657.1 | 12 | - | differs |
| lower | model_store | ref | 1172.2 | 675.4..8855.1 | - | 785.9 | 81 | - | reference |
| lower | model_store | py | 1940.0 | 1112.6..15174.4 | - | 1257.5 | 450 | - | differs |
| lower | model_store | ts | 1795.6 | 1080.9..14895.2 | - | 1682.3 | 239 | - | differs |
| lower | model_store | rust | 1476.2 | 822.1..10939.2 | 1464.0 | 955.8 | 21 | - | differs |
| lower | selfhost_lexer | ref | 864.5 | 719.0..6686.4 | - | 826.2 | 80 | - | reference |
| lower | selfhost_lexer | py | 2864.7 | 2336.0..18772.6 | 551.9 | 2616.3 | 450 | - | differs |
| lower | selfhost_lexer | ts | 1564.3 | 1274.6..9613.0 | - | 2237.6 | 253 | - | differs |
| lower | selfhost_lexer | rust | 156258.0 | 96433.8..429917.5 | 156245.9 | 106125.3 | 185 | - | differs |
| emit_py | arith | ref | 1761.7 | 835.4..9500.4 | 479.6 | 883.1 | 82 | 1.0x | reference |
| emit_py | arith | py | 2706.4 | 1346.8..13910.6 | 393.6 | 1240.2 | 451 | 0.8x | same |
| emit_py | arith | ts | 2296.9 | 1106.9..12299.7 | 375.0 | 1495.6 | 218 | 0.8x | differs |
| emit_py | records | ref | 1740.0 | 779.4..11943.3 | 457.9 | 867.5 | 81 | 1.0x | reference |
| emit_py | records | py | 2242.1 | 1067.6..14378.6 | - | 1181.7 | 450 | - | same |
| emit_py | records | ts | 2535.4 | 1017.6..13083.4 | 613.5 | 1567.7 | 219 | 1.3x | differs |
| emit_py | services_body | ref | 2347.1 | 780.9..12954.1 | 1064.9 | 888.5 | 82 | 1.0x | reference |
| emit_py | services_body | py | 2444.5 | 1046.4..17500.2 | 131.8 | 1246.3 | 451 | 0.1x | same |
| emit_py | services_body | ts | 2349.7 | 981.6..15996.9 | 427.8 | 1487.7 | 219 | 0.4x | differs |
| emit_py | retention | ref | 1318.7 | 765.4..10385.0 | 36.5 | 866.8 | 82 | 1.0x | reference |
| emit_py | retention | py | 2251.9 | 1114.8..14485.8 | - | 1197.9 | 451 | - | same |
| emit_py | retention | ts | 1938.3 | 1084.8..14333.7 | 16.4 | 1447.7 | 219 | 0.5x | differs |
| emit_py | model_store | ref | 1221.9 | 758.0..10826.2 | - | 863.0 | 83 | - | reference |
| emit_py | model_store | py | 1908.5 | 1078.5..17699.6 | - | 1168.1 | 451 | - | same |
| emit_py | model_store | ts | 1802.2 | 997.6..16563.0 | - | 1513.3 | 224 | - | differs |
| emit_py | selfhost_lexer | ref | 1194.3 | 728.8..5150.7 | - | 807.9 | 82 | - | reference |
| emit_py | selfhost_lexer | py | 2124.9 | 1351.0..10133.2 | - | 1630.0 | 451 | - | same |
| emit_py | selfhost_lexer | ts | 1239.7 | 834.5..6309.0 | - | 1394.9 | 223 | - | differs |
| emit_rust | arith | ref | 1828.7 | 968.4..9030.5 | 546.6 | 948.0 | 83 | 1.0x | reference |
| emit_rust | arith | py | 2623.5 | 1168.5..12672.1 | 310.7 | 1204.3 | 451 | 0.6x | differs |
| emit_rust | arith | ts | 2515.9 | 1195.4..11201.5 | 594.0 | 1517.2 | 218 | 1.1x | differs |
| emit_rust | arith | rust | 29.8 | 24.2..33.8 | 17.6 | 20.7 | 3 | 0.0x | differs |
| emit_rust | records | ref | - (5 failed) | -..- | - | - | - | - | failed |
| emit_rust | records | py | 2471.1 | 1080.1..14745.7 | 158.3 | 1183.5 | 450 | - | differs |
| emit_rust | records | ts | 2199.6 | 1138.2..14852.3 | 277.7 | 1546.9 | 219 | - | differs |
| emit_rust | records | rust | 15.5 | 10.9..46.0 | 3.3 | 6.2 | 2 | - | differs |
| emit_rust | services_body | ref | 1905.4 | 799.8..12952.8 | 623.3 | 944.1 | 82 | 1.0x | reference |
| emit_rust | services_body | py | 2418.6 | 993.4..15930.0 | 105.8 | 1210.8 | 450 | 0.2x | same |
| emit_rust | services_body | ts | 2054.2 | 964.1..12759.9 | 132.3 | 1505.8 | 217 | 0.2x | same |
| emit_rust | services_body | rust | 14.4 | 7.8..34.4 | 2.2 | 5.5 | 2 | 0.0x | same |
| emit_rust | retention | ref | 1383.2 | 864.2..11380.1 | 101.0 | 901.6 | 83 | 1.0x | reference |
| emit_rust | retention | py | 1682.2 | 1079.2..14764.9 | - | 1173.9 | 451 | - | differs |
| emit_rust | retention | ts | 1672.5 | 1000.3..14420.4 | - | 1510.6 | 220 | - | differs |
| emit_rust | retention | rust | 36.5 | 32.2..58.9 | 24.4 | 27.7 | 3 | 0.2x | differs |
| emit_rust | model_store | ref | 1335.9 | 755.8..12972.9 | 53.7 | 877.3 | 83 | 1.0x | reference |
| emit_rust | model_store | py | 1629.7 | 1058.1..13789.4 | - | 1151.1 | 451 | - | differs |
| emit_rust | model_store | ts | 1635.7 | 959.9..11339.6 | - | 1477.2 | 220 | - | differs |
| emit_rust | model_store | rust | 27.3 | 21.1..34.1 | 15.1 | 18.9 | 4 | 0.3x | differs |
| emit_rust | selfhost_lexer | ref | 1082.0 | 726.9..5337.8 | - | 895.6 | 81 | - | reference |
| emit_rust | selfhost_lexer | py | 1578.3 | 1015.1..6725.2 | - | 1239.3 | 452 | - | differs |
| emit_rust | selfhost_lexer | ts | 1299.4 | 1028.8..5712.1 | - | 1519.5 | 245 | - | differs |
| emit_rust | selfhost_lexer | rust | 608.5 | 556.8..3213.8 | 596.3 | 562.8 | 13 | - | differs |
| e2e_py | arith | ref | 1716.9 | 915.2..9148.3 | 434.7 | 912.7 | 80 | 1.0x | reference |
| e2e_py | arith | py | 4981.9 | 2203.5..22787.4 | 2669.1 | 2054.5 | 478 | 6.1x | same |
| e2e_py | arith | ts | 3742.1 | 1436.6..14572.5 | 1820.2 | 1832.1 | 236 | 4.2x | differs |
| e2e_py | records | ref | 1692.9 | 779.0..11271.5 | 410.7 | 895.5 | 82 | 1.0x | reference |
| e2e_py | records | py | 4003.7 | 1734.1..25614.7 | 1690.9 | 1956.8 | 478 | 4.1x | same |
| e2e_py | records | ts | 2651.4 | 1093.0..15193.6 | 729.5 | 1679.8 | 223 | 1.8x | differs |
| e2e_py | services_body | ref | 1851.1 | 803.5..12219.9 | 568.9 | 880.4 | 81 | 1.0x | reference |
| e2e_py | services_body | py | 3615.5 | 1653.7..23861.1 | 1302.7 | 1925.1 | 479 | 2.3x | same |
| e2e_py | services_body | ts | 2410.7 | 1051.7..14639.3 | 488.8 | 1655.7 | 225 | 0.9x | differs |
| e2e_py | retention | ref | 1405.1 | 833.5..10234.5 | 122.9 | 895.8 | 81 | 1.0x | reference |
| e2e_py | retention | py | 3505.5 | 1956.7..24037.3 | 1192.7 | 2222.4 | 480 | 9.7x | same |
| e2e_py | retention | ts | 2236.5 | 1240.7..14162.6 | 314.6 | 1940.1 | 251 | 2.6x | differs |
| e2e_py | model_store | ref | 1261.4 | 806.2..13147.2 | - | 888.5 | 82 | - | reference |
| e2e_py | model_store | py | 4244.9 | 1961.6..34725.0 | 1932.1 | 2137.4 | 478 | - | same |
| e2e_py | model_store | ts | 2428.4 | 1273.1..18417.2 | 506.5 | 2121.1 | 252 | - | differs |
| e2e_py | selfhost_lexer | ref | 1072.6 | 960.2..5271.4 | - | 926.9 | 81 | - | reference |
| e2e_py | selfhost_lexer | py | 6647.5 | 4892.1..29375.7 | 4334.7 | 5116.7 | 479 | - | same |
| e2e_py | selfhost_lexer | ts | 2752.8 | 1927.3..13947.1 | 830.9 | 3489.4 | 265 | - | differs |
| e2e_rust | arith | ref | 2334.1 | 918.2..11989.9 | 1051.9 | 973.6 | 81 | 1.0x | reference |
| e2e_rust | arith | py | 4878.3 | 2113.9..25471.6 | 2565.5 | 2106.7 | 479 | 2.4x | differs |
| e2e_rust | arith | ts | 3022.4 | 1235.7..16271.6 | 1100.5 | 1836.8 | 235 | 1.0x | differs |
| e2e_rust | arith | rust | 1953.4 | 835.9..11556.2 | 1941.2 | 913.3 | 11 | 1.8x | differs |
| e2e_rust | records | ref | - (5 failed) | -..- | - | - | - | - | failed |
| e2e_rust | records | py | 4018.6 | 1735.0..29549.4 | 1705.9 | 1997.1 | 479 | - | differs |
| e2e_rust | records | ts | 2342.0 | 1125.2..18468.8 | 420.1 | 1682.0 | 228 | - | differs |
| e2e_rust | records | rust | 87.5 | 74.9..735.9 | 75.3 | 78.0 | 5 | - | differs |
| e2e_rust | services_body | ref | 1664.6 | 788.6..12572.0 | 382.4 | 938.7 | 83 | 1.0x | reference |
| e2e_rust | services_body | py | 3493.7 | 1717.8..24725.8 | 1180.9 | 1941.8 | 479 | 3.1x | same |
| e2e_rust | services_body | ts | 2221.6 | 1172.6..15547.5 | 299.7 | 1663.0 | 224 | 0.8x | same |
| e2e_rust | services_body | rust | 72.1 | 51.0..416.2 | 60.0 | 54.7 | 5 | 0.2x | same |
| e2e_rust | retention | ref | 1612.9 | 881.2..11405.8 | 330.7 | 944.8 | 81 | 1.0x | reference |
| e2e_rust | retention | py | 3856.5 | 1929.7..23399.9 | 1543.7 | 2104.8 | 479 | 4.7x | differs |
| e2e_rust | retention | ts | 2270.1 | 1147.7..13644.7 | 348.2 | 1930.5 | 250 | 1.1x | differs |
| e2e_rust | retention | rust | 5231.0 | 2589.6..37117.6 | 5218.8 | 2862.6 | 15 | 15.8x | differs |
| e2e_rust | model_store | ref | 1254.0 | 858.8..10256.6 | - | 922.0 | 82 | - | reference |
| e2e_rust | model_store | py | 3061.0 | 2068.6..22111.1 | 748.2 | 2065.7 | 478 | - | differs |
| e2e_rust | model_store | ts | 2048.5 | 1351.3..13608.2 | 126.6 | 2022.6 | 252 | - | differs |
| e2e_rust | model_store | rust | 2512.4 | 1625.9..18867.7 | 2500.3 | 1695.4 | 29 | - | differs |
| e2e_rust | selfhost_lexer | ref | 1261.2 | 937.2..6374.4 | - | 1024.3 | 83 | - | reference |
| e2e_rust | selfhost_lexer | py | 5797.1 | 4483.4..26414.6 | 3484.3 | 4873.8 | 479 | - | differs |
| e2e_rust | selfhost_lexer | ts | 2534.0 | 2050.1..10658.5 | 612.1 | 3532.7 | 264 | - | differs |
| e2e_rust | selfhost_lexer | rust | - (1 failed) | -..- | - | - | - | - | timed out |

