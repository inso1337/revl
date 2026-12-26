# Passing `revl_check` answer size (#2847)

Measured in process through `revl.mcp.server.handle`, the same dispatch a
transport uses, with `tools/answer_ledger.py` and `tools/shape_ab.py`. Tokens
are `bench/tokens.py`'s proxy, not a model bill.

## Shapes

- **current**: text block is the payload indented (`indent=2`); every
  `selfCheck` row carries its guarantee sentence, also on a pass.
- **terse pass**: a passing guarantee row is `{code, status}` only. A failing
  row keeps its sentence, `fix` and `failures`; an unchecked row keeps its
  sentence.
- **terse pass + compact**: the same, with the text block serialised without
  whitespace (`separators=(",", ":")`). This is the shape that lands.

## One passing check (`examples/pulse.rvl`, answer text bytes)

| shape | bytes | est. tokens |
|---|---:|---:|
| current | 2934 | 928 |
| terse pass | 2289 | 746 |
| terse pass + compact | 1590 | 529 |

## Corpus: 136 briefs of `bench/results/shape-ab.md`, received tokens

The handle experiment replays `revl_fmt` then `revl_check` on every brief;
84 check ok and 51 are refused, so both passing and failing checks are in it.

| subset (arm A) | current | terse pass | terse pass + compact |
|---|---:|---:|---:|
| all 136 briefs | 170120 | 154832 | 121472 |
| checked ok (84) | 84949 | 69661 | 48551 |
| refused or not formattable (52) | 85171 | 85171 | 72921 |

The terse pass changes nothing on a refusal, by design: a failing check keeps
every sentence and repair. `tests/test_mcp_authoring_loop_1704.py::
test_a_failing_guarantee_keeps_its_full_sentence_and_repair` pins that.

## Not done here

- **Which content field each client feeds the model** (item 1, send the
  data once): not checked. This worker had no way to run an MCP client, so
  both `content` and `structuredContent` are still sent.
- Diffs across calls (item 4) and the verb's own compile cost (item 5).

## In CI

`tests/test_answer_ledger_2859.py::test_a_passing_check_answer_stays_inside_its_budget`
fails when the passing pulse check exceeds 1900 bytes, and the committed
ledger and shape tables fail to reproduce on any change in answer size.
