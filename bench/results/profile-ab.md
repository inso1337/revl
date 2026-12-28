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
| `revl_check` | 136 | 138984 | 98360 | -29.2% | 810 | 498 |
| `revl_check`, ok | 84 | 66613 | 38473 | -42.2% | 780 | 445 |
| `revl_check`, refused | 52 | 72371 | 59887 | -17.3% | 1404 | 1159 |
| `revl_query_withdraw` | 80 | 27229 | 18606 | -31.7% | 338 | 230 |
| `revl_query_withdraw`, ok | 80 | 27229 | 18606 | -31.7% | 338 | 230 |
| `revl_query_withdraw`, refused | 0 | | | | | |
| **every answer** | 216 | 166213 | 116966 | -29.6% | 779 | 444 |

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
