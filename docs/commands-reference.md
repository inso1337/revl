# revl command reference

Every `revl` subcommand, its flags, and what it prints. This is the complete
index, verified against `src/revl/cli/parser.py` (the subcommand tree
`main()` dispatches over) and `src/revl/__main__.py` (the dispatch). Run
`revl --help` for the same list, or `revl <command> --help` for one command's
flags.

The verb set, in the order the parser declares it:

<!-- docgen:cli-verbs begin -->
```text
compile  explain  context  split  grammar  idiom  adapt  doctor
scaffold  composition  layer  audit  goal  policy  simulate  diff
changelog  update  version  migrate  contract  erase-report
retention-receipt  receipts  plan  apply  undo  canary  promote  query
fmt  quarantine  analyze  test  mcp  gen-types  docs  import  export
sourcemap  serve  run  dev  recover  act  estop  slo  branch  compare
replay  why  metrics  trace  profile  pool  attest  dash  repair  bundle
emit  verify  deploy  deploy-admit  federation-apply  truc
```
<!-- docgen:cli-verbs end -->

Conventions used below:

- `FILES` is one or more `.rvl` source paths unless noted.
- A flag is shown exactly as the parser accepts it. Where a flag takes a
  fixed set of values, the set is listed; those are the only accepted values.
- `--json` always means "machine-readable output for an agent or CI" and is
  noted per command because not every command has it.
- Exit code is `0` on success. Gates (`--check`, `--strict`, `--diff`,
  `contract check`, `--require-runtime`, a failed admission) exit nonzero;
  the per-command notes call out which.

Two module entry points sit outside this subcommand tree and are documented at
the end: `python -P -m revl.lsp` (the language server) and `python -P -m
revl.otel` (the OpenTelemetry exporter). Both are reached by running a module
directly rather than as a `revl` subcommand (`revl lsp` is not a valid choice),
with the `-P` safety bit so a composition directory cannot shadow a same-named
import.

---

## A COMPOSITION document argument

Seven commands share one compile step: `compile`, `audit`, `version`, `test`,
`query`, `erase-report` and `goal audit`. A `FILES` argument may be a MODULE or a single
COMPOSITION document, and a composition is RESOLVED rather than compiled as a
module (roadmap item 439): its rows are compiled, and the providers a `remote`
row SYNTHESIZES are in the document these commands answer from, with their
folded `net.<host>` reach.

Before that they compiled every argument as a module, and a composition
document, which declares no module-level component, compiled to nothing. Each
command then answered from the empty compilation: `compile` wrote an IR
document with no services and no components and exited 0, `version` read that
same document and derived "the interface is unchanged", `test` printed "no
tests to run", `query` answered "unknown component", and `erase-report`
answered "unknown realm".

The shapes these commands cannot resolve refuse by name with a nonzero exit,
rather than answering from an empty compilation: a composition document listed
beside modules (a composition names the rows it compiles, so the two describe
different programs), two composition documents in one invocation (a composition
document is the compiled unit), and a layer document (a layer is a delta over
the composition that stacks it, so it has no composition of its own; run the
command over the composition instead).

A composition is admitted whole, never as a layer delta, so no row is skipped,
and a non-first-party stack-layer row is compiled under its own untrusted-author
profile. Both are the over-refusing direction, and there is deliberately no
`--trust-host-code` on this path.

The first six take `--root DIR`: the project root row provenance and origins
are recorded against (default: the working directory), the same root `revl
composition` takes. It is ignored for module arguments. `goal audit` takes no
`--root` and resolves a composition against the working directory.

Over a composition with no goal service, `goal audit` prints "no goal service"
and exits 0, as it does over a module (see `revl goal audit` below).

### The boundary-policy doors

Three more commands read the same composition document off their own compile
step rather than the shared one, and all three evaluate the item-33 boundary
policy: `policy evaluate` (the dry run of the gate), `dash --policy` (the
policy-exception queue) and `simulate policy-diff --composition` (the realms a
realm-scoped rule decides by). Each resolves a composition document, refuses
the same three shapes by name, and takes the same `--root DIR`.

Before that, `policy evaluate` reported `clean` and exited 0 over a composition
`revl audit --policy` refuses with a named violation, `dash --policy` showed an
empty pending-decision queue for the same composition, and `simulate
policy-diff` resolved no realms out of the document it was handed, leaving every
action a realm-scoped rule selects undecided.

`policy evaluate` and `simulate policy-diff` exit **2** on these refusals, not
1: on both verbs 1 already means a component would be refused, so a document
they could not read exits with their usage status instead. `dash` exits 1, the
status it already uses for an input it cannot read.

### Files under `.revl/export/`

