# dx designs, group 3: host bodies, runtime, program entry, routes, stdlib I/O

Issues: #3767, #3438, #3540, #3515, #3511, #3506, #3444, #3443, #3611.

Code read on `origin/main` at f529585c2 (2026-11-29). Line numbers are
approximate anchors, not contracts. Revised after the independent review in
`3-host-and-runtime.review.md`; each issue section ends with a "Review
response" note where a finding changed the design or was rebutted.

Every `revl` block below whose syntax is proposed, or whose bodies are elided,
is fenced `revl sketch`. None of it compiles today as written.

## How the code is laid out (what every plan below assumes)

- Two compilers must agree byte for byte. The reference frontend is
  `src/revl/parser.py` + `src/revl/lower.py`; the native one is
  `selfhost/parser.rvl` + `selfhost/lower.rvl`, compiled into the gate crate
  `crates/revl-gate/src/selfhost.rs` by `tools/build_gate_crate.py` (and the js
  and wasm gates by `tools/build_gate_js.py`, `tools/build_gate_wasm.py`).
  `tests/test_selfhost_compile.py` is the differential oracle. Any grammar,
  checker or IR change lands in both frontends, the regenerated gates,
  `grammar/revl.ebnf|.gbnf|.lark`, `schema/revl-interchange-v1.schema.json`
  (when the IR gains a key) and `docs/syntax-2.0.md`.
- Six emitters: `backends/{python,typescript,rust,go,java,wasm}/emit.py`, with
  native mirrors `selfhost/emit_*.rvl`. The py tier runs in process
  (`src/revl/run.py` `_Driver`, `backends/python/runtime.py`); the other tiers
  boot as a separate process over the bridge seam (`backends/python/bridge.py`,
  newline JSON `{"key","method","args"}` / `{"ok",...}`).
- The CLI: `src/revl/cli/parser.py` (`run` at ~1994, `act` at ~2236, `serve` in
  `src/revl/cli/interop.py`), dispatch in `src/revl/__main__.py` ~1683-1740.
  `run_command` is `src/revl/run.py:3274`; its preflight is compile ->
  `refuse_admission` -> `_load_config` -> `_load_env` ->
  `_env_contract_problem` -> `_merge_env` -> `_required_config_problem` ->
  boot. `revl serve` repeats the same preflight in `interop._run_serve` (~588).
  `revl run` and `revl serve` are operator doors: no approval gate, effects
  kept. `revl act` (`interop._run_act` ~1073) is the gated door: boot under
  the approval gate, JSON actions on stdin, commit or abort at end of input.
- The boot contract: `boot component X { config { ... } }`, parsed by
  `Parser.config_block` / `_config_bound` (`src/revl/parser.py` ~6535-6600),
  `ConfigField` dataclass (~262: name, type, default, line, secret, bound).
  Bounds today: `under "<prefix>"` and `in [lit, ...]` only. Lowered at
  `lower.py` ~608 into the component's `config` list; checked at injection by
  `run._contract_violations` (~398) and at the MCP seam by
  `Session._enforce_environment_contract` (`src/revl/mcp/session.py` ~2394);
  published by `audit_diff.py` ~169 (the env-contract table) and ~500 (the
  `env:<name>:<bound>` crossing rows). Docs: `docs/environment-binding.md`,
  `docs/syntax-2.0.md` §6.2. Declared secrets (item 256) already have an
  environment door: `run._resolve_secrets` (~562) reads `REVL_SECRET_<NAME>`.
  `1..65535` lexes as int, `.`, `.`, int today (`src/revl/lexer.py` ~614 opens
  a fraction only when a digit follows the dot), so a range needs no lexer
  change; `not`, `from`, `env`, `arg` are not keywords.
- Serving: `src/revl/mcp/http_face.py`. `HttpComposedServer` (~370) owns
  `_build_routes` (~557), `_serve_route` (~732: bind path/query/body/Bearer/
  Request params, then `self.session.call(key, op, args, raw=True)`),
  `_build_request` (~823: `body.decode("utf-8", "replace")`),
  `_encode_response_value` (~875). `_make_handler` (~1269) has `_write`
  (~1291 drops a handler `content-type`, sets `Content-Length` from the whole
  body) and `_respond` (~1317: reads the body, then `with
  server.dispatching(): server.dispatch_http(...)`). `serve_http` (~1503)
  makes a `Session()`, `session.load(...)`, then `httpd.serve_forever()` on
  the main thread over a `ThreadingHTTPServer`. `DispatchLock` is
  `src/revl/mcp/http_guard.py:322` (issue #1488): one request at a time
  because `Session._run` drives its own asyncio loop with `run_until_complete`
  on whichever thread calls it (`session.py` ~1847-1869).
- Three session invariants the serve path relies on, all per session or per
  process: (1) the caller identity is bound by `dispatching()` (~475-490)
  through `CallerBinding.as_caller`, whose `_apply`
  (`src/revl/mcp/http_transport.py` ~216-219) writes `session.operator`,
  `session.operator_registry`, `session.operator_bound_by` as plain session
  attributes (item 250); (2) there is one effect accumulator per session
  (`session.py` ~11360 `timeline`: "every effect step in order"; ~11389
  `step_back` unwinds "to step `to`"), so two interleaved calls would share
  one LIFO; (3) the process session turn (issue #3380, `session.py` ~55-96:
  `_TURN_LOCK`, `_TURN_TIMEOUT = 30.0`, `_SessionTurn`) is taken by every
  drive of a session loop, refuses re-entry from inside a running loop, and
  still guards the per-process live-instance registry, clock and frame table.
  Emitted py code awaits inside the runtime, so interleaving would not be
  limited to `async` user bodies.
- Routes in the language: `route get|post|put|patch|delete|head "<path>"` on a
  service method (`parser.py` ~4824, `_ROUTE_METHODS`), lowered at `lower.py`
  ~5085-5200 (`bind` kinds `path`, `query`, `body`, `header` for a `Bearer`
  param, `request` for a `Request` param; `_route_response_ir`: `plain`,
  `result`, `response`). `stdlib/http.rvl`: `Method`, `Body = Empty | Text(Str)
  | Json(Str)`, `Request`, `Response`, `Outcome`, `ApiError`. `Bytes` is a
  builtin type (`lower.py` ~1195; `stdlib/bytes.rvl`; schema base64 in
  `src/revl/type_schema.py:22`). The WebSocket half is `stdlib/wire.rvl`
  (service `Wire { take, say, close }`, `Knock = { seq, kind, line, who, text
  }`) with the `stdlib/socket.rvl` provider: `component SocketWire provides
  wire: Wire` (~139) owns its listener through `let door = effect
  socket_listen(...) undo socket_shut(door)`; py `backends/python/revl_socket.py`,
  ts `revl_socket_ts.ts`. Issue #3357 is still open although both providers
  are on main.
- Externs: classifications `pure`, `acquire` (must carry `undo`, returns a
  nominal opaque handle, R0 at `lower.py` ~5318-5352), `emission` (optional
  `compensate`), `witnessed` (must carry `undo`, must return `Result[W, E]`,
  inverse registered on `Ok` only, witness must be WAL-serialisable data;
  `lower.py` ~5600-5640; `docs/design/243-witnessed-externs.md`), `local`.
  `acquire` takes no capability scope (`stdlib/socket.rvl` ~21). The
  `undo`/`compensate` slot scope check is `lower.py` ~3440-3530: only the
  implicit `result` is in scope ("no tier defines teardown parameter
  capture"). A witnessed effect is admitted inside a provide method
  (`tests/fixtures/effect_statement_rules/ok_witnessed_effect_in_method.rvl`;
  py emitter ~4105 `_revl_frame.transactional_method`). `stdlib/fs.rvl`
  already ships the fallible reversible write: `pub extern witnessed[fs] fn
  write(path, contents) -> Result[WriteWitness, FsError] undo restore(result)`
  (~349) and `rm ... undo unrm(result)` (~401), whose inverses are `pub extern
  acquire fn restore(w) -> Unit undo settled()` (~267) and `unrm` (~301), with
  the reason at ~241-252: a `pure` inverse "would be a false statement of
  effect", so a host-mutating inverse is `acquire ... undo settled()`.
- Validation from JSON exists for one door only: a `validated` emission
  (item 257) derives a closed JSON schema with `type_schema.json_schema_for`
  (`additionalProperties: False` ~151, #3196 closed; every record member is in
  `required` ~146, an `Opt` member is `nullable` ~121; `Map[K, V]` is an
  object ~123) gated by `type_schema.fully_expressible` (~196-212: refuses an
  unknown nominal, an untagged `Result[T, E]`, a null-ambiguous `Opt`
  (`Opt[Unit]`, `Opt[Opt[U]]`), a `Map` with a non-`Str` key, and any type on
  a cycle), and checks at run time with `runtime.validate_response`
  (`backends/python/runtime.py:616`), which also builds the ADT case from a
  `{tag, value}` object. The py tier is the only one with that runtime check.
- Shell: `stdlib/shell.rvl` has `pub extern emission fn sh(cmd: Str) -> Str`
  (py body `revl_shell_host.run_opaque`: `subprocess.run(cmd, shell=True,
  capture_output=True)`, no timeout, stdin inherited, stderr folded in; ts body
  `globalThis.__revlShell.runOpaque`), plus the pure classifier.
- Argument checking: `src/revl/mcp/arg_check.py` `args_error(ir, key, method,
  args)` returns `None` when `declared_params` is `None` (~61-66), so an
  unknown `key.method` passes it. `run.unserved_key_reason` (~694) and
  `resolve_key` (~684) are the key resolvers.
- Doctor: `src/revl/doctor.py` (`Check`, `Prober`, `check_python`,
  `check_typescript`, ..., `diagnose` ~728, `doctor_command` ~958). It takes no
  files today.
- Related issues already closed on main: #3435 (`--once` on the py tier,
  `tests/test_run_once_py_stdin_3435.py`), #3436 (failed boot exits nonzero,
  `_Driver._run_exit_code`, `tests/test_3436_run_failed_component_exits_nonzero.py`).
  #3437 (SIGTERM) has `interop._sigterm_unwinds` on the serve path.

## Shared design decisions

### D1. One entry model: the boot contract is the only door for host inputs

#3767 (part 1), #3438 and #3506 all ask "how does a value from the host reach
the program". The language already has the answer for files: the boot
component's `config {}` block is the exhaustive, typed, bounded list of what the
host injects (item 350), and secrets already have a declared environment
source (`REVL_SECRET_<NAME>`). The decision is to widen that one door instead
of adding `argv` or `getenv` primitives:

