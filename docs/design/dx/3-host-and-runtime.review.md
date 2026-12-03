# Review: docs/design/dx/3-host-and-runtime.md

Read against origin/main f529585c2 plus the design commits. Read-only.

Verdict: fix first. The D2 concurrency plan (#3444, #3767 part 2, #3540 point 6) is unsound as written. Two stdlib sketches (#3511, #3515) misstate effects.

## Load-bearing claims checked

- #3515 shape exists: yes, and it already ships. `stdlib/fs.rvl:349` `pub extern witnessed[fs] fn write(...) -> Result[WriteWitness, FsError] undo restore(result)` and `:401` `rm ... undo unrm(result)`. Fixture `tests/fixtures/effect_statement_rules/ok_witnessed_effect_in_method.rvl` admits a witnessed effect in a provide method.
- #3444: confirmed. `src/revl/mcp/session.py:1847-1869` `_run` calls `self._loop.run_until_complete(coro)`. `DispatchLock` is at `src/revl/mcp/http_guard.py:322`, taken by `src/revl/mcp/http_face.py:1347` `with server.dispatching()`.
- #3611: `type_schema.json_schema_for` at `src/revl/type_schema.py:68`. Records are closed (`additionalProperties: False`, `:151`). #3196 is CLOSED.
- #3435 and #3436 are CLOSED, and both test files exist.
- #3506: confirmed. `_config_bound` accepts only `under "<p>"` or `in [lit, ...]`. `1..65535` lexes as int, `.`, `.`, int (`src/revl/lexer.py` ~614 only opens a fraction when a digit follows the dot), so no lexer change is needed. `not` and `from` are not keywords.
- #3540 content-type drop: confirmed at `src/revl/mcp/http_face.py:1291` (`if name and name.lower() != "content-type"`).
- Side note: #3357 is still OPEN, although `stdlib/wire.rvl`, `stdlib/socket.rvl` and both providers are on main.

## Findings, most severe first

### 1. #3444 / #3767 part 2 / #3540: dropping the per-request lock breaks three session invariants (high)

Claim: calls can interleave at `await` points on one owner loop, and `DispatchLock` stays only for the operator `as_caller` binding.

Evidence:
- (a) The face itself uses that binding. `src/revl/mcp/http_face.py:475-490` `dispatching()` calls `self._binding.as_caller(self._app_caller, ...)` when an operator listener is attached. `src/revl/mcp/http_transport.py:216-219` `_apply` writes `session.operator`, `session.operator_registry` and `session.operator_bound_by` as plain session attributes. Once two calls interleave, an app request can run under the operator's identity, or the reverse. That is a privilege leak through the approval gate (item 250).
- (b) There is one accumulator per session. `src/revl/mcp/session.py:11360` keeps "every effect step in order". `:11389` unwinds "to step `to`". If two in-flight calls interleave their steps, aborting or stepping back one of them undoes the other's effects, and LIFO order mixes the two. The doc says the accumulator "already serialise[s] through the loop". That is exactly the hazard, not a safeguard.
- (c) The plan never mentions the process session turn (#3380, `src/revl/mcp/session.py:55-70`, `_SessionTurn` at `:91`). Every loop drive takes `_TURN_LOCK`, and re-entry from inside a running loop is refused. With `loop.run_forever()`, either the main thread holds the turn forever (other threads get `SESSION_BUSY` after 30 s) or `acall` skips the turn, which the comment says still guards the per-process live-instance registry, clock and frame table. The proposed `loop_owner_thread` guard duplicates `_SessionTurn`.
- (d) Emitted py code awaits inside the runtime, so even sync bodies interleave. The exposure is not limited to `async` user bodies.

Fix: split the work. #3444 becomes "owner thread + single flight": keep one call at a time with an `asyncio.Lock` on the owner loop, keep the turn semantics, and the thread table and test still pass. Concurrent calls (#3767 part 2, #3540 point 6) need their own design first: a per-call transaction scope in the accumulator, a contextvar caller binding instead of session attributes, and a decision on the turn. Re-size #3444 to M-L and the concurrency work to L.

### 2. #3511: `start` escapes capability gating (high)

Claim: "each verb is one capability token".

Evidence: `pub extern acquire fn start(cmd: Cmd) -> Child` carries no token, and `stdlib/socket.rvl:21` says "`acquire` takes no capability scope". So a policy that grants no `proc.*` token still lets a program spawn any argv through `start`, and `revl audit` shows no crossing for it.

Fix: put a token on process creation. Options: an `emission[proc.start]` that returns a launch ticket the acquire consumes, or a provider row whose allowed argv set is boot config (the `SocketWire` pattern). Do not ship `start` uncapped.

### 3. #3511 and #3515: inverses declared `extern pure` while they mutate the host (high)

Evidence: the #3515 sketch has `extern pure fn restore(w)` writing a file, and #3511 has `extern pure fn reap(c)` killing a process. `stdlib/fs.rvl:241-252` explains why fs inverses are `acquire ... undo settled()` instead: "A `pure` spelling would be a false statement of effect ... a plain `fn` could unlink or rename a confined file with no effect-gate crossing at all."

Fix: declare both as `extern acquire fn ... -> Unit undo settled()`, as `stdlib/fs.rvl:267` and `:301` already do. Say so in the new hint text.

### 4. #3515: the answer already ships in stdlib (medium)

Evidence: `stdlib/fs.rvl:349` `write` and `:401` `rm` are witnessed fallible writes with preimage restore. The doc never mentions them.

Fix: point the R0 and undo-scope hints at `stdlib/fs.rvl` `write`/`rm` as the worked example. Drop `examples/witnessed_file.rvl`, or make it a `use "stdlib/fs.rvl"` example. Base test (2) on `fs.write` under `revl act` without `--commit`.

### 5. #3611: `decode`/`encode` disagree with the boundary schema (medium)

Claim: reusing `json_schema_for` means decode "cannot disagree with the `validated` boundary", and the round trip holds "for every value of T".

Evidence:
- (a) Opt members: the doc lets `Opt[T]` be absent or `null`, but the record schema lists every field in `required` (`type_schema.py` ~146, `sorted(fields)`). The boundary refuses an absent Opt member; decode would accept it.
- (b) Non-Str map keys: the doc encodes `Map[K, V]` with `K != Str` as a list of pairs. `fully_expressible` refuses that case (docstring ~209), and `json_schema_for` renders every Map as an object (`:123`).
- (c) Result: an untagged `Result` is refused by the same gate (~201), and cyclic types are refused too. So "every value of T" is false.

Fix: pick one rule. Either Opt members are required-but-nullable (the boundary's rule), or change the boundary as well. Refuse a non-Str map key and `Result` exactly as the gate does, or define a tagged rendering in `type_schema` used by both doors. State the recursive-type refusal.

### 6. #3438: an unknown operation is not refused before boot, and the effect door is unstated (medium)

Evidence: `src/revl/mcp/arg_check.py:61-66` returns `None` when `declared_params` is `None`. A typo'd `key.method` passes the "before boot" check.

Fix:
- Resolve `key.method` against the IR first, and exit 2 naming the operation.
- State that `revl call`, like `revl run`, is an operator door with no approval gate that keeps its effects. Otherwise offer `--gate` reusing `revl act`'s gate and commit or abort.
- Refuse `Secret[...]` parameters on argv: they are visible in `ps`.

### 7. #3767 / #3506: Secret fields from argv, and the one-door rule (medium)

Evidence: `from arg` is allowed for any field type, and argv is world-readable. Secrets already have a door, `REVL_SECRET_<NAME>` (`run._resolve_secrets`), which the one-door rule does not mention.

Fix: refuse `Secret[T] from arg` at compile time. Make the per-field one-door check cover `REVL_SECRET_<NAME>` as a third source.

### 8. #3540: connections escape teardown and undo (medium)

Evidence: the doc says the provider is "`requires wire: Wire` exactly like `stdlib/socket.rvl`", but `stdlib/socket.rvl:139` `SocketWire` *provides* `Wire`. There, the socket is owned by `socket_listen ... undo socket_shut` (`:146`). The doc gives the face-accepted lines no owning `acquire`, so teardown, abort and E-stop never close them. "nothing new to undo" also ignores that the accept is an emission: under `revl act` without `--commit`, or after an abort, the connection keeps streaming. The program also cannot tie an `Opened` line to the request that was accepted: a `Knock` carries only `who` (`stdlib/wire.rvl:52`). Multipart (the issue's case 1) is not addressed.

Fix:
- The `http_wire` row provides `Wire` and owns a line table through an `acquire` whose undo closes every line (1001) and detaches from the face.
- Refuse a `stream` or `ws` route when no such row is composed.
- Pass the line id to the accepting operation, or carry a request id on `Opened`.
- Close the line when the accepting call is aborted.
- Say whether multipart parsing is left to the program (in revl, over `Bytes`) or gets a stdlib helper.

### 9. #3511: `undo reap(result)` does not guarantee reaping (medium)

Evidence: `reap` signals only the child pid, so the grandchildren of `["sh","-c",...]` survive. `communicate(timeout=)` raises without killing the child. An `acquire` is not in the WAL, so a crashed or SIGKILLed revl leaves its children running and `revl recover` cannot find them. Stdin is not closed by default, though the issue asks for that and Popen inherits stdin. A started child that nobody reads blocks on a full pipe. Test (2) uses `sleep` directly, so it cannot catch the process-group case.

Fix: `start_new_session=True` and `killpg` in `run` and `reap`, kill on timeout, `stdin=DEVNULL` by default, background drain threads for `start`, and a test with `sh -c "sleep 30 & wait"`. Document the crash residue (or record pgids in the WAL).

### 10. #3511: retokenising `sh` is a policy break (low)

Evidence: adding `emission[proc.sh]` to an existing extern changes its audit row and its grants.

Fix: note it in the CHANGELOG and the audit-diff, and add a migration line.

### 11. #3444: acceptance item 2 is declined without an owner decision (low)

Evidence: the issue asks for a component to declare that it owns the main thread, and for a boot refusal when two components ask. The design declines both. A macOS Tk `mainloop()` cannot run as-is under the owner loop.

Fix: mark this as a scope change that needs owner sign-off. Keep the issue open for item 2, or record why it is closed.

### 12. #3443: distribution name versus import name (low)

Evidence: `"faster_whisper >= 1.0"` needs the distribution `faster-whisper` for `importlib.metadata.version`, but the module `faster_whisper` for `find_spec`. Test (2) uses `json`, which is a module, not a distribution, so a version check there would fail.

Fix: specify `{dist, module, spec}`, or check versions only when a spec is given and say which name is meant.

### 13. Text (low)

- #3506 Surface: "after the bound and before `=`... actually after the default" is a draft leftover; state the order once.
- #3438 Tests (3): "`start(5)` against `name: Str`... use an `Int`" is a draft leftover; rewrite.

## Order and sizes

Steps 1-4 and 6-8 are fine. Step 5 should land as single flight only (finding 1), sized M-L. The concurrency slice goes before #3540 as its own L design. #3540 stays L, and depends on that slice, not on #3444 alone.

## Verdict per issue

- #3515: needs changes (point at fs.rvl, fix the pure inverse)
- #3506: sound, with the Secret and REVL_SECRET one-door additions
- #3438: needs changes (unknown op before boot, gate statement, secrets on argv)
- #3767: part 1 needs changes (no Secret from arg); part 2 wrong as written
- #3444: needs changes (single flight, #3380 turn, item 2 scope)
- #3540: needs changes (teardown ownership, provides not requires, line correlation, depends on the concurrency design)
- #3511: needs changes (start uncapped, pure reap, process groups)
- #3443: sound, with the dist/module naming fix
- #3611: needs changes (Opt, Map keys, Result agreement with the boundary)