A file under a `.revl/export/` directory is author-written whoever loads it
(issue #2547): `revl_export`, the one MCP verb that writes to disk, writes
only there, and the MCP server compiles a file there under the authoring
profile by its path alone. Every command below applies the same rule to a
file on disk there, and so does any other compile in the process that names
the file by its path, such as a program that imports the compiler as a
library. Only the MCP server turns it off, inside each request it answers, for
the files it decides by its own rule.

A file that exists on disk and whose path, as named or as it resolves through
symbolic links, has a `.revl/export` directory among its ancestors (compared
case-folded; `.revl/exportX/` is not one, and `.revl/export/../x.rvl` is
`.revl/x.rvl`) compiles under that profile, whether it is named on the
command line or reached by `use`: no `extern` or host block, no reach into
one, no self-minted declassifier, no self-chosen realm. A `note:` line on
stderr names each file the first time it compiles that way, with the way to
compile it as your own: `--trust-exported` where the command takes it,
otherwise copying the file out of the export directory.

The rule decides by the file. Text a program holds in memory and compiles
under a file's name counts when a file is there and the name, as given or as
it resolves, lies under `.revl/export/`; an admission against a running
composition asks by the name as given. Text compiled under a label that is not a
file on disk (a virtual or relative name, a path remembered from an earlier
read, or text held only in memory) does not reach the rule and compiles as
before; that gap is tracked in issue #2563.

`--trust-exported`, accepted by every command except `revl mcp serve` (the
server decides by `--author-trust`) and `revl truc` (its tail is forwarded
verbatim), compiles those files as the operator's own instead. It applies only
to the command it is given to, it is never read from the environment or a
configuration file, and only its full spelling is accepted (`--trust-e` names
no option). It prints one line on stderr naming each file it compiled as the
operator's own. `revl run --pool private` refuses it by name: a pool member
compiles by its own rule. To adopt an exported file for good, copy it out of
the export directory.

---

## Authoring and admission

### `revl compile`

Parse, check, link, and lower `FILES` to a backend IR document.

- `FILES` - one or more sources, or a single composition document (required;
  see [A COMPOSITION document argument](#a-composition-document-argument)).
- `-o`, `--output PATH` - write the IR here (default: stdout).
- `--root DIR` - with a COMPOSITION document argument, the project root row
  provenance and origins are recorded against (default: the working
  directory). Ignored for module arguments.
- `--json-diagnostics` - on rejection, print a structured diagnostic (code,
  guarantee, expected/actual, `fix` hint) instead of the human rendering. A
  refusal of the untrusted-author profile also carries `plain`: one sentence
  for the person who wrote the source, naming their own identifier and no
  internal term, for a product to show in place of the message (issue #3432).
- `--taint-strict` - derive taint sinks and sources with no annotation (item
  249, slice D): a shell/exec/terminal-scoped crossing refuses untrusted
  input, and a web/net/fs/model/input emission mints its origin. Additive: a
  program that already passes without it is unaffected.
- `--bind-realm NAME=REALM` - bind the realm placeholder `realm(?NAME)` to
  `REALM` (repeatable, issue #1728). An unbound placeholder is refused by
  name; G2 is checked after binding.
- `--trust-exported` - compile files under `.revl/export/` as your own, for
  this command only; see [Files under `.revl/export/`](#files-under-revlexport).

The IR document it writes is the input other commands read as a "compiled
composition": `revl diff`, `revl version --against`, `revl profile`,
`revl attest`, `revl plan --manifest`, and `contract check --provider`.

```bash
revl compile app.rvl -o app.ir.json
revl compile app.rvl --json-diagnostics    # CI: parse the rejection
```

### `revl explain`

What a diagnostic code guarantees and how to satisfy it. No sources; it reads
the machine table in `src/revl/diagnostics.py` - `GUARANTEES`/`FIXES` for the
codes of the design catalogue, plus `OTHER_CODES` for every remaining code the
compiler, the gate, the session and the MCP faces emit. So a code a rejection
can hand back has an answer, not just the catalogue ones (issue #2028). The
exceptions are deliberate and are named below.

- `CODE` - a diagnostic code, e.g. `G4` (case-insensitive), required.
- `--json` - machine-readable output.

```bash
revl explain G4
revl explain t3 --json
revl explain r1
```

The two tables cannot drift apart: `src/revl/emitted_codes.py` derives the
emitted roster by walking the emitter sources for the sites that mint a code,
and `tests/test_explain_coverage_2028.py` holds `OTHER_CODES` to
`emitted - GUARANTEES - reserved` in both directions, so a new `code=` site
fails that file until it is explained.

The one exception is the codes the evolution curriculum reserves as tasks an
agent must solve from the refusal itself; `emitted_codes.reserved_codes()`
derives them by the same rule the curriculum uses, and `revl explain` refuses
them on purpose (`HOST-ARITY` is one).

A code that enforces no named guarantee - a verdict about the *run* rather
than about the source - says so: `classify()` reports
`"guarantee": "unclassified"` rather than leaving the field out, so a consumer
has something to branch on. The reserved codes are the deliberate exception
here too: `classify()` adds no machine field of its own for them, and a parse
error still projects the site-specific `fix` the parser attached to the exact
token, which is more use than a canned one.

The text renderer re-spells the same envelope field by field, and
`tests/fixtures/vocabulary_mirror_ledger.json` records the pair, so
`tools/check_vocabulary_mirrors.py` reds if a field the producer emits stops
reaching the terminal - a field the producer emits and the renderer never
reads is invisible to the human. `tests/test_explain_coverage_2028.py` holds
the same edge behaviourally, per entry.

### `revl idiom`

Print the minimal admitted example of one construct and the one or two rules
that make it correct (issue #1701). No sources; it reads the idiom files under
`src/revl/idioms/`. Each hole's `fillSpec` carries the idiom of its construct
already; this command is for reading one by name.

- `NAME` - an idiom: one per construct a fillSpec names (`provide-method`,
  `emission-method`, `component-setup`, `effect-acquire`, `effect-undo`,
  `function`, `test`) and a few served by name only (`spawn`, `subscribe`,
  `match`, `timer`, `try`, `secret`, `capability`, `grant`, `retention`, `secret-value`, `str-concat`, `str-format`). With no name, the list.
- `--json` - the entry as `{name, summary, rules, exampleExpression, example}`.
  The idiom is an example, not a set of fills to submit: `exampleExpression`
  stands inside the example and carries the example component's own names, so
  it is refused if submitted (issue #2115); a hole's
  `fillable.producers[].write` carries the fills.

Every idiom compiles, admits for an untrusted author, and, with its internal
`fill` marker replaced by a hole, yields a fillSpec naming that same construct
(`tests/test_idioms_1701.py`). An unknown name exits 2.

```bash
revl idiom                      # the list
revl idiom emission-method      # one idiom, as text
revl idiom effect-undo --json
```

### `revl context`

The service declarations a component must provide and may require, cut
verbatim from the source with no provider body, so an agent grounds on
signatures instead of reading the composition. Builds from the parse: a
component whose body does not check yet still gets its pack. Each service
carries the clause to write, its providers, the `use` line when it lives in a
non-root module, and a hash that moves on a signature edit and never on a doc
edit ([context.md](context.md)).

- `FILES` - the composition's `.rvl` files, required.
- `--component NAME` - ground this component. Without it, every service the
  files load. An unknown name exits 1 and lists the components.
- `--budget TOKENS` - shrink the pack to fit: docs off, then collapse, from the
  last service backwards. Every service stays named; `fits: false` when even
  the collapsed pack is over.
- `--json` - the rows, the pack, and its token size beside the raw files.

```bash
revl context examples/mediator.rvl --component NotesConsumer
revl context examples/app/notes.rvl --component NotesConsole --budget 200 --json
```

### `revl grammar`

Print the language surface, sized for a prompt, or a machine-readable grammar
of revl source for a grammar-constrained decoder. No sources, except the
`--tool` form below, which needs the files declaring the service.

- `--prompt` - the dense, complete, prompt-pinnable grammar (also shipped as
  `docs/syntax-2.0.prompt.txt`) instead of the short human summary.
- `--format lark|gbnf|ebnf` - a grammar derived from `src/revl/parser.py` by
  reading the parser's code (`src/revl/source_grammar.py`), not copied by hand.
  `lark` is llguidance's Lark dialect, `gbnf` the character-level GBNF the
  llama.cpp server and XGrammar read, `ebnf` a plain form for reading. The
  grammar is an over-approximation of the parser, and semantic checks stay
  with the checker. It still refuses shapes the parser refuses, such as a
  requirement written in a component body (`component C { requires k: S }`)
  instead of on the header. One rule is narrower than the parser, so that a
  constrained decoder cannot write prose: an expression statement that
  follows another statement starts a new line (or follows a `;`). The parser
  would read `the quick brown fox` in a function body as four statements;
  every corpus document the rule refuses is one the compiler refuses too.
- `--category program|component-body|statements|expression|type` - scope the
  grammar to one syntactic slot, so a generator filling a hole is held to that
  slot. Defaults to `program`. The MCP `revl_grammar` tool takes the same
  `format` and `category` ([mcp-reference.md](mcp-reference.md#revl_grammar)).
- `--notes` - where the derivation is looser than the parser: each read it
  models as any token (none today, issue #1698), and each backtracking
  construct.
- `--write` / `--check` - regenerate, or check, the committed `grammar/revl.lark`,
  `grammar/revl.gbnf` and `grammar/revl.ebnf` (run from a checkout). A parser
  change that alters the grammar fails `tests/test_source_grammar_1661.py` until
  `revl grammar --write` is run.
- `--tool Service.operation` - the contract of one service operation, derived
  from its declaration (issue #2704): the JSON Schema of its parameters, the
  GBNF grammar rendered from that same schema, the JSON-Schema dialect, the
  digests, and the operation's declared effect (`emission`, `capabilities`).
  Needs the `.rvl` sources that declare the service. This is the tool half of
  what a `validated` emission already gets for its return type; it changes no
  runtime. The contract is DATA: it does not check argument values against a
  held capability cone, which needs the caller's held set at the host's call
  boundary, so no such check is claimed here. Its `"integer"` is unbounded JSON
  while go, java and rust carry `Int` as an i64; that range divergence is
  pre-existing (the return boundary's schema has it too) and is not repaired by
  this command.

```bash
revl grammar                                      # the short summary
revl grammar --prompt                             # the full surface, to pin in a system prompt
revl grammar --format gbnf                        # a whole program, as GBNF
revl grammar --format lark --category expression  # one expression, for llguidance
revl grammar --check                              # is grammar/ current?
revl grammar --tool Mail.send app.rvl             # a tool's argument schema + grammar
```

### `revl doctor`

Diagnose each backend tier, runtime, and dependency, then smoke-test every
available tier. Each row reports `OK` / `WARN` / `MISSING` with a version and a
one-line reason; the footer counts them. Landed as roadmap item 291.

The report also prints a **toolchain resolution** block: a normalized
`component -> version` map (compiler, python, stdlib stamp, the exact cordis-py
and cordis-ts bindings, node, cargo, javac, go, wasmtime, wasm-tools) with an
absent component shown as `-`. It is the one place to pin a run: capture it on
one box and diff it against another to find the drift that broke a reproduction
(roadmap item 461). The cordis-py row names the exact binding that loads (its
on-disk origin and version when it carries one); cordis-ts reports the version
from its `package.json`.

- `--json` - machine-readable report (for an agent) instead of the table; carries
  the same `resolution` map as a top-level field, so an automation diffs one
  field rather than scraping the per-row detail strings. It also carries a
  `checkout` field, `null` for an installed revl.
- `--no-smoke` - skip the per-tier compile+boot smoke test (report only).
- `--smoke-timeout SECONDS` - per-tier smoke-test timeout (default: 90).

Run from a **source checkout** (not an installed wheel), `doctor` also prints
the one `export PYTHONPATH=...` line that checkout needs to boot a composition:
`<revl>/src`, cordis-py's `src` (the clone `backends/python/setup.sh` makes, the
`CORDIS_PY` override, or wherever `cordis` already imports from) and
`<revl>/backends/python`. When cordis is not found the line carries a comment
with the path it is expected at and `sh backends/python/setup.sh` to fetch it.
`--json` has the same facts as `checkout.pythonpath`, `checkout.export` and
`checkout.cordis`. The recipe that puts this into an MCP client config is in
[guide-ai-agents.md](guide-ai-agents.md#wiring-revl-mcp-serve-into-a-working-session).

```text
$ revl doctor --no-smoke
revl doctor - compiler 2.0.0

  [OK     ] compiler (revl)                   2.0.0  the running compiler
  [OK     ] python backend                    3.14.3  ...
  [MISSING] java backend (JDK)                 no working JDK found ...
  [WARN   ] cordis-py runtime                  'cordis' not importable ...

  8 OK, 3 WARN, 1 MISSING
```

A `MISSING` core tier is what makes another command's "runtime unavailable"
skip make sense; run `doctor` first when a tier behaves unexpectedly.

### `revl scaffold`

Generate a typed, holed composition skeleton from a spec, so an agent fills
holes rather than writing a whole component from a blank file (roadmap item
288, [scaffold.md](scaffold.md)). The skeleton compiles as a draft; admission
refuses it until every `hole[T]` is filled ([holes.md](holes.md)).

- `--service NAME` - the service the component provides (required).
- `--provides KEY` - the provision key (default: the service, lowercased).
- `--component NAME` - the component name (default: `<Service>Provider`).
- `--requires KEY[:Service]` - an injected dependency; repeatable. A bare
  `KEY` defaults its service to `KEY` capitalized.
- `--capabilities CAP` - a boundary the component may emit through;
  repeatable. Only a capability whose boundary is injected (via `--requires`)
  becomes an emission bound; an un-injected one stays a hole, never a silently
  widened permission.
- `--method 'name(p: T) -> R'` - a pure service method; repeatable.
- `--emits 'name(p: T) -> R'` - an emission service method, bound to the wired
  capabilities; repeatable.
- `--config name:Type` - a component config field; repeatable.
- `--resource Type` - the type of the effect-acquired resource (default:
  `<Service>Resource`). A type application like `Map[Str, Str]` names a host
  family whose `Unit`-returning operations a `Unit` method's fill spec lists
  (issue #1948).
- `--no-effect` - omit the acquire/undo effect block.
- `-o`, `--out PATH` - write the `.rvl` skeleton here (default: stdout).
- `--json` - print the skeleton, its obligations, and each hole's fill spec
  as one JSON document.

```bash
revl scaffold --service Cache \
  --requires db:Db --capabilities db \
  --method 'get(k: Str) -> Str' \
  --emits 'put(k: Str, v: Str) -> Unit'
```

Passing `--emits` for a capability whose boundary is not injected is refused
with a specific error rather than binding the emission to "any boundary"; wire
the boundary with a matching `--requires`/`--capabilities` pair, or drop
`--emits` so the method scaffolds pure.

---

## Composition analysis

### `revl composition`

Resolve a composition document's ROW TABLE: the label, claims, component,
config and requires of every row ([composition-rows.md](composition-rows.md)).
Header-only by default, so every row id resolves and the whole wiring renders
without lowering a single component body.

- `FILE` - the `.rvl` document declaring the composition (required).
- `--json` - the row table as JSON instead of the ROWS/WIRING panels.
- `--admit` - also COMPILE the rows the table names and print the resulting
  load order. Resolution alone compiles nothing. Admission is INCREMENTAL by
  default (item 426 S3): a composition with layers compiles its base once, then
  admits only the changed and withdrawn rows into that running manifest, so the
  cost is one compile of the layer delta, not of the whole composition.
- `--full` - with `--admit`, force WHOLE-COMPOSITION admission: every row is
  compiled, never just the delta. The verdict and resulting manifest are
  identical to the incremental default; this is the escape hatch for a
  cross-row rule a per-row admission cannot honour (426 §5.1).
- `--root DIR` - the project root row provenance and origins are recorded
  against (default: the working directory). A document under `trucs/<key>/`
  is scoped to the origin `<key>`; anything else to the project origin `.`.
- `--panel` - print the AUTHORITY PANEL comparing the base composition to the
  folded candidate (item 426 S5, section 8): the TRUST BASIS line, the re-keyed
  crossing tokens with `config:` value digests, the fail-closed headline, and
  the always-printed BLIND SPOTS block. The panel is the approval surface for
  applying layers.

Exits nonzero on a refusal: an unresolvable row, an assertion the component
header contradicts, two rows claiming one `(key, realm)` pair, a config field
the component does not declare or a value that does not fit its type, or a
`requires` outside the row's `granted` set.

```bash
revl composition base.rvl --admit
```

### `revl analyze`

Derive a Petri net from the composition IR - provisions as places, activations
as transitions - and search it by bounded reachability for a dead state, a
marking from which some component can never activate. This is the REACHABILITY
question G2/G3/G7 do not answer ([analyze-liveness.md](analyze-liveness.md), item
438). Report-only: it names the deadlocked cycle, it does not refuse admission.

- `FILE ...` - composition source(s) to compile and analyze.
- `--ir DOC.json` - analyze a precompiled composition IR document instead of
  compiling sources (the analyzed unit is the IR, item 426).
- `--json` - the verdict and findings as JSON.
- `--max-states N` - bounded-BFS state cap (default 20000). A search that hits
  it reports INCONCLUSIVE, never a false "no deadlock" (item 418).
- `--max-tokens N` - per-place token cap (default 64); exceeding it flags
  possible unboundedness.

Exits nonzero only on a PROVEN deadlock (so CI can consume it); zero on a live or
bounded-inconclusive result.

```bash
revl analyze base.rvl
```

### `revl adapt`

Check whether a candidate's provided service can stand in for a required one,
and optionally synthesize the adapter that makes it so.

- `need` - the `.rvl` file declaring the required service (required).
- `candidate` - the `.rvl` file declaring the candidate's provided service
  (required).
- `--need-service NAME` / `--candidate-service NAME` - name the service on
  each side (default: the sole one in the file).
- `--adapt JSON_FILE` - the opt-in map `D` of defaults, drops, merges and
  pairings. Without it, only a structural match is accepted.
- `--emit` - also render the synthesized adapter `.rvl` source, the artifact
  you commit.
- `--name NAME` - component name for `--emit` (default: `Adapter`).
- `--provide-key KEY` - provided key for `--emit` (default: the need service
  name, lowercased).
- `--require-key KEY` - the alias the candidate is required under for
  `--emit` (default: `backing`).

The output carries `chainDepth`: the total composed depth a bridge onto this
candidate would have (1 onto ordinary code). When the candidate is itself a
committed adapter (it carries the section-4 derivation marking), the check
FLATTENS the chain and adds a `chain` array listing the proposed hop and the
committed inner hop end to end, so the review sees the composed loss - every
merge, default and drop across all hops - in one place, not just the last hop's
slice of it. An inner hop whose committed body uses a construct outside the
flagship reconstruction (a per-variant closed merge, an explicit default, a
fabricated field) is reported `opaque`, pointing at that adapter's own
attestation rather than inventing a plan it never ran.

```bash
revl adapt need.rvl candidate.rvl
revl adapt need.rvl candidate.rvl --adapt map.json --emit
```

### `revl layer check`

Resolve every row id in a layered composition and render the folded table with
each row's layer provenance, without lowering any component body. `layer` has
one subcommand, `check`.

- `file` - the `.rvl` document declaring the base composition (required).
- `--json` - the folded row table as JSON, provenance included.
- `--root DIR` - the project root that provenance and origins are recorded
  against.
- `--set @ROW.FIELD=VALUE` - the invocation overlay, the same syntax
  `revl composition` accepts.

```bash
revl layer check app.rvl
revl layer check app.rvl --json --set @db.pool=8
```

### `revl policy evaluate`

Dry-run a boundary policy over a composition and report, per rule, which
clauses pass or fail and why (a fact against a threshold). `policy` has one
subcommand, `evaluate`. See [boundary-policy.md](boundary-policy.md) for the
DSL.

- `POLICY` - the boundary policy file, DSL or JSON (required).
- `PROGRAM.rvl ...` - the source(s) to evaluate against: modules, or a single
  composition document (see [A COMPOSITION document
  argument](#a-composition-document-argument)). A composition compiled as a
  module reported `clean` and exited 0 for a composition `revl audit --policy`
  refuses.
- `--json` - machine-readable per-clause verdicts.
- `--root DIR` - with a COMPOSITION document argument, the project root row
  provenance and origins are recorded against (default: the working
  directory). Ignored for module arguments.
- `--component NAME` - narrow the report to one component.
- `--evidence DIR` - a component entry directory holding an `evidence/`
  bundle, for a bare-source component.
- `--registry DIR` with `--candidate NAME` - evaluate a published registry
  entry instead of a bare source.
- `--trusted-publisher ID` - a publisher id in the operator trust set
  (repeatable).
- `--key PATH` - an attestation verification key.
- `--mcp-scope COMPONENT` - treat COMPONENT as MCP/agent-admitted; `*` means
  every component.
- `--recompute` - run the operator's own local producers (the fault sweep, the
  inverse round-trip, and a cold gauntlet) against the component in hand and
  grade that freshly produced dossier instead of the published bundle. The
  evidence is operator-run at evaluation time, so it needs no attestation root,
  and each facet is marked `recomputed` (as opposed to `published`) in the
  report and in `--json`. A producer whose runtime is absent is skipped, never
  faked, and that facet stays as the published bundle carried it.

```bash
revl policy evaluate prod.policy app.rvl
revl policy evaluate prod.policy app.rvl --json --component Billing
revl policy evaluate local.policy app.rvl --recompute
```

#### Graded outcomes

The hard `requires evidence` rule is unchanged: every clause must hold or the
gate refuses. A policy may also grade the same clauses without gating them,
with a soft rule that names the operator's disposition:

```
component vendored-* requires evidence [attestation valid]
component vendored-* review  on evidence [fault-sweep full] self-attested
component vendored-* canary  on evidence [inverse-roundtrip pass] self-attested
component vendored-* observe on evidence [gauntlet admissible] self-attested
```

A soft rule's failing clause never becomes a violation and never changes the
gate; it contributes to the component's graded `outcome`. The operator declares
only `observe`, `canary` and `review`, and each rule names its own facet and
threshold, so nothing is defaulted. `admit` and `quarantine` are computed: every
hard clause holding (with no soft failure) maps to `admit`; a hard failure maps
to `quarantine` when the policy declares `quarantine required`, and otherwise to
the gate's own `refuse`. When several soft clauses fail, the strictest outcome
wins (`review` over `canary` over `observe`).

The `strength` facet (issue #2804) grades what a recorded promotion verdict
licenses: `strength exact` holds only for an exact verdict, `strength sampled` for
a promoted sample or better. Nothing produces `exact` yet, so the rule below grades
a sampled-only candidate `review` and never `admit`. The clause's `fact` is the
sentence an approver reads: `sampled, 30 observations, failure rate below 0.1 at 95
percent on the paths the window exercised`, or `bound not quotable`, or `1 diverged,
no bound quoted`.

```
component vendored-* review on evidence [strength exact] self-attested
```

The `--json` report carries an `outcome` object per component and one overall
(worst) outcome. Each names the clause that decided it, except `admit`, where
no clause decided anything and `decidedBy` is `null`. The overall outcome is the
whole composition's worst even when `--component` narrows the report:

```json
"outcome": {
  "name": "review",
  "hard": false,
  "decidedBy": {
    "component": "CsvReader",
    "rule": "component CsvReader review on evidence [fault-sweep full] self-attested",
    "facet": "fault-sweep",
    "threshold": "full",
    "fact": "8/12 partial",
    "standing": "self-attested"
  }
}
```

The exit status remains the gate's: a soft-only failure is a graded `review`,
`canary` or `observe`, not a refusal, so it exits 0. The outcome's clause-level
grading covers the evidence and register clauses. When a reach, approval or
tenant rule refuses a component, that component's outcome is `refuse` with
`hard: true`, and its `decidedBy` names the violation's `kind` and `token`
instead of a clause. A document-global refusal such as the
`requires idempotent-teardown` floor forces the overall outcome to `refuse` the
same way, naming the recovery entry, so the outcome never reports `admit` while
the gate refuses. `refused` remains the whole gate's answer. A policy with no
evidence or register rules has no `outcome` section and evaluates exactly as
before.

### `revl simulate`

Simulate a change against a recorded run (roadmap item 468, issue #2713).
`simulate` has two subcommands. `policy-diff` reads two boundary policies and
one write-ahead log and computes the newly-allowed and newly-denied action sets
the change would have made over the crossings that run actually recorded, plus a
blast-radius summary bounded by that recorded action set. `swap` re-runs the
recorded calls into ONE component against a changed version of it, and reports
the first returned value that moved. Both are previews: neither admits, refuses
or mutates, and neither gives live effect authority to the change.

This is not `revl audit --diff`, which re-audits a generation and fails when it
adds boundary crossings but keeps no policy on its path. It is also not
`revl policy evaluate`, which answers the policy-only question over a whole
composition, over the capabilities the composition declares rather than the
ones a run took. `simulate policy-diff` answers what the change would have done
to the actions this run took, and it refuses to answer what one recorded run
cannot say. An action the run never took is invisible here however widely the
new policy opens it; an effect record whose step carried no capability scope is
withheld rather than resolved to the label it recorded; and a realm-scoped rule
stays undecided until the compiled composition supplies the component's realms.

An action is a recorded effect record whose scope names a capability, and the
capability verdict is the gate's own: the diff calls the same
`policy.capability_verdict` the admission refuses by, over the two legs that
predicate reads, the deny-lists and the closed allow-lists. The admission
refuses a crossing on more legs than those two, and the diff reads none of the
rest: the agent-sandbox allow-list, the taint-flow tier, the approval and
declassify rules, the per-component and composition pair rules, the
declaration-strength floors, the evidence bundle and the recovery surface all
decide by facts a WAL does not carry. Every leg is named in
the report and in `--json`, and a recorded pair whose surface moves on one of
them is reported undecided with the leg named, never as unchanged, so a widening
on a leg this diff cannot read is not reported clean.

No writer in this tree records the declared scope, so that definition is the
whole of the action channel: `scope.caps` reaches a record only where a timeline
step was annotated by hand, and the recorder never annotates, so on a WAL a run
wrote every effect record is unscoped and the recorded action set is empty. The
command reports those records as withheld, and exits non-zero on them, rather
than printing an empty diff as a clean change.

`--history` is the crash-recovery artefact, so a history that cannot be read
whole is exactly the shape that artefact is expected to have, and it is withheld
the same way rather than read as a run that took no actions. A torn tail (the
crash itself) and a recording that never reached its `activation-complete`
record are both reported as a finding with no record count, and both exit
non-zero; this is the reading `revl branch` already gives a torn tail
(`branch.py` reports it as a `torn-tail` finding, and the command exits `1` on
findings and residue). A file that is not a recording at all, such as a text
file or an empty one, reaches the same finding.

- `OLD` - the boundary policy in force (required).
- `NEW` - the boundary policy to simulate (required).
- `--history FILE` - the write-ahead log to read (required).
- `--composition FILE ...` - compile these composition sources and take each
  component's realms from them; without one a realm-scoped rule is undecided. A
  single COMPOSITION document is resolved rather than compiled as a module (see
  [A COMPOSITION document argument](#a-composition-document-argument)); as a
  module it named no component at all, so supplying one left the rule as
  undecided as omitting it.
- `--root DIR` - with a COMPOSITION document passed to `--composition`, the
  project root row provenance and origins are recorded against (default: the
  working directory). Ignored for module arguments.
- `--json` - machine-readable output.

Exit status follows the widening: `1` when the change newly allows a recorded
action, leaves one undecided, or withholds a record it could not name (including
every record of a history it could not read whole), and `0` when it only narrows
or changes nothing and every record was named.

```bash
revl simulate policy-diff prod.policy next.policy --history run.wal
revl simulate policy-diff prod.policy next.policy --history run.wal --json
revl simulate policy-diff loose.policy tight.policy --history run.wal --composition app.rvl
```

#### `revl simulate swap`

Re-run a recorded history against a changed component (issue #2713).
`simulate policy-diff` regrades what was recorded; `simulate swap` asks what the
recorded calls into ONE component would have returned if that component had been
the version in NEW. The history supplies the calls and their recorded outcomes;
the changed version supplies the code that is executed against them. The same
component must be declared in OLD and NEW, and the invocation is:

```bash
revl simulate swap old/counter.rvl new/counter.rvl --history run.wal
revl simulate swap old/counter.rvl new/counter.rvl --history run.wal --json
```

The command runs in two slices, and the first is a preflight that runs nothing:
when any of the following is missing it names the fact, prints how to read the
refusal, and exits non-zero without executing a step.

- `complete` - the history is whole. A torn tail (the crash itself), a recording
  with no `activation-complete` record, or one that finished activation but
  carries no `run-complete` shutdown marker is refused: the last is a
  steady-state kill whose post-activation crossings were never accounted, and
  it leaves no torn tail to mark it. A value diff over a prefix cannot report
  the steps it never saw.
- `hostResponses` - every recorded crossing into the swapped component carries
  its recorded outcome. The WAL journals a fenced crossing's `begin` before it
  dispatches and its `complete` with the returned value after, so a `begin`
  with no `complete` is a call whose value is not on the record. The refusal
  names the exact crossing (decision, ordinal, receiver, method), never a count.
- `seedsAndClock` - the history carries a `determinism` record with a seed and
  the clock readings. The record is a precondition on the history, not a value
  this executor reads: the pure subset has no clock or RNG reach, so no
  replayed step can consume it. It is required because the soundness rule is
  stated over the history, and a recorder that writes it is what will make a
  WAL a live run wrote re-runnable; that producer is the next slice.
- `callArgs` - a recorded method takes no parameters. The journal records the
  receiver and the method, not the arguments, so a parameterized method cannot
  be re-run from the record; the refusal names the method and its parameters.
- `recordedSteps` - the history records at least one crossing into the swapped
  component. A history with no such crossing has no recorded call to re-run;
  the command refuses rather than reporting an empty diff as a clean change.
- `purity` - the swapped component is inside the subset this command can
  execute offline: it requires no service, carries no config, its activation
  body is nothing but `provide` steps, and every provided method body is a
  `return` of a pure expression (literals, arithmetic, fields, and calls to
  user-declared `fn`s). A component that would need a host response, an effect,
  an emission, an await or a clock is refused with the reason named, because
  the command has no live world to supply it and must not acquire one.

Only when the preflight is clean does the re-run happen. Each recorded crossing
into the component is executed in recorded order, OLD first: if OLD cannot
reproduce the recorded outcome the history is not a replay of that version, and
that is reported (`not-reproducible`) rather than papered over. Then NEW is
executed and its returned value compared with the recording. The first step
whose value moved is named (`firstDifference`, with the recorded and new values)
and the re-run STOPS there; dependency tracking between a changed value and a
later crossing is not defined yet, so nothing downstream is claimed. A value
difference exits `1`.

The execution is the emitted py backend run in-process against a stub context
that can only provide, set and get: no cordis, no fiber, no workspace, no file,
no socket, no clock, no subprocess. That is why the purity gate is a refusal and
not a warning: the command must never dispatch a host call. The history is read
and never written, and `--json` carries the same document a caller can gate on
(`replayable`, `missing`, `steps`, `firstDifference`, `blastRadius`).

The report also carries a static surface diff of OLD against NEW (provided keys
and methods, required keys, the audit graph's emissions and capabilities, and
the activation lifecycle), computed without running the component, so a
lifecycle or capability change is visible even when the preflight refused to
execute. The command cannot say whether a newly declared capability would be
ALLOWED or DENIED, because the history carries no per-crossing admission verdict
and the policy is not an input here; `simulate policy-diff` answers that over
the recorded action set.

- `OLD` - the component version that produced the recording (a `.rvl` source,
  required).
- `NEW` - the changed component version, same accepted form (required).
- `--history FILE` - the write-ahead log to re-run (required).
- `--component NAME` - the component to swap when OLD or NEW declares more than
  one; without it each document must declare exactly one component.
- `--json` - machine-readable swap report.

Exit status: `0` when the history is replayable, OLD reproduces every recorded
step and NEW changes nothing; `1` when the preflight names a missing fact or the
first difference is found (including an outcome OLD could not reproduce); `2` on
a usage, read or compile error.

### `revl audit`

The composition manifest plus the G8 boundary surface: which emissions each
component can perform and the capabilities each crosses.

Also prints the **retention surface** (roadmap item 308 F10) when the
composition has one: every declared position at which a resource handle leaves
revl's sight - a resource-carrying parameter of a non-inverse extern, or of a
service method whose implementation may live host-side. This is report-only and
refuses nothing: the ownership checks refuse a borrow that escapes through a
revl position, but a host body that keeps the handle it was handed escapes
through a surface the declaration does not describe, so the frontier is listed
for review instead. A row is a may-retain, and an absent row is not a proof of
non-retention. Declared inverses are excluded: teardown closing a handle is the
contract working, not a hazard.

`--json` also carries one derived `inverse` class per extern crossing, so a
reviewer gets a single answer to "how can this be undone, and how far can the
undo be trusted" instead of reading the recovery, approval and compensation
documents separately. The closed vocabulary is `declared` (an exact inverse the
author declared), `generated` (an exact inverse derived from trusted metadata;
reserved, no current declaration produces one), `compensation` (a best-effort
offset), `forward` (irreversible, recovered forward by a safe re-issue),
`irreversible`, and `unknown`. `unknown` is a value, never a missing field. No
class is inferred from a name or a shape: an inverse is accepted only from a
declaration or from trusted metadata, and anything else is `unknown`. The
meanings and the drift rule are in
[interchange-format.md](interchange-format.md#the-inverse-class) and
[audit-diff.md](audit-diff.md#inverse-provenance-drift).

A `FILES` argument may be a MODULE or a single COMPOSITION document. A
composition is RESOLVED before it is audited (roadmap item 439): its rows are
compiled and the providers a `remote` row SYNTHESIZES are on the surface with
their folded `net.<host>` reach, so a composition that crosses to a peer over
the network audits as the crossings it makes. Before that the command compiled
its arguments as modules, and a composition, which declares no module-level
component, rendered an empty surface and exited 0. An empty audit surface reads
as an absence of authority, so that silence failed open.

The shapes the command cannot resolve refuse by name with a nonzero exit,
rather than rendering an empty surface: a composition document listed beside
modules (a composition names the rows it compiles, so the two describe
different surfaces), two composition documents in one invocation (a composition
document is the audited unit), and a layer document (a layer is a delta over
the composition that stacks it, so it has no boundary surface of its own; audit
the composition instead).

`--deploy-map MAP` (issue #2725) adds the participant-class view for a deploy
map: one line per process with the class derived from the declarations of the
components it holds (`prepare-reversible`, `deferred-irreversible`,
`recoverable-forward`, `compensable`, `irreversible`,
`irreversible-needs-approval`, or `no-crossing`). A participant with several
crossings takes the worst class. The command REFUSES (nonzero) a plan that
orders an `irreversible-needs-approval` participant before a participant that
can still fail, naming both; the same derivation is what `revl deploy` appends
to its plan-time admission, so the report and the gate cannot disagree.
`--json` carries the table under `participantClasses` (plus `participantRefusals`
when refused), additively and only when the flag is given. Not accepted with
`--policy` or `--diff`.

A composition is admitted whole, never as a layer delta, so no row is skipped
out of the surface being counted, and a non-first-party stack-layer row is
compiled under its own untrusted-author profile. Both are the over-refusing
direction. There is deliberately no `--trust-host-code` here: an audit that had
to be told to trust the code it is enumerating would be answering a different
question.

- `FILES` (required).
- `--json` - machine-readable output. This is the **supported surface for
  consumers**: a versioned, schema-published document
  ([interchange-format.md](interchange-format.md)). The default (prose) render
  is for people and is **not** a stability contract; its wording may change
  between releases. Parse `--json`, not the prose.
- `--wal FILE` - with plain `--json`, add the observed runtime ceiling records
  from one WAL as `runtime_ceilings`. Each record carries its WAL sequence and
  the calls, bytes, and elapsed values recorded for its budgeted crossing. The
  field also reports whether the activation completed and whether the WAL has a
  torn trailing record. It does not include effect arguments or error details;
  it cannot be combined with `--policy` or `--diff`.
- `--root DIR` - with a COMPOSITION document argument, the project root row
  provenance and origins are recorded against (default: the working
  directory), the same root `revl composition` takes. Ignored for module
  arguments.
- `--diff PREV.json` - authority-drift gate: re-audit and FAIL (nonzero) if
  the new generation ADDS boundary crossings not in `PREV.json`, or if a
  stable crossing weakens or widens: a weaker reach or `inverse` class, a
  wider capability scope, a new host backend body, a dropped or weakened
  recovery, a weakened register floor, or a raised emission ceiling
  ([audit-diff.md](audit-diff.md)).
- `--accept CROSSING` - acknowledge one gated token (an added crossing, or a
  token such as `inverse:<name>`, `scope:<component>:<label>` or
  `backend:<extern>:<backend>`), so it no longer fails `--diff` (the token
  printed after `+`); repeatable.
- `--accept-all` - acknowledge every gated token under `--diff`.
- `--policy POLICY` - boundary-policy gate (roadmap item 33): evaluate a
  policy file over the audit graph and REFUSE admission (nonzero) if any
  component reaches a capability it may not ([boundary-policy.md](boundary-policy.md)).
- `--mcp-scope COMPONENT` - treat `COMPONENT` as MCP/agent-admitted so the
  policy's `mcp` sandbox allow-list applies to it; repeatable, `*` = every
  component.
- `--placement PLACEMENT` - a TOML/JSON placement map. Also prints the item-411
  sandbox envelope per sandboxed process, and each model role's binding per
  host with the model bindings digest (item 515,
  [model-scheduling.md](model-scheduling.md)). A placement whose routed model
  actions cannot be scheduled exits nonzero with the scheduler's refusal.
  Human output only; the `--json` body is unchanged.
- `--recovery` - also print the item-309 recovery view: every inverse, deferred
  emission, and compensation with its replay class (free / fenced /
  human-finish) and idempotency register. Human output only.

### `revl goal audit`

The termination-contract blind-spot report: the class-(c) capabilities a run
reaches that no criterion in its own contract observes. A pure function of a
compiled IR, with no session, policy or runtime involved. `goal` has one
subcommand, `audit` (roadmap item 441,
[441-goal-contracts.md](design/441-goal-contracts.md) §5.2,
[458-termination-language-surface.md](design/458-termination-language-surface.md) §7).

- `files ...` - the composition source(s) to audit (required).
- `--json` - machine-readable output.

```bash
revl goal audit app.rvl
revl goal audit app.rvl --json
```

### `revl replay`

Replay-mode readiness over a durable write-ahead log (roadmap item 250,
Slice 3b, [250-slice3b-replay-modes.md](design/250-slice3b-replay-modes.md)).
For each mode - `exact`, `tool-only`, `model-substitute`, `counterfactual` - it
reports whether the WAL's durable model decisions carry enough to inform that
mode and what a live executor would still need. It reads the record and runs
nothing, the same offline-reader contract as `revl branch` and `revl compare`.

For each verified decision it also reports two per-entry replay verdicts
(issue #2808): `fromRecord` (the recorded answer can be served without calling
the model, true only when the evidence retained the completion) and
`rederivable` (the answer can be reproduced from the prompt, false when the
host returned only a summary or kept the reasoning span hidden). The plan
names which crossings had an opaque reasoning span and how many; the span
itself is never written, only its visibility and the host-reported size.

- `WAL` - a write-ahead log, ideally one written by a Slice-3a runtime that
  recorded its model decisions (required).
- `--mode <mode>` - report readiness for one mode only, instead of all four.
- `--under POLICY` - counterfactual incident replay (roadmap item 467,
  [467-counterfactual-replay.md](design/467-counterfactual-replay.md)):
  recompute this policy's reach rules over the crossings the WAL recorded and
  name the first dangerous crossing. Without a candidate the question is not
  answerable from the record, because a crossing's capability token is not on
  the WAL, and the command says so and exits 1.
- `--candidate FILE...` - the candidate composition to resolve each recorded
  crossing's capability token from and to admit under `--under`. It is compiled
  statically, so no live effect fires. Repeat the flag to give more than one
  composition; only `--probe` compares them.
- `--probe` - with `--under`, print the probe report instead (issue 2806, Slice
  1): one row per `--candidate` composition with the candidate's content hash,
  the number of recorded crossings regraded, the number the candidate does not
  declare, the newly refused and newly allowed counts, the first dangerous
  crossing and the bounds. A row that regraded fewer crossings than the record
  holds, or a record with no crossings, is marked as a coverage gap rather than
  read as clean: a `COVERAGE GAP` line in the text report and `coverageGap:
  true` in the `--json` row. It is ordering evidence
  only: a clean row admits nothing and a refused admission does not fail the
  command, which exits 0 whenever the report is produced.
- `--json` - machine-readable output.

Which modes run and which only report readiness:

- `exact` runs through the Python executor `revl.replay_branch.replay_exact`
  (the live half of Slice 3b); `revl replay --mode exact` on the command line
  still reports readiness only, and reports `exact` plannable when every
  decision carries a verified, retained completion. A recorded branch is
  re-run with every model crossing answered from its recorded
  `model-decision` record, and no model is called. Only a completion
  retained in VERIFIED sealed evidence is served, so the run needs the
  evidence key. Exact replay rests on the recorded response, never on
  re-sampling with the recorded seed or temperature. A crossing with no
  servable answer stops the replay with a named refusal
  (`no-decision-recorded`, `not-sealed`, `no-key`, `not-verified` or
  `no-retained-completion`). A completion over a `secret` or `confidential`
  input is never retained, so such a crossing is refused, not served. The
  parent WAL is only read: the re-run records onto a separate branch WAL
  whose first record is a `fork-branch` lineage record naming the parent.
- `tool-only`, `model-substitute` and `counterfactual` still report readiness
  only (`executable: false`).

```bash
revl replay run.wal
revl replay run.wal --mode exact --json
revl replay incident.wal --under policy/new.toml --candidate candidate.rvl
revl replay incident.wal --under policy/new.toml --probe --json \
  --candidate narrow.rvl --candidate wide.rvl
```

### `revl diff`

Semantic composition diff: the IR-level structural delta between two
compositions (components added/removed/changed, emissions gained/lost,
provide/require edges added/broken). The PR-review tool for agent-generated
compositions (roadmap item 123, [revl-diff.md](revl-diff.md)).

- `BEFORE` - the earlier composition: a compiled IR/interchange JSON
  (`revl compile -o` or `revl audit --json`) or a `.rvl` source (required).
- `AFTER` - the later composition, same accepted forms (required).
- `--json` - machine-readable delta.

```bash
revl diff before.ir.json after.rvl
```

### `revl migrate`

Plan one component version change against the real consumers in a composition
(issue #2685). Read-only: it joins the semantic diff, the derived semver bump,
the consumer compatibility predicate, the declared state hand-off and, with
`--policy`, the operator's boundary policy, and reports what a migration would
require. It compiles its inputs, admits nothing, swaps nothing and writes no
file.

- `OLD` - the old version of the component: a compiled composition document
  (`revl compile -o`) or a `.rvl` source (required).
- `NEW` - the new version, same accepted forms (required).
- `--against COMPOSITION` - the compiled composition whose real consumers
  decide compatibility (required). It must carry each consumer's required
  service (`requires` as a `{key: service}` map), which a compiled composition
  does; an `revl audit --json` report carries only key lists and is refused. It
  must also still run the OLD version: a composition already compiled against
  NEW is refused, because its consumers no longer pin the interface the plan
  is asking about.
- `--policy POLICY_FILE` - a boundary policy
  ([boundary-policy.md](boundary-policy.md)), evaluated over the composition as
  it would stand after the migration: the old version's components replaced by
  the new version's. See "The boundary policy" below.
- `--json` - machine-readable plan. Exit status is 0 whenever a plan is
  produced; unreadable or insufficient inputs are nonzero. The classification
  travels in the plan, so a CI gate can decide on `classification` without this
  command taking a side.

The plan reports the changed provisions, the derived bump, each real consumer,
the authority delta and the state hand-off. Classification is read off those
facts only:

| classification | meaning |
| --- | --- |
| `refused` | a real consumer cannot move (its pinned shape broke), the declared state hand-off cannot cross the swap, or the boundary policy refuses the composition after the migration |
| `needs-approval` | the new version widens the measured authority surface (a new crossing or host backend, a weakened reach, a widened emission capability or emission ceiling, a dropped or weakened recovery), the policy requires an approval for a capability the new version reaches, a consumer needs an authored adapter, or the successor drops the predecessor's state |
| `needs-handoff` | the successor declares a compatible state hand-off; live state must cross the swap |
| `needs-canary` | every real consumer can move, but the interface changed; exercise it on a canary slice first |
| `safe` | no consumer work, no authority widening, no state crossing |

Each consumer is `movable`, `needs-adapter` (an adapter is synthesizable, see
`revl adapt`) or `blocked`, with the failing service difference when one
exists. The adapter check uses the predicate's default opt-in map; an authored
opt-in is supplied through `revl adapt --adapt`. The plan also reports whether
the old version is removable (no consumer is still pinned to it) and whether a
rollback is proven possible. `realm` is the empty string for the shared realm.

#### The boundary policy

With `--policy`, the plan carries a `policy` block and the policy can refuse or
gate the migration. The composition is evaluated before and after the
migration, by the same `policy.evaluate` and approval admission the gate runs,
and only what the migration changes counts:

- `new` - a violation the migration introduces. Any kind but an approval
  requirement refuses the plan (`refused`). A capability the policy marks
  `requires approval` that the new version reaches makes it `needs-approval`:
  the policy permits the reach once an approval is obtained and threaded, so the
  plan names what to obtain. The gate still refuses the composition until that
  approval edge is in the code.
- `preexisting` - a violation the composition already has before the change.
  It is reported, never blamed on the new version, so a composition that is
  already out of policy does not read as refused by every plan.
- `resolved` - a violation the migration removes.
- `undecided` - the count of evidence rules, which read the candidate's
  published evidence at the gate and cannot be decided from a compiled
  document. They are reported, not failed for want of evidence. Register
  floors read the audit alone and are decided like any other rule. The `mcp`
  sandbox profile applies to components admitted through the MCP session, which
  a plan has none of, so it never selects.

No rule is added for migration. "Refuse any widening" is written the way it is
for admission, as an allow-list: `component * may reach llm` refuses a version
that starts reaching `mail`. A policy does not override the measured facts: a
widening the policy allows is still `needs-approval`. A policy file that does
not parse, or cannot be read, is an error (exit 1), never an empty policy.

A plan is not a gate: `migrate` reports and never admits.

```bash
revl migrate cache_v1.rvl cache_v2.rvl --against production.json
revl migrate old.ir.json new.ir.json --against comp.json --json
revl migrate cache_v1.rvl cache_v2.rvl --against production.json --policy boundary.policy
```

### `revl version`

Derive the required semver bump from the interface diff against a previous
composition ([derived-versioning.md](derived-versioning.md)). The bump is a
measurement of the change, not a policy choice.

- `FILES` (required).
- `--against PREV.json` - a previous compiled composition document to diff
  against (produce one with `revl compile <sources> -o prev.json` or
  `--emit-manifest`).
- `--current-version X.Y.Z` - the previous composition's declared version;
  when given, the computed next version is printed too.
- `--emit-manifest` - print the compiled composition document (the diff input
  a later `--against` reads) and exit, instead of deriving a bump.
- `--root DIR` - with a COMPOSITION document argument, the project root row
  provenance and origins are recorded against (default: the working
  directory). Ignored for module arguments. See
  [A COMPOSITION document argument](#a-composition-document-argument): a
  composition compiled as a module derived "the interface is unchanged" for a
  composition whose rows had changed.
- `--json` - machine-readable derivation.

### `revl changelog`

Derive a release note from the interface, structural and authority delta
between two compositions. The semver headline comes from the same interface
diff `revl version` uses.

- `--from OLD` - the earlier composition: a compiled IR/interchange JSON
  document (`revl compile -o`, `revl audit --json`) or a `.rvl` source
  (required).
- `--to NEW` - the later composition, same accepted forms (required).
- `--format {markdown,json,plain}` - `markdown` is the stable release-note
  skeleton (default), `json` the structured document a registry or bot
  consumes, `plain` the skeleton with no markup.
- `--json` - alias for `--format json`.
- `--no-semver` - skip the semver headline (structural + authority changelog
  only); implied when an input carries no interface table.
- `--current-version X.Y.Z` - the earlier composition's declared version; with
  it, the computed next version is printed in the headline.
- `--title TEXT` - an opaque header line for the Markdown note. It never
  enters a derived line.

```bash
revl changelog --from v1.ir.json --to v2.ir.json --current-version 1.4.0
revl changelog --from old.rvl --to new.rvl --json
```

### `revl update`

Check a GitHub release feed for a newer revl, verify the release and stage it
under the update home ([updates.md](updates.md)). Applying a staged release to
a running composition is the operator MCP surface, not a CLI side effect.

Each release carries a `release.json` asset beside its artifacts: version, tag,
commit, artifact sha256 values, pins, and a compatibility statement
(`gateApi`, `irVersion`, `minPython`, `live`, `hostChanges`). A repository with
no manifest resolves through its newest semantic tag and is marked
`tagFallback`, which is never applied automatically.

Common feed options:

- `--repo OWNER/NAME` - the feed (default `$REVL_UPDATE_REPO` or `inso1337/revl`).
- `--project NAME` - the project the manifest must declare (default: the feed's name).
- `--channel stable|prerelease` - the release channel (default `$REVL_UPDATE_CHANNEL` or `stable`).
- `--token-env VAR` - the environment variable holding a token for a private feed (default `REVL_UPDATE_TOKEN`).
- `--api-base URL` - GitHub REST base for a mirror (default `$REVL_UPDATE_API_BASE` or `https://api.github.com`).
- `--manifest PATH_OR_URL` - read that manifest instead of resolving the feed; validation is identical.
- `--home DIR` - the update home (default `$REVL_UPDATE_HOME` or `~/.revl/updates`).
- `--timeout SECONDS` - network timeout (default 20).
- `--json` - machine-readable report.

#### `revl update check`

Compares `compiler_version()`, `gate_version()`, the running IR revision and
the interpreter with the newest release. Reports the semver bump, whether the
release declares itself live-safe, whether the host satisfies its declared
gate, language and Python requirements, and the artifact names and sizes.
Exit codes: 0 up to date, 10 update available, 2 error.

#### `revl update fetch`

Downloads the release artifact, verifies its sha256 against the manifest,
extracts it safely under the update home and writes a `provenance.json` beside
the sources. A corrupt artifact, a hash mismatch, or an archive entry that is
absolute, climbs with `..`, carries a backslash or drive, or is a link is a
refusal; nothing is written outside the staging directory. Nothing is compiled
or executed.

#### `revl update status`

Prints the running identity, the staged releases and the tail of the update
journal in the update home.

### `revl contract`

Federated contracts between sovereign compositions ([federation.md](federation.md)).
Two subcommands:

`revl contract export FILES`

- `FILES` (required).
- `--consumer LABEL` - a name for the consumer, echoed into the artifact and
  its verdicts (default: none).

Projects composition A's compiled IR into its consumer surface: the pinnable
contract of everything A requires from a provider.

`revl contract check`

- `--consumer A-pinned.json` - the consumer surface a provider must satisfy
  (produce it with `revl contract export <A-sources>`), required.
- `--provider B ...` - the provider's current composition: its `.rvl` sources
  (compiled here), or a single compiled manifest `.json`; required, one or
  more.
- `--json` - machine-readable verdict.

`check` FAILs (nonzero) on a §5 drift that breaks the pinned surface.

### `revl query`

Ask the composition a question ([queries.md](queries.md)). Static verbs read
source; the two historical verbs read a recorded run. Every verb takes
`--json`.

Static (over source; each takes `TARGET FILES`):

- `emits-to TARGET FILES` - who emits to a service key, `key.method`, service
  or extern?
- `withdraw COMPONENT FILES` - what breaks if this component is withdrawn (the
  reactive cascade)?
- `depends-on TARGET FILES` - who depends on a provision key or service?
- `reaches COMPONENT FILES` - the transitive boundary surface of one component.
- `drift SERVICE FILES` - which providers and call sites a service interface
  change implicates. Adds `--gains METHOD` and `--loses METHOD` (each
  repeatable) to model a method the service would gain or lose.

Every static verb's `FILES` may be a single COMPOSITION document instead of
modules, and each takes `--root DIR` (see [A COMPOSITION document argument](#a-composition-document-argument)). A composition
compiled as a module answered "unknown component" for every name its rows
define.

Historical (over a recorded run):

- `emitted-between --timeline FILE --from X --to Y [--component C]` - which
  emissions crossed between steps X and Y of a replay recording JSON (a
  `revl_timeline` dump). `--from`/`--to` are inclusive step indices.
- `touched COMPONENT [--trace FILE] [--timeline FILE]` - everything a
  component touched during its life: `--trace` is a lifecycle JSONL
  (`revl run --trace`), `--timeline` a replay recording for the
  effects/emissions.

Live mode is session-bound and has no one-shot CLI entry; use the MCP
`revl_live_query` verb instead.

---

## Deployment and lifecycle

### `revl plan`

Dry run for admission: the delta a swap would produce, without applying it
([plan.md](plan.md)).

- `FILES` (required).
- `--manifest RUNNING.json` - compiled IR document of the RUNNING composition
  (as written by `revl compile -o`); omit for a cold start.
- `--replacing NAME` - a running component withdrawn in this admission
  (renames); repeatable.
- `-o`, `--output change.plan` - serialize an EXECUTABLE plan artifact
  (basis for drift, ordered ops, resulting IR); apply it with `revl apply`
  ([apply.md](apply.md)).
- `--json` - machine-readable output.

### `revl apply`

Execute a `revl plan -o` artifact against a live composition: drift-refuse,
verify each step, roll back on failure ([apply.md](apply.md)).

- `plan` - a plan artifact written by `revl plan -o` (required).
- `--against RUNNING.json` - boot this composition as the live pre-state
  instead of the plan's own; drift is refused if it differs from the plan's
  basis.
- `--json` - machine-readable output.

### `revl undo`

Operator undo: replay a generation history and return to an earlier generation
THROUGH THE GATE ([generation-history.md](generation-history.md)). The target's
sources are re-admitted, so a now-rejected target is refused, not forced.

- `history` - a `revl.generation-history` document (the session's history
  export), required.
- `--to GEN` - a recorded generation number to return to; omit to undo to the
  immediately previous generation (N−1).
- `--json` - machine-readable output.

### `revl canary`

Progressive delivery for one slice: run a candidate on a designated realm,
compare recorded worlds (replay), and prove the revert clean so the other
tenants are untouched ([verified-canary.md](verified-canary.md)).

- `FILES` - the running (baseline) composition's `.rvl` files (required).
- `--candidate FILE` - the successor generation of the slice's provider;
  repeatable, required.
- `--slice REALM` - the designated slice, a named realm (a tenant, a sandbox);
  required.
- `--provider COMPONENT` - the slice's provider to canary (only needed when
  the realm serves several).
- `--promote-to BACKEND` - report a promote (swap the remainder) admission
  verdict for this tier.
- `--json` - machine-readable, versioned report document.
- `--no-residue-proof` - skip the runtime teardown proof (static survivors
  proof only; use where cordis is unavailable).

### `revl promote`

Decide a promotion from RECORDED evidence (issue #1192): read a declared plan
and a recorded shadow window, check both against the composition the window was
taken over, run the composition → schedule → gate walk over them, and print the
verdict ([558-shadow-scheduling.md](design/558-shadow-scheduling.md)).

The verb decides; it does not land. Exit 0 means a `PROMOTE` whose replay
comparison actually ran; every other outcome (`REFUSE`, `REVERT`, a
malformed document, an unresolvable generation) exits non-zero.

The authority diff is measured from `FILES` and `--candidate`, not taken from
the plan: a candidate that widens any authority axis is refused
`authority-widened` even when the plan's `authority_diff` is empty.

- `FILES` - the running (incumbent) composition's `.rvl` files; the window's
  worlds are derived from these and the candidate generation (required).
- `--candidate FILE` - the successor generation of the slice's provider;
  repeatable, required.
- `--plan PLAN.json` - the declared plan document (`revl.shadow-plan`): the
  roles, the authority diff, the layer classes, and the stated threshold the
  promotion is judged against (required).
- `--window WINDOW.json` - the recorded shadow window document
  (`revl.shadow-window`): the schedule, the accumulated crossings, and both
  sides' sealed model-decision records (required).
- `--evidence-key PATH` - the model-decision evidence key, for checking the
  window's seals. Omit to run without one: an unverifiable record is refused,
  never admitted unchecked.
- `--json` - machine-readable, versioned verdict document.

The comparison is item 496's replay walk over the two generations' recorded
worlds, so a divergence is attributed to an exact (component, realm) step and
named; a stated metric is never what promotes.

Not to be confused with the peer pool's `promote`, the verb issue #1198 adds as
`revl pool promote` (item 546,
[550-private-peer-pool.md](design/550-private-peer-pool.md)). That one raises a
*peer*'s tier inside a private pool; this one promotes a *generation*. The two
share only the word.

### `revl repair`

The repair loop (roadmap item 62): a faulting component fixes itself within
policy - regenerate/reuse → gauntlet → policy → widening-ack → hot-swap,
unattended, with an incident dossier ([repair-loop.md](repair-loop.md)).

- `FILES` - the running composition to repair (required).
- `--component NAME` - the faulting component to repair (required).
- `--trace FILE` - a JSONL causal trace (`revl run --trace`): the fault's why.
- `--candidate FILE` - the regenerated repair source(s), a whole composition
  to swap in; repeatable.
- `--self-repair-policy FILE` - which components may self-repair and which
  capabilities a repair may touch; absent = closed (nothing self-repairs).
- `--boundary-policy FILE` - an item-33 boundary policy for the reach gate.
- `--predicate EXPR` - a bisect predicate to slice the fault to a step.
- `--accept CROSSING` - acknowledge a widening crossing (item-21 ack token);
  repeatable.
- `--plan` - run every gate but do not swap (a rehearsal).
- `--no-record` - load without recording (disables the timeline slice; the
  loop still runs).
- `--json` - print the incident dossier as JSON.

### `revl quarantine`

Prove an untrusted Str-surface candidate in the wasm sandbox (roadmap item 45):
grade it with the gauntlet, then run its lifecycle + fault battery as a
standard component under wasmtime, where an escape is a trap, not an incident
([quarantine-tier.md](quarantine-tier.md)).

- `FILES` (required).
- `--json` - machine-readable report.
- `--service NAME` - WIT interface name to group the candidate's Str-surface
  functions under (default: the sole declared service, else `Candidate`).
- `--policy POLICY` - a boundary policy (item 33): with `quarantine required`,
  the admission decision reports whether the candidate is admissible.
- `--require-runtime` - fail (exit 3) instead of exiting 0 when
  wasm-tools/wasmtime are absent, so the substrate battery could not actually
  run.

---

## Running and recovery

### `revl dev`

Run the exemplary web app under one parent process: Vite serves the frontend
and the Python Cordis driver boots the `.rvl` composition (roadmap item 724).
This is the local-development entry point; `revl run` is the same lifecycle
without the frontend.

- `files` - the `.rvl` app source (default: `examples/app/notes.rvl`).
- `--frontend DIR` - the Vite frontend directory (default: `frontend/`
  alongside the app source). It must exist and contain a `package.json`.
- `--host HOST` - the Vite bind host (default: `127.0.0.1`, loopback).
- `--port PORT` - the Vite port (default: `5173`). `0` is refused (exit 2)
  before anything is spawned: it asks Vite to bind an arbitrary free port, so
  the banner could not name the URL it printed.
- `--once` - boot the app, prove teardown has no residue, and exit.
- `--no-frontend` - boot only the app host, useful for diagnosing lifecycle
  failures without a frontend in the way. No Vite is spawned and no banner is
  printed, so `--port` is inert and is not validated.

```bash
revl dev                                  # examples/app/notes.rvl + its Vite frontend
revl dev myapp.rvl --frontend web --port 5180
revl dev --once                           # CI: boot, prove no residue, exit
revl dev --no-frontend                    # app host only
```

The app source is compiled and admitted before Vite is spawned, so a source
error reports with its `compile` or `admission` line and no port is bound. Vite
is started with `npm run dev`, and `npm` must be on `PATH`.

The banner names the URL the frontend is served on, so Vite is told not to
move: the child runs with `--strictPort`. A port already in use therefore exits
3 naming that port, instead of Vite quietly auto-incrementing to the next free
port behind a banner that still advertises the requested one. The same exit 3
covers a frontend whose dependencies are not installed; install them with
`npm ci` in the frontend directory, which resolves from the committed
`package-lock.json` and needs no peer-deps escape hatch.

The WebUI coeffect is a real scoped Cordis provision rather than a
process-global bridge: the development adapter records the entry the
composition registered, rejects an inline substitute or a path that escapes the
app root, and is withdrawn during normal LIFO teardown. Everything else -
compile, admission, config, boot and teardown - reuses the `revl run` driver, so
the two commands have precisely the same semantics.

### `revl run`

Boot a composition on a Cordis runtime and stream the lifecycle/host trace.
Holds and opens a REPL by default; `--watch`, `--once`, or `--plan` change that.

- `FILES` (required). A file under `.revl/export/` compiles under the
  authoring profile unless `--trust-exported` is given; see
  [Files under `.revl/export/`](#files-under-revlexport).
- `--backend {py, ts, rust, java, wasm, go}` - target runtime tier (default:
  `py`). All six boot live: `py` in-process, the rest each as a separate
  process over the bridge seam. A missing runtime is a skip with a reason and
  a nonzero exit.
- `--config FILE` - TOML/JSON file of `component-name = { ... }` config tables.
  Refused with `--placement` (issue #4186): a placement cuts each process only
  its own components' tables, so the placement file's own `[config]` table is
  the one door there.
- `--env FILE` - TOML/JSON file of flat `name = value` environment values,
  injected into the composition's `boot` component. Its `config {}` block is the
  ENVIRONMENT CONTRACT (item 350): a `--config` table naming the boot component,
  an `--env` key the contract does not declare, a missing required field, or a
  value outside a declared `under "<prefix>"` / `in [...]` bound each refuse the
  boot before any runtime is imported. See
  [environment-binding.md](environment-binding.md).
- `--providers FILE` - JSON/TOML provider configuration binding each
  `model role` to a runtime adapter (OpenAI-compatible, Anthropic Messages,
  Gemini). The composition's model `requires` keys are then served by those
  adapters. Checked before any runtime is imported: an `on_device` role bound
  to an endpoint off the device, a crossing on an unbound or undeclared role, a
  binding that reaches past its role, a credential written into the file, or
  an unset credential variable each refuse the boot. py tier only. `--plan`
  prints the bindings. With `--placement`, each process serves the model keys
  its components require, and an `ollama` role is loaded on the device the
  model schedule chose and unloaded at teardown, with the model in the residue
  proof. See [model-providers.md](model-providers.md) and
  [providers-ollama.md](providers-ollama.md).
- `--watch` - watch the sources and recompile on change; a rejected edit is
  refused and the run keeps going. Ambient host provisions (`revl dev`'s
  WebUI host, the `--providers` model hosts) belong to the run, not to one
  generation, so a reload keeps them provided. An edit that changes what the model hosts serve (a key, an
  operation, a role, or a binding in the provider file) is refused, because
  the hosts are bound at boot; restart the run to rebind them (issue #1569).
- `--record` - record the effect accumulator so the REPL can step backwards
  (`:timeline`, `:back k`); see [replay.md](replay.md).
- `--wal FILE` - persist the effect accumulator as a durable write-ahead log
  (implies `--record`). On restart, `revl recover --wal FILE` rolls forward or
  back with a checked verdict ([crash-recovery.md](crash-recovery.md)). With
  `--placement`, each process writes its own WAL (`FILE.<process>`) and FILE
  is the run's index; py processes only, unsandboxed, and no `revl swap`
  ([section 5d](crash-recovery.md#5d-recovering-a-placement-run-issue-1477)).
- `--receipts-out FILE` - at teardown, write a signed, chained receipt per
  consequential action the run's WAL recorded (issue #2757, see
  [`revl receipts`](#revl-receipts)). A plain run journals emission crossings;
  deferred emissions and approval spends are receipted when the log holds them.
  Requires `--wal`, `--receipts-worker` and a key, and the single-process Python
  backend; refused before anything boots otherwise. A chain that cannot be
  completed is not written and the run exits non-zero, and a chain already at
  the path is removed before the run. The verdict is `aborted` when the run
  died, teardown failed or residue was left, and `committed` otherwise.
- `--receipts-key PATH` - the receipt signing key file; falls back to
  `REVL_RECEIPT_KEY_FILE` (a path) then `REVL_RECEIPT_KEY` (the secret), never
  hardcoded.
- `--receipts-worker NAME` - the identity the receipts attribute the run's
  actions to.
- `--receipts-session NAME` - the session the chain is bound to (default: the
  WAL file's name without its extension).
- `--require-settled-wal` - refuse a new run while the `--wal` file still
  holds unresolved emissions (crossings neither completed nor acknowledged
  with `revl recover --operator-resolved`); the run exits 1 and prints them.
  Requires `--wal` and the single-process Python backend (exit 2 otherwise).
- `--allow-unsynced-wal` - explicitly permit WAL fsync failures. WAL durability
  is then not guaranteed, and a warning says so on stderr. Requires `--wal` and
  the single-process Python backend (exit 2 otherwise).
- `--estop-latch FILE` - watch FILE for an operator E-Stop, so `revl estop
  --latch FILE` from another terminal halts this run immediately
  ([443-estop.md](design/443-estop.md)). Unarmed by default; an unarmed run
  checks nothing. With `--placement` the CONDUCTOR watches the latch too and
  halts every process: a py child reads the latch itself, names its in-flight
  inventory and dies without unwinding; a child on any other tier is SIGKILLed,
  because that tier has no E-Stop seam. The halt report names every component
  left un-torn-down, one line each, and marks the residue it cannot enumerate
  UNKNOWN rather than omitting it.
  Without `--placement`, the E-Stop is honoured on the py and rust tiers; any
  other `--backend` refuses the boot when a latch is named by this flag or by
  `REVL_ESTOP_LATCH`, rather than running every crossing unwatched, until go and
  java forward the latch to their single-process runner and ts and wasm gain a
  seam.
- `--trace FILE` - write a causal lifecycle trace (JSONL); every transition
  carries the cause chain, queryable with `revl why` ([why-runtime.md](why-runtime.md)).
- `--quiet-trace` - leave the host trace (the `host` channel: every host
  resource call, config line, timer fire, stream item) out of stdout, so a
  long-running program's log holds its own output (issue #4025). One printed
  host line is bounded in any case: a detail longer than 300 characters is cut
  with its original length shown. The event itself is untouched; recording
  (`--wal`/`--record`) and trace observers still see it in full. Single-process
  py backend only; refused with `--placement` or another `--backend`.
- `--withdraw COMPONENT` - one-shot: boot, withdraw this live component while
  recording the causal cascade, diff the actual cascade against the static
  `withdraw` prediction (the runtime oracle), then tear down.
- `--plan` - print the load plan (order, config, callable keys) and exit,
  without a runtime.
- `--placement FILE` - TOML/JSON placement map: split components across
  processes and wire the seams. Opens a `swap>` prompt whose
  `swap <component> --to <backend>` migrates a live component across tiers
  ([swap.md](swap.md)). The config checks a single run applies run in the
  conductor before anything boots (issue #4186): required config is refused
  up front, and without `--env` the placement's own `[config.<boot>]` table
  takes the environment contract's rules — see
  [environment-binding.md](environment-binding.md).
- `--once` - bring the composition up, then tear down LIFO and exit (with
  `--placement`, run probes across processes first; with a non-py backend,
  boot the tier's process, prove no residue, exit).
- `--pool private` - run the composition on a PRIVATE PEER POOL member instead
  of this machine (roadmap item 524). The artifact is pinned by hash, the peer
  re-hashes what it runs, and the result comes back with a signed execution
  receipt that is verified before anything is recorded as delivered. `private`
  is the only value: a public or swarm pool needs a different threat model and
  is absent rather than unimplemented. See
  [design/567-pool-dispatch.md](design/567-pool-dispatch.md) and the
  [`revl pool`](#revl-pool) verbs.
  - `--pool-dir DIR` - the operator's pool directory (charter, roster,
    identities, delivery ledger).
  - `--peer ID` - the admitted member to run on. A peer that is not in the
    roster is refused on `not-a-member`.
  - `--peer-addr HOST:PORT` - where that member's `revl pool serve` is
    listening. The address is how to REACH the peer; its identity is the key it
    signs with, so an address nobody vouched for reaches a peer whose receipts
    then fail to verify. A non-loopback address needs the `revl[crypto]` extra
    for constant-time signing and exits 2 naming it, before the ledger is
    touched, when it is missing (issue #1460).
  - `--dispatch-identity PATH` - the operator's PRIVATE identity file, which
    signs the task. The peer holds only its public half.
  - `--attest-identity PATH` - the private identity file that attests the
    returned receipt. Its fingerprint must be in the charter's attest authority
    (`pool init --attest-identity`) or the receipt is checked and counts for
    nothing.
  - `--pool-runner {run-once-py, test-py}` - what the peer does with the
    artifact. `run-once-py` (default) boots the composition and proves teardown
    leaves no residue, which needs a cordis-py runtime ON THE PEER; `test-py`
    runs the artifact's own declared tests and needs only the revl frontend. A
    runner the peer does not implement is refused on `unknown-runner`, never
    defaulted.
  - `--pool-timeout SECONDS` - how long to wait for the peer (default 300). A
    timeout leaves the task OUTSTANDING in the ledger, because a task whose
    fate is unknown is neither delivered nor dropped.

  Every other `revl run` flag is honoured by the LOCAL runner and cannot cross
  to a pool member, so `--pool private` refuses it by name on
  `unsupported-with-pool` rather than accepting it and ignoring it. What the
  peer does with the artifact is `--pool-runner` and nothing else.

  One file is pinned by the sha256 of its bytes. Two or more files are one
  BUNDLE, pinned by a digest over every file's content, its path and its mode
  (`0644` or `0755`); print it with [`revl pool digest`](#revl-pool) and pin
  it with `pool init --artifact` and `pool request --artifact`. Each file is
  named by its path relative to the working directory, so run from the
  composition's root: a name that would leave it (`../x.rvl`) is refused on
  `bundle-path` before any file is read. The peer checks the manifest against
  the digest and every file against the manifest before it runs anything, and
  refuses a missing file, an extra file or an altered one by name
  (`bundle-missing-file`, `bundle-extra-file`, `bundle-file-digest`). It hands
  the runner every `.rvl` file in path order. The signed receipt and the
  ledger entry both carry the bundle digest and its file list. See
  [design/567-pool-dispatch.md](design/567-pool-dispatch.md), "Multi-file
  artifacts".

  Only a composition whose audited G8 boundary is EMPTY is dispatched. That is
  `EffectClass.pure` and nothing weaker is claimed: an extern whose declared
  class is `pure` still runs host code, so reading a declared class as an
  effect class would be fail-open on the one arrow that sends work to a machine
  nobody trusts. A composition that crosses is refused on
  `effect-class-unproven`, naming what the audit saw.

Under `--placement` the conductor waits for each child's own `[<name>] DOWN`
line - the runner's statement that its LIFO unwind covered every registered
entry and its no-residue proof printed - rather than for a fixed number of
seconds. A wedged child is still SIGKILLed after a backstop, so the conductor
cannot hang. **Any child that exits before saying `DOWN` is reported and the
run exits non-zero**, whichever signal ended it - the SIGKILL backstop, the
SIGTERM that asked it to stop, or a crash inside the unwind. Which signal it
died on says nothing about whether it finished unwinding; the `DOWN` line is
the only thing that does. Such a child leaves its entries STRANDED and its
residue UNKNOWN, the same verdict [`revl estop`](design/443-estop.md) gives a
halted session, and it is never a clean exit. Reconcile a durable run with
`revl recover --wal FILE`. Set `REVL_TEARDOWN_GRACE=<seconds>` (default 30)
when a teardown is legitimately long rather than wedged.

`run --record` opens the replay REPL (`:timeline`, `:back`, `:forward`,
`:inspect`, `:bisect`; see [replay.md](replay.md)).

### `revl act`

The agent tool loop in one call per action (issue #1708), the CLI form of the
`revl_act` MCP verb ([mcp-reference.md](mcp-reference.md#revl_act)). Boots the
composition in FILES under the approval gate with recording on, then reads
proposed actions from stdin, one JSON object per line:

    {"key": "ops", "method": "stash", "args": ["/srv/out/report.txt"]}

and prints one JSON result per line: the action's `class`, `outcome`
(`executed`, `deferred` or `ticket`), `receipt` and `residue`, exactly as
`revl_act` returns them. At end of input it prints the commit manifest, which
lists every action under `actions`.

- `--commit` - confirm the manifest at end of input: flush the deferred actions
  and keep the witnessed ones. Without it the session is aborted: nothing
  deferred fires and the witnessed actions are undone.
- `--wal FILE` - the session's write-ahead log (default: a file in the per-user
  approval WAL directory).

`revl act` has no operator, so it cannot approve a ticket: a class-(c) action
stays a ticket and never fires. To approve one, run the loop over
`revl mcp serve` instead ([harness-gate-guide.md](harness-gate-guide.md)). Exit
status: `0` when every line was acted on, `1` when a line was malformed or
refused or the composition did not boot.

### `revl recover`

Crash recovery: read a `revl run --wal` write-ahead log and roll forward
(resume the persisted generation) or roll back (run the boundary inverses
LIFO), ending in a checked verdict + residue proof
([crash-recovery.md](crash-recovery.md)).

- `--wal FILE` - a write-ahead log written by `revl run --wal` (required).
  For a `--placement` run, the index: recover finds every process WAL it
  names, recovers them consumers first, and gives one verdict naming each
  process's residue ([section 5d](crash-recovery.md#5d-recovering-a-placement-run-issue-1477)).
- `--operator-resolved SEQ` - acknowledge a reconciled crossing by its WAL
  sequence number, so recovery stops reporting it as unresolved; repeatable.
  Each acknowledgement is appended to the WAL as it is validated, so an invalid
  sequence number leaves the earlier ones applied. Not accepted on a placement
  index: resolve a crossing on its process WAL (exit 2).
- `--decision FILE` (issue #2725) - settle this participant's WAL against the
  conductor's ONE durable decision for a multi-node step: the `decision.jsonl`
  `revl deploy` writes next to its state. A commit-approved record rolls
  forward; an abort record, a `federation-decision-pending` record or an absent
  file rolls back; an unreadable record fails closed as `unresolved` rather
  than guessing. Not accepted with `--restore`, `--forward`,
  `--operator-resolved` or a placement index (exit 2).
- `--restore SNAPSHOT.json` - on roll-forward, the item-15 snapshot to
  re-admit so recovery resumes the persisted generation.
- `--approval-policy auto` - on `--restore`, re-arm the auto-approve policy the
  snapshot was taken under, so a class-(c) activation crossing re-prompts
  instead of firing unprompted.
- `--policy POLICY` - the boundary-policy file. On `--restore` it re-binds the
  posture the snapshot was taken under; a `recovery may re-issue owed
  emissions` rule also turns on the item-440 re-issue seam.
- `--forward` - finalize forward a two-phase admission whose runtime advanced
  past the crash and whose surface still matches. Without it, recover only
  reports each un-finalized decision.
- `--composition FILE...` - recover against the REAL world: the composition
  that wrote the WAL. Each open call is replayed only through the composition
  of the log opening that wrote it (the header, or a later `generation`
  record); another opening's calls are residue naming that opening, and a
  composition that wrote none of them is refused by name. A provider whose
  activation crosses the boundary is never booted to reach it (booting would
  cross again); calls through it are residue naming the provider and its
  crossings (`binding.refused`). The WAL's open discharge descriptors are re-issued through its own
  host bodies and the providers they call through, by the runtime's abort
  path, and the runtime's `aborted` record settles each one that ran.
- `--config FILE` - with `--composition`, the config the composition ran with,
  as for `revl run --config`.
- `--model-only` - accept a run against the in-memory model (see below).
- `--json` - machine-readable output. The verdict carries `world`, and with
  `--composition` a `binding` object naming the providers it booted.

Without `--composition`, `revl recover` replays against an in-memory model
(`DictWorld`). Every call it reports is marked `[modelled, not
performed]`, the verdict carries `"world": "model"` and `"worldCalls"`, and a
model run never writes an at-most-once fence to the WAL. Exit status: `0`
clean (with `--model-only` if the model stood in for any call), `1` honest
residue, `3` clean in the model after the model stood in for at least one call,
without `--model-only`, so nothing out there was reconciled. See [crash-recovery.md](crash-recovery.md#5b-the-model-is-not-the-world-issue-1477)
and, for `--composition`, [section 5c](crash-recovery.md#5c-recovering-against-the-real-world-issue-1477).

### `revl estop`

The operator's **emergency halt** ([443-estop.md](design/443-estop.md)). Arms a
latch that a running composition watches, so it stops dispatching NEW boundary
crossings immediately and reports what was in flight, instead of performing the
graceful two-phase LIFO unwind every other stop performs.

This is not `revl_abort` with a shorter name. Abort is a verdict on the work
and pays for a full unwind; estop pays for a latch flip. The price is stated,
not hidden: **nothing is unwound.** No inverse runs, no compensation runs,
nothing is discharged; every registered entry is left stranded (still owed) and
every acquired handle stays held. The instance is dead afterwards - there is no
resume, and the way back is `revl recover --wal FILE`.

- `--latch FILE` - the latch file the running process watches (`revl run
  --estop-latch FILE`, or the ambient `REVL_ESTOP_LATCH`). Required unless
  `--wal` is given.
- `--wal FILE` - the running session's write-ahead log. Derives the latch as
  `FILE.estop` when `--latch` is omitted, and names the log the outstanding
  inventory is read from. For a `--placement` run's index, the inventory is
  read from every process WAL it names, each entry tagged with its process.
  An entry is outstanding until a `discharge` record (a commit) or an
  `aborted` record (a recover replayed it) settles it; `settled` counts the
  ones that were.
- `--reason TEXT` - why the button was hit; carried into the halt record and
  every residue record it produces.
- `--operator TOKEN` - the operator accountable for the halt. An E-Stop is an
  operator authority (item 55's `estop` verb), never something a composition or
  an agent may invoke on itself.
- `--report` - read the latch back and print what was halted, without arming
  anything or touching the world.
- `--clear` - remove the latch so a *fresh* process may boot. Not a resume: the
  halted instance stays dead and its stranded entries stay owed.
- `--json` - machine-readable output.

Exit status follows the residue, as `revl recover` does: 0 when nothing is
outstanding, 1 when a halt is engaged and entries are owed. An E-Stop is never
clean.

**Across a placement.** `revl run --placement P --estop-latch FILE` arms the
same latch for a composition split across processes, and `revl estop --latch
FILE` halts all of them. The two populations are different and the report says
which one each component got:

- a process on a tier that HONORS the latch (today: `py`) refuses new crossings
  at its own seams from the instant the latch appears, prints its inventory -
  the entries it stranded and the at-most-one crossing that was already
  dispatched - and dies where it stands, running no teardown;
- a process on any other tier (`node`, `rust`, `go`, `java`, `wasm`) has no
  E-Stop seam, so the only halt available for it is a SIGKILL. It may have
  dispatched a crossing microseconds before it died and nothing recorded that,
  so its residue is **UNKNOWN** and the report says so by name.

`REVL_ESTOP_HALT_WINDOW` (default 2 seconds) bounds how long a latch-honoring
child gets to name its inventory before it is killed anyway. It is not a
teardown grace and must never grow into one: by the time it starts the child is
already refusing crossings, so it buys the inventory and nothing else.
### `revl slo`

The composition **SLO contract, observed** (item 473,
[473-slo-contracts.md](design/473-slo-contracts.md)). The compile-time half of
the contract needs no verb: it runs whenever a composition resolves, and refuses
a document whose own `emission[...]` ceilings contradict the `slo { ... }` block
it declares. This verb is for the two things that happen against a run that has
already finished: measuring it, and gating the next rollout on what the
measurement found.

Three acts, selected by flag:

- **measure** (the default) - read a recorded trace against the declared
  contract, take the declared `on breach` response, and sign a receipt bound to
  the generation.
- `--verify` - check a receipt. Fail closed: a wrong envelope, a wrong key, an
  altered body, or a summary that contradicts the verdicts it summarises is
  refused, and nothing reads as "valid but unverified".
- `--gate` - REFUSE this rollout when the receipt of the generation it replaces
  measurably breached an objective the candidate still declares.

Flags:

- `--composition FILE` - the composition whose `slo { ... }` block is the
  contract. Its IR is read rather than re-parsed, so the objectives gated here
  are the ones the compile-time gate already admitted.
- `--root DIR` - the composition root its rows resolve against.
- `--trace FILE` - a recorded causal trace. The measurement reads only this: no
  metrics backend is called and no service is scraped.
- `--generation N` - the generation the measurement belongs to. It is carried
  inside the signed body, and a receipt filed under another generation is
  refused before it is filed.
- `--latch FILE` / `--wal FILE` - where a `pause` or `halt` response writes, the
  same latch `revl estop` arms and a running composition watches.
- `--key PATH` - the receipt signing key (else `REVL_SLO_KEY_FILE`, else
  `REVL_SLO_KEY`). With no key the run is measured and reported but not signed,
  and the output says so.
- `--signer TOKEN` - who issued the receipt, recorded inside the signed body.
- `--seal` - sign the receipt even when nothing breached. This is the
  generation-boundary reading, and what a live `Session` does at its own
  boundary. Without it a clean run is measured and reported and no receipt is
  issued, because in flight a receipt is the account of an action taken.
- `--receipt FILE` - the receipt to verify, or the predecessor receipt to gate
  against.
- `--out FILE` - write the signed receipt.
- `--json` - machine-readable output.

Exit status distinguishes the two operator situations: **0** clean, **1** a
measured breach (the run missed its objectives), **2** a refused rollout (this
rollout was not allowed to start).

**What the gate refuses, and what it does not.** A datum the candidate still
declares, whose `breached` observation in the predecessor's receipt would also
breach the candidate's own target, refuses the rollout by name. A candidate that
widened the objective past the witnessed value is admitted, and the widening is
recorded: that is the author withdrawing a promise in the source, where a
reviewer sees it. An `insufficient` or `unmeasurable` datum never refuses
anything, because it is "nobody knows" rather than an observed failure, but it
is reported under `notHolding` so an admission is never mistaken for a clean
bill. A receipt
presented as evidence that does not verify is a refusal; the absence of a
receipt is not, because the first generation of any composition has no
predecessor.

**The window a verdict was taken over.** An entry may declare `over <duration>`,
`min <count>` and, on a rate, `of <denominator>`
([composition-rows.md](composition-rows.md#slo-the-rollout-contract)). A
declared window narrows the population before the verdict is taken and is
printed on the verdict and carried inside the signed body, because a target and
the window it was measured over are one promise. Two things it does not do. A
window can only be applied to a population whose records carry a timestamp, and
the run's own `model-decision` WAL records do not, so a window declared on
`p95_latency` against that population reads `insufficient` naming the record
rather than silently answering over the whole run. And an entry that declares no
window is measured over the whole of the generation's population, exactly as it
was before the qualifier existed.

### `revl branch`

Session branch lineage over durable write-ahead logs (roadmap item 250): what a
WAL is, the branch tree across several WALs, and the fork partition of a
recorded tail ([design/250-session-branching.md](design/250-session-branching.md)).

Reads through the tier-agnostic WAL core, so a branch written by any tier's
runtime reads the same. It runs nothing and rewinds nothing - an offline reader
has no workspace to rewind. Exit status follows the residue: `0` when the branch
stands on a clean fork point, `1` when honest residue (a crossed emission, an
unfired crossing inverse) or an unclosed lineage edge remains.

- `--wal FILE` - a write-ahead log (required). One WAL prints its lineage:
  `standalone`, `forked-parent` (frozen at its fork point), `branch`, or
  `forked-branch`, with the provenance a branch inherited and, listed
  explicitly, the provenance it did not. Repeat `--wal` to reconstruct the
  branch tree; an edge whose other end was not supplied is reported as an
  orphan or a dangling child rather than dropped.
- `--at SEQ` - instead of the lineage, enumerate the fork partition of the tail
  above this WAL position: what a fork there would put back, what already
  crossed and cannot be undone, what would be enumerated and never fired, and
  every reason the fork would be refused. `-1` is the whole recorded tail.
  Requires a single `--wal`.
- `--json` - machine-readable output.

### `revl compare`

Compare two recorded session histories that share a fork point (roadmap item
250): what each did after diverging, and what a comparison of durable logs
cannot yet say.

Two WALs with no recorded lineage relation are not compared against an invented
common point - the comparison says so and exits nonzero.

- `LEFT.wal` / `RIGHT.wal` - the two write-ahead logs (required).
- `--json` - machine-readable output.

### `revl why`

Explain a recorded lifecycle transition: the cause chain for a component in a
`revl run --trace` JSONL trace ([why-runtime.md](why-runtime.md)).

- `component` - the component whose transition to explain (required).
- `--trace FILE` - a JSONL causal trace written by `revl run --trace`
  (required).
- `--check FILE ...` - also run the oracle: compile these source files and
  diff the static `withdraw` prediction against the recorded cascade; a
  mismatch is a defect (nonzero exit).
- `--json` - machine-readable output.

---

## Observability and evidence

### `revl metrics`

Capability-aware runtime metrics over a `revl run --trace` JSONL trace
(roadmap item 122): emission count by capability, failure count by G-rule, and
average lifecycle duration ([revl-metrics.md](revl-metrics.md)).

- `trace FILE` - a JSONL causal trace written by `revl run --trace` (required).
- `--json` - machine-readable metrics document instead of the human table.

### `revl profile`

Capability/emission profiling (roadmap item 124): diff a component's DECLARED
emission surface against what a `revl run --trace` JSONL trace actually
emitted, flagging over-declaration ([revl-profile.md](revl-profile.md)).

- `composition` - the composition whose declarations to read: a `.rvl` source,
  a compiled IR (`revl compile -o`), or an `audit --json` document (required).
- `trace FILE` - a JSONL causal trace written by `revl run --trace` (required).
- `--json` - machine-readable profile document.
- `--strict` - least-privilege gate: exit nonzero if any component
  over-declares an emission the run never exercised.
- `--patch`, `--minimize` - repair mode (item 307), two spellings of one flag:
  instead of the profile, PROPOSE the least-authority `emission[...]` each
  over-declaring component should declare, narrowed to the observed reach and
  never past a `*`. The proposal is printed, never applied: apply it and
  re-run the gate. Combine with `--json` for an agent-consumable patch
  document.

### `revl trace`

The causal trace of a recorded run: which component caused which hop, in
order. Reads the JSONL that `revl run --trace` writes.

- `FILE` - a JSONL causal trace written by `revl run --trace` (required).
- `--json` - the machine-readable trace document instead of the human view.
- `--component NAME` - only that component's hops.
- `--model` - only model hops (the LLM view).
- `--otel` - emit the trace through the OTel SDK, delegating to `revl.otel`.

```bash
revl run app.rvl --trace run.jsonl
revl trace run.jsonl --component Billing
```

### `revl attest`

Cryptographic attestation of a verified composition (roadmap item 127): sign a
portable record that this exact composition was admitted (canonical IR hash +
verdict + guarantees + timestamp), or `--verify` one ([revl-attest.md](revl-attest.md)).

With `--certificate` the same verb signs a wider envelope instead (roadmap item
474): a component certificate that states what the composition's guarantees rest
on, read out of the formal package, beside the admitted verdict. See section 7
of [revl-attest.md](revl-attest.md) for the trust boundary.

- `target` - what to attest: a composition (`.rvl` source, compiled IR, or
  `audit --json`). With `--verify`, the attestation JSON to check instead
  (required). With `--verify-certificate`, the certificate JSON to check.
- `--verify` - verify mode: `target` is an attestation JSON; check its
  signature (and, with `--against`, that the composition still matches). Exits
  nonzero if the attestation is invalid.
- `--certificate` - sign a component certificate rather than an attestation:
  the same gate verdict, plus the per-guarantee coverage, the proof model, the
  artifacts' digests and the caveats the formal package records.
- `--verify-certificate` - verify mode for a certificate: re-derive its
  evidence from the formal package and check that the document matches it.
  Exits nonzero if the certificate is invalid. Never reads a status out of the
  document it is checking.
- `--formal DIR` - the formal package to read the evidence from, instead of the
  one found from the working directory or `REVL_FORMAL_DIR`. A directory with no
  `STATUS.md` is refused rather than silently searched past.
- `--anchor` - anchor mode: sign a chain-neutral record over named sha256
  digests to publish to an external log or timestamping service
  ([revl-anchor.md](revl-anchor.md)). No gate runs, because an anchor records a
  digest set and not a verdict.
- `--digest NAME=DIGEST` - with `--anchor`: one named sha256 digest to commit
  to, repeatable. A composition `TARGET` adds its canonical hash under the name
  `composition`.
- `--against COMPOSITION` - with `--verify` or `--verify-certificate`: the
  composition to re-hash and check the record against. Omit to check only the
  signature over the embedded hash.
- `--key PATH` - the signing/verifying key file. Falls back to the
  `REVL_ATTEST_KEY_FILE` (a path) or `REVL_ATTEST_KEY` (the secret) environment
  variables. Never hardcoded, and never passed as a value in argv.
- `--signer NAME` - an optional signer label recorded in (and signed into) the
  record; falls back to the `REVL_ATTEST_SIGNER` env var.
- `--json` - machine-readable output.

### `revl pool`

Stand up and operate a private peer pool (roadmap item 524): several
independent operators running work for each other without trusting each other's
machines. The verbs declare a pool, admit a peer that proves its identity and
its artifact, read the roster, check that members are still there, run work on
a member and read the delivery ledger, move a member up the ladder the charter
declares, and withdraw a peer. See
[design/550-private-peer-pool.md](design/550-private-peer-pool.md) for the trust
progression and the failure direction of every step in it, and
[design/567-pool-dispatch.md](design/567-pool-dispatch.md) for the task
envelope, the one-result ledger and the channel.

Work reaches a member through [`revl run --pool private`](#revl-run) on the
operator's side and `pool serve` on the peer's. The peer re-hashes the artifact
it is about to run, signs an execution receipt over the result, and the
operator verifies the result by hash and the receipt by signature before the
ledger records it as delivered.

The pool is a signed charter plus an append-only roster, and a directory of the
peers' public keys. A peer's identity is a key, not an address, and its join
request pins the charter by digest, so a peer agrees to a set of terms rather
than to a pool name. Every refusal names one lowercase link (`artifact-digest`,
`replayed-join`, `grant-ceiling`, ...), and the verb exits nonzero on one.

Several operator commands can run against one pool directory at once. Every
verb that changes pool state (`init`, `register`, `rotate`, `revoke-key`,
`join`, `promote`, `withdraw`, `probe`, and `run --pool private`) holds an
exclusive lock on `pool.lock` in the directory for its read-modify-write,
never while waiting on a peer, and every state file is replaced atomically, so
no update is lost and `status` never reads half a file. The lock is advisory:
it binds `revl` processes, not other programs editing the files.

A peer's identity is an asymmetric key pair by default (issue #1278): the peer
draws it with `pool keygen`, the operator pins only the public half with `pool
register`, and a join, an offer and a withdrawal are each verifiable by any
holder of that public key rather than only by the operator. A compromised
operator key therefore forges no peer's join. The original shared-key MAC
backing is still available as `--identity shared-key`, and `--identity mixed`
admits both during a migration, in which case `pool status` names the members
still on the weaker one. There is no fallback between the two: `sign_alg`
selects one verifier and its failure is a refusal, and a peer with a pinned
public key may never present a shared-key join. See
[design/555-asymmetric-peer-identity.md](design/555-asymmetric-peer-identity.md)
for the key lifecycle and what the signature binds.

- `init` - declare a pool and sign its charter.
  - `--dir DIR` - where `charter.json` and `roster.json` are written.
  - `--pool-id ID` - the pool's name. A peer pins the charter by digest, so
    renaming a pool does not let old terms be reused.
  - `--ceiling CAP` - the most authority this pool will ever delegate to any
    member at any tier. Repeatable. Every tier grant is diffed against it.
  - `--entry-caps CAP` - the grant the entry tier hands a newly admitted peer.
    Repeatable. Not covered by `--ceiling` means the pool admits nobody.
  - `--artifact DIGEST` - an artifact digest this pool admits. Repeatable.
  - `--trust-floor LEVEL` - the minimum attested trust a joining peer clears.
  - `--identity MODE` - `asymmetric` (default), `shared-key` or `mixed`. The
    mode is inside the signed charter body, so it cannot be flipped without
    re-signing.
  - `--revoke-identity PATH` - a public identity file whose fingerprint may
    also revoke. Repeatable. Give this when withdrawals should be signed with a
    key pair.
  - `--attest-identity PATH` - a public identity file whose fingerprint may
    attest an execution receipt. Repeatable. The public half is pinned in the
    pool's directory at the same time, because naming a fingerprint says who
    may attest and the directory is what holds the key a verdict is checked
    against. An execution receipt is an ASYMMETRIC record, so a pool with no
    `--attest-identity` can count no receipt at all and no member can rise
    above the entry tier.
  - `--key PATH` - the operator signing key (falls back to
    `REVL_ATTEST_KEY_FILE` / `REVL_ATTEST_KEY`).
  - `--tier NAME` - declare a rung of the ladder ABOVE the entry tier.
    Repeatable. A rung no pool declares is a rung no member can be moved to,
    so `promote --tier NAME` refuses `unknown-tier` unless init declared it.
    A pool offers only the rungs its operator declares. The ladder knows three
    names, in order: `probation` (the entry rung, declared by `--entry-caps`
    instead), `replayable` and `durable`.
  - `--tier-evidence NAME=N` - how many attested execution receipts a member
    must have accumulated before `promote` will move it to rung NAME.
    REQUIRED for every `--tier`, and deliberately not defaulted: `0` would
    make the rung free and any other number would be this tool inventing a
    threshold. The count is re-derived from the signed receipts at promote
    time, so this states a COST, not a credit a member can carry.
  - `--tier-caps NAME=CAP` - a capability rung NAME hands a member promoted
    onto it, in the capability grammar. Repeatable per rung. Every grant is
    diffed against `--ceiling` by the same monotonicity check spawn
    attenuation runs, so a rung that widens is refused `grant-ceiling` at
    promote time rather than silently narrowed.
- `keygen` - the peer side: draw a key pair on this machine. The private half is
  written 0600 and never leaves it; the public half is what the operator pins.
  - `--peer-id ID`, `--out PATH` (private), `--public PATH`
- `register` - pin a peer's public key. The only way a key enters the
  directory: a join request cannot introduce the key it is checked under. Check
  the fingerprint over a second channel before pinning.
  - `--dir DIR`, `--public PATH`
- `rotate` - replace a peer's active key. The old key stays in the directory and
  keeps verifying what it signed; it authorises nothing from the rotation on.
  - `--dir DIR`, `--public PATH` (the NEW public half), `--reason TEXT`
- `revoke-key` - withdraw a key's authority. It keeps verifying, so the records
  it signed stay checkable by anyone holding the public half.
  - `--dir DIR`, `--peer-id ID`, `--key-id FP`, `--reason TEXT`
- `request` - the peer side: sign a join request against a charter it was
  given, carrying its signed peer offer and the artifact digest it will run.
  - `--charter PATH`, `--peer-id ID`, `--artifact DIGEST`, `--out PATH`
  - `--ceiling CAP` - the most authority this peer will accept. Repeatable. A
    tier grant not covered by it is refused.
  - `--trust LEVEL`, `--region NAME`, `--hardware NAME` - the facets this peer
    attests.
  - `--identity-key PATH` - this peer's private identity file from `pool
    keygen`. The join and the offer are both signed with it.
  - `--key PATH` - this peer's shared key, exchanged with the operator out of
    band. Used only when `--identity-key` is not given.
- `join` - the operator side: decide a peer's signed join request against the
  charter. Admits at the entry tier or refuses, naming the link.
  - `--dir DIR`, `--join PATH`, `--key PATH`
  - `--peer-key PATH` - needed only for a legacy shared-key join. A peer with a
    pinned public key is verified against that.
- `status` - members, tiers, what each holds, the effect class each tier
  admits, who may admit, revoke and attest, and which members are on which
  identity backing. Each member's row also carries what it owes
  (`outstanding=N`) and its liveness: `health=live@<instant>`,
  `health=unreachable` or `health=unverified` with `since`, `failures`, the
  link and `last-live`, or `health=unknown` if nothing ever contacted it.
  A member with a recorded violation also carries `violations=N` on its row,
  and a `violations` block below the members lists each record: the member, the
  closed kind (`receipt-artifact-mismatch`, `attestation-rejected`,
  `offer-drift`, `probe-unanswered`), the instant and the refusal detail.
  Recording one is not an action: it moves no tier and removes nobody.
  Needs no key.
  - `--dir DIR`
  - `--json` - the charter, the roster with its event ledger, the identity
    directory, the violation census and the health record.
  - `--require-live SECONDS` - a health check: exit 1, naming the members on
    stderr, if any member's most recent contact was not a verified heartbeat
    or delivery within SECONDS. It withdraws nobody.
- `probe` - check that members are still there. Sends each a probe signed with
  the operator identity tasks are signed with; the member's `pool serve`
  answers with a heartbeat signed under its own key, echoing the probe's nonce.
  The heartbeat counts only if it verifies under an ACTIVE key the directory
  pins for that member and answers this probe; anything else at the address is
  recorded `unverified`, never live (`heartbeat-signature`, `heartbeat-key`,
  `stale-heartbeat`, `probe-refused`, ...). Results go to `health.json` in the
  pool directory. A probe changes no authority: an unreachable member stays a
  member until `pool withdraw` removes it under the revoke authority. Exits 1
  if any probed member is not live, and on an empty pool. See
  [design/550-private-peer-pool.md](design/550-private-peer-pool.md#liveness).
  - `--dir DIR`
  - `--peer ID` - a member to probe. Repeatable. Default: every member.
  - `--peer-addr HOST:PORT` - where that member's `pool serve` listens. Needs
    exactly one `--peer`. Without it the address of the member's last verified
    contact is used, and a member never contacted is refused on `no-address`.
    Probing a non-loopback address needs the `revl[crypto]` extra and exits 2
    naming it, before anything is signed, sent or recorded (issue #1460).
  - `--dispatch-identity PATH` - the operator's private identity file, the one
    `run --pool private` signs tasks with.
  - `--timeout SECONDS` - per member (default 10).
  - `--json` - every outcome, with the recorded health row.
- `withdraw` - remove a peer and report, in three disjoint sets, what that
  revokes (an inverse exists), what it retains (no inverse: the work is done
  and the ledger keeps it) and what it orphans (outstanding work, handed to the
  lawful-retry dispatcher). Every key the directory pins for the peer is
  revoked, not only the one that signed its join: each confers no authority and
  each still verifies what it signed, so the ledger stays checkable.
  - `--dir DIR`, `--peer ID`, `--reason TEXT`, `--key PATH`
  - `--identity-key PATH` - sign the withdrawal receipt with an operator key
    pair, so any holder of the matching public key can check who removed whom.
    Its fingerprint must be in the charter's revoke authority.
- `promote` - move a member up the ladder, by RECOUNTING the signed execution
  receipts the delivery ledger already holds for it. It reads the ledger and
  states no threshold of its own: `peer_pool.promote` re-verifies each
  `(receipt, attestation)` pair through `pool_receipt.count_evidence` against
  the charter's `--attest-identity` keys, so the count that decides the
  promotion is arithmetic over signed bytes rather than a number the operator
  typed. A member with too few verified receipts STAYS WHERE IT IS rather than
  being demoted, because a missing proof is not a violation, and a rung the
  charter cannot lawfully issue is refused `grant-ceiling` before a single
  receipt is verified. A rung at or below the member's own tier is refused
  `not-a-promotion`: no verb lowers a member, and naming the tier it already
  holds writes no second receipt. Promotion is an ADMISSION decision and uses the
  admitting key, so a peer that compromised the attesting key cannot walk
  itself up the ladder.
  There is no `--force`, no `--evidence-count` and no `--bypass-ceiling`.
  - `--dir DIR`, `--peer ID`, `--key PATH`
  - `--tier NAME` - the rung to move the member to. It must be a rung
    `pool init --tier` declared, so the cost of the rung was stated by the
    operator who owns the pool, not by the peer.
  - `--identity-key PATH` - sign the promotion receipt with an operator key
    pair, so any holder of the matching public key can check it. Its
    fingerprint must be in the charter's admit authority.
- `serve` - the PEER side: listen for signed tasks, run the artifact the task
  pins BY HASH, and answer with a signed execution receipt. It holds its own
  private identity and the operator's PUBLIC one, so there is no secret here
  that could admit anybody, which is what makes running it on a machine the
  operator does not trust coherent. Every refusal names a link
  (`task-signature`, `charter-identity`, `artifact-digest`, `stale-task`,
  `replayed-task`, ...) and is answered on the connection rather than dropped. It also answers
  `pool probe` with a signed heartbeat, after checking the probe against the
  same pinned operator key; a probe runs nothing.
  - `--charter PATH` - the charter this peer joined. A task must pin its
    digest, so a charter re-signed with different terms invalidates every task
    minted under the old ones.
  - `--identity-key PATH` - this peer's private identity file from `pool
    keygen`. It signs the receipt and names the peer a task must address.
  - `--operator-public PATH` - the operator's public identity, pinned out of
    band. A task that does not verify under it is refused before any member of
    it is read as meaningful.
  - `--host HOST` / `--port PORT` - bind address (default loopback) and port
    (0 asks the OS for a free one, which is printed).
  - `--allow-remote` - permit a non-loopback bind. The channel has NO transport
    security: every record on it is signed, so nothing can be forged
    undetected, and nothing on it is secret - the artifact source crosses in
    the clear. A confidential cross-machine channel is roadmap item 118's mTLS
    work, which this is a caller of rather than a second copy of. A
    non-loopback bind also needs the `crypto` extra (the `cryptography`
    package), installed from a source checkout with
    `pip install -e '.[crypto]'`, and exits 2 naming it before binding,
    because the peer signs a receipt for every task a remote party sends and
    the pure-Python signer's timing leaks its key (issue #1460; see
    [tee-attestation-root.md](tee-attestation-root.md)).
  - `--workdir DIR` - where artifacts are written and run (default: a fresh
    temporary directory removed on exit). The ids of the tasks this peer has run
    are also kept here, in `seen@tasks.jsonl`, written before each run, so a
    restarted peer refuses a task it already ran (`replayed-task`). Without it
    nothing survives a restart; the freshness check below still applies. A task
    whose signed `issued_at` is further from the peer's clock than the charter's
    `join_window_s` (300 seconds by default), in either direction, is refused
    on `stale-task` before it runs; a peer that cannot write the id down refuses
    on `peer-state`.
  - `--timeout SECONDS` - how long one artifact may run (default 300).
  - `--once` - serve one task and exit.
- `ledger` - the delivery ledger: every task dispatched, its state
  (`dispatched`, `delivered`, `orphaned`, `refused`), and the append-only event
  log. A refused SECOND delivery for a task is an appended event carrying both
  result digests, which is the visible half of "delivered twice must be
  impossible or visible". Needs no key, for the same reason `status` does not.
  A multi-file task's line carries `bundle=<digest> (N files)`, and `--json`
  carries its whole manifest.
  - `--dir DIR`, `--json`
- `digest FILE...` - print the artifact digest `run --pool private` would pin
  for these files, for `init --artifact` and `request --artifact`. One file
  prints the sha256 of its bytes. Several files print the bundle digest and
  then one line per file (mode, file digest, path). Reads the command line
  exactly as `run --pool private` does, so run it from the same directory.
  Touches no pool and needs no key. Exits 1 on a name the bundle would refuse.
  - `--json` - the digest, its form (`file` or `bundle`) and the manifest.

### `revl erase-report`

Right-to-erasure evidence for one realm: in-process state gone (no-residue
proof), boundary crossings compensated-vs-bare, and other realms provably
untouched ([erase-report.md](erase-report.md)).

- `FILES` - sources, or a single composition document (required; see [A COMPOSITION document argument](#a-composition-document-argument)). A composition compiled as a module answered "unknown realm" for
  every realm its rows declare.
- `--realm R` - the realm to report erasure evidence for (required).
- `--root DIR` - with a COMPOSITION document argument, the project root row
  provenance and origins are recorded against (default: the working
  directory). Ignored for module arguments.
- `--json` - machine-readable, versioned report document.
- `--no-residue-proof` - skip the runtime teardown proof (static sections
  only; use where the cordis runtime is unavailable).
- `--receipt-key PATH` - sign a portable erasure receipt over this report and
  embed it under `receipt` (roadmap item 472). Falls back to
  `REVL_ERASURE_KEY_FILE` (a path) or `REVL_ERASURE_KEY` (the secret); never
  hardcoded.
- `--receipt-signer NAME` - the identity to record as the receipt's issuer, so
  a verifier can tell who requested the erasure. Used when a receipt is signed.

### `revl retention-receipt`

The erasure REQUEST under a declared `retention` policy, and the check on a
receipt somebody presents (roadmap item 472). The receipt is a signed
ENUMERATION of the replicas and derivatives the system knows about, not a proof
of destruction: what the signature establishes is which copies were named, under
which policy, by whom, and that the document has not been altered since.

The sources are PARSED, not compiled. Past a policy's deadline a composition
that persists a value under it is refused (`G-RETAIN`), and that refusal is why
the erasure is being requested, so this verb has to work on a composition the
checker will not admit.

- `FILES` - the sources declaring the policy (required when issuing).
- `--policy NAME` - the `retention <NAME> { ... }` the request is made under.
- `--requester WHO` - who is requesting the deletion. Must be one of the
  policy's own `deleters`, or the request is refused rather than signed.
- `--replica TOKEN[@RESIDENCE]` - one known copy; repeatable. A replica whose
  residence differs from the policy's is reported `residence-mismatch`.
- `--derivative NAME=CLASS[@RESIDENCE]` - one value made from the retained data;
  repeatable. `CLASS` is one of `summary`, `index`, `embedding`, `backup`,
  `export`, `cache`. A class the policy does not cover is reported
  `not-covered` and explicitly not claimed erased.
- `--inventory PATH` - an operator enumeration as JSON,
  `{"replicas": [...], "derivatives": [...]}`, for the rows a command line
  cannot carry. An unknown member is refused by name.
- `--receipt-key PATH` - the signing key file; falls back to
  `REVL_ERASURE_KEY_FILE` (a path) then `REVL_ERASURE_KEY` (the secret), and is
  never hardcoded.
- `--signer NAME` - the issuer identity recorded inside the signed body.
- `--issued-at INSTANT` - the RFC-3339 instant to stamp, so an issue is
  reproducible; defaults to now.
- `--verify PATH` - check a presented receipt instead of issuing one.
- `--json` - machine-readable receipt or verdict.

Exit codes, and the two directions they fail in. Issuing: a receipt that cannot
be signed is never printed, so an unresolvable key, an unauthorised requester,
an unknown derivative class, an undeclared policy name and sources declaring no
policy at all are each exit `1` with nothing on stdout. Verifying: a receipt
that IS presented and does not verify is exit `1` naming the one reason -
including when no key can be resolved, because "could not check it" is never
"valid". An ABSENT receipt is not a refusal here at all; that is the issue path.

### `revl receipts`

Signed, chained receipts for consequential actions (issue #2757). `export` signs
one receipt per action and chains them; `verify` checks a chain somebody
presents. Each receipt binds the bundle and policy digests, the approval used,
the capability crossed, a commitment to the input and a commitment to the
result, the worker identity, the session verdict and the previous receipt's
digest, so a receipt that is removed, reordered or altered breaks a link. A
value carrying a `secret` or `confidential` origin is committed to as a
suppressed commitment with the reason, never as a digest a reader could use as
a confirmation oracle. The design note, including key custody, rotation and the
anchoring option, is [design/570-action-receipt-chain.md](design/570-action-receipt-chain.md).

- `--actions FILE` - the actions to sign, as JSON: a bare list, or
  `{"actions": [...], "session_verdict": "committed"|"aborted"}`. Each action
  names `receipt_kind` (`effect-crossing` or `approval-use`), `task`,
  `component`, `capability`, `worker`, `input` and `result`; `bundle`,
  `policy`, `approval` and the two origins lists are optional.
- `--wal FILE` - instead of `--actions`, derive the actions from a write-ahead
  log (`revl run --wal`): every emission crossing, every deferred emission that
  fired and every approval spend, in the order the log recorded them, with a
  declared `Secret[T]` argument suppressed. Needs `--worker`. The rules, and
  what is not covered, are section 12 of the design note.
- `--worker NAME` - with `--wal`: the identity the receipts attribute the
  actions to (the log holds none).
- `--task NAME` - with `--wal`: the task the actions belong to (default: the
  session name).
- `--policy-digest HEX` - with `--wal`: the 64-hex digest of the policy in
  force, bound as given; omitted means the run had none.
- `--session NAME` - the session the chain belongs to (required).
- `--session-verdict VERDICT` - `committed` or `aborted`, bound into every
  receipt. With `--actions` the default is `committed`. With `--wal` it is read
  from the log (`commit-approved` or an `aborted` marker), and a log that says
  neither is refused until this is given.
- `--key PATH` - the signing key file; falls back to `REVL_RECEIPT_KEY_FILE` (a
  path) then `REVL_RECEIPT_KEY` (the secret), never a default in the tree.
- `--salt HEX` - the 64-hex commitment salt; random when omitted.
- `--out FILE` - write the chain here instead of stdout.
- `CHAIN` (for `verify`) - the chain document to check.
- `--key PATH` (for `verify`) - a verification key; repeat after a rotation,
  because every receipt names the fingerprint of the key that signed it.
- `--json` (for `verify`) - machine-readable verdict.

Exit codes: `verify` exits `0` only on a full pass and `1` on any refusal,
naming the check that fired; a chain this process cannot check, including one
presented with no key resolvable, is a refusal and never "valid". `export` is
the opposite direction: a chain that cannot be signed is never printed, so an
unresolvable key or a malformed action is exit `1` with nothing on stdout.

### `revl dash`

The supervisor's cockpit (roadmap item 63): a READ-ONLY live view over a
session or a recorded run - the dependency graph (realms, seams), the causal
trace streaming, and the pending-decisions queue with evidence attached
([dash.md](dash.md)).

- `FILES` - the composition whose graph to show (required): modules, or a
  single composition document (see [A COMPOSITION document
  argument](#a-composition-document-argument)). A composition compiled as a
  module rendered an empty graph and an empty `--policy` decision queue.
- `--root DIR` - with a COMPOSITION document argument, the project root row
  provenance and origins are recorded against (default: the working
  directory). Ignored for module arguments.
- `--trace FILE` - a lifecycle JSONL (`revl run --trace`): streams the causal
  pane with no live runtime.
- `--timeline FILE` - a replay recording JSON (a `revl_timeline` dump) for the
  effect/emission detail behind the lifecycle.
- `--live-state FILE` - a live-state snapshot JSON (`{generation, servedKeys,
  componentStates}`) that colors the graph as it stands now.
- `--against PREV.json` - a previous `audit --json` document; the boundary
  additions since it become the widening queue.
- `--accept CROSSING` - mark one added crossing as already acknowledged;
  repeatable.
- `--accept-all` - mark every added crossing as acknowledged.
- `--policy POLICY` - a boundary policy file (item 33); its violations over the
  current audit are the policy-exception queue, each with its why-trace.
- `--rejected` - add the rejected-candidates section (issue #2756): for each
  candidate `--policy` refuses, the refused edge, the guarantee it broke and the
  repairs `navigate` allows. Read-only. A source under `.revl/export/` is
  author-written and shows the collapsed author verdict unless `--trust-exported`
  is given.
- `--mcp-scope COMPONENT` - treat `COMPONENT` as MCP/agent-admitted for the
  policy's `mcp` sandbox; repeatable, `*` = every component.
- `--watch` - periodic-refresh loop: re-read the sources and reprint on an
  interval (read-only; Ctrl-C to stop).
- `--interval SECONDS` - refresh interval for `--watch` (default: 2.0).
- `--no-color` - plain output with no ANSI color.
- `--json` - print the structured model instead of the text view.

---

## Formatting and testing

### `revl fmt`

Canonically format `.rvl` sources, gated on IR equivalence (the reformat must
lower to the same IR).

- `FILES` (required).
- `--migrate` - rewrite 1.x `$` interpolation to backtick templates instead of
  formatting.
- `--check` - do not write; exit nonzero if any file is not already canonical
  (the CI gate).
- `-o`, `--output PATH` - write the result to this path instead of in place
  (single input).

### `revl split`

Report a module split (issue #3899), read-only: nothing is written. Given the
program's files, the file to split and a set of declarations, it prints the
closure that must move together (the declarations in the file the selected ones
transitively reference), the `use` lines the new module takes for names
declared in other program files, and any name the move would make collide with
a declaration in another file of the merged program.

- `FILES` (required) - the whole program's `.rvl` files (the merged namespace
  collisions are read against).
- `--from FILE` (required) - the file to split; must be one of `FILES`, else
  exit 1.
- `--decls A,B,C` (required) - comma-separated declaration names to move;
  repeatable. An unknown name exits 2 naming it.
- `--json` - machine-readable report.

### `revl test`

Compile and run in-file `test` blocks (and `prop test` / `fault test` /
`lifecycle test`).

- `FILES` - sources, or a single composition document (required; see [A COMPOSITION document argument](#a-composition-document-argument)). A composition compiled as a module collected nothing and printed
  "no tests to run".
- `--root DIR` - with a COMPOSITION document argument, the project root row
  provenance and origins are recorded against (default: the working
  directory). Ignored for module arguments.
- `--backend {py, ts, rust, java, wasm, go, all}` - tier to run the blocks on
  (default: `py`); `all` runs every tier whose toolchain is present.
- `--list` - print every test name the compilation collects (plain `test`,
  `prop test` and `fault test` units, in the order the py tier runs them) and
  execute nothing: no tier runner, no emit, no runtime. A query, so the mode
  flags below do not apply to it; with `--filter`, list only the selection.
  Listing a compilation that collects no test units exits 2.
- `--filter PATTERN` - run only the collected test units whose name *contains*
  `PATTERN`. A plain substring, not a regex. A `PATTERN` that selects nothing
  exits 2 with a message on stderr: an empty selection is never a silent green.
  The selection is applied to the IR, so every tier and every mode that reads a
  test section honours it, and `--mock-requires` (which runs `lifecycle test`
  units by name) honours it too. A tier the selection leaves with no unit it
  runs (`prop test` and `fault test` are py-tier-only) reports `skip` with that
  reason and exits 0: nothing was expected to run there, which is never printed
  as a pass. `--sweep` and `--schedule-*` sweep steps and interleavings rather
  than named units, so combining them with `--filter` exits 2 instead of
  filtering nothing.
- `-v`, `--verbose` - append a per-test duration to each one-line `PASS`/`FAIL`
  (py tier only).
- `--report {json,tap}` - emit a machine-readable per-test report (name, status,
  duration) in JSON or TAP form instead of the human per-test lines. Verdicts
  and exit codes are unchanged; py tier only. The JSON carries `collected` and
  `ran`. The human summary line states the collected count too:
  `3 test(s) passed; 3 collected`. Verified-effect round-trips count in
  "passed" but not in "collected" (they have no name to list or select), so
  `5 test(s) passed; 3 collected` is expected for a document that has them.
- `--sweep` - fault sweep: inject failure at every step of every component and
  check L-Raise / no-residue / LIFO / siblings at each (py tier). With
  `--backend all`, sweep every runtime whose toolchain is present and assert
  they agree - residue-free on every tier; a toolchain-absent or
  not-yet-capable tier loud-skips, never a false green. Set `REVL_SWEEP_CAP=N`
  to take a representative corpus on the heavy tiers (§10 of
  [fault-tests.md](fault-tests.md)).
- `--mock-requires` - run every `lifecycle test` in mock world: each unmet
  `requires` is filled by an auto-generated mock provider, so a consumer boots
  with zero real providers (py tier; [auto-mocks.md](auto-mocks.md)).
- `--schedule-seed SEED` - schedule testing: replay one seeded interleaving of
  the composition's concurrent lifecycle steps and check residue / deadlock /
  stable-final-state / teardown / use-after-withdrawal. Reproducible from the
  seed (py tier; [design/295-schedule-testing.md](design/295-schedule-testing.md)).
- `--schedule-seeds N` - schedule testing: sample `N` seeded interleavings (a
  random walk over the schedule space) plus the canonical sequential baseline,
  and report any interleaving that violates a property (py tier).
- `--fault-profile SEED` - fault profile: inject a seeded list of fault events
  drawn from the sweep points, judge each like the sweep, and print the seed,
  every injected fault and the count of failures with no classified cause. The
  same seed injects the same sequence; the run exits 1 when any event did not
  end contained (py tier; section 11 of [fault-tests.md](fault-tests.md)).
- `--fault-profile-events N` - with `--fault-profile`, how many events to draw
  (default 8).

Between calls, `revl test` reuses the compile: the IR, and each tier's emitted
module, are kept in a per-user cache keyed by a hash of every source the
compilation read, the compiler's own digest and the flags that change the
output, so a repeated call over unchanged sources skips parse, check, lower
and emit. A changed file is a miss, never a stale hit. The cache lives under
`REVL_CACHE_DIR` (default `$XDG_CACHE_HOME/revl` or `~/.cache/revl`), never
inside the project; set `REVL_COMPILE_CACHE=off` to disable it.

SIGTERM and SIGINT stop the run by unwinding it. On the py tier the running
`lifecycle test` tears its composition down (each loaded component's `undo`
runs, except when the signal lands while that test is already disposing a
component, in its own final teardown or an `unload` step: then a component
can be left undisposed, #3868), the runner prints `stopped by SIGTERM after N test(s)` and exits 143
(130 for SIGINT). A second signal that arrives while that teardown runs does
not cut it short: it is recorded, noted once on stderr
(`teardown in progress; the composition is being unloaded`) and named in the
`stopped by` line. On the ts tier the signal is forwarded to the vitest run
(SIGTERM, then SIGKILL after a grace of a tenth of the `REVL_TS_TIMEOUT` bound,
at least 5 s), but vitest 4.1.12 runs no `afterEach`/`afterAll` hook on a
signal, so teardown on a signal is a py-tier guarantee for now.

---

## Emitting and packaging

### `revl emit`

Render one backend's source for a composition, without the IR round-trip
`revl compile` does. This is the emitter surface the conformance matrix
measures.

- `files` - one or more `.rvl` sources (required).
- `--backend {python,typescript,rust,java,go,wasm}` - the emitter to render
  (default: `typescript`).
- `--target TARGET` - a rendering of that backend's emitter, orthogonal to
  `--backend`. `temporal` renders the TypeScript emitter for the Temporal TS
  SDK; omit for the backend's native runtime.
- `-o`, `--output PATH` - output path (default: stdout).

```bash
revl emit app.rvl --backend rust -o app.rs
revl emit app.rvl --backend typescript --target temporal
```

### `revl bundle`

Emit a whole composition into a portable bundle directory: every backend's
source plus the runtime manifest, so one artifact carries every tier.

- `files` - the `.rvl` sources to bundle, the whole composition (required).
- `--out DIR` - the bundle directory to write, e.g. `app.revlbundle`
  (required).
- `--backend BACKEND` - a backend to emit into the bundle; repeatable. Omit to
  emit every backend (python, typescript, rust, java, go, wasm). An emitter
  that is absent from this machine is omitted quietly and the bundle still
  exits 0; an emitter that *refuses* this IR is recorded under
  `refusedBackends` in the runtime manifest with its own diagnostic, printed
  to stderr in the emitter's own words, and the bundle exits 4
  (`docs/bundle.md` §4).
- `--topology PLACEMENT` - a placement/topology map (TOML or JSON) carried in
  the bundle as `topology.json`; omit for a single-process bundle.
- `--one-file FILE` - also pack the bundle into ONE self-contained file (for
  example `app.revlbundle1`) beside the `--out` directory. `revl verify FILE`
  checks it exactly as it checks the directory (item 305).
- `--json` - print the bundle path and its runtime manifest as JSON.

```bash
revl bundle app.rvl --out app.revlbundle
revl bundle app.rvl --out app.revlbundle --backend rust --backend wasm
```

### `revl verify`

Check a bundle: that each tier in it is present, well-formed and agrees with
the manifest. Exits nonzero when a tier fails, so it is usable as a release
gate.

With `--anchor FILE`, check a chain-neutral anchor record written by
`revl attest --anchor` instead ([revl-anchor.md](revl-anchor.md)): recheck its
signature, recompute its anchor hash, and compare any digest the verifier holds.
No network access is performed.

- `BUNDLE` - a bundle directory written by `revl bundle`. Required unless
  `--anchor` is given.
- `--anchor FILE` - an anchor record to verify instead of a bundle.
- `--key PATH` - with `--anchor`: the verifying key file, or the
  `REVL_ATTEST_KEY_FILE` / `REVL_ATTEST_KEY` environment variables.
- `--digest NAME=DIGEST` - with `--anchor`: a digest the verifier holds; the
  anchor may not omit it or commit to a different value. Repeatable.
- `--json` - machine-readable tier-by-tier report, or the anchor verdict.

```bash
revl verify app.revlbundle
revl verify app.revlbundle --json    # CI: parse the per-tier verdict
revl verify --anchor anchor.json --key ci-signer.key
```

### `revl deploy`

Deploy a compiled composition across process seams with attested admission and
coordinated rollback (roadmap item 118). A target is deployed over the process
boundary (`via = local`) or, under a pinned host key, across a machine boundary
(`via = ssh`). An ssh target must name, in its `[processes.<p>.deploy]` table,
`host` and `known_hosts` (the pinned host key), `host_key` (a copy of the far
host's receipt-signing key, used to verify the signed admission and COMMIT
receipts it returns) and `remote_bundle` (where to stage the bundle on the far
host), and the command needs `--bundle`. A target missing any of these is
refused at the stage phase, before anything commits. Admission also checks the
shape of the remote fields: `host` is `[user@]name` (a DNS name or IPv4
address), `remote_bundle` and `runner` are one shell-safe word not starting
with `-`, `extra_args` carries only the far runner's own flags (`--key`,
`--host-key`, `--runtime-version`, `--require-gauntlet`,
`--require-conformance`), `port` is an integer in 1..65535, and the
`known_hosts` path carries no whitespace, quotes, `%`, `~` or `$` (ssh reads it as an
option value). A process name
containing `/`, `\`, `:`, `..` or a NUL byte is refused, since it names a file in
the deploy state directory. See [mcp-reference.md](mcp-reference.md#revl_deploy)
for the full rule. Container launch
orchestration is still to come.

- `MAP` - the deploy/placement map (TOML or JSON): `[processes.<p>]` with an
  optional `[processes.<p>.deploy]` table per process.
- `--dry-run` - run the admission plan and stop before any COMMIT; reports the
  targets, refusals and boundaries without opening a boundary or activating any
  participant.
- `--json` - machine-readable verdict: the admission plan under `--dry-run` (or
  on a refusal), otherwise the coordinated deploy report.
- `--bundle DIR` - an attested reproducible bundle (item 305, see
  [`revl bundle`](#revl-bundle)) to admit before deploying. Its
  whole-composition attestation chain is re-hashed against the staged bytes
  and verified in PREPARE (item 118 section 2), and a refused chain refuses the
  deploy before any boundary opens. The check is effect-free and also runs
  under `--dry-run`, where a refusal reports the failing chain link and exits
  1. A cross-machine (`ssh`) deploy requires it, because the far host re-hashes
  the staged bytes.
- `--key PATH` - a file holding the raw HMAC verify key the receiver trusts;
  repeatable. Used only with `--bundle`; each key is selected by its
  attestation `key_id`. With no key the chain cannot be verified and admission
  refuses at the signer link.
- `--backend {py,ts,rust,java,wasm,go}` - with `--bundle`, the receiver backend
  whose emitted artifact bytes the chain is re-hashed over (default: python).
- `--require-gauntlet` - with `--bundle`, refuse a chain that binds no item-31
  gauntlet evidence rather than admitting on absent evidence.
- `--require-conformance` - with `--bundle`, refuse a chain that binds no
  item-306 conformance cert for `--backend` rather than admitting on absent
  evidence.

Admission is the load-bearing half: the receiver re-hashes the IR and artifact
bytes it will actually execute and verifies item 127's signed `evidence_bindings`
chain (`source -> IR -> artifact -> policy -> evidence`) against a local trust
store, never trusting a self-declared `backend`/`artifact_hash`. A machine
target is admitted only for `via = ssh` with both a `host` and a `known_hosts`
(the pinned host-key file): host-key checking is never trust-on-first-use, and
any other machine target (including `via = peer`) is refused by name. An
unknown `via` is refused rather than read as local, and a container target is
refused unless it is proven seam-free.

Without `--dry-run`, an admitted map is DEPLOYED: one participant per process
is driven through the two-phase PREPARE/COMMIT protocol. A `via = local`
participant is a spawned child process. A map that admits a `via = ssh` target
stages the `--bundle` onto each far host under its pinned host key and drives
the same protocol over an ssh channel, so a mixed map of local and ssh targets
deploys as one coordinated unit; such a deploy requires `--bundle`, and
without one it is refused at the stage phase. The `--bundle` chain is verified
in PREPARE before any boundary opens (`--dry-run` runs it too). For an ssh
target the far host's `revl deploy-admit` runner also verifies the staged bytes
against its own local trust store and returns a signed verdict. The coordinator holds only an ordered commit
ledger and, on any COMMIT failure, drives ABORT in reverse ledger order so each
participant runs its own local LIFO unwind - a participant it cannot reach is
reported `unresolved`, never rolled back. The aggregate verdict is `applied`
only when every participant applied, `aborted-clean` only when every committed
participant rolled back clean, otherwise `aborted-with-residue`. Because
admission supplies no seam set here, a container target is refused, so only
process-boundary and pinned ssh targets reach the COMMIT path; container launch
orchestration is still to come.

```bash
revl deploy deploy.toml --dry-run     # plan admission, stop before COMMIT
revl deploy deploy.toml               # deploy over the process boundary
revl deploy deploy.toml --json        # machine-readable verdict
revl deploy deploy.toml --bundle app.revlbundle --key host.pub --dry-run
```

### `revl deploy-admit`

The far-side runner of the deploy orchestration channel (roadmap item 118). It
reads one JSON request per line on stdin and writes one signed verdict per line
to stdout: a PREPARE admit-request runs the attestation-chain verify, and a
COMMIT commit-request runs the load-time measurement. It is the process a
transport spawns to have the RECEIVING side do the check, against that host's
own local trust store, rather than the conductor checking in its own process.

- `--key PATH` - a file holding a raw HMAC verify key this host trusts;
  repeatable. The file is read the way `attest.load_key` reads it (one trailing
  newline stripped). The request carries no key, so with no `--key` the chain
  cannot be verified and admission refuses at the signer link.
- `--host-key PATH` - a file holding this host's own signing key, read the same
  way (one trailing newline stripped). PREPARE signs its admission verdict with
  it and COMMIT signs the load-time measurement with it; with no `--host-key` a
  COMMIT refuses rather than returning an unsigned, unattributable measurement.
- `--require-gauntlet` / `--require-conformance` - refuse a chain that binds no
  item-31 gauntlet or item-306 conformance evidence. The host is the floor: a
  request may add either requirement but never turn one off.
- `--max-age SECONDS` - refuse an attestation whose signed timestamp is more
  than SECONDS old (the receiver's freshness TTL). Off by default.
- `--not-before INSTANT` - refuse an attestation signed before INSTANT, a unix
  timestamp or an ISO-8601 instant, typically the last deploy this host
  accepted. An independent anchor, so replaying old-but-in-window evidence
  still fails.
- `--capability-ceiling NAME` - refuse a staged composition that reaches a
  capability outside these names; repeatable. Measured from the signature-bound
  `ir/ir.json`, not from `policy.json`.
- `--revoked-key KEY_ID` - refuse a chain signed by KEY_ID; repeatable. Revokes
  one signer while the other key files this host trusts stay in force.
- `--recheck-source` - re-run THIS host's frontend over the staged source and
  refuse unless it admits and reproduces the staged IR, instead of trusting the
  signer's gate run.
- `--runtime-version NAME=VER` - a runtime this host reports on its verdicts
  (e.g. `python=3.14`); repeatable.

The trust configuration is the runner's own, never anything the request carries:
a request can ASK for admission but cannot supply the trust that would grant it.
Behind a `via = ssh` deploy map the same flags reach the far runner through the
target's `extra_args` (the allowlist there is exactly the runner's own flags).
Locally the conductor spawns the `revl deploy-admit` runner as a local child
process and speaks to it over stdin/stdout (`deploy.StdioRunnerTransport`);
across a machine boundary it
is the same command behind `ssh <host>`, with the bundle staged onto the far
host under a pinned SSH host key (`revl deploy`, `via = ssh`).

```bash
# usually spawned by a transport, not by hand; driven over stdin/stdout:
revl deploy-admit --key host.pub --host-key host.key --runtime-version python=3.14
```

### `revl federation-apply`

Apply an all-or-nothing update of several co-located compositions from a written
plan (issue #2718). The admission half is the same `federation_admission` rule
the Python API exposes: a plan that breaks a pinned consumer surface,
necessarily crosses a non-deferrable irreversible effect, or widens a
composition's capability set without the plan allowing it is refused as one
unit, before any boundary opens.

A plan is TOML or JSON:

```toml
federation = "shop"     # optional; defaults to the plan file's stem
generation = 2          # the generation this update deploys

[compositions.app]
source = "app.revl"             # the new generation's source
prior = "app-v1.revl"           # optional: the generation it replaces
health_probe = ["python3", "probe_app.py"]   # argv, exit 0 is healthy
allow_capabilities = ["net"]    # optional: widened capabilities it permits

[compositions.billing]
source = "billing.revl"
prior = "billing-v1.revl"

[[contracts]]
surface = "app.surface.json"    # a `revl contract export` artifact
provider = "billing"
```

Relative paths resolve against the plan's own directory. An unknown key, a
missing source, an unreadable consumer surface, a composition id that cannot
be a file name and a NUL byte in a `health_probe` word are refused rather than
ignored.

The run has the deploy protocol's shape:

1. **Admission**, effect-free. Each source is compiled, every contract is
   checked against the provider's new IR with the landed `federation.check`
   predicate, and each composition's derived capability surface is compared with
   the generation it names in `prior`. Every capability in the new generation
   and not in the old one is reported; one the plan does not name in that
   composition's `allow_capabilities` refuses the update. A composition with no
   `prior` is reported as not compared (`notCompared` in `--json`). No
   participant is spawned and no directory is created, so a refusal leaves
   every composition on its prior generation.
2. **Lock and freshness.** The generation's state directory is locked
   (`<state-dir>/lock`) for the whole run; a second apply on the same
   directory is refused while the first holds it. The lock covers that one
   directory, not the federation: applies of two different generations of one
   federation are not serialized. A directory that already holds a decision
   record (`decision.jsonl`, or any entry in its place, a dangling symlink
   included) is refused before anything is written: a generation directory is
   used once, so give a new update a new `generation` or a new `--state-dir`.
   A run that got past this point uses the generation up even when PREPARE
   refuses or a participant cannot be launched.
3. **Commit** through the coordinated PREPARE/COMMIT/ABORT protocol over one
   local participant per composition. The decision records are the same ones
   `revl deploy` writes, in its order: `federation-decision-pending` before the
   first participant is launched, `federation-abort-decided` before any abort
   message, and `federation-commit-approved` only after every participant
   committed and every declared probe passed. federation-apply tags each with
   `"writer": "federation-apply"`. A conductor killed before that
   leaves the pending record or the abort decision last, so `revl recover
   --decision` never reads an approval for the run and returns `rolled-back`
   for every stranded participant, including one whose own commit finished
   (that last case is federation-apply's only: `revl deploy` reuses its WAL,
   issue #3147).
   That verdict is computed against a model world unless `--composition`
   binds the real one; it does not rewrite the participant's world file. It
   refuses (`unresolved`) while the apply still holds `<state-dir>/lock`.
4. **Health probes** declared per composition, run after the commit. A probe is
   an argv list run in the plan's directory in a process group of its own;
   exit 0 is healthy, and a composition that declares none is reported as not
   declared, not failed. A probe that runs past `--probe-timeout` fails and its
   whole process group is killed. The probe's own exit decides: a child it
   leaves holding its output does not delay the verdict, and is killed with its
   group. What a probe prints is not copied into the
   report (only its exit code and the size of its output), since the report may
   be logged.
5. **Unwind the update.** A probe that fails, times out or raises (Ctrl-C on a
   hung probe included) writes the durable abort decision first, then every
   committed participant runs its own local LIFO unwind of this generation; an
   interrupt is re-raised after that. Participants ignore SIGINT, so a
   terminal's Ctrl-C, which reaches the whole foreground process group, stops
   only the conductor, which then asks them to unwind. Each generation has its own state
   directory and a directory is used once, so the update never writes the
   previous generation's WAL or world files.

- `PLAN`, the plan file (TOML or JSON).
- `--dry-run`, run only the admission half and print the verdict; opens no
  boundary and moves no composition.
- `--json`, machine-readable verdict: admission or deploy report, widened
  capabilities, participant outcomes and probe results.
- `--state-dir DIR`, the participant state directory for this generation
  (default: `<wal-dir>/federation/<federation>/<generation>`, keyed on the
  plan's `federation` name, which must then be usable as a directory name).
- `--probe-timeout SECONDS`, how long one declared probe may run before it
  counts as failed and its process group is killed (default: 30).

```bash
revl federation-apply federation.toml --dry-run   # admit, open nothing
revl federation-apply federation.toml             # apply as one unit
revl federation-apply federation.toml --json      # machine-readable report
```

The command exits non-zero, with the refusal named, when admission refuses, the
state directory is locked or already used, a commit fails, or a health probe
fails. Two-phase commit across hosts, with partial failure and
coordinator crash, stays out of this command: every participant is the
conductor's own child on one kernel (see [deploy.md](deploy.md) section 4).

## Interop: MCP, import, export, source maps, serve

### `revl mcp`

The MCP bridge ([mcp-bridge.md](mcp-bridge.md)). Four subcommands:

`revl mcp serve` - run the compiler itself as an MCP server over stdio. This is
the server whose verbs are documented in [mcp-reference.md](mcp-reference.md).

- `--files [FILE ...]` - optional default composition for tools called without
  one.
- `--restore SNAPSHOT.json` - re-admit a `revl_snapshot` document into the
  session before serving (self-evolution across a restart;
  [persistence.md](persistence.md)).
- `--operator-profile PROFILE` - bound the management verbs this session may
  call (swap/unload/restore/undo/edit/load/snapshot) to an operator's declared
  grants (item 55); a DSL or JSON file. Omit for ungated (root over transport)
  ([operator-capabilities.md](operator-capabilities.md)).
- `--operator TOKEN` - which operator in the profile this session runs as (its
  session token); optional when the profile declares exactly one operator.
- `--policy POLICY` - a boundary-policy file (item 33) bound to this session:
  its `mcp` sandbox bounds admitted agent code, and `leases enforced` refuses a
  swap that would replace a component another operator leases (item 61). Omit
  for advisory-only leases.
- `--approval-policy {auto, advisory, off}` - the effect-class approval gate (item 246,
  [harness-gate-guide.md](harness-gate-guide.md)). `auto` is the default:
  - class (a) witnessed crossings with an inverse proceed;
  - class (b) deferred emissions wait for commit;
  - class (c) emissions return a ticket and fire nothing;
  - the identity that raised a ticket cannot approve it (issue #1706), so with
    no operator profile the session raises tickets but cannot answer them.

  `advisory` runs the same gate but lets the raiser approve its own ticket, so
  the prompt is advisory; this is what `auto` meant before issue #1706, and the
  server says so at startup. `off` turns the gate off, the default before issue
  #1706, and says so with a startup warning.
- `--http HOST:PORT` - serve MCP 2026-07-28 Streamable HTTP at
  `http(s)://HOST:PORT/mcp` instead of stdio, one operator per request
  ([mcp-http-transport.md](mcp-http-transport.md)). Needs `--operator-profile`
  and refuses `--operator`. With it:
  - `--auth {bearer, mtls}` - a bearer secret whose SHA-256 is the operator's
    `key sha256:` line (default), or a client certificate whose commonName is
    the operator token.
  - `--tls-cert PEM`, `--tls-key PEM` - serve HTTPS. Required for any address
    other than loopback.
  - `--tls-client-ca PEM` - require client certificates from this CA (`--auth
    mtls`).
  - `--allow-host NAME` - a Host value to answer besides the bind address
    (repeatable); required for a wildcard bind.
  - `--allow-origin ORIGIN` - a browser origin that may call the server
    (repeatable); any other `Origin` is refused.
- `--profile-settle-ms MS` - adopt an edited `--operator-profile` only once it
  reads identical twice this far apart (default: `1000`). Requests other than
  `revl_estop` are refused while it settles. `0` removes the protection against
  adopting a half-written file; write the profile atomically either way.
- `--author-trust {untrusted,trusted}` - how much to trust the agent on the
  other end as an AUTHOR. `untrusted` (the default) compiles its source under
  the item-329 untrusted-author profile: it may compose granted services but may
  neither declare nor reach an `extern`/host block. `trusted` lets it author
  host code, and stamps every class-(c) ticket with the unreviewed host bodies
  a yes would also run.
- `--attempt-limit N` - the attempt budget for the check/admit loop (issue
  #2690, N at least 1): a refusal from `revl_check` or `revl_admit` carries
  `attempt` and, when this is set, `attemptsRemaining`. Omit for no limit, in
  which case no `attemptsRemaining` is reported. Advisory only: the budget
  never changes admission.
- `--grant SERVICE` - a service name an admitted turn may reach (repeatable).
  Naming any turns on the item-329 reach allowlist; omit them all and reach is
  not bounded by this flag.
- `--bind-realm NAME=REALM` - bind the realm placeholder `realm(?NAME)` to
  `REALM` for every source this server admits (repeatable, issue #1728). An
  untrusted agent may not name a realm (G9); it may write a placeholder, and
  only this operator flag says which realm it is. An unbound placeholder is
  refused by name.
- `--print-config` - print the MCP client config block (an absolute interpreter
  that can import revl and cordis, and the module invocation) and exit without
  serving (issue #2281).
- `--all-tools` - advertise every verb in `tools/list`. Without it, `tools/list`
  shows the core tier plus `revl_verbs`, which returns any other verb's schema
  and - given `name` and `args` - calls that verb, so every verb is reachable
  from the advertised list; `--all-tools` costs about 22,800 extra cold-start
  tokens, the hatch about a hundred. `REVL_MCP_ALL_TOOLS=1` does the same
  (issue #1697, #2073, [mcp-reference.md](mcp-reference.md#find-a-verb)).

`revl mcp schema FILES` - project provided services to MCP tool definitions
(the `revl -> MCP` direction, annotations derived from the checker).

- `FILES` (required).
- `--composition PREFIX` - tool-name prefix (default: `revl`).

`revl mcp import MANIFEST` - turn an MCP `tools/list` manifest into revl source
(the `MCP -> revl` direction; everything the manifest does not assert read-only
becomes an `emission`).

- `manifest` - JSON file: a `tools/list` result (or `{"tools": [...]}`),
  required.
- `--service NAME` - generated service name (default: `Imported`).
- `--key KEY` - provision key (default: `imported`).
- `--backend {ts, py}` - host block backend for the generated externs
  (default: `ts`).
- `--undo TOOL=INVERSE[:result]` - declare `INVERSE` as the tool that reverts
  `TOOL`, making `TOOL` `witnessed` (repeatable). `INVERSE` receives `TOOL`'s
  arguments, or with `:result` its `structuredContent`. Your assertion, not the
  server's.
- `-o`, `--output PATH` - output path (default: stdout).

`revl mcp proxy [OPTIONS] -- COMMAND [ARG ...]` - gate an existing MCP server
with no `.rvl` written ([mcp-proxy.md](mcp-proxy.md)). The proxy starts
`COMMAND`, speaks MCP over stdio to it and to its own client, classifies each
upstream tool with the same classifier `revl mcp import` uses, and routes every
tool call through a live session with the approval policy on: approval, the
write-ahead log and declared undos apply at call time.

- `upstream` - the server command after `--` (required).
- `--undo TOOL=INVERSE[:result]` - as for `revl mcp import`; a witnessed tool
  runs without a prompt and is reverted on abort.
- `--trust-read-only-hints` - admit a tool whose uncontradicted `readOnlyHint:
  true` revl cannot check, as `plain`. By default such a tool is gated like any
  emission and its verdict reads `gated: unchecked read-only claim`.
- `--upstream-timeout SECONDS` - how long to wait for one upstream answer
  (default: `120`).
- `--wal PATH` - the session write-ahead log (default: the per-user state
  directory).
- `--operator-profile PROFILE`, `--operator TOKEN`, `--policy POLICY`,
  `--approval-record-values {bound, withheld}` - as for `revl mcp serve`.
- `--http HOST:PORT`, `--auth`, `--tls-cert`, `--tls-key`, `--tls-client-ca`,
  `--allow-host`, `--allow-origin` - serve the gated tools over HTTP, one
  operator per request, as for `revl mcp serve`.
- `--profile-settle-ms MS` - as for `revl mcp serve`.

### `revl gen-types`

Turn a typed model document (entities, fields, relations, identity keys,
labels, locale) into revl source: a key type and a record type per entity and
one service signature, with the model's sha256 in the header. The compiler
refuses the generated file once the model no longer has that digest
([gen-types.md](gen-types.md), issue #1896).

- `model` - the model document, JSON with `revl_model: 1` (required).
- `-o`, `--output PATH` - output path (default: stdout). The header names the
  model relative to this file's directory, so the model must be there or below.
- `--json-diagnostics` - on rejection, print a structured diagnostic instead of
  the human rendering.

### `revl docs`

Keep the derived part of a component's behavior comment honest. `revl docs
gen FILES` writes or refreshes a managed comment block directly above each
component and template declared in `FILES`, and `revl docs check FILES` refuses
a block that no longer matches the IR (issue #2856). Both take the same file
list `revl compile` takes, because a component file alone may not declare the
services it requires; the composition is compiled once and each block is
written back to the file that declares its component.

The block carries the facts that can be derived from the lowered IR rather
than reviewed by hand: the effect summary, the capability tokens its emission
call sites and reached externs name, the realm placement (`isolate`/`routes`),
the extern surface (declared externs reached transitively plus direct host
calls) and the sha256 of the IR it was derived from.

The digest covers the component's own lowered entry and the lowered entry of
every module function and extern its body reaches, transitively (the same
reference walk the emission analysis uses). A change to the component, to a
function it calls or to the host body of an extern it reaches therefore stales
the block. Source positions and the source path are excluded, so moving or
reformatting the file does not. The digest does not cover another component,
which carries its own block, or a service declaration, whose signature the
`capabilities` line already spells.

```revl sketch
// the consumer: requires the `db` key, provides the `cache` key ...
// revl:behavior begin
// kind: component
// effects: 2 reversible effects, 1 emission
// capabilities: db
// realms: shared
// externs: Map.new
// digest: sha256:5f0c...
// revl:behavior end
component UserCache requires db: Database provides cache: Cache { ... }
```

Prose outside the markers is never touched. Adoption is incremental: a
component with no block is not an error, and it becomes managed the first time
`revl docs gen` writes a block for it. A block above no component is refused,
and so is a malformed marker pair or a marker with trailing text. A marker line
inside a multi-line string, a template or a host body is data, not a comment,
and is ignored. A stale block exits 1 naming the file, the line, the committed
digest and the current one; regenerate it with `revl docs gen` instead of
editing the derived lines by hand.

`gen` rewrites only the block's own lines. A CRLF file stays CRLF (a new block
takes the line ending of the declaration under it, or of the line above it when
the declaration is the last line with no final newline), every other line is
kept byte for byte, a block that is already current is not touched whatever its
line endings, and a leading byte-order mark stays the first bytes of the file.
The file is replaced through a temporary file in its own directory that is
flushed to disk and then renamed over the source, so an interrupted run leaves
the source as it was.

`FILES` must be files: a directory is refused with one line and exit 2, because
the `.rvl` files under a directory are not necessarily one composition. Name the
files of the composition, as `revl compile` takes them.

- `gen` - write or refresh the block above every component and template.
- `check` - exit 1 on a stale, hand-edited, malformed or orphaned block.

### `revl import`

Import an external interface definition as typed revl source. Three
subcommands.

`revl import wit FILE` - a WIT world/interface ([import-wit.md](import-wit.md)).

- `file` - a `.wit` file (required).
- `--backend {wasm, ts, py, rust}` - host block backend for the generated
  extern stubs (default: `wasm`).
- `--pure NAME` - assert that `<interface>.<func>` (or `<func>`) is reversible,
  so it is emitted as a plain `fn` instead of `emission`; repeatable. WIT makes
  no such claim; this is your assertion, recorded in the output.
- `-o`, `--output PATH` - output path (default: stdout).
- `--json-diagnostics` - on rejection, print a structured diagnostic instead of
  the human rendering.

`revl import openapi FILE` - an OpenAPI 3.x document ([import-openapi.md](import-openapi.md)).

- `file` - a `.json` (or `.yaml`, if PyYAML is importable) OpenAPI 3.x document
  (required).
- `--backend {ts, py, rust}` - host block backend (default: `ts`).
- `--service NAME` - generated service name (default: from `info.title`).
- `--pure OP` - assert that an operation whose HTTP verb is not safe (a
  `POST /search`) changes nothing, so it emits as a plain `fn`; name it by
  generated name, `operationId`, or `"POST /search"`; repeatable.
- `--emission OP` - assert that a safe-by-spec operation (a `GET` that writes)
  is irreversible after all, overriding the verb; named the same way;
  repeatable.
- `--compensate OP` - promote a write to a COMPENSATE-grade network effect
  (item 254): attach a best-effort, audit-surface reversal to its emission. The
  verb picks the route: `PUT` restores the `GET` preimage, `DELETE` recreates
  from it, `POST` deletes what it created. A hard error on `PATCH`. Pair with
  `--preimage`, `--undo` and `--undo-key`; repeatable.
- `--preimage OP=GETOP` - name the safe `GET` operation a compensate-grade `PUT`
  or `DELETE` reads its preimage from; repeatable.
- `--undo OP=UNDOOP` - name the operation the reversal issues: the `PUT` that
  writes the preimage back (the default for a `PUT`), the create a `DELETE`
  recreates through, or the delete that removes what a `POST` created. It must
  be an operation in the document whose verb fits the route (`PUT` for a
  restore, `POST` or `PUT` for a recreate, `DELETE` for a delete of what was
  created) and an `emission`, so one weakened with `--pure` cannot be an undo;
  otherwise the promotion is refused. Repeatable.
- `--undo-key OP=FIELD` - for a compensate-grade `POST`, the REQUIRED response
  field naming the resource it created, which the reversal delete is addressed
  by. Without it the compensation is unkeyed and refused; repeatable.
- `--if-match OP` - assert that a compensate-grade endpoint exposes a
  version/ETag token, so the reversal issues under `If-Match`
  (`If-None-Match: *` for a recreate) and fails loudly on a racing writer.
  Without it the reversal is best-effort and may clobber; repeatable.
- `--require-if-match` - refuse a compensate-grade promotion on any endpoint
  that claims no version/ETag token, instead of emitting a best-effort,
  may-clobber reversal for it.
- `-o`, `--output PATH` - output path (default: stdout).
- `--json-diagnostics` - structured diagnostic on rejection.

`revl import cordis FILE` - a Cordis (TS) plugin's inject/provide surface
([import-cordis.md](import-cordis.md)).

- `file` - a Cordis plugin `.ts` (or `.js`) file (required).
- `--backend {ts, py, rust}` - host block backend (default: `ts`).
- `--service NAME` - generated service name (default: from the provided service
  key).
- `--pure OP` - assert that a method changes nothing, so it emits as a plain
  `fn`; name it `<Service>.<method>` or `<method>`; repeatable.
- `--mark-unrecovered` - instead of refusing an operation whose signature
  cannot be recovered, emit a loud `// UNRECOVERED` marker so a partial surface
  still compiles (nothing is ever guessed).
- `-o`, `--output PATH` - output path (default: stdout).
- `--json-diagnostics` - structured diagnostic on rejection.

`revl import a2a FILE` - an A2A 1.0.0 Agent Card's skill surface
([import-a2a.md](import-a2a.md), roadmap item 439 slice 1).

- `file` - an A2A 1.0.0 Agent Card `.json` (required).
- `--backend {ts, py}` - host block backend (default: `ts`). Unlike its
  siblings the bodies are real: a JSON-RPC 2.0 `message/send` crossing.
- `--service NAME` - generated service name (default: from the card's `name`).
- `--long-running` - project the four-op A2A Task lifecycle
  (`<skill>_start`, `_poll`, `_reply`, `_cancel`) instead of one terminal
  crossing per skill (item 439 T1). A card that declares
  `capabilities.streaming` triggers this on `--backend py` automatically; the
  flag forces it for a skill the composing engineer knows is long-running.
  `py` only: a Task crossing suspends, and the ts async recolour is a later
  slice.
- `--allow-plaintext` - import a card whose `url` is plaintext `http`; refused
  without it, and the generated header records that the flag was used.
- `--follow-redirects` - let the generated crossing follow a **same-origin**
  307 or 308. Off by default: the endpoint is part of what the file declares
  and what the composition admits, so a redirect is refused rather than
  followed. A 301, 302 or 303 stays refused even with the flag, because it
  re-issues the `POST` as a `GET` and drops the body
  ([import-a2a.md](import-a2a.md) §3a).
- `-o`, `--output PATH` - output path (default: stdout).
- `--json-diagnostics` - structured diagnostic on rejection.

Every result is `Untrusted[Str]`, the reach is derived from the endpoint's host
alone, and no inverse is ever synthesized: a remote call cannot participate in
G7 teardown. See [import-a2a.md](import-a2a.md) §2.

### `revl export`

The reverse of `revl import`. Three subcommands: `wit`, `client` and `openapi`.

`revl export wit FILES` - generate the standard WIT interface for a revl
service or composition ([wit-bridge.md](wit-bridge.md)).

- `FILES` - `.rvl` source files (required).
- Exactly one of (required, mutually exclusive):
  - `--service NAME` - export a single service by name.
  - `--composition` - export every service the composition provides.
- `--package NS:NAME` - WIT package id for the generated file (default:
  `revl:exported`).
- `-o`, `--output PATH` - output path (default: stdout).
- `--json-diagnostics` - structured diagnostic on rejection.

`revl export client FILES` - generate a typed remote CLIENT for a NON-revl
consumer, over the canonical value encoding the bridges already speak
([interop-bridge.md](interop-bridge.md); item 424 gap (c), slice C1). Pure IR
codegen: no runtime, no emission, no language change. The client's types ARE the
wire encoding (a record is a plain object, `Opt[T]` is `T | null`, a user ADT or
`Result` is the adjacently-tagged `{$kind, $value}` object), so a value
round-trips to the placement bridge by construction. It carries the gate
FRONTIER (item 338) and is bounded LOCALLY: it makes no claim about what the
callee runs (D-424c.8; there is no verified-remote badge - a mutual guarantee
between two revl peers is `revl contract export`/`check`). A method the
projection cannot express - a resource handle (an `extern acquire` return), a
`Map` with a non-`Str` key - is refused at generation, naming the method. The
generated file also ships an `httpTransport(base)` factory that drops straight
onto a `revl serve --http` face (below): `base` is the service's route prefix
`http://host:port/<composition>/<key>`, and each call POSTs its positional
arguments as a JSON array. That face serves the canonical path only for an
operation marked public, and none can be yet, so a client of `revl serve
--http` today reaches the routed operations, which the generated class calls
at their routes.

`--face webui` projects a different typed boundary from the same IR: the Cordis
WebUI channel of ONE component (item 457 slice S4, design note 530 Decision B;
see [frontend-assets.md](frontend-assets.md)). The reactive state is the record
type of the `data` parameter the component publishes through `webui.add_entry`,
and the RPC method set is the services the component `provides` - the surface
`revl audit` reports as G1 - so the browser's `useRpc<T>()` type and the server's
published fields are one declaration. It emits `<Component>State`,
`<Component>Rpc` and `<Component>Channel`, and no transport: Cordis WebUI owns the
WebSocket seam. A component with no webui requirement, an `add_entry` with no
`data` parameter, a `data` type that is not a declared record, or a component that
provides nothing is refused rather than projected as half a contract.

- `FILES` - `.rvl` source files (required).
- `--lang LANG` - target language for the generated client (default: `ts`; `ts`
  is the slice-C1 target).
- `--face FACE` - which typed boundary to project: `rest` (default, the remote
  client above) or `webui` (a component's browser channel).
- Exactly one of (required, mutually exclusive):
  - `--service NAME` - export a client for a single service by name (`rest`).
  - `--composition` - export a client for every service the composition
    provides (`rest`).
  - `--component NAME` - export this component's browser channel (`webui`).
- `-o`, `--output PATH` - output path (default: stdout).
- `--json-diagnostics` - structured diagnostic on rejection.

`revl export openapi FILES` - generate an OpenAPI 3.1 document (JSON) for one
service's routed operations, the reverse of `revl import openapi`
([import-openapi.md](import-openapi.md); roadmap item 457). It renders one path
item per ROUTED operation (an operation that heads a `route` clause), the
compiler-resolved bind table as path and query `parameters` and `requestBody`,
the derived schemas under `components/schemas`, the `200`/`204` success and
`ApiError` error responses, and the compiler's `x-revl-emission` hint. Pure IR
codegen: no runtime, no emission, no language change. A type it cannot render
exactly is refused rather than degraded to an unconstrained schema.

The document carries NO `securitySchemes` and NO `security` requirement. There
is nothing in a `route` clause to derive an authorization requirement from:
authorization is the handler's explicit step on a required `Auth` service, not a
fact the router or this document can stand in for. An operation with a `Bearer`
parameter gets a documentation-only `x-revl-auth: bearer` marker that grants
nothing.

- `FILES` - `.rvl` source files (required).
- `--service NAME` - the service whose routed operations to export (required).
  There is no `--composition` form: an OpenAPI document is one API surface with
  one `info.title`. A name not in the compiled IR is refused, listing the known
  services.
- `-o`, `--output PATH` - output path (default: stdout).
- `--json-diagnostics` - on rejection, print a structured diagnostic instead of
  the human rendering.

```bash
revl export openapi notes.rvl --service Notes -o notes.openapi.json
```

### `revl sourcemap`

Compose Source Map v3 documents. One subcommand.

`revl sourcemap compose MAP` - rewrite every mapping of MAP that points INTO a
generated file through that file's own map, so one document reaches the original
([frontend-assets.md](frontend-assets.md), item 459 F2). The case it exists for:
`stdlib/template.rvl` maps rendered text back to the template that produced it,
a bundler maps its output back to the files it read, and when a rendered file is
one of those inputs nothing composes the two, so devtools follow the bundler's
map back to the generated file and stop.

It compiles nothing and takes no `.rvl` files. The composition is defined as the
walk a consumer would do holding both documents (the last mapping on the line at
or before the column, no interpolation), mappings into other sources pass
through untouched, and a mapping the inner map does not cover becomes a 1-field
mapping rather than being kept or deleted.

A source map is a build artifact, so this reads exactly the paths on its own
command line: a `sources`, `sourceRoot`, `file` or `sourceMappingURL` entry
INSIDE a document is compared and copied as text and is never opened.

- `MAP` - the OUTER map, the bundler's, describing the artifact a browser loads
  (required).
- `--through [NAME=]MAP` - an INNER map: one generated input's own, the document
  `stdlib/template.rvl`'s `source_map` writes. `NAME` is how the OUTER map
  spells that input in its `sources`; without it the inner map's own `file` is
  used. Repeatable, applied in order (required). A `NAME` naming no source of
  the outer map is refused rather than returning the outer map unchanged, and a
  `NAME` whose path suffix matches two different sources is refused as
  ambiguous.
- `-o`, `--output PATH` - output path (default: stdout).

```bash
revl sourcemap compose dist/console.js.map \
  --through generated.ts=build/generated.ts.map \
  -o dist/console.js.map
```

Exits 1 naming the document and the reason on any refusal: a version that is not
3, an index map (`sections`), a malformed `mappings` run, an index outside its
array, or a `sourcesContent` whose length does not match `sources`.

### `revl serve`

Serve a composition's OWN provided operations (the fourth quadrant: hints
derived by the compiler), over one of two transports. Distinct from `revl mcp
serve`, which serves the compiler itself. The checked emission hints and the
wire shape are the compiler's.

Neither transport ever decodes an authority value from a request (item 569,
issues #1502 and #1503). An operation with a parameter whose type carries
`Principal` (directly, inside a generic, or inside a record or variant) or
whose declared type carries `Trusted[...]` is withheld: it is not served, not
listed, and a request naming it is refused with the operation, the parameter
and its type. A `Principal` comes only from the validator that mints it
(`Auth.validate`, `stdlib/auth.rvl`), and a `Trusted[...]` value only from
first-party code, so `stdlib/admit.rvl`'s `admission.admit` (whose `granted` is
`Trusted[List[Str]]`) is never served. `revl serve` prints each withheld
operation to stderr at start.

The face authenticates nobody itself: a routed handler that takes a `Bearer`
runs `auth.validate`, and on the py tier `stdlib/auth.rvl` backs that with an
HS256 JWT validator (issue #1554). It verifies the signature and requires
`exp`, `iss`, `aud` and `sub`. Configure it through the environment of the
`revl serve` process, never through `--config`:

- `REVL_AUTH_HS256_SECRET` (or `REVL_AUTH_HS256_SECRET_FILE`, a file holding
  it) - the shared key, at least 32 bytes.
- `REVL_AUTH_ISSUER` - the exact `iss` a token must carry.
- `REVL_AUTH_AUDIENCE` - the audience a token's `aud` must contain.
- `REVL_AUTH_LEEWAY` - optional clock-skew allowance, 0 to 300 seconds.

A valid token's `sub` becomes the `Principal`'s subject. A bad token is a `401`.
With no validator configured, every authenticated route answers `503`
`auth_not_configured`, naming the variables to set. The any-token test stub
(a non-blank token is that subject) runs only with
`REVL_AUTH_INSECURE_DEV_STUB=1`, and is refused if a key is also set. With
that flag set to any value, `revl serve --http` refuses to start (exit 2,
naming the flag), before it loads or binds anything, unless the command line
also passes `--insecure-dev-auth`; that option is never read from the
environment, so a stray value alone cannot turn authentication off, even on a
loopback bind behind a reverse proxy. With both, it still refuses a
non-loopback `--host` (naming the address); `127.0.0.1`, `::1` and names that
resolve only to loopback start, with a warning that any token is accepted.
The ts,
rust, go, java and wasm tiers have no validator body, so emitting a composition
that composes `stdlib/auth.rvl` for them is refused at compile time.

An address the face or the operator listener cannot bind (the port is in use or
needs privileges, the host is not this machine's or does not resolve), and TLS
files that cannot be loaded, are one `error:` line naming the address and port or
the files, and exit 1. Nothing was served by then, so the composition is rolled
back as after a failed activation: its undos and compensations run (issue #4184).

- `FILES` (required).
- One transport (mutually exclusive; required):
  - `--mcp` - serve over the MCP stdio protocol. Every provided operation that
    is not withheld is a tool.
  - `--http` - serve over HTTP. The face serves the composition's PUBLIC
    SURFACE, not its wiring: the routed operations (a `route` clause, item 457)
    at their declared method and path, plus any operation explicitly marked
    public at `POST /<composition>/<key>/<op>`. The language has no public
    marking yet, so today the face serves the routed operations only; a
    canonical path answers `404`, and a withheld operation's canonical path or
    route answers `403` naming the parameter. On the canonical path the request
    and response bodies are the canonical value encoding
    ([interop-bridge.md](interop-bridge.md)) - the server face
    `revl export client` pairs with (item 424 gap (c), D-424c.6). A request
    body is the operation's positional arguments as a JSON array (or an object
    `{"args": [...]}`, or empty for a no-argument call); a success replies
    `{"ok": true, "value": <encoded result>}`, the exact shape the placement
    bridge returns. An operation that raises answers `500` with a generic
    message and a `ref`, never the exception's text; the exception and its
    traceback go to the server's log (logger `revl.serve.http`, stderr by
    default) under the same `ref`. `GET /` returns the manifest: exactly the
    served surface (its canonical operations with their compiler-derived
    `readOnly`/`emission` hints, and its routes) and the gate FRONTIER the face
    was projected under. The face is LOCAL contract only - it makes no safety
    claim about any callee it in turn reaches - and binds loopback by default.
    Requests are served one at a time against the one live session (issue
    #1488): concurrent requests all complete, but a slow operation delays every
    request queued behind it.
- `--host HOST` - `--http` bind address (default: `127.0.0.1`). Any address
  other than loopback needs `--tls-cert` and `--tls-key`, or the server refuses
  to start.
- `--port PORT` - `--http` bind port (default: `8080`). The listener binds
  with a socket listen backlog of 128, not socketserver's default of 5, so a
  burst of simultaneous connects waits in the queue rather than in `connect`;
  `REVL_HTTP_BACKLOG` overrides the value (a non-positive or non-numeric value
  keeps 128, values above 65535 are clamped, and the kernel caps the queue at
  `somaxconn`).
- `--tls-cert PEM`, `--tls-key PEM` - serve HTTPS.
- `--allow-host NAME` - a Host value to answer besides the bind address
  (repeatable). A request with any other Host is refused (403), which stops DNS
  rebinding; a wildcard bind needs at least one.
- `--allow-origin ORIGIN` - a browser origin that may call the face
  (repeatable); a request with any other `Origin` is refused (403).
- `--config FILE` - TOML/JSON file of `component-name = { ... }` config tables,
  supplied to each component at boot.
- `--env FILE` - TOML/JSON file of flat `name = value` environment values,
  injected into the composition's `boot` component. Its `config {}` block is the
  ENVIRONMENT CONTRACT (item 350): a `--config` table naming the boot component,
  an `--env` key the contract does not declare, a missing required field, or a
  value outside a declared `under "<prefix>"` / `in [...]` bound each refuse the
  boot before any runtime is imported. See
  [environment-binding.md](environment-binding.md).
- `--composition PREFIX` - tool/route-name prefix (MCP tools are
  `<prefix>.<key>.<op>`; HTTP routes are `/<prefix>/<key>/<op>`; default:
  `revl`).

The callers of `--http` are the application's users (design 569, option B): the
face authenticates nobody and serves no operator verb. Operators reach the same
session through the operator listener below (option C2, issue #1553). These
options apply to `--http` only; with `--mcp` they are refused.

- `--approval-policy auto` - load the auto-approve policy (item 246) on the
  served session. A class-(c) crossing (an irreversible emission with no checked
  inverse) that an app request reaches is held with a ticket instead of firing,
  and the app caller gets `403` with
  `{"ok": false, "approvalRequired": true, "pendingApproval": true, "code":
  "pending_approval", "message": ..., "ticket": {"hash": ...}}`: the ticket id
  and nothing else, no operator identity and no way to approve. The app sends
  the identical request again once an operator has answered: after an approve
  it runs once; after a revoke it is refused once with `403` and
  `"code": "approval_refused"`; asking after either is a new question. The
  session records (a WAL at the default path), because an approval spend must be
  durable. Without `--operator-listen` nothing can answer a ticket, so those
  requests stay pending (a warning says so at start). Without this option there
  is no policy, and a class-(c) crossing an app request reaches fires unapproved.
- `--health-path PATH` - opt-in liveness route. The face serves one request
  at a time, so a health check that is a declared route waits behind any slow
  handler. With this option the listener answers `GET`/`HEAD PATH` itself,
  before that queue and without the session: `200` with `{"ok": true,
  "live": true, "halted": false}`, and `405` for other methods. It shows
  that the process is up and accepting requests, NOT that the session can
  serve one. After an E-Stop it still answers `200`, with `"halted": true`,
  so a probe that restarts a process on a failed liveness check does not
  restart (and so un-halt) a process an operator stopped; every other route
  answers `503`. The Host and Origin checks still apply. `GET /` lists it as
  `health`. A path that the manifest, a canonical operation path or a
  declared route already answers refuses the start (exit 2), before the
  load.
- `--insecure-dev-auth` - opt-in, local development only. Allows the
  any-token auth stub (`REVL_AUTH_INSECURE_DEV_STUB`) on a loopback bind;
  without it the stub refuses the start. It does nothing when the stub is not
  set.
- `--refuse-ungated-emissions` - opt-in. While no approval policy is loaded,
  an app request that reaches a class-(c) crossing is refused by name instead
  of firing: `403` with `{"ok": false, "ungatedEmission": true, "code":
  "ungated_emission", "message": ...}`, naming the operation (never its
  capabilities), and nothing runs. An operation whose crossing class cannot be
  resolved is refused the same way. The class comes from the checked reach
  facts of the live composition (the same classifier the approval policy uses).
  At start it lists the public operations it will refuse. With
  `--approval-policy` it changes nothing: the policy holds such a crossing with
  a ticket. Without either option, a class-(c) crossing an app request reaches
  fires unapproved, as before.
- `--operator-listen HOST:PORT` - also serve operators, on a second address:
  the MCP Streamable HTTP transport ([mcp-http-transport.md](mcp-http-transport.md))
  at `/mcp`, against the same session and the same dispatch lock as the face.
  Every request authenticates on its own against `--operator-profile`, exactly
  as on `revl mcp serve --http`, and each verb is gated by that operator's
  grants. The verbs this exists for: `revl_approve` and `revl_revoke` with the
  ticket `hash` the app caller was given, and `revl_estop` (never fenced, and
  never queued behind a busy session: it latches, the request in flight is
  refused at its next crossing seam that reads the latch (item 443; issue #1504
  gates every crossing before its host body), and the face answers `503` with
  `"code": "halted"` from then on, including to a request that was queued).
  Refused at start: the app face's port, a non-loopback address without
  `--operator-tls-cert`, and a missing `--operator-profile`. It takes no
  `--allow-origin`, so any request carrying an `Origin` header is refused
  (`403`): no browser page can reach it. It prints its own E-Stop latch path
  (`revl estop --latch <path>`); that latch's directory is removed when the
  server stops, including on SIGTERM, which shuts it down cleanly (exit 0).
  Both listeners hold ONE session reference, changed only under the shared
  lock: after `revl_fork_confirm` on the operator listener freezes the parent
  and makes the branch the live session (item 250), the next app request is
  served by the branch. With an operator listener the served composition keeps
  its source files as its admission inputs, so it can be snapshotted and
  forked.
- `--operator-profile PROFILE` - the operator profile the operator listener
  authenticates against (a `key sha256:` line per operator for bearer auth) and
  gates by (item 55). Re-read when it changes, adopted once it settles
  (`--profile-settle-ms`, default 1000). Refused without `--operator-listen`.
- `--operator-auth bearer|mtls` - how an operator proves who it is: a bearer
  secret (default) or a client certificate whose commonName is its token (needs
  `--operator-tls-client-ca`).
- `--operator-tls-cert PEM`, `--operator-tls-key PEM`,
  `--operator-tls-client-ca PEM` - TLS and mutual TLS for the operator listener.
- `--operator-allow-host NAME` - a Host value the operator listener answers
  besides its bind address (repeatable).
- `--profile-settle-ms MS` - see `--operator-profile`.

An operator credential sent to the face is only an app request: the face has no
`/mcp` endpoint and no operator route, and an `Authorization` header there is
bound, untouched, only into a routed `Bearer` parameter for the application's
own validation (item 457).

**Updating a served composition without a restart (issue #3430).** The
operator listener serves the compiler server's swap verbs on the face's
session, so a new version is admitted and cut over while the face keeps its
port and its process:

```sh
revl serve --http app.rvl --operator-listen 127.0.0.1:8471 \
    --operator-profile ops.profile
# ops.profile grants the operator that updates it:
#   operator deploy key sha256:<sha256 of the bearer secret>
#   operator deploy may swap, undo on *
```

Each step is one MCP `tools/call` to `http://127.0.0.1:8471/mcp` with
`Authorization: Bearer <secret>` (any MCP client over the Streamable HTTP
transport, [mcp-http-transport.md](mcp-http-transport.md)):

1. `revl_plan` with `{"source": "<the new app.rvl>"}` (or `files`/`modules`):
   the delta against the running composition, nothing applied. Needs no grant.
2. `revl_swap` with the same arguments (grant `swap`): the candidate is admitted
   against the running composition, then cut over. The face answers the next
   app request from the new generation. A candidate admission refuses is an
   `"ok": false` answer and the face keeps answering from the running one.
3. `revl_undo` (grant `undo`) returns to the previous generation (`to` names an
   older retained one), through the same admission.

What a swap can change: operation bodies, components, wiring, anything the
served surface does not show. What it cannot: the face's routes and public
surface are bound at boot, so a successor that adds, drops or moves a route, or
changes a served operation's parameters, return, route bindings or a type they
name, is refused with `"code": "SERVED_SURFACE_CHANGED"`, naming each operation,
and the running composition is untouched. Restart `revl serve` to serve a new
surface, as `revl run --watch` asks for a change its boot-bound hosts cannot
serve (issue #1569). An undo or rollback to a generation with another surface is
refused the same way.

---

## The component manager

### `revl truc`

`revl truc <verb> ...` is the namespaced form of the standalone `truc <verb>`
(roadmap item 136, [truc.md](truc.md)). It is a pure passthrough: the tail
after `truc` is handed verbatim to truc's own launcher (`revl.truc:main`, the
same entry point the `truc` console script calls), so `revl truc add X` ==
`truc add X`. `argparse.REMAINDER` captures the tail untouched, flags included.

truc's dispatch, help text, and refusal logic for its state-changing verbs live
in its `.rvl` components (`src/revl/truc/components/cli.rvl`), not in Python. The
verbs it accepts today:

- `truc add <name>` - add a dependency to the workspace.
- `truc rm <name>` - remove a dependency.
- `truc assemble` - assemble the workspace into a build (`--check` is the
  dry-run that writes nothing).
- `truc ship <target>` - publish the assembled composition to a registry. A free
  name is claimed first-come; a name already published is republished as a NEW
  RELEASE, declared in `[ship] version` (roadmap item 49 phase 2,
  [registry.md §1.2](registry.md#12-releases--the-update-flow)). A published
  release is immutable, an unversioned entry cannot be replaced, and the
  declared version must satisfy the bump `revl version` computes from the
  interface diff against the release it replaces - an under-bump is refused by
  name. A version the bump check cannot read (a date, a build id) refuses unless
  `[ship] version_scheme = "opaque"`, which publishes with the check recorded as
  `cannot verify`. `[ship] publisher` must stay the same across releases of a
  name (continuity of a self-asserted label, not authentication). Each release
  freezes its bytes, manifest, record and derived changelog (item 261) under
  `components/<name>/releases/<version>/`.
- `truc reproduce <component@version>` - deterministic package reproduction
  (roadmap item 297, [truc.md](truc.md#truc-reproduce)). Rebuilds a published
  component and verifies it is bit-for-bit what was published, comparing
  recomputed hashes tier by tier: version, source, independent pin, dependency
  lock, IR, policy surface, backend version, attestation, and emitted artifact. Each
  tier reports OK, MISMATCH, or "cannot verify" (nothing was recorded for it -
  honest degradation, not a pass). On the emitted-artifact tier a backend that
  is absent from this machine is "cannot verify"; a backend that *refuses* the
  rebuilt IR is a MISMATCH quoting the emitter's own diagnostic, with no rebuilt
  hash, because nothing was rebuilt (issue #1403). `reproduce` is a verifier and
  changes no truc state, so the launcher intercepts it before the component
  dispatch rather than routing it through `cli.rvl`.
  - `component` - the component to reproduce, `name` or `name@version`
    (required; omitting it exits 2). `@version` is a pin: it is checked against
    the version the registry records for the entry (its `version` file, carried
    into the index row). A version the registry does not record refuses the
    resolution; a registry that records none at all makes it a MISMATCH on the
    `version` tier, never a silent reproduction of whatever `name` is today.
    Asking for no version leaves the `version` tier "cannot verify", so an
    unpinned run is at best *partially* reproduced.
  - `--registry PATH` - reproduce against this registry directory instead of the
    one declared in `truc.toml`.
  - `--json` - print the tier-by-tier report as JSON.
  - Exit codes: `0` reproduced (no tier diverged), `1` on any MISMATCH, `2` on a
    usage or resolution error.

`revl truc reproduce <component@version>` is the namespaced spelling of the same
verb.

Because truc boots itself through the gate on every invocation, it needs the
cordis-py runtime installed (`sh backends/python/setup.sh`); without it, any
`revl truc <verb>` reports the runtime is missing rather than running.

---

## Entry points outside the subcommand tree

Two Python module entry points are not `revl` subcommands.

`python -P -m revl.lsp` runs the human-facing language server over stdio
(`revl lsp` is not a subcommand; the parser rejects it as an invalid choice,
and the module is the only spelling). The `-P` is PYTHONSAFEPATH, the safety bit
that closes the CWD-shadowing window issue #317 names. It pushes
`textDocument/publishDiagnostics` from the checker, answers
`textDocument/hover` from the diagnostic explanations and symbol info,
answers `textDocument/definition` and `textDocument/references` from the
resolver, and `textDocument/documentSymbol` with the document outline, reusing
the compiler surfaces read-only (`src/revl/lsp/`, see [lsp.md](lsp.md)).

`python -P -m revl.otel run.jsonl` exports a `revl run --trace` lifecycle
trace to OpenTelemetry spans, events, and links (a transition is a span, its
cause an event, a causal edge a link), so a composition's causality shows up
in Grafana, Datadog, Honeycomb, or Jaeger. The OTel SDK is the optional
`revl[otel]` extra; `--json` prints the span model without it
([opentelemetry.md](opentelemetry.md)). `-P` is required: `-m` puts the
CWD at `sys.path[0]` and the otel subcommand imports `opentelemetry` from
bare name.

---

## See also

- [mcp-reference.md](mcp-reference.md) - every verb the `revl mcp serve` server
  exposes.
- [guide-humans.md](guide-humans.md) - the language and toolchain for people.
- [guide-ai-agents.md](guide-ai-agents.md) - the same, oriented for an agent
  driving the compiler over MCP.
