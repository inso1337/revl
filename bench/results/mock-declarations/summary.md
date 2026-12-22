# syntax-2.0 acceptance benchmark — run summary

runner: `mock`
max iterations: 3
autofix: on
scored by: `this tree (hand-written corpus)`

## revl variants — compile-gated (residue refused at compile)

| variant | specs | first-pass compile | green ≤ max iters | mean compile attempts | mean model turns to green | mean tokens_in to green | mean output tokens-to-green | cost | green via autofix |
|---|---|---|---|---:|---:|---:|---:|---:|---:|
| v2 | 4 | 2/4 (50%) | 4/4 | 1.75 | — | — | — | $0.00 | 1/4 |

## Model turns and input tokens per invocation

Each row is one compile-gated revl invocation. Probe-scored variants are summarized in their own sections. `turn_count` is the model-loop count inside it; `attempt` is the separate compiler-feedback retry index. Missing usage stays `—`.

| spec | variant | attempt | turn_count | tokens_in | tokens_in / turn |
|---|---|---:|---:|---:|---:|
| 31-web-handler | v2 | 1 | — | — | — |
| 31-web-handler | v2 | 2 | — | — | — |
| 32-pipeline | v2 | 1 | — | — | — |
| 33-game-loop | v2 | 1 | — | — | — |
| 34-build-system | v2 | 1 | — | — | — |
| 34-build-system | v2 | 2 | — | — | — |
| 34-build-system | v2 | 3 | — | — | — |
