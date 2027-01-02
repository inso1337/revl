# MCP answer profiles, measured per answer

Received tokens of each answer in the `full` profile (the CLI's shape)
and the `agent` profile (the MCP default), on the same briefs. Produced
by `tools/profile_ab.py` from the text a client actually receives, and
reproduced in CI by `tests/test_profile_ab.py`.

**Briefs:** 136, the corpus of `bench/results/shape-ab.md`. Each
brief is checked (`revl_check`); a brief that compiles is also queried
(`revl_query_withdraw` of its first component). Tokens are
`bench/tokens.py`'s `count_tokens`.

| answers | n | full total | agent total | delta | full median | agent median |
|---|---:|---:|---:|---:|---:|---:|
| `revl_check` | 136 | 93170 | 75490 | -19.0% | 397 | 323 |
| `revl_check`, ok | 84 | 31983 | 25767 | -19.4% | 368 | 294 |
| `revl_check`, refused | 52 | 61187 | 49723 | -18.7% | 1187 | 962 |
| `revl_query_withdraw` | 80 | 21248 | 12545 | -41.0% | 265 | 156 |
| `revl_query_withdraw`, ok | 80 | 21248 | 12545 | -41.0% | 265 | 156 |
| `revl_query_withdraw`, refused | 0 | | | | | |
| **every answer** | 216 | 114418 | 88035 | -23.1% | 367 | 293 |

The agent answer is larger than the full one on 0 of 216 answers. It lost a next-step fact on 0 of them (`ok`, `verdict`, the first
diagnostic's code, line and fix, the `next` verbs, `admissible`, the
hole count; for a query the withdrawal order and the break count).

## Reading it

- These are *received* tokens: what enters the agent's context and is
  paid again on every later turn. The agent profile is the default, so
  it adds no argument and leaves *emitted* tokens, and so the
  tokens-to-green baseline (mean 149, median 130 est. output tokens,
  `bench/results/tokens-to-green.md`), unchanged; that number measures
  what the model writes, which an answer profile does not touch.
- Messages are cut to 240 characters and lists paged at 20 items by default.
- Not measured: a real model's tokenizer (the proxy ranks and tracks,
  it is not a bill) and whether a model reaches green in fewer turns.

## Re-run

```
python3 tools/profile_ab.py            # print the table
python3 tools/profile_ab.py --write    # rewrite this file
python3 tools/profile_ab.py --compare  # reproduce it; exit 1 on drift
```