- A boot config field may declare its source: `from env "NAME"` (a process
  environment variable, #3506) or `from arg "--name"` (a program flag given
  after `--` on the command line, #3767). No source means "the `--env` file",
  as today.
- The same type check, bound check, default and refusal apply to every source,
  and the refusal names the field and the door, never the value.
- A `Secret[T]` field may not be `from arg`: argv is readable by every process
  of the account (`ps`), so the spelling is refused at compile time.
- Two doors carrying one field is refused (rule 1 of item 350, "one door", read
  per field). The doors are: the `--env` file, a `--config` table (already
  refused for a boot component), `from env`, `from arg`, and for a `Secret`
  field whose name is also a declared secret, `REVL_SECRET_<NAME>`. A stated
  precedence was considered and rejected: a reviewer reading the host
  invocation should see exactly one source per field. See the open question
  under #3506.
- `revl audit` and `revl run --plan` show the source of every field
  (`env:<NAME>`, `arg:<--flag>`, `file`), so the set of variables and flags a
  composition reads is part of the published environment contract.
- No primitive reads the process environment or argv from program code. A
  program that wants `--profile` declares `profile: Str in [...] from arg
  "--profile"` and reads `config.profile` in the boot component's provide,
  exactly as it reads `data_dir` today.

#3438's one-shot call is the third leg: the operation's own parameters are the
typed contract for what follows the operation name, checked before boot with
the same `arg_check.args_error` the MCP session uses, after the operation
itself has been resolved against the IR.

### D2. One owner thread for the session loop, one call at a time

#3444 and the dispatch half of #3767 and #3540 share one cause: under `revl
serve` the session loop is driven from whichever HTTP handler thread holds the
`DispatchLock`, while under `revl run` it is driven from the main thread. The
decision in this group is the thread, not the concurrency: the session's
asyncio loop is owned by one thread, the process main thread, under every
command, and HTTP handler threads submit a call to it and wait. Calls stay
single flight: one at a time on the owner loop, exactly the guarantee
`DispatchLock` gives today, because three session invariants depend on it (the
caller identity binding written as session attributes, the single effect
accumulator whose LIFO and `step_back` assume one call's steps, and the
process session turn of #3380).

The operator listener's verbs (`load`, `swap`, `fork`, `fork_confirm`,
`commit_confirm`) run on the owner loop too. Today they reach the session from
the listener thread through `dispatching()` and drive it with `_run`, which
is `run_until_complete` and cannot run while the owner loop is in
`run_forever`; under D2 each verb gets a coroutine form the listener submits
to the owner loop under the same single-flight lock, bound as the operator.
A verb that boots a second session (`fork_confirm`'s branch) does so on a
worker thread under `_lend_turn`. The session turn (#3380) is taken once per
call on the owner thread and held across two calls nowhere
(`decision-3444-session-turn.md`).

Concurrent calls on one session are a separate design that has to land before
#3540: a per-call transaction scope in the accumulator, a contextvar caller
binding in place of the session attributes, and which operations may overlap.
It is listed in the landing order as "design C" and sized L; nothing in this
group depends on it except #3540.

### D3. Effects stay declared and reversible; nothing new is added where a shape already exists

- #3515's shape exists and ships: `stdlib/fs.rvl` `write` and `rm` are
  `witnessed` fallible writes with a preimage restore. The two refusals the
  issue hit are correct and merely silent about it. Fix the hints and the docs
  to point there; do not add teardown parameter capture (an undo closing over
  call arguments dies with the process; the witness is the WAL-durable record,
  G8).
- A host-mutating inverse is never `pure`: it is `acquire ... undo settled()`,
  the `fs.rvl` pattern. Every inverse sketched below follows it.
- #3511 is new stdlib surface, but process creation is capability-gated the way
  the socket listener is: a provider row owns the children through one
  `acquire` with a real `undo`, every verb on the row's service is one
  `emission[token]`, and a time bound is a required record field so the type
  system cannot express "no bound".
- #3611 is type-directed code generation from the declared type, reusing the
  closed schema `json_schema_for` derives and the `fully_expressible` gate, so
  it accepts exactly what the `validated` boundary accepts.

### D4. Every frontend change lands in both compilers; every runtime change names its tiers

Each plan says which emitters it touches. Grammar and checker changes are
"reference + selfhost + regenerated gates + grammar files + syntax doc".
Runtime-only changes (the serve path, `revl call`, doctor) are py-side Python
and need no selfhost work.

### D5. Every new refusal carries a code and a plain sentence

The sibling design (2-language-surface.md, D3) sets the contract: every
`RevlError` an author can meet carries `plain=` (one sentence, names the
author's identifier, says what to write instead, none of the words
`tests/test_untrusted_refusal_plain_3432.py` forbids) and a `code` that `revl
explain` answers for, either an existing family or a new `diagnostics.
OTHER_CODES` row with `category`, `guarantee`, `meaning`, `fix`
(`tests/test_explain_coverage_2028.py` derives the roster from every
`code="..."` in the tree, so a code without a row fails there). Preflight
refusals in `run.py` are strings printed as `error: ...` today, with no code;
the new ones below are raised as `RevlError` and rendered by the same path,
so they join the contract. Route lowering refusals (`lower.py` ~5085-5200) and
the R0 and undo-scope refusals (~5340, ~3473) carry no `code=` today either;
the ones this group touches gain one.

New rows for `OTHER_CODES`:

| code | category | refusals |
|---|---|---|
| `CONFIG_SOURCE` | environment | a `from env`/`from arg` clause outside a `boot` component; a source value that does not parse as the field's type; a required field whose source is unset; one field arriving by two doors; a program flag no field declares (#3506, #3767) |
| `UNKNOWN_OPERATION` | entry | `revl call` with a key or operation the IR does not serve (#3438) |
| `ROUTE_SHAPE` | boundary | two `Bytes` parameters, `Bytes` on `get`/`head`, a missing or misplaced `Line` parameter, a `stream`/`ws` operation not returning `Result[Unit, ApiError]` (#3540) |
| `ROUTE_UNWIRED` | environment | a `stream`/`ws` route served with no row providing the face's `Wire` (#3540) |
| `NEEDS_UNMET` | environment | a `spec` with no `dist` on py (compile time); a module missing or a version outside `spec` on the selected tier (preflight) (#3443) |

Existing families reused where honest: `G-SECRET` for `Secret[T] ... from
arg`, a `Secret` parameter on `revl call`'s argv, and a `Secret` member under
`decode`/`encode`; `T1` for a `revl call` argument that does not match the
declared parameter type; `G4` with category `validated` for a `decode`/`encode`
type the expressibility gate refuses (the code the `validated` boundary raises
at `lower.py` ~4866); `G4` with category `reversibility` for the R0 and
undo-scope refusals of #3515; `TIER_REFUSED` for `revl call` and `decode` on a
tier that lacks them; `SESSION_BUSY` unchanged.

Plain sentences, one per refusal, in the table module 2-language-surface.md D3
introduces (keyed by code and kind), for example:

- `CONFIG_SOURCE`, two doors: "`smtp_port` arrives both from `CLOUD_SMTP_PORT`
  and from the environment file; keep one."
- `CONFIG_SOURCE`, unknown flag: "no config field is declared `from arg
  "--colour"`; declare one in the boot component or drop the flag."
- `G-SECRET`, from arg: "`signing` is a secret, and a command-line flag is
  visible to every process; read it `from env` or from the environment file."
- `UNKNOWN_OPERATION`: "`launcher` has no operation `stop`; it provides
  `start`."
- `ROUTE_SHAPE`, two raw: "`upload` names two `Bytes` parameters; the request
  body binds to one."
- `ROUTE_UNWIRED`: "`VoiceApi.speech` is a `route stream`, but no row in this
  composition provides `Wire`; add `row @lines from "stdlib/http_wire.rvl"`."
- `NEEDS_UNMET`, preflight: "`transcribe` needs the module `faster_whisper`
  on this tier and it is not installed."
- `G4` reversibility, R0: "`put_row` can fail and must be reversible: declare
  it `witnessed`, return `Result[Witness, Error]`, and undo with the witness,
  as `stdlib/fs.rvl` `write` does."

Each issue's implementation names its rows; the tests of each issue assert
the code and that `plain` is set and free of the forbidden words.

---

## #3515: a reversible host write that can fail

**Problem.** An `acquire` cannot return a `Result` (R0) and its undo sees only
`result`, so an author who wants "a file write that can fail and whose undo
restores the previous content" finds no compiling shape. The shape exists
(`witnessed`, item 243) and already ships for files (`stdlib/fs.rvl` `write`,
`rm`); neither refusal names it.

**Surface.** No new grammar. For files the answer is the stdlib:

```revl sketch
use "stdlib/fs.rvl" { write, rm, WriteWitness, RmWitness, FsError }

component Store {
  provide files {
    fn put(name: Str, text: Str) -> Result[WriteWitness, FsError] {
      return effect write(name, text)      // inverse `restore(result)` registered on Ok only
    }
    fn drop(name: Str) -> Result[RmWitness, FsError] {
      return effect rm(name)               // inverse `unrm(result)`: the file is parked, not lost
    }
  }
}
```

For a write the stdlib does not cover, the same shape by hand, with the
inverse declared as `fs.rvl` declares its own:

```revl
pub type RowWitness = { key: Str, before: Opt[Str] }      // WAL-serialisable data
pub type KvError = { code: Str, message: Str }

extern witnessed[kv] fn put_row(key: Str, value: Str) -> Result[RowWitness, KvError]
  undo restore_row(result)
  = @py { ... }
  = @ts { ... }

// Host-mutating inverse: `acquire`, never `pure` (stdlib/fs.rvl ~241-252).
extern acquire fn restore_row(w: RowWitness) -> Unit undo settled()
  = @py { ... }
  = @ts { ... }
extern pure fn settled() -> Unit = @py { return } = @ts { return }
```

The two refusals gain a second sentence:

- R0 (`lower.py` ~5340): "... A write that can fail and must be reversible is
  `witnessed`, not `acquire`: see `stdlib/fs.rvl` `write` (`-> Result[WriteWitness,
  FsError] undo restore(result)`); the `Ok` value is the witness the inverse
  receives, and the inverse is an `acquire ... undo settled()`."
- undo scope (`lower.py` ~3473, and the "runs with no variables in scope"
  sibling ~3481): "... The extern's parameters are not captured by its
  teardown. Put what the inverse needs into the returned value: for a
  fallible write, a `witnessed` extern whose `Ok` witness records the preimage,
  as `stdlib/fs.rvl` `write`/`restore` do."

**Fit with the guarantees.** Unchanged. `witnessed` already registers the
inverse on `Ok` only, replays on abort, discharges on commit, and refuses a
host-handle witness (G8). Teardown parameter capture is rejected on purpose:
after a crash only the WAL survives, and closure-captured arguments are not in
it.

**Implementation.**
- `src/revl/lower.py`: the two hints (R0 at ~5340, scope at ~3473 and ~3481),
  and both refusals gain `code="G4", category="reversibility"` and the D5
  `plain=` sentence (they carry no code today, so `revl explain` cannot name
  them). Mirror in `selfhost/lower.rvl` (~15185 and the R0 site near ~15370);
  regenerate the gate crate (`tools/build_gate_crate.py`) and the js/wasm
  gates.
- `docs/syntax-2.0.md` §6.1 gains a subsection "a fallible, reversible host
  write is `witnessed`" that shows the `use "stdlib/fs.rvl"` example first and
  the hand-rolled shape second, with the `acquire ... undo settled()` inverse
  rule stated. No new `examples/` file; `examples/durable_log.rvl`'s header
  comment gains one line pointing at `fs.rvl` for the fallible case.

**Tests.** `tests/test_3515_witnessed_hint.py`: (1) compile the issue's two
programs with `compile_files(..., sources=...)` and assert each refusal names
`witnessed` and `stdlib/fs.rvl` (fails today); (2) with cordis, boot the
`Store` component above under `revl act` without `--commit`, call
`files.put` on a file with known content, and assert the content is restored
by the abort (the "undo reverses nothing" half of the issue); (3) compile the
hand-rolled shape on py and ts. The selfhost differential test covers hint
parity.

**Open questions and risks.** None of substance. Whether to also let `undo`
name parameters is the only design fork; this plan says no and records why.

**Size.** S. No dependencies. Recommend closing #3515 as answered once the
hints and docs land.

**Review response.** Findings 3 and 4 accepted: the sketch's `pure` inverse
was a false effect statement and is now `acquire ... undo settled()`; the hints
and the test point at `stdlib/fs.rvl` `write`/`rm`, and the proposed example
file is dropped.

---

## #3506: a boot config field read from an environment variable (and a negated bound)

**Problem.** A boot `config {}` field is filled from `--env FILE` only, so a
product keeps an 80-line host writer that maps `CLOUD_*` variables to a JSON
file. There is also no "not this prefix" bound.

**Surface.**

```revl sketch
boot component CloudBoot provides env: Env {
  config {
    smtp_port: Int in [1..65535] = 587 from env "CLOUD_SMTP_PORT",
    data_dir:  Str under "/var/lib/revl-sp" from env "CLOUD_DATA_DIR",
    audience:  Str not under "revl-sp-admin" from env "CLOUD_AUDIENCE",
    signing:   Secret[Str] from env "CLOUD_SIGNING_KEY",
    mode:      Str in ["mock", "real"] = "mock",             // still from --env FILE
  }
  provide env { ... }
}
```

Grammar, in `config_block`. A field reads, in this order: name, type, optional
bound, optional default, optional source.

```
configfield := IDENT ':' type [bound] ['=' literal] ['from' ('env' | 'arg') STRING]
bound       := ['not'] ('under' STRING | 'in' '[' (literal | range) (',' (literal | range))* ']')
range       := INT '..' INT
```

`from`, `env`, `arg`, `not` are contextual in this slot only (like `under`), so
the lexer and the gate frontier tables are untouched. `from env` and `from arg`
are legal only in a `boot` component (same refusal shape as a bound outside
`boot`). `Secret[T] ... from arg` is refused at parse time: "a secret cannot
arrive on the command line; use `from env` or the `--env` file".

Semantics:
- The source is read at preflight, as text. `Str` takes the raw text; `Int`,
  `Float`, `Bool` are parsed from it (`"587"`, `"true"`); a parse failure is
  refused naming the field and the variable, never the text. An unset variable
  leaves the field at its default; unset and no default is "no missing value"
  (rule 3), naming the variable.
- A `Secret[T]` field read this way is marked secret exactly as from the file.
- Rule 1 per field. A field is refused when a value for it arrives by two
  doors: `from env` or `from arg` together with a key in `--env FILE` ("`smtp_port`
  is declared `from env "CLOUD_SMTP_PORT"` and also arrives through --env
  FILE"); and, for a `Secret` field whose name is also a declared secret
  binding, a set `REVL_SECRET_<NAME>` together with any other door. The check
  names the doors, never a value.
- The runtime reads only the declared names. Host bodies are trusted code and
  can still read `os.environ`; the language gains no `getenv`.
- `not` negates `in`/`under`: the value is admitted when it is outside the set
  or does not start with the prefix. A range `[lo..hi]` is a closed `Int`
  interval and may be mixed with literals in one `in [...]`.

**Fit with the guarantees.** The contract stays closed and audited: `revl
audit` publishes the source and the bound (author source, never a value); the
MCP seam (`_enforce_environment_contract`) checks the same bounds on the single
config channel and ignores `from` (there is no process environment to read at
`revl_load`; the caller supplies values). The emptied-environment case
(`env -i` children) is unaffected because the composition reads at preflight;
whether `revl run` should also remove the declared names from its own
environment before activation (so host children never inherit them) is an open
question, suggested as an opt-in flag `--scrub-env`.

**Implementation.**
- `src/revl/parser.py` `ConfigField` (+ `source: dict | None`,
  `{"kind": "env" | "arg", "name": str}`), `_config_bound` (+ `not`, + range
  items `{"kind": "range", "lo", "hi"}` inside `in`, + `{"negated": true}` on
  the bound dict), `config_block` (+ `from` clause, + the `Secret from arg`
  refusal). Mirror in `selfhost/parser.rvl`.
- `src/revl/lower.py` ~608: carry `source` into the IR field; `selfhost/lower.rvl`
  same; `schema/revl-interchange-v1.schema.json` gains the two keys.
- `src/revl/run.py`: new `_read_declared_sources(ir, environ, program_args) ->
  (values, problems)` beside `_load_env`; `_env_contract_problem` adds the
  per-field one-door check, including the `REVL_SECRET_<NAME>` door for a
  `Secret` field that `_secret_rows` also lists; `_contract_violations` learns
  `negated` and `range`; `_merge_env` merges file values and source values
  after the checks. `_print_plan` prints sources. Same helpers are called from
  `interop._run_serve` (and from `revl call`, below).
- `src/revl/mcp/session.py` `_enforce_environment_contract`: bounds only (it
  already calls `_contract_violations`).
- `src/revl/audit_diff.py` ~169: `source` column in the env table; ~532: the
  crossing row spelling becomes `env:<field>:<bound>:<source>` (additive;
  keep the old spelling when `source` is absent so existing audits are
  byte-identical).
- `grammar/revl.ebnf|.gbnf|.lark`, `docs/syntax-2.0.md` §6.2,
  `docs/environment-binding.md` (a fifth rule: "declared sources").
- `src/revl/diagnostics.py`: `OTHER_CODES["CONFIG_SOURCE"]` (D5). The parse
  refusals (`from` outside `boot`, `Secret from arg`) raise `RevlError` with
  `code="CONFIG_SOURCE"` and `code="G-SECRET"`; the preflight refusals (type
  parse, unset required, two doors) are raised as `RevlError(code=
  "CONFIG_SOURCE")` from `_read_declared_sources` and `_env_contract_problem`
  instead of returned as strings, each with its `plain=` sentence.
- Emitters: none. The field reaches the component as config exactly as today.

**Tests.** `tests/test_3506_config_from_env.py`, following
`tests/test_environment_binding_350.py` (pure frontend + `run` helpers, no
cordis): (1) a field `from env` set in `os.environ` boots with that value and
the IR carries `source` (fails today: parse error at `from`); (2) a wrongly
typed variable is refused naming field and variable, and the message does not
contain the value; (3) set in both the variable and `--env FILE` is refused;
(4) `Secret[Str] from arg` is a parse refusal; (5) a `Secret` field set both
by `from env` and `REVL_SECRET_<NAME>` is refused naming both doors; (6) `not
under` admits `"x"` and refuses `"revl-sp-admin-1"`; (7) `in [1..65535]`
admits 587 and refuses 70000; (8) `revl audit` JSON shows the source. A
`python -m revl run --once` subprocess test with `env=` for the end-to-end
door.

**Open questions and risks.** Refuse-on-two-doors versus precedence: refusing
is consistent with item 350 but makes "file for defaults, variables for
overrides" impossible; if that is wanted, the precedence should be declared in
source (`from env "X" else file`), not assumed. Whether `REVL_SECRET_<NAME>`
should be documented as the implicit `from env` of a declared secret, making
`from env` on a `Secret` field redundant, is for the owner. Whether `revl
doctor` should report unset required variables for a given composition belongs
with #3443's `revl doctor FILES`.

**Size.** M (two frontends, run preflight, audit, docs). No dependencies.

**Review response.** Finding 7 accepted: `Secret[T] from arg` is refused at
parse time and `REVL_SECRET_<NAME>` is a door the one-source check sees.
Finding 13 accepted: the field order is stated once.

---

## #3438: a one-shot call with an exit status

**Problem.** Nothing boots, calls one operation with typed arguments, prints the
value as data, tears down and returns the outcome as the exit status. `revl
run` evaluates a Python expression at a prompt; `revl act` reads JSON lines and
exits 0 on `Err`.

**Surface.** A new command, shape 1 of the issue:

```
revl call FILES... key.method [ARG...] [--arg name=value]... [--args-json FILE|-]
         [--env FILE] [--config FILE] [--backend py|ts|...] [--quiet] [--gate]
```

- Before boot, in this order: compile and admission (as `revl run`); resolve
  `key.method` against the IR (`run.resolve_key`/`unserved_key_reason` and
  `arg_check.declared_params`); an unknown key or operation is refused with
  exit 2 naming it and listing the operations of the key (this is needed
  because `args_error` returns `None` for an undeclared operation); then parse
  the arguments against the declared parameter types and check them with
  `arg_check.args_error`, exit 2 naming the parameter on a mismatch.
- Positional arguments bind to the operation's declared parameters in order;
  `--arg name=value` binds by name; `--args-json` takes one JSON array or
  object for all of them. `Str` takes the text; `Int`, `Float`, `Bool`,
  `Opt[scalar]` are parsed; records, lists, maps and sum types are JSON.
- A parameter typed `Secret[T]` is refused on argv and `--arg` (exit 2: "a
  secret cannot be passed on the command line; use `--args-json -` on stdin"),
  because argv is readable by every process of the account.
- stdout carries exactly one line: the result rendered as canonical JSON
  (`http_face._encode_value` is the shared encoding; a `Unit` prints nothing).
  The lifecycle trace goes to stderr (`--quiet` silences it; the body's own
  prints are untouched, which is why the value is written last).
- Exit status: 0 for a plain value or `Ok`; 1 for `Err` (the `Err` payload is
  rendered on stderr, as text when it is a `Str`, as JSON otherwise); 1 for a
  refused admission, a failed boot, a FAILED component or a residue at
  teardown (the `_run_exit_code` rules of #3436); 2 for a usage, operation or
  argument refusal before boot.
- The effect door. `revl call` is an operator door exactly like `revl run`:
  no approval gate, the operation's effects are kept, the WAL options
  (`--wal`, `--record`) record them. `--gate` is the other door: boot under
  the approval gate `revl act` uses, run the one call as one action, and at
  exit commit when the result is `Ok` and abort (undo the witnessed effects)
  when it is `Err` or a refusal. The exit status is the same in both modes;
  what differs is whether an `Err` leaves its effects behind.
- Program arguments for the boot contract (D1) follow `--`:
  `revl call app.rvl launcher.start bad -- --profile prod`.

```revl
service Launcher { fn start(name: Str) -> Result[Int, Str] }
```
```
$ revl call op.rvl launcher.start bad; echo $?
no
1
$ revl call op.rvl launcher.start good --quiet
3
$ revl call op.rvl launcher.stop; echo $?
error: `launcher.stop` is not an operation of `launcher` (it provides: start)
2
```

**Fit with the guarantees.** The call goes through the same admission, config
and environment preflight as `revl run`, the same `_Driver` activation and
LIFO teardown, and the same WAL options, so an emission in the called
operation is recorded exactly as under the REPL. Nothing is evaluated as host
code: the REPL's `eval` path (`_Driver._eval`, ~2715) is not used; the
arguments are data. With `--gate` the call is one `revl act` action, so the
approval ceilings and the commit manifest apply unchanged.

**Implementation.**
- `src/revl/cli/parser.py`: `call` subparser sharing `run`'s preflight flags
  (factor the common `--config/--env/--wal/--record/--trace/--policy/--backend`
  additions into a helper used by `run`, `serve` and `call`).
- `src/revl/__main__.py` dispatch -> `src/revl/cli/call.py` `_run_call(args)`.
- `src/revl/run.py`: split `run_command` into `prepare_run(args) -> (ir,
  config, driver_factory)` and the existing tail, so `call` reuses the
  preflight. `_Driver.call_once(key, op, args) -> int`: `_emit_module`,
  `_load`, `resolve_key`, call, render, `_teardown`, exit code; the same shape
  as `withdraw_once`. `--gate` reuses `interop._run_act`'s server with a
  one-line action and `commit=(result is Ok)`.
- `src/revl/mcp/arg_check.py`: `parse_cli_args(declared_params, positional,
  named) -> list` turning text into typed values from the declared types,
  refusing a `Secret[...]` parameter; `args_error` is then the check.
- Codes (D5): `OTHER_CODES["UNKNOWN_OPERATION"]` for an unresolved
  `key.method`; `T1` for an argument that does not match its declared type
  (the `args_error` text with `plain=` naming the parameter); `G-SECRET` for a
  `Secret` parameter on argv; `TIER_REFUSED` for a non-py `--backend` until
  the seam slice lands. All four exit 2 and are raised before boot.
- Tiers: py in process first. For ts/rust/go/java/wasm the bridge seam already
  carries `{"key","method","args"}`; `call` on those tiers is a follow-up slice
  that sends one call over the seam after `--once`-style boot
  (`backends/python/bridge.py`). Until then a non-py `--backend` is refused
  with the tier named, the way `--providers` is.
- Docs: `docs/one-shot-call.md`, and the `run` help text points at `call`.

**Tests.** `tests/test_3438_call_once.py`, subprocess style like
`tests/test_3436_...`: (1) `Ok(3)` -> stdout `3`, exit 0; (2) `Err("no")` ->
stderr `no`, exit 1, stdout empty; (3) an operation declaring `count: Int`
called with `abc` -> exit 2, the message names `count`, and stderr has no "==
load composition ==" (refused before boot); (4) `launcher.stop` on a key that
has no `stop` -> exit 2 naming the operation, before boot; (5) a `Secret[Str]`
parameter on argv -> exit 2; (6) `--quiet` leaves stdout with exactly one
line; (7) a failed boot exits 1 (reuses the #3436 fixture); (8) `--gate` with
an `Err` result leaves a witnessed file write undone.

**Open questions and risks.** Whether `--gate` should be the default for a
command whose name suggests a one-shot action; this plan keeps parity with
`revl run` and makes the gate explicit, because the issue's launcher use
expects effects to stick.

**Size.** M. Depends on nothing; benefits from #3506's helpers for `--`.

**Review response.** Finding 6 accepted on all three points: the operation is
resolved before `args_error` (which cannot see an unknown operation), the
effect door is stated with `--gate` as the gated alternative, and `Secret`
parameters are refused on argv. Finding 13 accepted: test (3) rewritten.

---

## #3767: program flags, and routes beside a long-running operation

**Problem.** (1) A launcher cannot read `--profile <name>`; (2) `revl serve
--http` serves one call at a time, so a component whose operation runs for the
life of the process blocks every route.

**Surface, part 1 (flags).** D1's `from arg`:

```revl sketch
boot component Launch provides env: Env {
  config {
    profile: Str in ["dev", "prod"] = "dev" from arg "--profile",
    verbose: Bool = false from arg "--verbose",
    // token: Secret[Str] from arg "--token"      refused: a secret cannot arrive on argv
  }
  provide env { fn profile() = config.profile }
}
```
```
revl serve --http app.rvl -- --profile prod --verbose
revl run app.rvl -- --profile=prod
```

Everything after `--` is the program's; `--name value`, `--name=value` and a
bare `--flag` for a `Bool` are accepted; an unknown program flag is refused
("the environment contract declares no `--colour`"), typed and bounded like any
contract field. The composition's file list is still the host's; choosing a
different *config file* from a flag is done inside the program by reading
`config.profile`, which is what the launcher wanted the flag for.

**Surface, part 2 (routes beside a loop).** Not in this group. Under D2 the
served session stays single flight, so a routed operation that runs for the
life of the process still blocks the other routes; what changes with #3444 is
that the stall is on the owner thread and is reported: `revl serve` logs a
named warning when a routed call has held the session longer than
`--slow-call-seconds` (default 30) ("`poller.run` has held the session for 30
s; every other route waits"). The documented interim shape is to run the loop
as a timer-driven operation (one tick per call) rather than one call that
never returns. Concurrent calls on one session are design C (see D2 and the
landing order); that design closes part 2.

**Fit with the guarantees.** Part 1 is D1: typed, bounded, audited, one door
per field, no secret on argv. Part 2 changes nothing here.

**Implementation.**
- Part 1: `src/revl/cli/parser.py` `run`, `serve`, `call` take
  `argparse.REMAINDER` after `--`; `src/revl/run.py` `_read_declared_sources`
  (from #3506) parses the vector against the `from arg` fields; refusals as
  above, each `code="CONFIG_SOURCE"` with its `plain=` sentence (D5), and the
  `Secret from arg` parse refusal `code="G-SECRET"`. `audit_diff.py` source
  column shows `arg:--profile`.
- Part 2: the slow-call watchdog lands with #3444; the rest is design C.
- Docs: `docs/mcp-http-transport.md` gains "one call at a time" with the
  timer-driven shape and a pointer to design C.

**Tests.** `tests/test_3767_program_args.py` (frontend + run helpers): `--
--profile prod` lands in `config.profile`; an unknown flag is refused; a
`Bool` bare flag; `Secret from arg` is a parse refusal. The slow-call warning
is tested under #3444.

**Open questions and risks.** The REMAINDER split interacts with `revl run
FILES` taking `nargs="+"`: the first `--` ends files, so `revl run a.rvl --
--profile x` is unambiguous, but `revl run a.rvl --profile x` must be refused
as an unknown revl flag with a hint about `--`.

**Size.** Part 1: S after #3506. Part 2: design C, L.

**Review response.** Finding 1 accepted: part 2 as written would have let an
app request run under the operator identity (`CallerBinding._apply` writes
session attributes), mixed two calls' steps in the one accumulator, and
ignored the #3380 turn. It is withdrawn from this group and moved to design C.
Finding 7 accepted for part 1.

---

## #3444: the thread a host body runs on

**Problem.** Under `revl run` a body runs on the main thread; under `revl serve
--http` a routed call runs on an HTTP handler thread. Undocumented, not
requestable; toolkit loops that must own the main thread break under serve.

**Surface.** D2 makes the py tier uniform: activation and every call run on the
process main thread under `run`, `serve --http`, `serve --mcp`, `act`, `call`,
one call at a time. The documented table (new section in
`docs/mcp-http-transport.md`, pinned by a test):

| command | activation | call | tier |
|---|---|---|---|
| `revl run`, `revl call`, `revl act` | main thread | main thread | py |
| `revl serve --http` | main thread | main thread (handler threads submit and wait) | py |
| `revl serve --mcp` | main thread | main thread | py |
| any, `--backend ts` | the worker's single JS thread | same | ts |
| any, `--backend rust/go/java/wasm` | the tier process's main thread | same | bridge |

Acceptance item 2 of the issue (a component declares that it owns the main
thread, calls are marshalled onto it, two such components refuse the boot) is
deferred: see `decision-3444-main-thread.md`. Two shapes were weighed, (a) no
declaration and the toolkit pumped from the session loop, (b) `component ...
owns main thread` with the session loop moved to a worker; (b) would put the
main thread inside the toolkit's loop, so a SIGTERM would never reach a sync
body blocked on the worker, which is the guarantee this slice adds, and no
composition in the tree or the product needs a toolkit today. The declaration
is not added; the trigger that reopens it and the constraints a future (b)
must keep are recorded in the decision file.

The documented pattern is (a). With the session loop idling in `run_forever`
on the main thread between calls, an activation can hand the toolkit the
running loop and schedule a repeating pump:

```revl sketch
component Window provides ui: Ui {
  // the activation takes asyncio.get_running_loop() and schedules a 10 ms
  // `call_later` pump of root.update(); each tick re-schedules itself
  let root = effect window_open() undo window_close(root)
  provide ui { ... }
}
```

Two rules go with it. A sync body freezes the window for its duration; the
slow-call watchdog below is the signal for that. And a pumped toolkit callback
(a button handler `root.update()` fires between calls) runs on the owner loop
outside `dispatch_one`'s lock, outside the caller binding and outside the
turn, so it may only submit a call through the face (an `acall` under single
flight, from the loop via `loop.create_task(server.dispatch_one(...))`) and
must never run component code directly; otherwise it would touch the
per-process runtime slots while an embedded sibling holds the turn. The doc
table section states both rules beside the example.

**Fit with the guarantees.** None changed; single flight is kept, so the
caller binding, the accumulator and the turn behave as today.

**Implementation.**
- `src/revl/mcp/http_face.py` `serve_http`: create the session loop on the
  main thread and `loop.run_forever()`; start the `ThreadingHTTPServer` in a
  daemon thread (it is already multi-threaded per connection). The handler's
  `_respond` replaces `with server.dispatching(): server.dispatch_http(...)`
  by submitting `server.dispatch_one(method, path, body, headers)` with
  `asyncio.run_coroutine_threadsafe` and waiting on the future (with the
  existing framing refusals still answered on the handler thread).
- `HttpComposedServer.dispatch_one` is an `async def` that takes an
  `asyncio.Lock` (single flight on the owner loop; `DispatchLock.hold(
  blocking=False)` callers map to `lock.locked()`), binds the caller through
  the same `as_caller` binding as today, and awaits the call.
- `src/revl/mcp/session.py`: `async def acall(...)`, the coroutine `_run`
  wraps today, callable from the owner loop. The session turn: `acall` takes
  the `_SessionTurn` per call on the owner thread, not around `run_forever`,
  so the loop idles holding nothing between calls, an embedder's other session
  can take the turn while the face is idle, and a second thread still gets
  the named `SESSION_BUSY` after `_TURN_TIMEOUT` as today. Taking it inside a
  coroutine must not block the loop: `_SessionTurn.__enter__` calls
  `_TURN_LOCK.acquire(timeout=_TURN_TIMEOUT)` (~127), which would freeze the
  owner loop for up to 30 s while another session holds the turn. `acall`
  therefore uses a new `_SessionTurn.enter_async()`: the same holder and
  lending checks, then `_TURN_LOCK.acquire(blocking=False)` retried with
  `await asyncio.sleep(0.05)` until `_TURN_TIMEOUT` has elapsed, then the
  same `SessionError(..., code="SESSION_BUSY")` with the same text. The
  polling form is kept on purpose: `loop.run_in_executor(None,
  _TURN_LOCK.acquire, True, _TURN_TIMEOUT)` was considered and rejected,
  because a cancelled waiter leaves the executor thread to take the lock
  with nobody left to release it, after which every session in the process
  gets `SESSION_BUSY`, and the pending executor thread can hold shutdown for
  up to `_TURN_TIMEOUT`, breaking the SIGTERM grace period. Decided per
  `decision-3444-session-turn.md`: the turn is taken once per call, "every
  drive of a session's loop" means one call, which is what
  `run_until_complete` meant and what `revl serve` does today, and the turn
  is held across two drives nowhere, so an embedder's second session, the
  offloaded teardown worker, the `_close_loop` drain and a forked branch's
  boot can all take it between served calls. The re-entry refusal stays in
  `_SessionTurn.__enter__`, keyed on a contextvar `_IN_CALL` that `acall`
  sets for the duration of the call instead of on `loop.is_running()`
  (which is true throughout a served call under D2 and would refuse every
  `_one_turn` verb reached on the owner thread): a same-session `_one_turn`
  verb entered from inside a running call is refused before it can change
  state, which is what `_one_turn` exists for. `_run` keeps refusing a sync
  drive from inside its own running loop. No separate `loop_owner_thread`
  guard: `_SessionTurn` already is that guard.
- `interop._sigterm_unwinds` is kept as it is: `signal.signal(SIGTERM,
  interrupt)` raising `KeyboardInterrupt` into the main thread (#1553). A
  loop signal handler would not do: `loop.add_signal_handler` runs its
  callback as a loop callback, which cannot run while a sync host body blocks
  the owner loop, so a stuck call would ignore SIGTERM. With the loop on the
  main thread the raise lands inside the blocked body's frame and propagates
  out of `run_forever` into `serve_http`'s `finally`. That `finally`
  (~1608-1614) only stops the wall clock, stops the operator listener and
  closes the HTTP server today; neither it nor its caller
  (`interop._run_serve` ~679-693) unloads the session, so the LIFO undo after
  a SIGTERM is work in this slice, not existing behaviour: the `finally`
  gains `session.unload()` (bounded, on the main thread, the loop no longer
  running), followed by the `HaltLatch` removal the #1553 docstring promises.
  A SIGTERM between calls interrupts `run_forever` at its selector wait and
  reaches the same `finally`. `mcp/composed.py` `serve_composition` (stdio
  MCP) already runs on the main thread; it adopts `acall` for parity.
- Operator listener verbs. Today the `--operator-listen` thread
  (`src/revl/mcp/server.py` ~3466 for `fork_confirm`) reaches the session
  through `dispatching()` and drives it with `_run`, that is
  `run_until_complete` (`fork_confirm` at `session.py` ~6095 rewinds with
  `self._run(timeline.step_back(...))`). Under D2 the session loop is in
  `run_forever` on the main thread, so that raises "This event loop is
  already running" from the listener thread, and on the owner thread `_run`
  is refused as re-entry; the existing async forms (`aclose`, `aabort`,
  `acommit_confirm`) call `_require_distinct_loop` (~5025-5042), which
  refuses exactly when the caller's running loop is the session loop. So
  every operator verb gets an owner-loop coroutine form (`aload`, `aswap`,
  `afork_confirm`, `acommit_confirm` without the distinct-loop requirement
  when submitted from another thread), and the listener submits it with
  `run_coroutine_threadsafe` under the same single-flight lock as an app
  call, bound as the operator through `as_caller`. `afork_confirm` is the
  hard one: the branch is a second `Session` whose `restore` boots a second
  loop, which the owner thread cannot start; the branch therefore boots on
  a worker thread under `_lend_turn` (~163) while the owner coroutine awaits
  the worker's future, then the face's `_follow` points at the branch. Until
  this lands, `fork_confirm` is refused under `revl serve` with a named
  `SESSION_BUSY`-family message rather than the asyncio error; the slice is
  not complete without it, and test (d) below depends on it.
- The slow-call watchdog runs on its own daemon thread, not as a loop task:
  under D2 a sync host body blocks the owner loop thread, so a loop task
  would only observe the stall after the call returned. `dispatch_one`
  records `(started_at, key.method)` in a plain attribute before awaiting
  the call and clears it after; the watchdog thread wakes every second,
  and when the recorded call is older than `--slow-call-seconds` (default
  30) writes the warning to stderr once per call ("`poller.run` has held
  the session for 30 s; every other route waits"). The thread touches no
  session state and takes no lock, so it cannot deadlock with the body.
  This is the honest signal for #3767 part 2 until design C.
- Codes and plain sentences per D5: `SESSION_BUSY` is unchanged; the
  watchdog line is a warning, not a refusal, and carries none.
- Doc table.

**Tests.** `tests/test_3444_host_body_thread.py` (cordis, py): a body returning
`threading.current_thread() is threading.main_thread()`; three subprocess runs
(`run --once` with a call via `revl call`, `serve --http` with a routed GET,
`act`) all report `true`. The serve case fails today (`false`, Thread-N). A
second test: two concurrent GETs to a served session complete one after the
other (single flight kept), and the operator-listener tests of
`tests/test_serve_http_operator_listener_1553.py` still pass. A third: a
routed sync body that sleeps 3 s under `--slow-call-seconds 1`; the test
reads the server's stderr while the request is still open and asserts the
warning has arrived before the response does (a loop-task watchdog fails
this: the warning would only appear after the body returns). A fourth: send
SIGTERM to a served process while a routed sync body is blocked in
`time.sleep`; the process exits within the grace period with the teardown
trace on stderr and no `HaltLatch` directory left (fails today because the
`finally` never unloads, fails with a loop signal handler, passes with the
kept `signal.signal` raise plus the unload). A fifth, the pump pattern: an
activation hands a fake toolkit (a py object counting `update()` calls) to a
10 ms `call_later` pump on the running loop; after 300 ms a routed GET
reports `is_main` true and `updates > 0`, and a second GET 300 ms later a
larger count (fails on today's per-request loop). Alongside it a parser test
that `component X owns main thread { }` is refused with `code="SYNTAX"`, so
the absence of the declaration is a recorded choice. Turn tests, in
`tests/test_3444_session_turn_per_call.py` from the #3380 probe source: (a)
face idle, a second `Session` on the test thread calls within 1 s; (b) a
routed call blocked on an `Event`, the sibling's call pending, completes
within 1 s of the event; (c) 200 served and 200 sibling calls interleaved,
both counting `(200, 0, 0, 0)`; (d) `fork` on the served session, one
sibling call, `fork_confirm` through the operator listener: `forked` is true
and the branch answers a call (depends on the owner-loop verb forms above).

**Open questions and risks.** The turn decision above. Hosts that embed a
`Session` from their own running loop (`_require_distinct_loop`, items
524/625) must keep working: the owner thread is whoever created the session
loop, which for an embedder is the embedder's thread.

**Size.** M-L (the turn decision and the operator-listener parity are the
L part). Shared with the #3767 slow-call watchdog.

**Review response.** Finding 1 accepted: this slice is "owner thread + single
flight"; concurrency is design C. Finding 11 accepted, then settled:
acceptance item 2 is deferred by `decision-3444-main-thread.md`, the pump
pattern and the pumped-callback rule are documented above. From the review of
the two decision files: the turn is once per call with the `enter_async`
polling kept and the executor wait rejected; the re-entry refusal stays in
`__enter__` keyed on a call contextvar; the operator listener verbs get
owner-loop coroutine forms with the forked branch booting on a worker under
`_lend_turn`; the unload after SIGTERM is named as new work, since
`serve_http`'s `finally` does not unload today.

---

## Design C (new, not an issue in this group): concurrent calls on one served session

Named here so #3540 and #3767 part 2 have a dependency to point at. Scope:
(1) a per-call transaction scope in the accumulator so two in-flight calls
have separate LIFO ranges and `step_back`/abort act on one call's steps; (2)
the caller identity as a contextvar read by the approval gate, replacing the
`session.operator*` attributes written by `CallerBinding._apply`; (3) the
#3380 turn is already answered by `decision-3444-session-turn.md` (once per
call; an embedder's second session sees bounded waiting, then
`SESSION_BUSY`, as today), so C only has to say how two overlapping calls on
one owner loop share that one per-call turn, and close the `WallClockPump`
gap (it calls `Clock.advance` from a daemon thread with no turn); (4) which
operations may overlap (`async`-declared only, or any) and the reentrancy
review of `cache pure`, the seam cache and `served_surface_check` (#3430).
Size L. It lands after #3444 and before #3540.

---

## #3540: bytes, streaming and WebSocket on a routed operation

**Problem.** The request body reaches a handler as replaced UTF-8 text, the
answer is one buffered `Text`/`Json` body with a content type the face picks,
no streaming, no upgrade, one request at a time.

**Surface.** Additive, in four pieces. `Body` is not changed (adding a case
would break every exhaustive `match` on it); the new carriers are new
parameter and return types the route lowering recognises, the way `Request`
and `Bearer` are recognised today.

1. Raw request body: a parameter of type `Bytes` binds the body as bytes
   (`bind kind "raw"`). It may stand beside `req: Request` (headers, method,
   path) and replaces the `body` candidate. Multipart is left to the program
   in this slice, in revl over `Bytes`: a pure `stdlib/multipart.rvl`
   (`parts(content_type: Str, body: Bytes) -> Result[List[Part], Str]`, `Part
   = { name, filename: Opt[Str], content_type, data: Bytes }`) is a follow-up
   S that needs `stdlib/bytes.rvl` to grow `slice`/`find`.
2. Raw answer with the handler's content type: a new stdlib record
   `pub type RawResponse = { status: Int, status_text: Str, headers:
   List[Header], body: Bytes }` in `stdlib/http.rvl`; return kind
   `raw_response`: the face writes it byte for byte and honours the handler's
   `content-type` (and fixes the same drop at `_write` ~1291 for `Response`,
   which the stdlib doc already promises is handler-owned).
3. A streamed answer and a WebSocket are the same thing: a connection the
   handler accepts and the program then talks to through the `Wire` contract
   (`stdlib/wire.rvl`). Two new route kinds, and a `Line` parameter:

   ```revl sketch
   use "stdlib/http.rvl" { Request, ApiError, RawResponse }
   use "stdlib/wire.rvl" { Wire, Line }

   service VoiceApi {
     route post "/v1/audio/transcriptions"
     emission fn transcriptions(req: Request, audio: Bytes) -> RawResponse   // 1 + 2

     route stream post "/v1/audio/speech"                                     // text/event-stream
     emission fn speech(req: Request, line: Line) -> Result[Unit, ApiError]

     route ws "/v1/audio/transcriptions/realtime"                            // 101 upgrade
     emission fn realtime(req: Request, line: Line) -> Result[Unit, ApiError]
   }

   // The face's Wire provider, composed like SocketWire (stdlib/socket.rvl):
   //   row @lines from "stdlib/http_wire.rvl" provides wire
   component Voice requires wire: Wire provides api: VoiceApi { ... }
   ```

   Before the call the face reserves a line id in the `http_wire` row and
   binds it to the `Line` parameter (`bind kind "line"`), so the operation
   can record which line belongs to which request. The operation decides
   (auth, settings, refusal with a status) and returns `Ok(Unit)` to accept.
   The face then either starts an SSE response (`200`, `content-type:
   text/event-stream`, chunked) or completes the RFC 6455 handshake (`101`),
   and hands the socket to the row as that line: the program sees `Opened`
   with that `line` from `wire.take`, writes with `wire.say(line, text)` (one
   event or one text frame), ends with `wire.close`. On `Err` the face answers
   the status and releases the reserved id. For SSE the row frames `say` as
   `data: ...\n\n` and `take` yields only `Opened`/`Shut`. Binary frames and
   binary SSE payloads stay base64 in `Str` in this slice (which is what the
   Python server the issue quotes does for audio).
4. Ownership and dispatch. `stdlib/http_wire.rvl` is `component HttpWire
   provides wire: Wire` that owns its line table through `let lines = effect
   http_wire_attach(config) undo http_wire_detach(lines)`, with
   `http_wire_detach` an `acquire ... undo settled()` that closes every open
   line with 1001 and detaches from the face. So teardown, abort and E-stop
   close every accepted connection the way `socket_shut` frees the port.
   The accept itself is an emission with a declared `compensate` registered
   by the face: `compensate http_wire_drop(line)`, so under `revl act`
   without `--commit`, or after an abort of the accepting call, the line is
   closed (1001) instead of streaming on. A `stream` or `ws` route in a
   composition that has no `HttpWire` row is refused at `revl serve`
   preflight ("`VoiceApi.speech` is `route stream` but no row provides the
   face's `Wire`"). The accepting operation returns at once, so a minutes-long
   connection never holds a dispatch under single flight; the program's own
   `take` loop, however, is a long-running call, so this slice depends on
   design C.

**Fit with the guarantees.** The decision to accept is an ordinary routed
emission under the approval gate and the realm rules (#3121, #3211), with a
compensation that closes the line. Every byte the program sends is a
`wire.say` emission under the `wire.say` token; `revl audit` shows the three
Wire verbs on the HTTP row as it does on the socket row. Request bytes are
tainted input exactly as `Text` is (`tests/test_route_input_taint_457.py`
extends to `Bytes`). Open lines are owned by one `acquire` and die with it.

**Implementation.**
- Frontend: `src/revl/parser.py` ~4824: `route stream <method> "<path>"` and
  `route ws "<path>"` (contextual `stream`, `ws`); `src/revl/lower.py`
  ~5085-5200: bind kind `raw` for a `Bytes` parameter (refuse two of them, and
  refuse `raw` on `get`/`head`), bind kind `line` for a `Line` parameter
  (required on `stream`/`ws`, refused elsewhere), response kinds
  `raw_response`, `stream`, `ws` with the rule that `stream`/`ws` operations
  return `Result[Unit, ApiError]`; mirror in `selfhost/parser.rvl`,
  `selfhost/lower.rvl`; gates, grammar files, `schema/`.
- Stdlib: `stdlib/http.rvl` `RawResponse` + constructors; `stdlib/wire.rvl`
  `pub type Line = Int` alias or a nominal wrapper (the `Knock.line` field is
  `Int` today, so an alias keeps `say(line, ...)` unchanged);
  `stdlib/http_wire.rvl` row (py: `backends/python/revl_http_wire.py`, sharing
  the framing code of `revl_socket.py`; ts: `revl_http_wire_ts.ts`).
- Face: `http_face.py` `_serve_route` (bind `raw`, `line`), `_encode_return`
  (`raw_response`, `stream`, `ws`), `_make_handler._write` (honour handler
  content type; a `stream` reply switches to chunked writes and hands the
  socket to the row; a `ws` reply performs the handshake with the code already
  in `revl_socket.py`), `_frame_request` (allow a missing `Content-Length` for
  `ws`), `serve_http` preflight (the no-row refusal),
  `served_surface`/`export_openapi.py` (the OpenAPI export names bytes and
  event streams).
- Codes (D5): `OTHER_CODES["ROUTE_SHAPE"]` on the lowering refusals (two
  `Bytes`, `Bytes` on `get`/`head`, `Line` missing or misplaced, wrong return
  type), with `plain=` naming the operation; `OTHER_CODES["ROUTE_UNWIRED"]`
  on the serve preflight refusal, raised as `RevlError` from `serve_http`
  before the session is loaded.
- Depends on design C for the `take` loop and on #3357's provider code
  (present on py and ts).

**Tests.** `tests/test_3540_route_bytes_stream_ws.py` using the
`HttpComposedServer` fixture style of `tests/test_serve_http_routes_457.py`
plus a real socket for the upgrade: (1) a POST with bytes `b"\xff\x00"`
reaches the handler intact and comes back in a `RawResponse` with the
handler's `content-type` (fails today: U+FFFD and `application/json`); (2)
`route stream` writes two `say` events that arrive as separate chunks; (3)
`route ws` completes the handshake, the operation saw the same `line` the
`Opened` knock carries, and a text frame round-trips through `take`/`say`;
(4) tearing the session down closes an open line with 1001; (5) under `revl
act` without `--commit`, an accepted line is closed at abort; (6) a `stream`
route without an `HttpWire` row is refused at serve preflight; (7) a `/health`
GET answers while a `ws` line is open (needs design C).

**Open questions and risks.** Binary frames (`Bytes` on `say`) need a `Wire`
change (#3357's contract); keep text-only first. Whether `Request.body`
should become `Bytes` for everybody is a breaking change the issue does not
need. `BaseHTTPRequestHandler` is a thin server; a streamed route under load
may justify moving the face onto `asyncio.start_server`, which D2 makes
natural but is a bigger step. A crash (SIGKILL) closes the sockets with the
process, so there is no connection residue to recover.

**Size.** L. Depends on #3444, design C and #3357.

**Review response.** Finding 8 accepted on every point: the row provides
`Wire` (as `SocketWire` does) and owns the line table through an `acquire`
whose undo closes every line; the accept carries a compensation that closes
the line on abort; a `Line` parameter ties the accepted request to its line;
a `stream`/`ws` route without a row is refused; multipart is stated as
program-side over `Bytes` with a pure helper as follow-up; the dependency is
design C, not #3444 alone.

---

## #3511: `stdlib/shell.rvl`: argv, env, cwd, time bound, exit code, child handle

**Problem.** `sh(cmd: Str) -> Str` is one shell string in and text out: no
argv, no environment or working directory, no time bound, no exit code or
signal, no handle. A product's test runner and ops checks stay in Python.

**Surface.** An extension of `stdlib/shell.rvl` (the issue's correction),
shaped like `stdlib/socket.rvl`: a service of capability-scoped verbs and a
provider row that owns every child it starts.

```revl sketch
pub type Cmd = {
  argv: List[Str],          // never re-parsed by a shell
  cwd: Str,                 // "" means the row's `cwd_under` root
  env: Map[Str, Str],       // the child's environment
  inherit_env: Bool,        // true: `env` is layered over the parent's; false: `env` is all of it
  timeout_ms: Int,          // required: there is no "no bound"
  merge_err: Bool,          // true: stderr folded into `out`
}
pub type Ended = Exited(Int) | Signaled(Int) | TimedOut
pub type Run = { ended: Ended, out: Str, err: Str, ms: Int }
pub type Sig = Term | Kill | Stop | Cont

pub service Procs {
  emission[proc.run]    fn run(cmd: Cmd) -> Result[Run, Str]
  emission[proc.run]    fn run_all(cmds: List[Cmd], at_most: Int) -> List[Result[Run, Str]]
  emission[proc.start]  fn start(cmd: Cmd) -> Result[Int, Str]        // a child id in the row's table
  emission[proc.signal] fn signal(child: Int, s: Sig) -> Bool
  emission[proc.wait]   fn wait(child: Int, timeout_ms: Int) -> Opt[Run]
  emission[proc.wait]   fn read_out(child: Int, most: Int) -> Str       // incremental capture
}

pub type Table = Opaque
extern acquire fn proc_open(allow: List[Str], cwd_under: Str) -> Table undo proc_close(result)
extern acquire fn proc_close(t: Table) -> Unit undo settled()           // kills every live group
extern pure fn settled() -> Unit

component ProcHost provides proc: Procs {
  config { allow: List[Str] = [], cwd_under: Str = "" }   // argv[0] prefixes admitted; [] admits none
  let table = effect proc_open(config.allow, config.cwd_under) undo proc_close(table)
  provide proc { ... each verb is one extern over `table` ... }
}
```

```revl sketch
// a composition: row @proc from "stdlib/shell.rvl" provides proc config { allow: ["pytest", "/usr/bin/"] }
let r = emit proc.run({ argv: ["pytest", "-q", path], cwd: root, env: {}, inherit_env: true,
                        timeout_ms: 600000, merge_err: true })
match r {
  Ok(run) => match run.ended { Exited(0) => ..., Exited(c) => ..., Signaled(s) => ..., TimedOut => ... },
  Err(why) => ...
}
```

`sh` stays as the opaque fallback and gains the token it lacks,
`emission[proc.sh]`. `run_all` returns results in the order asked; `at_most`
bounds concurrency.

**Fit with the guarantees.** A command run is the widest effect a program has.
Process creation is gated twice: every verb, `start` included, is one
`emission[proc.*]` token a policy can grant or deny and `revl audit` shows as a
crossing; and the row's `allow` config is the boot-contract bound on which
programs may be started (an argv[0] outside every listed prefix is `Err`
before any fork; the empty default admits none, so composing the row is not
itself a grant). The row owns every child: `proc_close` is the one `acquire`
undo, so teardown, abort and E-stop terminate the children (TERM to the
process group, a grace period, KILL). `run`'s required bound guarantees the
emission returns. "A capability token that names argv[0]" is recorded as the
open design question; `allow` is the honest first step.

Reaping, concretely (py): every child is started with
`start_new_session=True` and is signalled as a process group (`os.killpg`),
so the children of `["sh", "-c", ...]` die with it; `run` on timeout kills the
group and reports `TimedOut` (`communicate(timeout=)` raising is not enough on
its own); `stdin` is `DEVNULL` unless `Cmd` grows a `stdin: Str` field later;
`start` drains stdout and stderr on background threads into a bounded buffer
that `read_out` consumes, so a child nobody reads never blocks on a full
pipe; `wait` reaps with a bound. Crash residue: an `acquire` is not in the
WAL, so a revl that is SIGKILLed leaves its children running. The row writes
each live group id to a sidecar file `<cwd_under>/.revl-proc/<session>.pgids`
on `start` and removes it on reap, so `revl recover` can report (and, with a
flag, kill) the groups a crashed run left; whether that belongs in the WAL
proper is an open question.

**Implementation.**
- `stdlib/shell.rvl`: the declarations above with `@py` and `@ts` bodies, and
  `emission[proc.sh]` on `sh`.
- py: `backends/python/revl_shell_host.py` gains `open_table(allow,
  cwd_under)`, `close_table(t)`, `run_argv(t, cmd)`, `run_all(t, cmds,
  at_most)` (a small thread pool, ordered results), `start(t, cmd)`,
  `signal(t, child, sig)`, `wait(t, child, ms)`, `read_out(t, child, most)`,
  all on `subprocess.Popen(start_new_session=True, stdin=DEVNULL)`, group
  signals via `os.killpg`, signal/exit discrimination from `returncode < 0`,
  the pgid sidecar. `run_opaque` unchanged.
- ts: `backends/typescript/revl_shell_host_ts.ts` through the `= @ts ref` door
  (the one `classify` uses), on `node:child_process` (`spawn` with
  `detached: true`, `process.kill(-pid)`, `timeout`). Replace the
  `globalThis.__revlShell` seam for `sh` while there.
- Other tiers: the stdlib module compiles only where bodies exist; rust/go/java
  bodies are a later slice (the extern shape is tier-neutral).
- `src/revl/recover.py` (or wherever `revl recover` renders residue): report
  pgid sidecar files.
- `docs/stdlib-shell.md` (new) with the capability table; CHANGELOG with a
  migration line: "`sh` now carries `emission[proc.sh]`: a policy that granted
  `sh` by bare `emission` must grant `proc.sh`; `revl audit --diff` shows the
  row change." `audit_diff` reports the retokenised row as a surface change.

**Tests.** `tests/test_3511_shell_run.py` (py; ts under the existing ts
runner when available), following `tests/test_shell_witnessed.py`: (1)
`run(["sh","-c","echo hi; exit 3"])` -> `Exited(3)`, `out == "hi\n"`; (2)
`run(["sh","-c","sleep 30 & wait"])` with `timeout_ms: 200` -> `TimedOut`
within 1 s and no process of that group left (checked from the host by pgid);
(3) `run_all` of three commands returns in the asked order with `at_most: 2`;
(4) `start` of a child that writes 1 MiB to stdout completes and `read_out`
drains it; (5) `start` then session abort reaps the group; (6) an argv[0]
outside `allow` is `Err` and no process is forked; (7) `revl audit` lists
`start [proc.start]` and `sh [proc.sh]`, and `--diff` against the previous
stdlib shows the `sh` row change. All but (7) fail today at compile time
(undeclared names).

**Open questions and risks.** Capture as `Str` loses bytes; add `out_bytes:
Bytes` later or when #3540 lands `Bytes` on the stdlib surface. A `Map[Str,
Str]` literal for `env` relies on the Map literal being available on both
tiers (it is used by `json_stringify` tests). Process listing and socket
inspection (case 2 of the issue) stay host code, as the issue allows. The
`allow` prefix bound is the same shape as `under`; the argument-level bound
is not settled by this design and remains an open question (see Decision
below).

**Decision.** The argument-level bound is out of #3511's scope: this row's
`allow` bounds argv[0] only, and this design adds no argument-level bound.
Whether to add one, and in what form, is an open question for a future
design issue; such an issue would need to settle four questions: (1)
whether the bound is a per-program list of argument patterns or a capability
token that names the argv; (2) exact, prefix or glob matching, and the
handling of `--` and flag forms; (3) whether it reuses the boot-contract
`under`/`in` grammar; (4) backward compatibility for existing
`allow: List[Str]` rows, whose default stays no argument bound.

**Size.** M-L (the row and the reaping discipline are the L part). No
dependencies.

**Review response.** Finding 2 accepted: `start` was an uncapped `acquire`; it
is now an `emission[proc.start]` verb on a provider row whose one `acquire`
owns the table and whose `allow` config bounds argv[0]. Finding 3 accepted:
`reap` is gone; `proc_close` is `acquire ... undo settled()`. Finding 9
accepted: process groups, kill on timeout, `stdin=DEVNULL`, drain threads, the
`sh -c "sleep 30 & wait"` test, and the crash residue (pgid sidecar) are
stated. Finding 10 accepted: migration note and audit-diff.

---

## #3443: declaring the packages a host body needs, and another interpreter

**Problem.** A body may import anything; nothing declares it, so a missing
package is found at the first call. A body cannot run under another
interpreter without leaving the `.rvl` file.

**Surface, slice 1 (declaration and preflight).** A clause after the return
type and `reaches`, per tier:

```revl sketch
extern pure fn transcribe(path: Str) -> Str
  reaches [fs.read]
  needs { py: [{ module: "faster_whisper", dist: "faster-whisper", spec: ">= 1.0" }, "numpy"],
          ts: [{ module: "whisper-node", spec: "^1" }] }
  = @py { from faster_whisper import WhisperModel; ... }
  = @ts { ... }
```

A component may carry the same clause for its own bodies. A bare string is
the import name (`module`) with no version check. `dist` is the distribution
name a package index knows (`importlib.metadata.version(dist)`), `module`
the name the body imports (`importlib.util.find_spec(module)`); for ts the
package name serves as both. `spec` is checked only when given, against
`dist` on py (PEP 440) and the package's `package.json` version on ts
(semver); a `spec` without `dist` on py is refused at compile time ("a version
needs the distribution name"). IR: `needs: {"py": [{"module", "dist",
"spec"}], "ts": [...]}`.

- `revl doctor FILES...` (new optional positional) resolves every `needs` of
  the tiers it would run, reporting each as a `Check` row (module found,
  version satisfied).
- `revl run/serve/call` refuse before boot when a module is missing or a spec
  is not met on the selected tier: "`transcribe` needs `faster_whisper`
  (`faster-whisper >= 1.0`) on py: not installed". `revl audit` lists needs
  per extern.

**Surface, slice 2 (another interpreter), deferred.** Run the component under
another interpreter with the existing placement seam: a process entry in the
`--placement` map gains `interpreter = "/path/venv/bin/python"`; the bridge
runner boots that component there and wires the seam. This needs the runtime
(`backends/python/runtime.py`, bridge) importable in the other environment,
which the issue measured is not the case today; a self-contained runner
(`python -m revl.worker`, stdlib-only) is the piece to design. Not in this
slice.

**Fit with the guarantees.** A declaration, not a sandbox, like `reaches`:
it narrows nothing and refuses early. It joins the audit surface per tier
("the per-backend surface" the syntax doc already promises).

**Implementation.** `src/revl/parser.py` extern and component tail (`needs`
contextual), `src/revl/lower.py` extern entry (~6014 region where `undo` is
lowered) and component entry; `selfhost/parser.rvl`, `selfhost/lower.rvl`,
gates, grammar, `schema/`; `src/revl/run.py` `_needs_problem(ir, backend)`
beside `_required_config_problem`, called from `run_command`,
`interop._run_serve`, `revl call`; `src/revl/doctor.py` `check_needs(prober,
ir, tiers)` and `doctor_command` accepting files; `src/revl/audit_diff.py`
needs rows; `docs/syntax-2.0.md` §6. Codes (D5): `OTHER_CODES["NEEDS_UNMET"]`
on both the compile-time refusal (`spec` without `dist` on py, raised in
`lower.py` with `plain=` naming the extern) and the preflight refusal
(`_needs_problem` raises `RevlError(code="NEEDS_UNMET")` naming the extern,
the module and the tier). Emitters: none (the clause emits nothing).

**Tests.** `tests/test_3443_needs.py`: (1) an extern with `needs { py:
["no_such_module_3443"] }`: `python -m revl run --once` exits 1 before "==
load composition ==" and names the module and the extern (fails today: parse
error at `needs`); (2) `needs { py: ["json"] }` (a module, no version) boots;
(3) `needs { py: [{ module: "pytest", dist: "pytest", spec: ">= 1" }] }`
boots in the test environment and `spec: ">= 999"` is refused naming the
found version; (4) `spec` without `dist` on py is a compile refusal; (5)
`revl doctor app.rvl --json` has a failing check naming the module; (6)
selfhost parity.

**Open questions and risks.** Whether `needs` on a stdlib module
(`stdlib/shell.rvl` needing nothing beyond the standard library) should be
declared `needs {}` to mean "checked, none".

**Size.** Slice 1: S to M. Slice 2: L, separate design. No dependencies.

**Review response.** Finding 12 accepted: the clause separates `module` from
`dist`, versions are checked only with a `spec` and need `dist` on py, and
test (2) is a module-only check with a separate versioned test.

---

## #3611: a decoder (and encoder) between a parsed JSON value and a declared type

**Problem.** JSON that arrives outside a `validated` boundary is checked member
by member with `value_*` accessors (200 lines per shape; 900 lines of codecs in
a store). `json_stringify` refuses a union on py and loses `Map` on ts.

**Surface.** Two type-directed builtins, spelled like `spawn` (a keyword form,
no generic function syntax needed):

```revl sketch
use "stdlib/json.rvl" { json_try_parse, DecodeError }

pub type Assessment = { verdict: Verdict, score: Int, notes: Opt[Str] }
pub type Verdict = Accept | Reject(Str)

fn read(text: Str) -> Result[Assessment, DecodeError] {
  let v = match json_try_parse(text) {
    Ok(v) => v,
    Err(e) => return Err({ path: "$", expected: "json", found: e }),
  }
  return decode Assessment from v
}

fn write(a: Assessment) -> Str { return json_stringify(encode a) }
```

- `decode T from <expr: Any>` -> `Result[T, DecodeError]`, `DecodeError = {
  path: Str, expected: Str, found: Str }` (declared in `stdlib/json.rvl`).
- The accepted shape is exactly the `validated` boundary's: the schema is
  `type_schema.json_schema_for(T, types, validated=True)` and `T` must pass
  `type_schema.fully_expressible`, so `decode` refuses at compile time an
  unknown nominal, an untagged `Result[T, E]` (declare a named variant), a
  null-ambiguous `Opt` (`Opt[Unit]`, `Opt[Opt[U]]`), a `Map` with a non-`Str`
  key, and any type on a cycle, with the gate's own messages. Records are
  closed (an extra member is `Err` at its path). An `Opt[T]` member is
  required but nullable: the member must be present and may be `null`
  (`required` lists every field, `nullable` marks the `Opt`); an absent
  member is `Err` at `$.notes` with `expected: "Opt[Str] (null for None)"`.
  Sum types use the `{ "tag": ..., "value": ... }` shape the boundary uses, a
  nullary case as `{ "tag": "Accept" }`. `Map[Str, V]` is an object. `Bytes` is
  base64 (as `type_schema` says).
- `encode <expr: T>` -> `Any`, for the same expressible `T`, producing exactly
  the shape `decode` accepts (`None` as `null`, present for every member).
  For every expressible `T` and every value `x: T`, `decode T from (encode x)
  == Ok(x)`; for a non-expressible `T` both forms are refused at compile time,
  so the round trip is total on what compiles. `json_stringify` then handles
  any encoded value on every tier (the union refusal and the Map loss go away
  because the program passes a plain `Any`, not a native ADT).

**Fit with the guarantees.** Pure: a decoder crosses nothing. Reusing the
schema derivation and the expressibility gate means a value a `validated`
emission would accept is a value `decode` accepts, and the reverse, so a
product can share fixtures between the two doors. Secrets: a `Secret[T]`
member is refused in `decode`/`encode` (a confidential value must not be
re-materialised from or into plain JSON).

**Implementation.**
- Frontend: `src/revl/parser.py` expression forms `decode T from e` and
  `encode e` (contextual `decode`/`encode`/`from`); `src/revl/lower.py`
  expression nodes `{"kind": "decode", "type": T, "schema": ..., "value": e}`
  and `{"kind": "encode", "type": T, "value": e}` (the static type of `e` is
  known to the checker); the expressibility refusal reuses
  `_validated_response_ir`'s gate (`fully_expressible`, `has_revl_stub`).
  Mirror in `selfhost/parser.rvl` and `selfhost/lower.rvl`; gates; grammar;
  `schema/`; `docs/syntax-2.0.md` and `docs/stdlib-json.md`.
- py: `backends/python/runtime.py` `decode_value(value, schema, type_name,
  constructors) -> Ok|Err` built on `_json_schema_error` (which yields the
  path) and the constructor mapping `validate_response` already uses;
  `encode_value(value, type_name)` walking records/cases/Maps/Opt/Bytes;
  `backends/python/emit.py` emits the two calls (a `_runtime_ref`, like
  `validate_response`).
- ts: `backends/typescript/runtime.ts` the same two functions (the ts tier
  has no `validate_response` today, so this is the first JSON schema check
  there; keep it to the subset `json_schema_for` emits: object/array/string/
  integer/number/boolean/null, `const`, `oneOf`, `nullable`,
  `additionalProperties`, `contentEncoding`).
- rust/go/java/wasm: emit a refusal "decode is not available on <tier> yet"
  (`code="TIER_REFUSED"`, like other tier refusals) in the first slice;
  follow with the runtime pieces.
- Codes (D5): the expressibility refusals reuse `code="G4",
  category="validated"` with the gate's messages and a `plain=` naming the
  type and the offending member ("`Assessment.scores` is a `Map[Int, Str]`;
  JSON object keys are text, so key it by `Str`"); a `Secret` member is
  `code="G-SECRET"`.
- `selfhost/emit_py.rvl`, `selfhost/emit_ts.rvl` mirror the emission for the
  differential oracle.

**Tests.** `tests/test_3611_json_decode.py`: (1) a well-formed object decodes
to the record (fails today: parse error at `decode`); (2) a missing member
yields `Err` with `path == "$.score"` and `expected == "Int"`; (3) an absent
`Opt` member is `Err` at `$.notes`, a `null` one is `Ok` with `None`; (4) an
extra member is `Err` at `$.extra`; (5) a wrong case tag names the type;
(6) `decode` of `Result[Int, Str]`, `Map[Int, Str]` and `Opt[Opt[Int]]` are
compile refusals with the gate's messages; (7) a round trip over a record
containing a union, a `Map[Str, Int]`, an `Opt` and a `List` on py and on ts
(`encode` then `json_stringify` then `json_parse` then `decode`); (8) the
same JSON text is accepted by a `validated` emission and by `decode`, and
the same malformed text refused by both; (9) the selfhost differential test.

**Open questions and risks.** Whether `decode` should also accept `Str` and
parse (one call instead of two); keep it on `Any` so the parse error stays the
parser's. The required-but-nullable `Opt` rule is the boundary's; a product
that wants "absent means None" writes a wrapper type with a default or asks
for the boundary rule to change in both doors at once.

**Size.** M to L (two frontends, two runtimes, four tier refusals). No
dependencies.

**Review response.** Finding 5 accepted: `Opt` members follow the boundary
(required, nullable); non-`Str` map keys, untagged `Result`, null-ambiguous
`Opt` and cycles are refused through `fully_expressible`; the round-trip claim
is restricted to expressible types, and a test pins agreement with the
`validated` door.

---

## Suggested landing order

1. #3515 hints and docs (S). Independent; closes an issue without new surface.
2. #3506 `from env`, `not`, ranges, no `Secret from arg`, `REVL_SECRET` door (M).
   Establishes the declared-source model.
3. #3438 `revl call` with operation resolution, `--gate`, no secrets on argv
   (M). Independent; the py tier first.
4. #3767 part 1 `from arg` (S). On top of #3506's helpers.
5. #3444 owner thread, single flight, turn per call, owner-loop operator
   verbs, unload on SIGTERM, slow-call watchdog (M-L). Acceptance item 2
   deferred, see `decision-3444-main-thread.md`.
6. #3511 `stdlib/shell.rvl` row and verbs (M-L). Independent; decide the
   argv capability question and the pgid residue question before starting.
7. #3611 `decode`/`encode` (M-L). Independent.
8. #3443 slice 1 `needs` + `revl doctor FILES` (S-M). Independent; slice 2 is
   its own design.
9. Design C, concurrent calls on one session (L). Its own document; after 5.
10. #3540 bytes, `RawResponse`, `route stream`, `route ws`, `HttpWire` row
    (L). After 9, on #3357's provider code.

Merges and closures to propose: #3515 is answered by `witnessed` and
`stdlib/fs.rvl` once the hints land (close). #3767 part 2 and #3540 point 6
are design C; keep #3767 for the flags and record part 2 as depending on C.
#3444 acceptance item 2 is deferred by `decision-3444-main-thread.md`, with
the reopening trigger recorded there. #3438's "wrongly
typed argument refused before boot" is `arg_check.args_error` after the
operation is resolved, already the MCP seam's check, so the acceptance test is
cheap.
