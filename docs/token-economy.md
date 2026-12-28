# The token economy — make revl the cheapest language for an agent to write

**Status:** generation and response metrics + one compound verb implemented
(roadmap item 50); the benchmark now records provider-reported input tokens
beside model turns.
- **Metric:** `bench/tokens.py`, committed snapshot `bench/results/tokens-to-green.md`,
  pinned by `tests/test_tokens_to_green.py`.
- **Response metric:** `bench/mcp_response_size.py`, pinned by
  `tests/test_mcp_response_size.py`: how much text an MCP verb's answer puts
  back into the agent's context.
- **Shape A/B:** `tools/shape_ab.py` replays the committed corpus through the
  current and the shaped form of an exchange; committed table
  `bench/results/shape-ab.md`, reproduced by `tests/test_shape_ab_2847.py`
  (issue #2847).
- **Compound verb:** `revl_ship` in `src/revl/mcp/ship.py`, registered in
  `src/revl/mcp/server.py`, pinned by `tests/test_mcp_ship.py`.
- **Input side (grounding):** `revl context` / `revl_context`
  ([context.md](context.md)), pinned by `tests/test_context.py`: the
  declarations a component may depend on, with no bodies. Its token number is
  recorded; its rounds-to-green is not, so it stays out of the core tier and the
  authoring loop until a benchmark run says it pays.
- **Deferred this wave:** the terse authoring form (needs the parser — owned by
  item 53). See the last section.

The house rule for this item is **measure first, optimize second**: no
token-saving change ships until the number it moves is already recorded, so the
saving is a demonstrated delta and not a story.

---

## 1. The metric — tokens-to-green

`run.py` counts compiler-feedback attempts to a compiling component. One such
attempt starts a model invocation, and that invocation may contain multiple
model turns while the agent uses tools. These are separate counts. The run
records `turn_count` and provider-reported `tokens_in` for every invocation and
keeps the pair together in the run summary. **Tokens-to-green** (`bench/tokens.py`)
is the output-side measure: the output tokens a model emits over its committed
attempts to get **one component admitted**, scored with a deterministic
BPE-shaped proxy (`count_tokens`) and, where a run recorded exact usage, the
recorded figure verbatim.

Committed snapshot (`bench/results/tokens-to-green.md`): across **136** admitted
components, **mean 149 est. output tokens-to-green** (median 130). The costliest
cells are ranked in that file so optimization has a target. Every later
optimization on this item has to move *this* number before it ships.

### Input-side cost and model turns

The committed corpora predate input-token and model-turn recording, so the
report leaves those values unavailable for those runs. New benchmark
invocations store the two fields together: `turn_count` (model-loop turns) and
`tokens_in` (provider-reported input tokens), plus the derived input tokens per
turn. The raw pair remains visible so a low average cannot hide how many turns
the invocation took. Providers that do not report input usage also remain
unavailable; the report never substitutes zero or a proxy. Run-summary means
use only admitted cells that recorded both fields, so the two means share one
denominator. A local adapter call makes one request and therefore records a
structural `turn_count` of 1; it does not report an agent tool-loop count.

The discussion in [issue #2612](https://github.com/inso1337/revl/issues/2612)
motivated the instrumentation, but it does not link a committed raw run
artifact. This document does not carry forward an unverified per-turn baseline
or reduction claim.

There are three measured halves to the spend:

- **Generation side**: the tokens the model emits to write the component. That
  is what tokens-to-green measures directly, and it is the *small* half.
- **Protocol side**: the tokens the agent spends *driving the MCP surface* to
  ship that component. `bench/results/token-surface-audit.md` ranks these:
  re-sending source the session already holds, and walking chatty verb
  sequences that take three or four round-trips to express one intent. That is
  the large half, and it is what the compound verb below attacks.
- **Response side**: the text each verb's answer puts back into the agent's
  context, paid again as input tokens on every later turn of the session. A
  verbose refusal, a full IR echo or a long diagnostic list is easy to miss
  until it is measured: `bench/mcp_response_size.py` runs a fixed scripted
  session (a passing `revl_ship`, a refused one, a `revl_plan`) through the
  real dispatcher and reports per-call and per-verb (count, median, max) sizes
  in the same proxy tokens. `tests/test_mcp_response_size.py` pins one ceiling
  per scripted call at its measured size, so a response that grows has to raise
  the ceiling in the same diff.

---

### Answer profiles: `agent` and `full`

`revl_check` (authoring) and the five `revl_query_*` verbs (query) answer in
one of two profiles, chosen by the call's `profile` argument
(`src/revl/mcp/answer_profile.py`, pinned by `tests/test_mcp_answer_profile.py`):

- **`agent`**, the default for MCP clients: a documented subset of the full
  answer. It keeps `ok`, `verdict`, `refusal`, `next`, `repairId`, every id and
  name, and each diagnostic's code, file, line, `hint` and `fix`. It drops prose
  the caller can ask for (a query's `question`, `precisionNote`, `assumptions`,
  `guarantee`, the drift roll-up `existingCallSites`, named in `omitted`; a
  check's guarantee sentences and its passing self-check rows, counted by
  `summary`). It cuts `message` and `plain` to 240 characters, marked `…`. It
  pages the verb's one list (`holes`, `sites`, `cascade`, `keys`,
  `reachedComponents`, `callSites`) at `limit` items (default 20, at most 200),
  with `total` and, while items remain, `nextCursor`: send it back as `cursor`
  with the same arguments. The answer carries `profile: "agent"`.
- **`full`**: the verb's payload unchanged, the shape the CLI prints. It is
  never paged and carries no marker.

A bad `profile`, `limit` or `cursor` is a `usage` refusal before the verb runs.
`tools/profile_ab.py` replays the shape A/B corpus through both profiles and
commits the per-answer received tokens to `bench/results/profile-ab.md`
(reproduced by `tests/test_profile_ab.py`): across 216 answers on 136 briefs,
the agent profile receives **29.6% fewer** tokens (median 779 to 444), is larger
on no answer and loses no fact the next loop step acts on. The profile adds no
argument by default, so it leaves emitted tokens, and with them tokens-to-green
(mean 149, median 130), unchanged. `tools/shape_ab.py` holds its replay at
`full`, so that table keeps measuring answer shape alone.

---

## 2. One intent, one call — `revl_ship`

The audit's **finding #3** measures the ship-a-component loop. An agent that has
generated a component walks four verbs to land it:

```
revl_check  ->  revl_admit  ->  revl_plan  ->  revl_swap
```

That is four schema+result exchanges for a single intent — *ship this* — and,
because each call re-serialises the candidate (and `revl_admit` additionally
round-tripped the running manifest back in before issue #4396 gave it the
session default `revl_plan` has), roughly **4× the source in tokens**.

`revl_ship` fuses the chain into one call:

- **Read-only rehearsal (default):** `check -> admit -> plan` in a single
  request, returning a per-stage verdict and the delta the swap would produce.
- **`apply: true`:** extends the chain with the hot-swap, so the whole
  `check -> admit -> plan -> swap` loop is one call.

### Early-exit — no wasted work

The stages run in order and **stop at the first that fails**, exactly like the
gauntlet (`docs/gauntlet.md`) that this shape follows:

| stage stops | meaning | later stages |
|---|---|---|
| `check` | the candidate does not compile, or has open typed holes | never run |
| `admit` | compiles, but is not admissible against the running composition | plan/swap never run |
| `plan`  | admissible, but the swap delta could not be produced | swap never run |
| `swap`  | (`apply` only) planned, but the swap did not apply | — |

The consolidated result carries one `stages` list, a `stoppedAt` field naming
the first failure (or `null` on full success), and the failing stage's own
payload (diagnostic / holes) merged up — so the agent learns *how far it got and
why it stopped* from a single exchange, and a candidate that does not compile is
never admitted, one that is not admissible is never planned, and nothing is
swapped unless every prior stage passed.

### Two token wins, both structural

1. **Round-trips collapse** from up to four to one. `roundTrips.saved` reports
   the difference for the stages actually run (e.g. `{fused: 1, wouldHaveBeen: 3,
   saved: 2}` for a passing rehearsal).
2. **The running manifest is not re-sent.** Like `revl_plan`, the admit and plan
   stages default their `manifest` to the composition the server already holds
   (`SESSION.ir`) when the agent does not pass one — so the agent never
   round-trips the running IR through its own context just to admit against it.
   The `against` field names what was used (`"session"` / `"manifest"`).

### Result shape (rehearsal, success)

```jsonc
{
  "ok": true,
  "shipped": false,              // true only when apply actually swapped it in
  "stoppedAt": null,             // or "check" / "admit" / "plan" / "swap"
  "against": "session",          // manifest source: session | manifest | null
  "stages": [
    {"stage": "check", "ok": true, "holes": 0},
    {"stage": "admit", "ok": true, "against": "session"},
    {"stage": "plan",  "ok": true}
  ],
  "roundTrips": {"fused": 1, "wouldHaveBeen": 3, "saved": 2},
  "summary": { "loadOrder": [...], "components": [...], "services": [...] },
  "boundary": { ... },           // the G8 surface, from the admit stage
  "plan": { ... },               // the delta, without a second revl_plan call
  "note": "checked, admitted and planned in one call — pass `apply: true` ..."
}
```

### Design notes

- The orchestration lives in `src/revl/mcp/ship.py` and is free of `server`
  imports: it receives the primitive stage handlers (`_tool_check`,
  `_tool_admit`, `_tool_plan`, `_tool_swap`) as callables. This keeps it a pure
  function a test can drive with fakes (`test_orchestration_*`), and keeps the
  additions to `server.py` a thin wiring handler plus one `TOOLS` entry — a
  single new verb, not a rewrite of the surface.
- Annotations: `revl_ship` advertises `readOnlyHint: false, destructiveHint:
  true` — it is *capable* of mutation via `apply`, even though it defaults to a
  read-only rehearsal, so an agent is never surprised by a mutation.

---

## 3. Deferred this wave — the terse authoring form

The item's third optimization is a **terse authoring form** that an agent writes
in fewer tokens and the toolchain **self-provingly expands** to the full,
checked source. It is deferred here because it needs the parser/lowering
frontend (`src/revl/parser.py`, `lower.py`), which roadmap item 53 owns this
wave. When that lands, the terse form drops in beside the two pieces above, and
tokens-to-green — already recorded — is the number that will say whether it
actually pays.
