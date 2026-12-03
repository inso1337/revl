# Review: docs/design/dx/2-language-surface.md

Read against origin/main f529585c2 plus the design commits (98554738e). Paths are relative to the repo root.

Verdict: fix first. The plan is sound in shape, but two slices would break valid programs or the self-host build as written, and one wrapper is missing.

## Findings, most severe first

### 1. #3448: the host-handle exemption uses the wrong test on the component path (high)
Claim: the refusal fires when "receiver root a name whose `scope` entry is not `"host"`", in both `_lower_pure_stmt` and the component variant (:11664).
Evidence: only the fn path marks host lets with `scope[name] = "host"` (src/revl/lower.py:7319, read by `_is_host_valued` at :505). In component bodies `scope` maps names to mangled names (`"name": scope[stmt.name]` at :11663), and host handles live in `env.host_handles` (added at :15432; consulted at :11271 as `scope[root] in env.host_handles`). `_BUILTIN_METHODS` contains `set`, `remove`, `has`, `keys`, `size`, `lookup` (:362-363), and `remove` is a sanctioned overlap with host verbs (src/revl/typecheck.py:2096). So `m.remove(k)` as a statement on `let m = effect Map.new() undo m.drop()` would be refused as a dropped value. Test (3) uses `m.put`, which is not in `_BUILTIN_METHODS`, so it cannot catch this.
Fix: on the component path exempt `scope[root] in env.host_handles` (the existing #1968 predicate); add a test with `m.remove(k)` and `m.set(k, v)` on a host Map that must still compile.

### 2. #3434: an unconditional refusal breaks in-tree revl source, including the self-host (high)
Claim: "Migration: an existing `"a\nb"` ... becomes `"a\\nb"`", with no in-tree count.
Evidence: plain strings containing `\n`, `\t` or `\r` on non-comment lines: selfhost 38, stdlib 6, examples 1, tests 2 (`grep -rnE` over `*.rvl`). Some are inside host blocks (stdlib/json.rvl:271, selfhost/emit_go.rvl:139) and may not reach `_lex_string`, but selfhost/checker.rvl:4170 is revl code: `return c == " " || c == "\t" || c == "\n" || c == "\r"`. Today that compares against two-character strings and never matches (a latent self-host bug); the refusal stops the self-host from compiling, and fixing it changes the differential oracle's behaviour.
Fix: before the lexer change, run the new rule over selfhost/, stdlib/, examples/ and the embedded sources in tests/, and list every site with its intended meaning. Fix selfhost/checker.rvl:4170 to `str_tab()`/`str_newline()`/`str_char(13)` as its own commit with a test. Confirm whether host-block bodies go through `_lex_string`. Raise the size from S to M.

### 3. #3498: `AdmitResult` is missing from the wrapper list, and a test targets the wrong type (medium)
Claim: the wrappers are `Verdict`, `GateError`, `ProposeResult` and `AdmitVerdict`; "`Gate.admit` ... returns a `Verdict` whose `as_dict()["plain"]`".
Evidence: `Gate.admit` returns `AdmitResult` (src/revl/gate.py:885-906, class at :500 with `__slots__` at :506), built from `verdict.code`/`verdict.message` only (:905). The module-level `admit()` (:258) is the one that returns a `Verdict`. Also, "ProposeResult has none (:522)" reads as session.py; it is src/revl/gate.py:522.
Fix: add `AdmitResult` (slot, `as_dict`, the copy at :905) and test both `gate.admit()` -> `Verdict` and `Gate.admit()` -> `AdmitResult`.

### 4. #3498: the rust parity change is unneeded, and as worded it risks the byte-equality contract (medium)
Claim: emit `plain` only when non-empty and add `plain: Option<String>` to the rust `Verdict` so the two stay byte-equal.
Evidence: `to_json()` is hand-built with exactly `verdict, admitted, code, message` (src/revl/gate.py:154-172) and is separate from `as_dict()`. Once the raise sites carry `plain`, a py refusal would have it and the native gate (selfhost compile, `from_native` "TAG|message") would not, so putting `plain` into `to_json` breaks parity on the shared `refused` arm for the same input.
Fix: put `plain` in `as_dict()` only, state that `to_json()` is unchanged, and drop the crates/revl-gate change.

### 5. #3498: several listed raise sites have no `code=`, and the generalised test requires one (medium)
Evidence: `_confine_use` (src/revl/compiler.py:681-697) passes `category="admission"` with no `code`; so do both mcp/server.py refusals (:1009, :1019). The plan says the generalised `_raise_sites()` demands "a literal `code=`", and D3.4 says every refusal has a code, but the per-site bullets do not say which code each gets.
Fix: name the code per site (for example `G2` for the placeholder and module-key cases; a new `CONFINEMENT` row in `OTHER_CODES` for `_confine_use` if no guarantee fits), with explain entries.

### 6. #3494 / #3453: the landing order breaks the D2 test (medium)
Claim: #3494 (step 6) ships `_NEAR_NAMES` with rows pointing at `result_unwrap_or` from stdlib/result.rvl, and its test checks that every target is a real builtin, a `_STDLIB_FREE_FNS` entry or `try`. #3453 (step 8) creates result.rvl. Also `upper`/`lower` exist in stdlib/str.rvl (:259, :275) but are not in `_STDLIB_FREE_FNS["stdlib/str.rvl"]` (src/revl/lower.py:298-300), so those rows fail the same check.
Fix: the Result rows (and the `match`/`search`/`replace` rows for #3451) ride with their own slices; add `upper`/`lower` to the table in #3494.

### 7. #3494: D2 rows for names that are already builtins never fire (low)
Evidence: `size`, `has`, `keys`, `remove`, `set` are in `_BUILTIN_METHODS` (:362-363), and both component refusal sites return early when `method in _BUILTIN_METHODS` (:18286). A `len`/`size`/`count` row cannot be reached for `size`. Also the cited function names are wrong: it is `_refuse_value_method` (:18273), not `_refuse_unknown_value_method` at :18292.
Fix: drop `size` from that row (or route Str/List `size` through the typecheck refusal) and correct the names.

### 8. D1: the rule's premise is false for `push`, `trim` and `codepoint_at` (low, but it is the text that ships)
Evidence: rule 1 lists `push` as having "the same meaning" as TypeScript. TS `push` mutates and returns the new length; revl's returns a new list, which is the whole of #3448. `trim` is in TS's `String.prototype` but is listed under rule 2 as "revl adds". TS has `codePointAt`, while revl spells it `codepoint_at` (code-point index, not UTF-16). `indexOf`, `slice` and `length` also count code points, not UTF-16 units.
Fix: reword to "same name, revl's code-point and value semantics", name `push` as the deliberate value-semantics exception (with a pointer to #3448), move `trim` to rule 1, and record `codepoint_at` as a pinned exception in the allowlist test.

### 9. #3451: the Pike VM has tier performance traps the "few million steps, fine" estimate misses (medium)
Evidence: on rust, `codepoint_at(i)` lowers to `chars().nth(i)`, which is O(i) (backends/rust/emit.py:946-956). The `&[char]` view that makes it O(1) is threaded only from a `pub` entry to non-pub helpers through `Str` parameters, and is banned where a call site would have to materialise it. A VM that keeps the input in a state record, or `regex_find_all` calling the `pub` `regex_find_from` per match, goes O(n^2) or O(matches * n) on a 64 KB page. `push` is persistent (`x + [v]` on py, `[...x, v]` on ts), so building a thread list, a per-step visited set and per-thread capture slots by `push` costs O(threads^2 + prog) per input character, not O(prog).
Fix: specify the data layout. The input goes as a `Str` parameter to non-pub helpers only; `find_all` loops in a non-pub helper; the visited set is a persistent `Map[Int, Bool]` or a generation-stamped list rebuilt once per step; captures are shared and copied only on `save`. Add a timed test on a 64 KB input under `run_rust` and `run_py` with a budget, before calling it linear.

### 10. #3434: the template premise is wrong (low)
Claim: "#3503 gave templates the same two escapes, so `` `a\nb` `` has the same trap".
Evidence: docs/strings.md:218-221 says the opposite: a template has no escape processing at all, not even `\\`.
Fix: restate it. A template's `\n` is also verbatim, so the same trap exists there, and the escape a template offers is a real line break. Keep it as a follow-up.

### 11. #3434: "the compiler has no warning channel" is overstated (low)
Evidence: `classify` emits `"severity": "error"` (src/revl/diagnostics.py:682), but the holes report already ships a non-fatal record with `"ok": True` and `"severity": "obligation"` (:772-784). The issue also allows "a refusal under a profile".
Fix: say why an obligation-style lint was rejected. Or, given finding 2, consider refusing under the untrusted-author profile first and everywhere once the tree is migrated.

### 12. #3439: wrong lowering site and a duplicated derivation (low)
Evidence: `LetEffect` is at src/revl/parser.py:311, not the ":1905 region". The component `LetEffect` lowering does not record `scope[bind] = "host"`; it computes `acquired_type` (src/revl/lower.py:15400-15433, `Map` -> `Map[Any, Any]`, other host families -> the family, plus `infer_ir` for spawn and extern returns).
Fix: compare `declared` with `parse_type(acquired_type)[0]` there instead of re-deriving from the acquisition head. That also covers `Frame`/`Job`/extern heads for free.

### 13. #3453: minor accuracy (low)
`list_reverse` uses the explicit form `list_reverse[T](...)` (stdlib/list.rvl:128), not the implicit one. Implicit generics are documented (docs/generics.md:6-17), so the design holds, but cite the right example. `try` is refused in provide methods and component bodies (docs/syntax-2.0.md:347-349), so closing the "early return" half holds for fn bodies only; say so when closing. The acceptance requires "on every tier", but the test lists py/ts/rust plus go/java "where installed", and wasm is not named.
Fix: run the first-order helpers on wasm too (they carry no function values), or state the gap.

### 14. #3514: the line numbers drifted (low)
The capture line is :3253, and it is `arm_scope[cap] = "host" if scope.get(cap) == "host" else False`. The `CAPTURED` sentinel must replace only the `False` branch and keep the `"host"` one.

## Verified as claimed
- src/revl/realm_placeholders.py:97/:119, src/revl/holes.py:84, compiler `_confine_use`, src/revl/mcp/server.py:1014/:1024 and the taint.py sites all lack `plain=`. `_plain_field` is at src/revl/mcp/server.py:1303.
- There are ten `raise GateError(str(error))` sites at the listed gate.py lines, and `_verdict_from_error` (:214) drops `plain`.
- `RevlError.plain` exists (src/revl/errors.py:44, :90), and `classify` copies it (src/revl/diagnostics.py:693-695).
- `SYNTAX` appears only in `_PATTERNS` (src/revl/diagnostics.py:658-659), not in `OTHER_CODES`.
- `_BUILTIN_METHODS["indexOf"] = 1` (src/revl/lower.py:328) and `_BUILTIN_SIG["indexOf"]` (src/revl/typecheck.py:1827).
- The six emitters' cited indexOf lines exist. There are more indexOf sites than listed (python :1951; ts :3880, :4878-4884, :5160, :5224, :5395; go :8541, :12297; java :2178, :3921, :7182; rust :933, :4800, :7152, :8213, :8458; wasm :2997-3002, :4846-4937, :5342, :7049-7081), so grep each emitter rather than trusting the list.
- docs/guide-ai-agents.md:83-86 matches docs/strings.md:177-178 on the two escapes.
- `try e` (#1900) is in docs/syntax-2.0.md §3.6 and lowered by `_lower_try_let` (src/revl/lower.py:7242).

## Verdict per issue
- #3498: needs changes (findings 3, 4, 5)
- #3448: needs changes (finding 1)
- #3434: needs changes (findings 2, 10, 11)
- #3514: sound (finding 14 is a line fix)
- #3439: needs changes, minor (finding 12)
- #3494: needs changes (findings 6, 7, 8)
- #3512: sound (widen the emitter site list)
- #3453: sound with notes (finding 13)
- #3451: needs changes (finding 9)
