# dx designs, group 3: host bodies, runtime, program entry, routes, stdlib I/O

Issues: #3767, #3438, #3540, #3515, #3511, #3506, #3444, #3443, #3611.

Code read on `origin/main` at f529585c2 (2026-11-29). The shared checkout's working
tree is 1263 commits behind that, so every path and line number below is from
`origin/main`, read with `git show`/`git grep`. Line numbers are approximate
anchors, not contracts.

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
- The boot contract: `boot component X { config { ... } }`, parsed by
  `Parser.config_block` / `_config_bound` (`src/revl/parser.py` ~6535-6600),
  `ConfigField` dataclass (~262: name, type, default, line, secret, bound).
  Bounds today: `under "<prefix>"` and `in [lit, ...]` only. Lowered at
  `lower.py` ~608 into the component's `config` list; checked at injection by
  `run._contract_violations` (~398) and at the MCP seam by
  `Session._enforce_environment_contract` (`src/revl/mcp/session.py` ~2394);
  published by `audit_diff.py` ~169 (the env-contract table) and ~500 (the
  `env:<name>:<bound>` crossing rows). Docs: `docs/environment-binding.md`,
  `docs/syntax-2.0.md` §6.2.
- Serving: `src/revl/mcp/http_face.py`. `HttpComposedServer` (~370) owns
  `_build_routes` (~557), `_serve_route` (~732: bind path/query/body/Bearer/
  Request params, then `self.session.call(key, op, args, raw=True)`),
  `_build_request` (~823: `body.decode("utf-8", "replace")`),
  `_encode_response_value` (~875). `_make_handler` (~1269) has `_write`
  (drops a handler `content-type`, sets `Content-Length` from the whole body)
  and `_respond` (~1317: reads the body, then `with server.dispatching():
  server.dispatch_http(...)`). `serve_http` (~1503) makes a `Session()`,
  `session.load(...)`, then `httpd.serve_forever()` on the main thread over a
  `ThreadingHTTPServer`. `DispatchLock` is `src/revl/mcp/http_guard.py:322`
  (issue #1488): one request at a time because `Session._run` drives its own
  asyncio loop with `run_until_complete` on whichever thread calls it
  (`session.py` ~1863-1869).
- Routes in the language: `route get|post|put|patch|delete|head "<path>"` on a
  service method (`parser.py` ~4824, `_ROUTE_METHODS`), lowered at `lower.py`
  ~5085-5200 (`bind` kinds `path`, `query`, `body`, `header` for a `Bearer`
  param, `request` for a `Request` param; `_route_response_ir`: `plain`,
  `result`, `response`). `stdlib/http.rvl`: `Method`, `Body = Empty | Text(Str)
  | Json(Str)`, `Request`, `Response`, `Outcome`, `ApiError`. `Bytes` is a
  builtin type (`lower.py` ~1195; `stdlib/bytes.rvl`; schema base64 in
  `src/revl/type_schema.py:22`). The WebSocket half is `stdlib/wire.rvl`
  (service `Wire { take, say, close }`) with the `stdlib/socket.rvl` provider
  (py: `backends/python/revl_socket.py`, ts: `revl_socket_ts.ts`), issue #3357.
- Externs: classifications `pure`, `acquire` (must carry `undo`, returns a
  nominal opaque handle, R0 at `lower.py` ~5318-5352), `emission` (optional
  `compensate`), `witnessed` (must carry `undo`, must return `Result[W, E]`,
  inverse registered on `Ok` only, witness must be WAL-serialisable data;
  `lower.py` ~5600-5640; `docs/design/243-witnessed-externs.md`), `local`.
  The `undo`/`compensate` slot scope check is `lower.py` ~3440-3530: only the
  implicit `result` is in scope, and the comment says why: "no tier defines
  teardown parameter capture". Emitted on py by `_witnessed_step`
  (`backends/python/emit.py` ~4040) and the provide-method variant (~4105,
  `_revl_frame.transactional_method`); every tier's emit.py handles the
  `transactional` entry kind.
- Validation from JSON exists for one door only: a `validated` emission
  (item 257) derives a closed JSON schema with `type_schema.json_schema_for`
  (`additionalProperties: false`, #3196 is fixed) and checks it at run time
  with `runtime.validate_response` (`backends/python/runtime.py:616`), which
  also builds the ADT case from a `{tag, value}` object.
- Shell: `stdlib/shell.rvl` has `pub extern emission fn sh(cmd: Str) -> Str`
  (py body `revl_shell_host.run_opaque`: `subprocess.run(cmd, shell=True,
  capture_output=True)`, no timeout, stderr folded in; ts body
  `globalThis.__revlShell.runOpaque`), plus the pure classifier.
- Doctor: `src/revl/doctor.py` (`Check`, `Prober`, `check_python`,
  `check_typescript`, ..., `diagnose` at ~728, `doctor_command` at ~958). It
  takes no files today.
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
source (`REVL_SECRET_<NAME>`, `run._resolve_secrets` ~562). The decision is to
widen that one door instead of adding `argv` or `getenv` primitives:

- A boot config field may declare its source: `from env "NAME"` (a process
  environment variable, #3506) or `from arg "--name"` (a program flag given
  after `--` on the command line, #3767). No source means "the `--env` file",
  as today.
- The same type check, bound check, default and refusal apply to every source,
  and the refusal names the field and the door, never the value.
- Two doors carrying one field is refused (rule 1 of item 350, "one door", read
  per field). A stated precedence was considered and rejected: a reviewer
  reading the host invocation should see exactly one source per field. See the
  open question under #3506.
- `revl audit` and `revl run --plan` show the source of every field
  (`env:<NAME>`, `arg:<--flag>`, `file`), so the set of variables and flags a
  composition reads is part of the published environment contract.
- No primitive reads the process environment or argv from program code. A
  program that wants `--profile` declares `profile: Str in [...] from arg
  "--profile"` and reads `config.profile` in the boot component's provide,
  exactly as it reads `data_dir` today.

#3438's one-shot call is the third leg: the operation's own parameters are the
typed contract for what follows the operation name, checked with the same
`arg_check.args_error` the MCP session uses, before boot.

### D2. One runtime owner thread, calls marshalled onto it

#3444, #3767 (part 2) and #3540 (point 6) have one cause: under `revl serve`
the session loop is driven from whichever HTTP handler thread holds the
`DispatchLock`, while under `revl run` it is driven from the main thread. The
decision: the session's asyncio loop is owned by one thread, the process main
thread, under every command. HTTP handler threads submit a call with
`asyncio.run_coroutine_threadsafe` and wait on the future. This pins the thread
a host body runs on (closes #3444 for the py tier), retires the dispatch lock
(calls interleave at `await` points, so an `async` long-running operation no
longer blocks `/health`), and is the precondition for a streamed or upgraded
route (#3540). A sync host body that never returns still owns the loop; the
documented answer is an `async` body (item 80) that yields between ticks.

### D3. Effects stay declared and reversible; nothing new is added where a shape already exists

- #3515's shape exists: it is `witnessed`. The two refusals the issue hit are
  correct and merely silent about the alternative. Fix the hints and the docs;
  do not add teardown parameter capture (an undo closing over call arguments
  dies with the process; the witness is the WAL-durable record, G8).
- #3511 is new stdlib surface, but every new extern is one `emission[token]`
  verb (the `stdlib/server.rvl` one-token-per-verb rule), a child handle is an
  `acquire` with a real `undo`, and a time bound is a required record field so
  the type system cannot express "no bound".
- #3611 is type-directed code generation from the declared type, reusing the
  closed schema `json_schema_for` already derives, so it cannot disagree with
  the `validated` boundary.

### D4. Every frontend change lands in both compilers; every runtime change names its tiers

Each plan says which emitters it touches. Grammar and checker changes are
"reference + selfhost + regenerated gates + grammar files + syntax doc".
Runtime-only changes (the serve path, `revl call`, doctor) are py-side Python
and need no selfhost work.

---

## #3515: a reversible host write that can fail

**Problem.** An `acquire` cannot return a `Result` (R0) and its undo sees only
`result`, so an author who wants "a file write that can fail and whose undo
restores the previous content" finds no compiling shape. The shape exists
(`witnessed`, item 243); neither refusal names it.

**Surface.** No new grammar. The documented shape is:

```revl sketch
pub type FileWitness = { name: Str, before: Opt[Str] }   // WAL-serialisable data
pub type FsError = { code: Str, message: Str }

extern witnessed[fs] fn remove_file(name: Str) -> Result[FileWitness, FsError]
  undo restore(result)
  = @py { ... read the old content, remove, return Ok({"name": name, "before": old}) ... }
  = @ts { ... }

extern pure fn restore(w: FileWitness) -> Unit
  = @py { ... write w["before"] back when it is Some ... }
  = @ts { ... }

component Store {
  provide files {
    fn drop(name: Str) -> Result[FileWitness, FsError] {
      return effect remove_file(name)        // inverse registered on Ok only
    }
  }
}
```

The two refusals gain a second sentence:

- R0 (`lower.py` ~5340): "... If the write can fail and must be reversible,
  declare it `witnessed`: `extern witnessed[cap] fn remove_file(...) ->
  Result[Witness, Error] undo restore(result)`; the `Ok` value is the witness the
  inverse receives."
- undo scope (`lower.py` ~3473): "... The extern's parameters are not captured
  by its teardown. Put what the inverse needs into the acquired value: for a
  fallible write, a `witnessed` extern whose `Ok` witness is a record of
  (`name`, previous content)."

**Fit with the guarantees.** Unchanged. `witnessed` already registers the
inverse on `Ok` only, replays on abort, discharges on commit, and refuses a
host-handle witness (G8). Teardown parameter capture is rejected on purpose:
after a crash only the WAL survives, and closure-captured arguments are not in
it.

**Implementation.**
- `src/revl/lower.py`: the two hints (R0 at ~5340, scope at ~3473 and the
  "runs with no variables in scope" sibling at ~3481). Mirror in
  `selfhost/lower.rvl` (~15185 and the R0 site near ~15370); regenerate the
  gate crate (`tools/build_gate_crate.py`) and the js/wasm gates.
- `docs/syntax-2.0.md` §6.1 gains a subsection "a fallible, reversible host
  write is `witnessed`" with the example; `examples/` gains
  `witnessed_file.rvl` next to `durable_log.rvl`.
- Check that a `witnessed` call inside a provide-method body is admitted (it is:
  `backends/python/emit.py` ~4105 `transactional_method`); add that to the test.

**Tests.** `tests/test_3515_witnessed_hint.py`: (1) compile the issue's two
programs with `compile_files(..., sources=...)` and assert the refusal text
contains `witnessed` (fails today); (2) compile the example above on py and ts
(`compile_files` + emit) and, on py with cordis, boot under `revl act` without
`--commit`, call `files.drop`, and assert the file content is restored by the
abort (the "undo reverses nothing" half of the issue). The selfhost
differential test covers the hint parity.

**Open questions and risks.** None of substance. Whether to also let `undo`
name parameters is the only design fork; this plan says no and records why.

**Size.** S. No dependencies. Recommend closing #3515 as answered once the
hints and docs land.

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

Grammar, in `config_block` after the bound and before `=`... actually after the
default, so the field reads "type, bound, default, source":

```
configfield := IDENT ':' type [bound] ['=' literal] ['from' ('env' | 'arg') STRING]
bound       := ['not'] ('under' STRING | 'in' '[' (literal | range) (',' ...)* ']')
range       := INT '..' INT
```

`from`, `env`, `arg`, `not` are contextual in this slot only (like `under`), so
the lexer and the gate frontier tables are untouched. `from env` and `from arg`
are legal only in a `boot` component (same refusal shape as a bound outside
`boot`).

Semantics:
- The source is read at preflight, as text. `Str` takes the raw text; `Int`,
  `Float`, `Bool` are parsed from it (`"587"`, `"true"`); a parse failure is
  refused naming the field and the variable, never the text. An unset variable
  leaves the field at its default; unset and no default is "no missing value"
  (rule 3), naming the variable.
- A `Secret[T]` field read this way is marked secret exactly as from the file.
- Rule 1 per field: a field with `from env` that also appears in `--env FILE`
  (or in a `--config` table, already refused) is refused: "`smtp_port` is
  declared `from env "CLOUD_SMTP_PORT"` and also arrives through --env FILE".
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
  the bound dict), `config_block` (+ `from` clause). Mirror in
  `selfhost/parser.rvl`.
- `src/revl/lower.py` ~608: carry `source` into the IR field; `selfhost/lower.rvl`
  same; `schema/revl-interchange-v1.schema.json` gains the two keys.
- `src/revl/run.py`: new `_read_declared_sources(ir, environ, program_args) ->
  (values, problems)` beside `_load_env`; `_env_contract_problem` adds the
  per-field one-door check; `_contract_violations` learns `negated` and
  `range`; `_merge_env` merges file values and source values after the checks.
  `_print_plan` prints sources. Same helpers are called from
  `interop._run_serve` (and from `revl call`, below).
- `src/revl/mcp/session.py` `_enforce_environment_contract`: bounds only (it
  already calls `_contract_violations`).
- `src/revl/audit_diff.py` ~169: `source` column in the env table; ~532: the
  crossing row spelling becomes `env:<field>:<bound>:<source>` (additive;
  keep the old spelling when `source` is absent so existing audits are
  byte-identical).
- `grammar/revl.ebnf|.gbnf|.lark`, `docs/syntax-2.0.md` §6.2,
  `docs/environment-binding.md` (a fifth rule: "declared sources").
- Emitters: none. The field reaches the component as config exactly as today.

**Tests.** `tests/test_3506_config_from_env.py`, following
`tests/test_environment_binding_350.py` (pure frontend + `run` helpers, no
cordis): (1) a field `from env` set in `os.environ` boots with that value and
the IR carries `source` (fails today: parse error at `from`); (2) a wrongly
typed variable is refused naming field and variable, and the message does not
contain the value; (3) set in both the variable and `--env FILE` is refused;
(4) `not under` admits `"x"` and refuses `"revl-sp-admin-1"`; (5) `in
[1..65535]` admits 587 and refuses 70000; (6) `revl audit` JSON shows the
source. A `python -m revl run --once` subprocess test with `env=` for the
end-to-end door.

**Open questions and risks.** Refuse-on-two-doors versus precedence: refusing
is consistent with item 350 but makes "file for defaults, variables for
overrides" impossible; if that is wanted, the precedence should be declared in
source (`from env "X" else file`), not assumed. Whether `revl doctor` should
report unset required variables for a given composition belongs with #3443's
`revl doctor FILES`.

**Size.** M (two frontends, run preflight, audit, docs). No dependencies.

---

## #3438: a one-shot call with an exit status

**Problem.** Nothing boots, calls one operation with typed arguments, prints the
value as data, tears down and returns the outcome as the exit status. `revl
run` evaluates a Python expression at a prompt; `revl act` reads JSON lines and
exits 0 on `Err`.

**Surface.** A new command, shape 1 of the issue:

```
revl call FILES... key.method [ARG...] [--arg name=value]... [--env FILE] [--config FILE]
         [--backend py|ts|...] [--quiet] [--json]
```

- Positional arguments bind to the operation's declared parameters in order;
  `--arg name=value` binds by name. Each is parsed against the declared type:
  `Str` takes the text; `Int`, `Float`, `Bool`, `Opt[scalar]` are parsed;
  records, lists, maps and sum types are JSON. The whole argument vector is
  checked with `arg_check.args_error(ir, key, method, args)` before boot and a
  mismatch is refused with exit 2 naming the parameter.
- stdout carries exactly one line: the result rendered as canonical JSON
  (`http_face._encode_value` is the shared encoding; a `Unit` prints nothing).
  The lifecycle trace goes to stderr (`--quiet` silences it).
- Exit status: 0 for a plain value or `Ok`; 1 for `Err` (the `Err` payload is
  rendered on stderr, as text when it is a `Str`, as JSON otherwise); 1 for a
  refused admission, a failed boot, a FAILED component or a residue at
  teardown (the `_run_exit_code` rules of #3436); 2 for a usage or argument
  refusal before boot.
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
```

**Fit with the guarantees.** The call goes through the same admission, config
and environment preflight as `revl run`, the same `_Driver` activation and
LIFO teardown, and the same WAL options (`--wal`, `--record`), so an emission
in the called operation is recorded exactly as under the REPL. Nothing is
evaluated as host code: the REPL's `eval` path (`_Driver._eval`, ~2715) is not
used; the arguments are data.

**Implementation.**
- `src/revl/cli/parser.py`: `call` subparser sharing `run`'s preflight flags
  (factor the common `--config/--env/--wal/--record/--trace/--policy/--backend`
  additions into a helper used by `run`, `serve` and `call`).
- `src/revl/__main__.py` dispatch -> `src/revl/cli/call.py` `_run_call(args)`.
- `src/revl/run.py`: split `run_command` into `prepare_run(args) -> (ir,
  config, driver_factory)` and the existing tail, so `call` reuses the
  preflight. `_Driver.call_once(key, op, args) -> int`: `_emit_module`,
  `_load`, `resolve_key`, call, render, `_teardown`, exit code; the same shape
  as `withdraw_once`.
- `src/revl/mcp/arg_check.py`: a `parse_cli_args(declared_params, positional,
  named) -> list` helper that turns text into typed values from the declared
  types; `args_error` is then the check.
- Tiers: py in process first. For ts/rust/go/java/wasm the bridge seam already
  carries `{"key","method","args"}`; `call` on those tiers is a follow-up slice
  that sends one call over the seam after `--once`-style boot
  (`backends/python/bridge.py`). Until then a non-py `--backend` is refused
  with the tier named, the way `--providers` is.
- Docs: `docs/` a short `one-shot-call.md`, and the `run` help text points at
  `call`.

**Tests.** `tests/test_3438_call_once.py`, subprocess style like
`tests/test_3436_...`: (1) `Ok(3)` -> stdout `3`, exit 0; (2) `Err("no")` ->
stderr `no`, exit 1, stdout empty; (3) `start(5)` against `name: Str`... use an
`Int` parameter and pass `abc` -> exit 2, message names the parameter, no
"== load composition ==" on stderr (refused before boot); (4) `--quiet` leaves
stdout with exactly one line; (5) a failed boot exits 1 (reuses the #3436
fixture).

**Open questions and risks.** Whether `revl call` should accept a JSON object
for all arguments (`--args-json`) for scripts; cheap to add. Streaming the
operation's own output while it runs is preserved because the body prints to
stdout; `--quiet` must therefore only silence the lifecycle lines, not the
body's prints, which is why the value goes last.

**Size.** M. Depends on nothing; benefits from #3506's helpers for `--`.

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

**Surface, part 2 (routes beside a loop).** D2. No new syntax. After the
owner-thread change, two things are documented and tested:

- Calls on a served session interleave at `await` points. A long-running
  operation written as an `async` body that yields (py: `await
  asyncio.sleep(...)` between ticks; ts: a promise) lets `/health` answer while
  it runs.
- A sync body that loops forever still owns the loop. `revl serve` detects a
  routed call that has not returned within a configurable deadline and logs a
  named warning ("`poller.run` has held the session loop for 30 s; a routed
  session needs an `async` body or a timer"), rather than failing silently.

```revl sketch
service Poller { async emission[http] fn run() -> Unit }
component Tick provides poller: Poller {
  provide poller {
    async fn run() {
      // loop: await a sleep, emit a fetch, update state; routes answer between awaits
    }
  }
}
```

**Fit with the guarantees.** Part 1 is D1: typed, bounded, audited, one door
per field. Part 2 changes no effect semantics: the accumulator, approval gate
and WAL are per session and already serialise through the loop; what changes
is that two routed calls may be in flight on one loop, so every session-level
bookkeeping that assumed single flight (`cache pure` memo writes, the seam
cache entry, `served_surface_check` on live swap #3430) is reviewed for
reentrancy at await points. The `DispatchLock` stays for the operator
listener's `as_caller` binding (item 250), which swaps the session reference
and must not interleave.

**Implementation.**
- Part 1: `src/revl/cli/parser.py` `run`, `serve`, `call` take
  `argparse.REMAINDER` after `--`; `src/revl/run.py` `_read_declared_sources`
  (from #3506) parses the vector against the `from arg` fields; refusals as
  above. `audit_diff.py` source column shows `arg:--profile`.
- Part 2 (with #3444): `src/revl/mcp/http_face.py` `serve_http`: create the
  session loop on the main thread, `loop.run_forever()`; start the
  `ThreadingHTTPServer` in a daemon thread; handler `_respond` replaces `with
  server.dispatching(): ... dispatch_http(...)` by submitting
  `session.acall(key, op, args)` with `asyncio.run_coroutine_threadsafe` and
  waiting on the future. `src/revl/mcp/session.py`: an `async def acall(...)`
  twin of `call` that awaits the coroutine `_run` wraps today, and a
  `loop_owner_thread` attribute so `_run` refuses a `run_until_complete` from
  a non-owner thread with a named message instead of the "already running"
  crash. `src/revl/mcp/http_guard.py` `DispatchLock`: kept for the operator
  binding; the face no longer takes it per request. `interop._sigterm_unwinds`
  becomes `loop.add_signal_handler(SIGTERM, ...)`.
- `src/revl/mcp/http_face.py`: the slow-call warning (a loop watchdog task
  that reports an awaited call older than the deadline; `--slow-call-seconds`).
- Docs: `docs/mcp-http-transport.md` gains "concurrency and threads".

**Tests.** `tests/test_3767_program_args.py` (frontend + run helpers): `--
--profile prod` lands in `config.profile`; an unknown flag is refused; a
`Bool` bare flag. `tests/test_3767_routes_beside_loop.py` (cordis, py): a
served composition with an `async` operation that loops with `await
asyncio.sleep(0.05)` started by one request; a concurrent `GET /health`
answers within 1 s (fails today: the second request waits on the
`DispatchLock` until the first returns). A third test asserts the slow-call
warning for a sync body.

**Open questions and risks.** The REMAINDER split interacts with `revl run
FILES` taking `nargs="+"`: the first `--` ends files, so `revl run a.rvl --
--profile x` is unambiguous, but `revl run a.rvl --profile x` must be refused
as an unknown revl flag with a hint about `--`. Reentrancy review of the
session is the real risk of part 2; land it behind `--concurrent` first, flip
the default once the suite is green on the live-swap and approval tests.

**Size.** Part 1: S after #3506. Part 2: M, with #3444. Part 2 and #3444 and
#3540 point 6 are one slice; suggest tracking them under #3444 and leaving
#3767 for part 1 plus the documentation of part 2.

---

## #3444: the thread a host body runs on

**Problem.** Under `revl run` a body runs on the main thread; under `revl serve
--http` a routed call runs on an HTTP handler thread. Undocumented, not
requestable; toolkit loops that must own the main thread break under serve.

**Surface.** D2 makes the py tier uniform: activation and every call run on the
process main thread under `run`, `serve --http`, `serve --mcp`, `act`, `call`.
The documented table (new section in `docs/mcp-http-transport.md`, pinned by a
test):

| command | activation | call | tier |
|---|---|---|---|
| `revl run`, `revl call`, `revl act` | main thread | main thread | py |
| `revl serve --http` | main thread | main thread (handler threads marshal) | py |
| `revl serve --mcp` | main thread | main thread | py |
| any, `--backend ts` | the worker's single JS thread | same | ts |
| any, `--backend rust/go/java/wasm` | the tier process's main thread | same | bridge |

No component-level "owns the main thread" declaration in this slice: with one
owner thread there is nothing to arbitrate. What a toolkit needs beyond the
thread is the loop: a Tk `mainloop()` body would hold the session loop
forever, so the documented pattern is an `async` body that pumps the toolkit
(`root.update()` on a short `await asyncio.sleep`) or an activation that hands
the toolkit the running asyncio loop. If two components both need a pumped
toolkit, that is a product question, not a boot refusal.

**Fit with the guarantees.** None changed; it removes a difference between
commands that the effect model never knew about.

**Implementation.** The part 2 list under #3767: `http_face.serve_http`,
`Session.acall` and the owner-thread guard in `Session._run`,
`http_guard.DispatchLock` scope, `interop._sigterm_unwinds`. `mcp/composed.py`
`serve_composition` (the stdio MCP transport) already runs on the main thread;
add the same guard. Doc table.

**Tests.** `tests/test_3444_host_body_thread.py` (cordis, py): a body returning
`threading.current_thread() is threading.main_thread()`; three subprocess runs
(`run --once` with a call via `revl call`, `serve --http` with a routed GET,
`act`) all report `true`. The serve case fails today (`false`, Thread-N).

**Open questions and risks.** Hosts that embed a `Session` from their own
running loop (`_require_distinct_loop`, items 524/625) must keep working: the
owner thread is whoever created the session loop, which for an embedder is the
embedder's thread; the guard only refuses a different thread.

**Size.** M (shared with #3767 part 2).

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
   path) and replaces the `body` candidate.
2. Raw answer with the handler's content type: a new stdlib record
   `pub type RawResponse = { status: Int, status_text: Str, headers:
   List[Header], body: Bytes }` in `stdlib/http.rvl`; return kind
   `raw_response`: the face writes it byte for byte and honours the handler's
   `content-type` (and fixes the same drop for `Response`, which the stdlib
   doc already promises is handler-owned).
3. A streamed answer and a WebSocket are the same thing: a connection the
   handler accepts and the program then talks to through the `Wire` contract
   (`stdlib/wire.rvl`). Two new route kinds:

   ```revl
   use "stdlib/http.rvl" { Request, ApiError }
   use "stdlib/wire.rvl" { Wire }

   service VoiceApi {
     route post "/v1/audio/transcriptions"
     emission fn transcriptions(req: Request, audio: Bytes) -> RawResponse   // 1 + 2

     route stream post "/v1/audio/speech"                                     // text/event-stream
     emission fn speech(req: Request) -> Result[Unit, ApiError]

     route ws "/v1/audio/transcriptions/realtime"                            // 101 upgrade
     emission fn realtime(req: Request) -> Result[Unit, ApiError]
   }

   component Voice requires wire: Wire provides api: VoiceApi { ... }
   ```

   The operation decides (auth, settings, refusal with a status) and returns
   `Ok(Unit)` to accept. The face then either starts an SSE response
   (`200`, `content-type: text/event-stream`, chunked) or completes the
   RFC 6455 handshake (`101`), and hands the socket to the composition's
   `Wire` provider as a new line: the program sees `Opened` from `wire.take`,
   writes with `wire.say(line, text)` (one event or one text frame), ends with
   `wire.close`. For SSE the provider frames `say` as `data: ...\n\n` and
   `take` yields only `Opened`/`Shut`. Binary frames and binary SSE payloads
   stay base64 in `Str` in this slice (which is what the Python server the
   issue quotes does for audio).
   The provider is a new `stdlib/http_wire.rvl` row (py:
   `backends/python/revl_http_wire.py`, sharing the framing code of
   `revl_socket.py`; ts: `revl_http_wire_ts.ts`), `requires wire: Wire`
   exactly like `stdlib/socket.rvl`.
4. Dispatch: D2. The accepting operation returns at once, so a minutes-long
   connection never holds a dispatch; the program's own `take` loop is an
   `async` operation that yields.

**Fit with the guarantees.** The decision to accept is an ordinary routed
emission under the approval gate and the realm rules (#3121, #3211). Every
byte the program sends is a `wire.say` emission under the `wire.say` token;
`revl audit` shows the three Wire verbs on the HTTP provider as it does on the
socket provider. Request bytes are tainted input exactly as `Text` is
(`tests/test_route_input_taint_457.py` extends to `Bytes`). Streaming is
write-only after accept, so there is nothing new to undo.

**Implementation.**
- Frontend: `src/revl/parser.py` ~4824: `route stream <method> "<path>"` and
  `route ws "<path>"` (contextual `stream`, `ws`); `src/revl/lower.py`
  ~5085-5200: bind kind `raw` for a `Bytes` parameter (refuse two of them, and
  refuse `raw` on `get`/`head`), response kinds `raw_response`, `stream`,
  `ws` with the rule that `stream`/`ws` operations return `Result[Unit,
  ApiError]`; mirror in `selfhost/parser.rvl`, `selfhost/lower.rvl`; gates,
  grammar files, `schema/`.
- Stdlib: `stdlib/http.rvl` `RawResponse` + constructors; `stdlib/http_wire.rvl`
  provider.
- Face: `http_face.py` `_serve_route` (bind `raw`), `_build_request` (no
  change: `body` stays `Text` for compatibility; add `Request.content_type`
  helper in stdlib instead), `_encode_return` (`raw_response`, `stream`,
  `ws`), `_make_handler._write` (honour handler content type; a `stream` reply
  switches to chunked writes and returns the socket to the provider; a `ws`
  reply performs the handshake with the code already in `revl_socket.py`),
  `_frame_request` (allow a missing `Content-Length` for `ws`),
  `served_surface`/`export_openapi.py` (the OpenAPI export names bytes and
  event streams).
- Depends on D2 (#3444/#3767 part 2) for the long-lived connection and
  `take` loop, and on #3357's provider code (present on py and ts).

**Tests.** `tests/test_3540_route_bytes_stream_ws.py` using the
`HttpComposedServer` fixture style of `tests/test_serve_http_routes_457.py`
plus a real socket for the upgrade: (1) a POST with bytes `b"\xff\x00"`
reaches the handler intact and comes back in a `RawResponse` with the
handler's `content-type` (fails today: U+FFFD and `application/json`); (2)
`route stream` writes two `say` events before the first client read of the
second completes (chunks arrive separately); (3) `route ws` completes the
handshake, a text frame round-trips through `take`/`say`; (4) a `/health`
GET answers while a `ws` line is open.

**Open questions and risks.** Binary frames (`Bytes` on `say`) need a `Wire`
change (#3357's contract); keep text-only first. Whether `Request.body`
should become `Bytes` for everybody is a breaking change the issue does not
need. `BaseHTTPRequestHandler` is a thin server; a streamed route under load
may justify moving the face onto `asyncio.start_server`, which D2 makes
natural but is a bigger step.

**Size.** L. Depends on #3444 (D2) and #3357.

---

## #3511: `stdlib/shell.rvl`: argv, env, cwd, time bound, exit code, child handle

**Problem.** `sh(cmd: Str) -> Str` is one shell string in and text out: no
argv, no environment or working directory, no time bound, no exit code or
signal, no handle. A product's test runner and ops checks stay in Python.

**Surface.** An extension of `stdlib/shell.rvl` (the issue's correction):

```revl sketch
pub type Cmd = {
  argv: List[Str],          // never re-parsed by a shell
  cwd: Str,                 // "" means the process's
  env: Map[Str, Str],       // the child's whole environment; {} means empty
  inherit_env: Bool,        // true: `env` is layered over the parent's
  timeout_ms: Int,          // required: there is no "no bound"
  merge_err: Bool,          // true: stderr folded into `out`
}
pub type Ended = Exited(Int) | Signaled(Int) | TimedOut
pub type Run = { ended: Ended, out: Str, err: Str, ms: Int }

pub extern emission[proc.run] fn run(cmd: Cmd) -> Result[Run, Str]
pub extern emission[proc.run] fn run_all(cmds: List[Cmd], at_most: Int) -> List[Result[Run, Str]]

pub type Child = Opaque
pub extern acquire fn start(cmd: Cmd) -> Child undo reap(result)
pub extern pure fn reap(c: Child) -> Unit                       // TERM, grace, KILL; idempotent
pub type Sig = Term | Kill | Stop | Cont
pub extern emission[proc.signal] fn signal(c: Child, s: Sig) -> Bool
pub extern emission[proc.wait]   fn wait(c: Child, timeout_ms: Int) -> Opt[Run]
pub extern emission[proc.wait]   fn read_out(c: Child, most: Int) -> Str   // incremental capture
```

`sh` stays, and gains the token it lacks: `emission[proc.sh]`. `run_all`
returns results in the order asked; `at_most` bounds concurrency.

```revl sketch
let r = emit shell.run({ argv: ["pytest", "-q", path], cwd: root, env: {}, inherit_env: true,
                         timeout_ms: 600000, merge_err: true })
match r { Ok(run) => match run.ended { Exited(0) => ..., Exited(c) => ..., Signaled(s) => ..., TimedOut => ... },
          Err(why) => ... }
```

**Fit with the guarantees.** A command run is the widest effect a program has;
each verb is one capability token, so a policy can grant `proc.run` and deny
`proc.signal`, and `revl audit` shows which extern crosses under which. The
child is an `acquire` with a real inverse (`reap`), so an interrupted run
(teardown, abort, E-stop) terminates children LIFO; `run`'s required bound
guarantees the emission returns. Naming *which* commands a grant covers is
attenuation (`docs/capability-attenuation.md`): propose `emission[proc.run]`
plus a boot-contract bound on the program's own command list (`in [...]`) as
the honest first step, and record "a capability token that names argv[0]" as
the open design question; it should not be invented here.

**Implementation.**
- `stdlib/shell.rvl`: the declarations above with `@py` and `@ts` bodies.
- py: `backends/python/revl_shell_host.py` gains `run_argv(cmd) -> dict`,
  `run_all(cmds, at_most)` (a small thread pool, ordered results),
  `start(cmd)`, `reap(child)`, `signal(child, sig)`, `wait(child, ms)`,
  `read_out(child, most)`; all on `subprocess.Popen`, `timeout` via
  `communicate(timeout=)`, signal/exit discrimination from `returncode < 0`.
  `run_opaque` unchanged.
- ts: `backends/typescript/revl_shell_host_ts.ts` through the `= @ts ref` door
  (the one `classify` uses), on `node:child_process` (`spawnSync` with
  `timeout`, `spawn` for the handle). Replace the `globalThis.__revlShell`
  seam for `sh` while there.
- Other tiers: the stdlib module compiles only where bodies exist; rust/go/java
  bodies are a later slice (the extern shape is tier-neutral).
- `docs/stdlib-shell.md` (new) with the capability table; CHANGELOG.

**Tests.** `tests/test_3511_shell_run.py` (py; ts under the existing ts
runner when available), following `tests/test_shell_witnessed.py`: (1)
`run(["sh","-c","echo hi; exit 3"])` -> `Exited(3)`, `out == "hi\n"`; (2)
`run(["sleep","5"])` with `timeout_ms: 200` -> `TimedOut` within 1 s and no
child left (`ps` check by pid from the host side); (3) `run_all` of three
commands returns in the asked order with `at_most: 2`; (4) `start` + abort
of the session reaps the child; (5) `revl audit` lists `run [proc.run]`. All
fail today at compile time (undeclared names).

**Open questions and risks.** Capture as `Str` loses bytes; add `out_bytes:
Bytes` later or when #3540 lands `Bytes` on the stdlib surface. A `Map[Str,
Str]` literal for `env` relies on the Map literal being available on both
tiers (it is used by `json_stringify` tests). Process listing and socket
inspection (case 2 of the issue) stay host code, as the issue allows.

**Size.** M. No dependencies.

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
  needs { py: ["faster_whisper >= 1.0"], ts: ["whisper-node"] }
  = @py { from faster_whisper import WhisperModel; ... }
  = @ts { ... }
```

A component may carry the same clause for its own bodies. IR: `needs:
{"py": [{"name": "faster_whisper", "spec": ">= 1.0"}], "ts": [...]}`.

- `revl doctor FILES...` (new optional positional) resolves every `needs` of
  the tiers it would run, with `importlib.metadata`/`find_spec` for py and
  `require.resolve` for ts, reporting each as a `Check` row.
- `revl run/serve/call` refuse before boot when a package is missing on the
  selected tier: "`transcribe` needs `faster_whisper >= 1.0` on py: not
  installed (found none)". `revl audit` lists needs per extern.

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
needs rows; `docs/syntax-2.0.md` §6. Emitters: none (the clause emits
nothing).

**Tests.** `tests/test_3443_needs.py`: (1) an extern with `needs { py:
["no_such_pkg_3443"] }`: `python -m revl run --once` exits 1 before "== load
composition ==" and names the package and the extern (fails today: parse
error at `needs`); (2) `needs { py: ["json"] }` boots; (3) `revl doctor
app.rvl --json` has a failing check naming the package; (4) selfhost parity.

**Open questions and risks.** Version specs: accept PEP 440 for py and semver
ranges for ts as opaque strings checked by the tier's own resolver. Whether
`needs` on a stdlib module (`stdlib/shell.rvl` needing nothing beyond the
standard library) should be declared `needs {}` to mean "checked, none".

**Size.** Slice 1: S to M. Slice 2: L, separate design. No dependencies.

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
  let v = match json_try_parse(text) { Ok(v) => v, Err(e) => return Err({ path: "$", expected: "json", found: e }) }
  return decode Assessment from v
}

fn write(a: Assessment) -> Str { return json_stringify(encode a) }
```

- `decode T from <expr: Any>` -> `Result[T, DecodeError]`, `DecodeError = {
  path: Str, expected: Str, found: Str }` (declared in `stdlib/json.rvl`).
  Records are closed (an extra member is `Err` at its path). Sum types use the
  `{ "tag": ..., "value": ... }` shape the `validated` boundary already uses,
  a nullary case as `{ "tag": "Accept" }`. `Opt[T]` accepts absent or `null`.
  `Map[Str, V]` is an object; `Map[K, V]` with another key type is a list of
  `[k, v]` pairs. `Bytes` is base64 (as `type_schema` says).
- `encode <expr: T>` -> `Any`, the exact inverse, so `decode T from (encode x)
  == Ok(x)` for every value of `T`. `json_stringify` then handles any encoded
  value on every tier (the union refusal and the Map loss go away because the
  program passes a plain `Any`, not a native ADT).

**Fit with the guarantees.** Pure: a decoder crosses nothing. It reuses
`type_schema.json_schema_for(T, types, validated=True)` at lowering, so the
closed shape is the one `validated` enforces (#3196), and the IR carries the
schema and the type so every emitter can check without reimplementing the
type walk. Secrets: a `Secret[T]` member is refused in `decode`/`encode`
(a confidential value must not be re-materialised from or into plain JSON).

**Implementation.**
- Frontend: `src/revl/parser.py` expression forms `decode T from e` and
  `encode e` (contextual `decode`/`encode`/`from`); `src/revl/lower.py`
  expression nodes `{"kind": "decode", "type": T, "schema": ..., "value": e}`
  and `{"kind": "encode", "type": T, "value": e}` (the static type of `e` is
  known to the checker); refusal for an unexpressible `T` (reuse the
  expressibility gate of `_validated_response_ir`). Mirror in
  `selfhost/parser.rvl` and `selfhost/lower.rvl`; gates; grammar; `schema/`;
  `docs/syntax-2.0.md` and `docs/stdlib-json.md`.
- py: `backends/python/runtime.py` `decode_value(value, schema, type_name,
  constructors) -> Ok|Err` built on `_json_schema_error` and the constructor
  mapping `validate_response` already uses; `encode_value(value, type_name)`
  walking records/cases/Maps/Opt/Bytes; `backends/python/emit.py` emits the
  two calls (a `_runtime_ref`, like `validate_response`).
- ts: `backends/typescript/runtime.ts` the same two functions (the ts tier
  has no `validate_response` today, so this is the first JSON schema check
  there; keep it to the subset `json_schema_for` emits: object/array/string/
  integer/number/boolean/null, `const`, `oneOf`, `additionalProperties`).
- rust/go/java/wasm: emit a refusal "decode is not available on <tier> yet"
  (named, like other tier refusals) in the first slice; follow with the
  runtime pieces.
- `selfhost/emit_py.rvl`, `selfhost/emit_ts.rvl` mirror the emission for the
  differential oracle.

**Tests.** `tests/test_3611_json_decode.py`: (1) a well-formed object decodes
to the record (fails today: parse error at `decode`); (2) a missing member
yields `Err` with `path == "$.score"` and `expected == "Int"`; (3) an extra
member is `Err` at `$.extra`; (4) a wrong case tag names the type; (5) a
property-style round trip over a record containing a union, a `Map[Str,
Int]`, an `Opt` and a `List` on py and on ts (`encode` then `json_stringify`
then `json_parse` then `decode`); (6) the selfhost differential test.

**Open questions and risks.** Whether `decode` should also accept `Str` and
parse (one call instead of two); keep it on `Any` so the parse error stays the
parser's. Sum-type wire shape: `{tag, value}` is already what the model
boundary uses, so a product can share fixtures between the two.

**Size.** M to L (two frontends, two runtimes, four tier refusals). No
dependencies.

---

## Suggested landing order

1. #3515 hints and docs (S). Independent; closes an issue without new surface.
2. #3506 `from env`, `not`, ranges (M). Establishes the declared-source model.
3. #3438 `revl call` (M). Independent; the py tier first.
4. #3767 part 1 `from arg` (S). On top of #3506's helpers.
5. #3444 owner thread and marshalled calls (M). The session change behind a
   flag, then default. Carries #3767 part 2 and #3540 point 6.
6. #3511 `stdlib/shell.rvl` extension (M). Independent; decide the capability
   naming question before starting.
7. #3611 `decode`/`encode` (M-L). Independent.
8. #3443 slice 1 `needs` + `revl doctor FILES` (S-M). Independent; slice 2 is
   its own design.
9. #3540 bytes, `RawResponse`, `route stream`, `route ws` (L). After 5, on
   #3357's provider.

Merges and closures to propose: #3515 is answered by `witnessed` once the
hints land (close). #3767 part 2 is the same slice as #3444 and #3540 point 6;
track the concurrency work under #3444 and keep #3767 for the flags. #3438's
"wrongly typed argument refused before boot" is `arg_check.args_error`,
already the MCP seam's check, so the acceptance test is cheap.
