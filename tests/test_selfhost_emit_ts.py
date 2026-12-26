"""The self-hosted cordis-v4 (TypeScript) EMITTER (selfhost/emit_ts.rvl, roadmap
item 190 — Path B): compiled by revl, emitted through the python backend,
executed, and cross-checked BYTE-FOR-BYTE against the reference emitter
(backends/typescript/emit.py's ``emit``) over a corpus of interchange-IR
documents.

This is the TypeScript instance of the self-host emit oracle — the exact shape of
tests/test_selfhost_emit_py.py. Two independent implementations of one lowering
(the reference backend and its revl port) are forced to agree, and the agreement
is the strongest kind an emitter can be held to: the emitted TypeScript source
must be identical to the last byte. The reference defines the byte contract for
admitted corpus inputs; deferred shapes are audited separately rather than waived.

Navigation reads the IR in PURE revl through stdlib/value.rvl's ``value_*`` (item
180). Only host FORMATTING stays ``@py``: ``json_dumps`` (the reference renders
string/number literals with ``json.dumps``), ``template_text`` (the
template-literal escaper), ``newline``, and ``py_rstrip``/``py_strip``.

Covered subset (what emits byte-identical) — the v3 FUNCTION-ONLY document:
  * module scaffold — the two generated-header comments, the
    ``import type { Context }`` line + ``import { host } from '../runtime.ts'``;
  * the conditional helper preludes (``_revl_helpers``): ``revlEq``, ``revlI64``,
    ``revlI32``, the named-integer-arithmetic block, and the code-point string
    helpers, each gated exactly as the reference gates them;
  * ``_emit_ts_functions`` -> ``_v3_stmt`` -> ``_expr`` for the base surface:
    let/assign (const/let), return, if/while/for, expr; and the 2.0 expression
    algebra — lit, var, bin (incl ``??``, structural ``==`` via revlEq, bounded
    ``+ - *``, true ``/``, truncated ``%``), un, call, field, index, len, stdlib
    builtins, maplit, sync arrow (incl captures IIFE), match (Opt Some/None and
    the tagged switch), record, list, record-update, string interpolation,
    optional field/call; plus the ``Number(...)``/``BigInt(...)`` widen markers
    and the document-wide ``$revl_match_N`` temp counter.

Slice 2 (item 204) extends the covered subset to the component-dialect tail of
``_emit_v3``, byte-identical: service interfaces (scalar signatures), the
``_context_augmentation`` committed-view block, config interfaces (required +
defaulted fields), and each component's plugin object — ``_component`` (inject/
provide wiring, ``apply``/``applyConfigDefaults``, the ``ctx.effect(function* …)``
body), ``_component_step`` (let-effect/effect/emit+compensate/provide/if/fail),
and ``_provide_impl``/``_method_body`` (let/assign/return/effect/emit), reusing
the single ``_expr`` (the component kinds ``req``/``config``/``name`` and the
component-shaped ``call``).

Slice 4 (item 219) adds ASYNC COLORING across the component tail, byte-identical:
async service operations (``Promise<T>`` signatures), ``async`` provide methods,
the item-141 await-seed on a req-keyed async-op call (direct + nested-in-ternary),
and the async-generator activation body (``ctx.effect(async function* …)``) with
the ``await`` step's iteration boundary.

Slice 5 (item 226) adds the MODULE-FN async path, byte-identical: async externs
(``export async function …: Promise<T>`` carrying the verbatim ``@ts`` body) and
phase-2 async-colored module ``fn``s (same signature form), with a ``var``-callee
call naming an async callable (``async_names``) or an async-value parameter
(``async_locals``, the item-92 ``(…) -> Async[T]`` slot) awaited; the async
``match`` shape (both the Opt IIFE and the tagged switch, arm-arrows and inner
calls awaited); and the async ARROW (``async (…) => …``). The ``ACx`` async-state
of slice 4 now threads to the module-fn level (and through ``v3_stmt``).

Slice 6 (item 234) adds SPAWN/INSTANCES + REALM PLACEMENTS, byte-identical: the
``spawn`` expr kind (``spawn(ctx, Worker, {config}, [realms])`` with the
``_uses_spawn`` runtime-import gate adding ``spawn``), the ``instance-get`` expr
kind (``w.counter`` -> ``w.get("counter")``), the ``isolate`` placement
(``isolate: {…},`` after the apply method), and the ``intercept`` metadata (the
dict-form ``inject: {key: metadata},`` replacing the array form). All four
fixtures are on the v3 emit path (the isolate/intercept ones carry a trivial
top-level 2.0 ``fn`` to keep them off the deferred v1/v2 path).

Slice 7 (item 240) pins the v1/v2 DISPATCH path (``emit()`` -> ``_emit_v1``),
byte-identical. A component-only document with no v3 feature (no declared
type/fn/extern/test, no ``if``/``fail``/setup-effect body step, no
builtin/adt/spawn/async-op) lowers to ir_version 1; a component carrying ONLY a
realm placement (``isolate``) or intercept metadata lowers to ir_version 2 —
item 234 kept its realm fixtures off this path by adding a trivial top-level 2.0
``fn`` (forcing v3), and this slice removes that crutch. The self-hosted
``emit_ts_src`` is version-agnostic: it assembles the same shape ``_emit_v1`` does
for a component-only doc (the header, ``_revl_helpers``, service interfaces, the
``_context_augmentation`` block, and each ``_component`` plugin object), so its
output is byte-identical to the reference's v1/v2 emission with NO emitter change
— the item-234 concern ("compiles to irv2, which the port doesn't mirror") is
closed by verification. ``components_await.rvl`` (already v1 in the corpus) covers
the async-generator body on this path; the three new fixtures add the config /
saga / provide-method v1 body and the isolate/intercept-only v2 dispatch.

Slice 8 (issue #106) closes the families the port used to refuse by name or
diverge on silently, each held byte-identical by a CORPUS document that failed
against the previous port: ROUTED requires (item 167: the verbatim router
helper, the ``realmLabel`` import, the inject gate less the routed keys, the
per-key ``revlRouter`` proxy and the routed ``req`` read), ``@ts ref`` externs
(item 396 option B) and config externs (item 378), the ``Map`` subscript
(#957), in-file ``test`` and ``lifecycle test`` drivers, the activation-body
``timer`` step, the stream surface (item 130) and the ``do`` block arm. The
whole-tree survey (``tools/selfhost_differential_survey.py --tiers ts``) now
reads zero divergences and zero refusals on this tier.

Declared boundaries tracked by the coverage ledgers are witnessed transactions,
``fault test`` sections (the reference refuses the document; the port names the
section), temporal expressions and the canonical ABI. These remain explicit
source-backed boundaries rather than implied full compiler parity.
"""

import copy
import importlib.util
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402

CORPUS_DIR = ROOT / "tests" / "fixtures" / "emit_ts_corpus"

# item 243 Slice 2b (docs/design/teardown-contract.md): the reference emitter's
# `emit ... compensate ...` lowering registers a Phase-2 compensation entry
# through `Frame` (two-phase abort) instead of a bare `yield () => <compensate>`.
# `selfhost/emit_ts.rvl` was ported to that lowering (item 323, py's item 317
# analog), so the three saga fixtures below byte-match the reference like every
# other fixture — no `xfail` remains.
CORPUS = [
    "arith.rvl",       # bounded int/int32, division/modulo, comparisons, unary
    "case_global_names.rvl",  # ADT case named like a JS global (issue #3404)
    "int_inline_2904.rvl",  # inline Int bound test in fn/test bodies, call in arrows and arms (issue #2904)
    "bitwise.rvl",  # Int32 bitwise & | ^ << >> and unary ~ (item 366, item 391 self-host port)
    "strings.rvl",     # the stdlib string builtins and `${…}` interpolation
    "control.rvl",     # while/for/if, match (Some/None/wildcard), sync arrow
    "records.rvl",     # record literal, functional record update, list literal
    "optionals.rvl",   # optional-call chaining (opt receiver)
    "mixed.rvl",       # a cross-section of the above in three functions
    # slice 2 (item 204) — components/services, byte-exact:
    "services_methods.rvl",       # provide methods (params, ternary, builtin), context aug
    "services_body.rvl",          # let-effect (bound), if/fail guard, emit/compensate saga
                                   # (compensation -> Frame two-phase teardown, item 323)
    "services_config.rvl",        # config interface (required + defaulted), applyConfigDefaults
    "services_method_block.rvl",  # block-form provide method: let/return, req-as-ctx in method
    "components_mixed.rvl",       # a pure fn alongside a provider (independent match counters)
    # slice 3 (item 208) — composite signatures + the host/format/fn/adt kinds:
    "services_composite.rvl",         # List/Opt/Map/Result/fn-type + declared-record `List[Msg]`
    "services_composite_provide.rvl", # composite provide-method params (Row[], Map) via `_ts_type`
    "component_exprs.rvl",            # host (`host.Job.run`), format (`` `…${}` ``), fn, adt
                                       # (compensation -> Frame two-phase teardown, item 323)
    # slice 4 (item 219) — async coloring across the component tail, byte-exact:
    "services_async.rvl",       # async op `Promise<T>` sigs, `async` methods, the item-141
                                # await-seed (direct `fetch` + nested ternary arm `pick`)
    "components_await.rvl",     # activation-body `await` -> `async function*` + iteration boundary
    "async_effects.rvl",        # awaited activation acquisition + emission (`async: true` steps)
    # slice 5 (item 226) — the MODULE-FN async path, byte-exact:
    "async_module_extern.rvl",  # async extern (`export async function …: Promise<T>` + verbatim
                                # @ts body) + a colored fn awaiting it (`var`-callee, let + return)
    "async_module_local.rvl",   # item-92 async-value local: a `(Str) -> Async[Str]` param, awaited
    "async_module_match.rvl",   # async `match` (Opt form): async IIFE + awaited binding arm-arrow
    "async_module_switch.rvl",  # async `match` (tagged switch over built-in `Result`): case-bind await
    "async_module_arrow.rvl",   # async ARROW (`async (y) => …`) + awaited call to a colored fn
    # item 435(b): an arrow whose body IS the un-awaited emission Promise, so the
    # `async` is dropped: `((msgs: any) => (ctx.model.complete(msgs)))`. No other
    # fixture puts an emission call in an arrow body, so without this one the
    # 435(b) port would be invisible to the oracle (item 429's trap).
    "async_arrow_emission.rvl",
    # slice 6 (item 234) — spawn/instances + realm placements, byte-exact:
    "spawn.rvl",            # a supervisor spawning a Worker template: the `spawn` expr node
                            # (`spawn(ctx, Worker, {cfg}, [realms])`) + the `_uses_spawn` import gate
    "instance_get.rvl",     # reading a provision off a handle: `w.counter` -> `w.get("counter")`
    "realm_isolate.rvl",    # `isolate db in realm("primary")` -> `isolate: {…},` after apply
    "realm_intercept.rvl",  # `intercept db with {…}` -> the dict-form `inject: {"db": {…}},`
    # slice 7 (item 240) — the v1/v2 DISPATCH path (`emit()` -> `_emit_v1`), byte-exact:
    "v1_component_body.rvl",  # a component-only doc with no v3 feature lowers to ir_version 1
                              # (config, effect/undo, emit/compensate saga, provide method + ternary)
                              # (compensation -> Frame two-phase teardown, item 323)
    "v2_isolate_only.rvl",    # isolate ONLY (no trivial v3 `fn`) -> ir_version 2 (closes item 234's flag)
    "v2_intercept_only.rvl",  # intercept ONLY (no trivial v3 `fn`) -> ir_version 2, dict-form inject
    # item 383 / 391 (self-host port) — `.map`/`.filter`/`.reduce` desugar to the
    # `list_*` free calls; the ts tier lowers the function-value params + arrows
    "transforms.rvl",
    # item 421 F6 (self-host port per item 429(d)) — the three sites a declared
    # `Secret[T]` survives to: the `host.secretResult` extern wrapper (origin),
    # `host.markSecret` at the head of a receiver provide method, and the
    # `, secret: true` config-field stamp. NO other fixture declares a `Secret[T]`
    # anywhere, so before this one the whole redaction surface was invisible to
    # the oracle and `selfhost/emit_ts.rvl` emitted none of it while the suite was
    # green — item 429's trap, and a live security divergence.
    "secrets.rvl",
    # item 233 / 276 (self-host port, item 391): the ASCII classification
    # builtins + `codepoint_at`, the ts tier's arrow-IIFE (`_rc`) forms and the
    # astral-aware `revlCharCodeAt` redirect. Added red, exactly as on the py
    # tier: no ts corpus document called any of them.
    "classify.rvl",
    # Issue #2297: block match arms capturing structural records (a record,
    # records inside lists, a nested record, an empty record) lift into
    # helpers whose signatures carry `{ a: bigint; ... }`. No other document
    # renders a structural record type, so the port's `ts_record_type` was
    # unreached.
    "block_arm_records.rvl",
    "../../../backends/typescript/tests/fixtures/unique_writes.rvl",
    "../../../bench/results/gpt-oss-20b-oneshot/03-user-cache/v1/attempt-1.rvl",
    "../../../stdlib/str.rvl",
    "../../../backends/typescript/tests/fixtures/fr3_json_int.rvl",
    "../../../examples/java_match.rvl",
    "../emit_py_corpus/checked_arith.rvl",  # total checked_add/sub/mul (docs/arithmetic.md)
    "../emit_py_corpus/checked_arith_read.rvl",  # the same forms bound by a let and matched
    "../emit_wasm_corpus/forloop.rvl",
    "../../../bench/codegen/python/programs/maps.rvl",
    "../emit_wasm_corpus/builtins.rvl",
    "../emit_py_corpus/floats.rvl",
    "../emit_wasm_corpus/strlit.rvl",
    "unique_writes.rvl",
    "../../../bench/codegen/java/cases/map_keys/case.rvl",
    "../../../stdlib/value.rvl",
    "../emit_py_corpus/optionals.rvl",
    # Corpus-first regressions: host property spelling, assertions and async
    # calls from provide methods were absent from the original slice corpus.
    "../emit_py_corpus/hostroots.rvl",
    "../emit_java_corpus/control.rvl",
    "../../../backends/typescript/tests/fixtures/async_http.rvl",
    "../../../backends/typescript/tests/fixtures/async_fn_values.rvl",
    "branch_edges.rvl",
    "destructuring.rvl",
    "module_keyword_names.rvl",  # module fn `class_` -> `class__` and a local of that name (#3179)
    # Issue #4085: the six strict-mode reserved words (`implements`,
    # `interface`, `package`, `private`, `protected`, `public`) as a parameter
    # and as locals, escaped one rung at the binding and at every read. Added
    # FAILING FIRST on the reference side: both emitters wrote the word bare,
    # agreed with each other, and node refused the module with
    # ERR_INVALID_TYPESCRIPT_SYNTAX.
    "strict_reserved_bindings.rvl",
    "property_edges.rvl",
    "component_edges.rvl",
    "cas_runtime.rvl",
    "../emit_go_corpus/variants.rvl",
    "../emit_py_corpus/services_method_effects.rvl",
    # GHSA-mrqv-535q-jw3x A4 — a `config` field whose name is a JS reserved word
    # (`static`, `delete`) keys the spec, the `<Comp>Config` interface, and the
    # `config.<field>` read through the SAME raw key (quoted / bracket form), so
    # a supplied value is no longer silently dropped. Byte-identical across the
    # reference and the self-host emitter.
    "config_reserved.rvl",
    # issue #721 / item 458: provide-method CONTROL FLOW (`if`/`else`/`while`/
    # `for`/`break`/`continue`, items 548 and 681) — the shape a ternary-chained
    # dispatch migrates to once the emission-hoist helpers come out. Shared with
    # the py corpus: one document, two oracles, so the two tiers cannot drift
    # apart on it. Added FAILING FIRST — the port answered
    # `<<UNSUPPORTED-METHOD-STEP:if>>` and dropped every route in the document.
    "../emit_py_corpus/services_control_flow.rvl",
    # issue #106 / item 391: the families the port used to refuse by name or
    # diverge on silently. Each document below failed against the previous
    # port (a named `<<UNSUPPORTED-...>>` marker, or different bytes with none).
    # A `Map` subscript (#957): `revlMapIndex`, not the List guard `revlIndex`.
    "../emit_py_corpus/maps.rvl",
    # A routed require (item 167) on the v2 path: the verbatim router helper,
    # the `realmLabel` import, the inject gate less the routed key, and the
    # per-key `revlRouter` proxy built in `apply()`.
    "../../../stdlib/router.rvl",
    # `@ts ref` externs (item 396 option B): the three `node:` imports, the ref
    # runtime, and one lazy sync thunk per extern against the stdlib root.
    "../../../stdlib/fs.rvl",
    # A provided method named after a JS/TS reserved word (issue #1512): the
    # contract name verbatim at every site, quoted in the interface. Added
    # FAILING FIRST: the port renamed `delete` and wrote it bare.
    "../../../stdlib/server.rvl",
    # In-file tests: vitest `it(...)` cases, the test-mode `assert` through
    # `revlEq`/`revlShow`, and lifecycle drivers (load with config, call with
    # and without a binding, unload, assert no residue).
    "../../../examples/lifecycle_cache.rvl",
    "../../../backends/go/testdata/opt_gaps_280.rvl",
    # Activation-body timers (item 57): `scheduleEvery`/`scheduleAfter` with a
    # `Frame.bracket` cancel; an async timer body's in-flight set (item 170);
    # a lifecycle driver's `advance` step and its clock reset.
    "../emit_py_corpus/services_timers.rvl",
    "../../../examples/async_timer.rvl",
    "../../../backends/go/scenarios/advance.rvl",
    # The stream surface (item 130): `subscribe` with merge, stages, capacity
    # and drain; the `every ... in` loop; the typed-event `on ... as` gate.
    "../../../backends/go/testdata/stream_130.rvl",
    "../emit_rust_corpus/comp_stream.rvl",
    # A statement-block match arm (`do`, item 361) in a provide method.
    "../emit_py_corpus/branches.rvl",
    # Written for this port, for the shapes no document above reaches: a routed
    # require READ in a provide method (least_loaded), an async timer body that
    # mixes async and plain emissions, an async `do` arm with a mutable binding,
    # and a lifecycle driver awaiting an async operation.
    "routed_timers.rvl",
    # ...and at function level: async and `Secret[T]` `@ts ref` externs against
    # the user root, empty-list inference through a `Map` subscript, and the
    # three in-file assert shapes (empty body, `!=`, a plain condition).
    "ref_externs.rvl",
    # Issue #1592: an emission extern that declares its own `compensate`
    # registers it at an activation-body emit (alone and beside a site-spelled
    # clause), a provide-method emit and a timer firing (sync, and the plain
    # emission of an async body). Added FAILING FIRST: the port rendered the
    # forward call alone at every site.
    "extern_compensate.rvl",
    # Issue #1954 (item 256, self-host port): a capability-bound secret read
    # from an extern body — `secret NAME for CAP`, which makes the emitter
    # inject the `_REVL_SECRET_NAMES` / `_REVL_SECRETS` / `_revlSecret(name)`
    # scaffold and a `const NAME = _revlSecret("NAME");` first local in each
    # bound extern body, sync AND async. A different feature from the declared
    # `Secret[T]` in `secrets.rvl` above (that one stamps a RETURN qualifier).
    # Added FAILING FIRST: the port emitted none of it, so any document that
    # bound a secret diverged. `ping` is the secret-free control beside them.
    #
    # The path leaves this directory because the native chain cannot parse the
    # declaration yet, so the gate REFUSES the document and a corpus directory
    # would put it in the census baseline as a `false-reject` waiver. The gap is
    # named in `LOWER_GAP_DOCS["ts"]` (issue #2012) instead; the emitter half
    # below is byte-exact on the reference IR, which is the claim this corpus
    # makes.
    "../../noncensus_corpus/emit_ts_bound_secret.rvl",
    # Issue #1911 (item 377, self-host port): the `abort` lifecycle step — the
    # frame-marking LIFO teardown that reverts a witnessed mutation instead of
    # committing it, and the `frameForCtx` import the step alone needs. No
    # other document reaches `abort`, so the port could refuse it silently
    # (item 429's trap). Added FAILING FIRST: the port answered
    # `<<UNSUPPORTED-LIFECYCLE-STEP:abort>>`.
    "lifecycle_abort.rvl",
    # Issue #2009 (the py #1945 part 2 fold, ported per item 429(d)): the
    # host-map journal. A component whose ONLY bracketed host-map write sits
    # inside a provide-method body — `set` writes under `effect`, `put` writes
    # unwrapped — is the one shape where the component needs a `Frame` that no
    # activation-body bracket ever created, so it is the only shape that
    # reaches the `provide` arm of `_has_bracket` and the whole of
    # `_method_body_has_bracket`. No document above has it, so the arm was
    # invisible to the oracle: `selfhost/emit_ts.rvl` emitted no `journalBegin`
    # at all while the suite was green.
    "host_map_journal.rvl",
    # issue #1972: the computer-use UI transaction unit (item 522 slice 3,
    # issue #1369), in the py corpus because it is the tier that carried the
    # only computer-use document before this one. It holds the `uiTransaction`
    # /`uiTransactionAsync` scope, the `uiCrossing` wrapper on each
    # computer-use extern, the `compensate` thunk, and a method that reaches a
    # crossing through a module `fn` and must get NO scope (the IR marks it
    # `"unit": "ui"`; the reference derivation does not). NOT joined by the
    # rust and java oracles: each records the construct this document needs as
    # an open gap (`selfhost_blind_spots.json`), and those two oracle modules
    # say why in their own `CORPUS` comment.
    "../emit_py_corpus/ui_transaction_unit.rvl",
    "to_char.rvl",  # Int.to_char, the primitive behind str_char (issue #2285)
    # Issue #2501: a ternary acquisition renders as a `(`-led line, which JS
    # ASI glued onto the `journalBegin()` above it; the reference `;`-leads it
    # at both bracket sites and the port must agree. Issue #2508: the same
    # document holds a fn-body statement that is only a record literal, which
    # both emitters wrap as `;({...})`. Outside the census walk only to keep
    # the census baseline still (the document's own header).
    "../../noncensus_corpus/emit_ts_ternary_effect_asi.rvl",
    # Issue #3127: module fns and an extern spelled like a JS global, an
    # imported name, a helper or the scaffolding, renamed one rung up at the
    # declaration and at every read (`mangle_module`).
    "module_name_family.rvl",
    # issue #3611: `decode`/`encode` hand the runtime codec the record/variant
    # table their type reaches; an emitter oracle outside the census directories
    "../../noncensus_corpus/codec_decode_encode.rvl",
]

def _load_reference_emit():
    """The reference TS emitter, loaded by path so we compare against the exact
    file this slice mirrors (not whatever `revl` re-exports)."""
    spec = importlib.util.spec_from_file_location(
        "tsemit_reference", ROOT / "backends" / "typescript" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_emitted() -> dict:
    """Compile selfhost/emit_ts.rvl, emit python (the emitter itself runs on the
    py tier), exec it. The file's component wrapper makes the emitted module
    `from runtime import …`; the pure emitter functions under test never touch
    it, so a lazy stub suffices (as in the other self-host stage tests)."""
    ir = compile_files([str(ROOT / "selfhost" / "emit_ts.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "tsemit_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_emit_ts.py", "exec"), namespace)
    finally:
        if had_runtime:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def emitted():
    return _exec_emitted()


@pytest.fixture(scope="module")
def reference():
    return _load_reference_emit()


@pytest.mark.parametrize("rel", CORPUS)
def test_selfhosted_ts_emitter_is_byte_identical(emitted, reference, rel):
    """The self-hosted emitter's TypeScript output == the reference's,
    byte-for-byte, for every interchange-IR document in the covered subset."""
    ir = compile_files([str(CORPUS_DIR / rel)])
    want = reference.emit(ir)
    got = emitted["emit_ts_src"](ir)
    assert got == want, (
        f"self-hosted TS emitter diverged from the reference on {rel}\n"
        f"--- lengths ref={len(want)} got={len(got)} ---"
    )


def _legacy_assert_ir(ir, *, keep_file, keep_line):
    """A pre-#3499 IR: assert steps carry no `source`, and maybe no position."""
    variant = copy.deepcopy(ir)

    def walk(node):
        if isinstance(node, dict):
            if node.get("step") == "assert":
                node.pop("source", None)
                if not keep_file:
                    node.pop("file", None)
                if not keep_line:
                    node.pop("line", None)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(variant)
    return variant


@pytest.mark.parametrize("keep_file,keep_line", [
    (True, False), (False, True), (False, False),
])
def test_pre_3499_ir_keeps_the_old_assert_message(emitted, reference, keep_file, keep_line):
    """A document built before the provenance keys still emits its old text.

    The reference supports it, and the port mirrors the fallback; the corpus
    cannot produce such an IR because current lowering always stamps the keys.
    """
    ir = compile_files([str(CORPUS_DIR / "branch_edges.rvl")])
    legacy = _legacy_assert_ir(ir, keep_file=keep_file, keep_line=keep_line)
    want = reference.emit(legacy)
    got = emitted["emit_ts_src"](legacy)
    assert got == want


# issue #3513: every shape of a `&&` chain operand, in a plain test body and in
# a lifecycle body. An equality, an ordering (Int and Str) and a bare Bool each
# name themselves under the chain; the chain crosses a line in both bodies.
ASSERT_CHAIN_SRC = """service Ping { fn ping() -> Int }
component P provides p: Ping {
  provide p { fn ping() = 1 }
}
fn one() -> Int { return 1 }
fn check(n: Int) {
  assert n == 1 && n < 2
}
test "plain" {
  let n = one()
  let s = "x"
  let ok = n == 1
  assert (ok && n == 1) &&
    n < 2 && s < "y" && s != "z"
  assert ok
  assert n >= 1
  check(n)
}
lifecycle test "probe" {
  load P
  let n = call p.ping()
  assert n > 0 && n == 1 &&
    n < 2
  assert n > 0
}
"""


def test_assert_chain_operands_agree(emitted, reference):
    ir = compile_source(ASSERT_CHAIN_SRC, "chain_3513.rvl")
    want = reference.emit(ir)
    # the reference renders each shape this case is here for
    chain = 'chain_3513.rvl:13: assert (ok && n == 1) && n < 2 && s < \\"y\\" && s != \\"z\\"'
    for operand, matcher in (("ok", "toBeTruthy()"), ("n == 1", "toBe(true)"),
                             ("n < 2", "toBeTruthy()"), ('s < \\"y\\"', "toBeTruthy()"),
                             ('s != \\"z\\"', "toBe(false)")):
        lines = [ln for ln in want.splitlines()
                 if f'"{chain}\\n  failed: {operand}"' in ln]
        assert len(lines) == 1 and lines[0].rstrip(" }").endswith(matcher), (operand, lines)
    assert 'expect(revlStrCmp($revl_l, $revl_r) < 0, ' in want
    assert '"chain_3513.rvl:22: assert n > 0 && n == 1 && n < 2\\n  failed: n < 2"' in want
    assert '"chain_3513.rvl:7: assert n == 1 && n < 2\\n  failed: n < 2"' in want
    assert emitted["emit_ts_src"](ir) == want


# Issue #2384: a namespaced provision key with no collision. The reference
# spells `acme::greeter` as the host identifier `acme__greeter` (issue #1914's
# `_host_key`) at every place a key becomes a host name: the context
# augmentation, the inject and provide lists, `ctx.provide`, the `req` member
# (named by its binding, the last segment), the router proxy and a lifecycle
# test's `root.<key>` call. The port carried the qualified key verbatim, so
# each document below emitted `acme::greeter` where the reference emits
# `acme__greeter`, with no marker. `unqualified` is the positive control: the
# same wiring without namespacing, byte-equal before and after.
NAMESPACED_KEYS = {
    "provide_require_lifecycle": """service Greeter { fn hello(name: Str) -> Str }
service Client { fn greet(name: Str) -> Str }

component AcmeGreeter provides acme::greeter: Greeter {
  provide acme::greeter { fn hello(name) = "acme " + name }
}

component GlobexGreeter provides globex::my_greeter: Greeter {
  provide globex::my_greeter { fn hello(name) = "globex " + name }
}

component AcmeClient requires acme::greeter: Greeter provides acme::client: Client {
  provide acme::client { fn greet(name) = greeter.hello(name) }
}

component GlobexClient requires globex::my_greeter: Greeter provides globex_client: Client {
  provide globex_client { fn greet(name) = my_greeter.hello(name) }
}

lifecycle test "each namespace answers for itself" {
  load AcmeGreeter
  load GlobexGreeter
  load AcmeClient
  load GlobexClient
  let a = call acme::client.greet("x")
  let g = call globex_client.greet("x")
  assert a == "acme x"
  assert g == "globex x"
  unload GlobexClient
  unload AcmeClient
  unload GlobexGreeter
  unload AcmeGreeter
  assert no_residue
}
""",
    "routed": """service Worker { fn call(request: Int) -> Int }
service Front { fn ask(q: Int) -> Int }

component W1 provides acme::worker: Worker {
  isolate acme::worker in realm("w1")
  provide acme::worker { fn call(request) = request + 1 }
}

component W2 provides acme::worker: Worker {
  isolate acme::worker in realm("w2")
  provide acme::worker { fn call(request) = request + 2 }
}

component Router requires acme::worker: Worker provides front: Front {
  isolate acme::worker in realms("w1", "w2") strategy(least_loaded)
  provide front { fn ask(q) = worker.call(q) }
}
""",
    "intercept": """fn zero() -> Int { return 0 }

service Db { fn q() -> Int }
service Api { fn run() -> Int }

component App requires acme::db: Db provides api: Api {
  intercept acme::db with { tag: "primary", tier: 2 }
  provide api { fn run() = db.q() }
}
""",
}

UNQUALIFIED_CONTROL = """service Greeter { fn hello(name: Str) -> Str }
service Client { fn greet(name: Str) -> Str }

component AcmeGreeter provides greeter: Greeter {
  provide greeter { fn hello(name) = "acme " + name }
}

component AcmeClient requires greeter: Greeter provides client: Client {
  provide client { fn greet(name) = greeter.hello(name) }
}

lifecycle test "an unqualified key answers" {
  load AcmeGreeter
  load AcmeClient
  let a = call client.greet("x")
  assert a == "acme x"
  unload AcmeClient
  unload AcmeGreeter
  assert no_residue
}
"""


@pytest.mark.parametrize("case", [*sorted(NAMESPACED_KEYS), "unqualified"])
def test_a_namespaced_key_is_mangled_as_the_reference_mangles_it(
        emitted, reference, tmp_path, case):
    """The port's output for a namespaced key equals the reference bytes."""
    source = NAMESPACED_KEYS.get(case, UNQUALIFIED_CONTROL)
    path = tmp_path / f"{case}.rvl"
    path.write_text(source)
    ir = compile_files([str(path)])
    want = reference.emit(ir)
    if case != "unqualified":
        assert "acme__" in want  # the reference mangled it
    assert emitted["emit_ts_src"](ir) == want


def test_a_reserved_service_key_is_refused_by_name(emitted, reference):
    """`tests/fixtures/emit_ts_refusals/reserved_service_key.rvl` (issue
    #2390): the reference refuses a provide or require key that cannot be a
    `ctx.<key>` property, and the port names every such key."""
    ir = compile_files([str(REFUSALS_DIR / "reserved_service_key.rvl")])
    with pytest.raises(reference.EmitError,
                       match="is not host-safe on the ts tier"):
        reference.emit(ir)
    got = emitted["emit_ts_src"](ir)
    for where in ("Then.then", "Logger.logger", "Ctor.constructor"):
        assert f"<<UNSUPPORTED-RESERVED-SERVICE-KEY:{where}>>" in got
    assert got.count("<<UNSUPPORTED-RESERVED-SERVICE-KEY:") == 3


def test_a_provider_capture_named_ctx_ladders_like_the_reference(emitted, reference):
    """Issue #3573: a capture named `ctx` is bound by the frontend as `ctx_`;
    the local ladder must take the scaffolding (`EMITTER_RESERVED`) rung too, so
    both emitters declare `const ctx__` and read `ctx__` — byte-identical."""
    source = """
fn seed() -> Int {
  return 0
}

service Store {
  fn get(key: Str) -> Opt[Int]
  emission fn put(key: Str, value: Int)
}

component Ledger provides store: Store {
  let ctx = effect Map.new() undo ctx.drop()

  provide store {
    fn get(key) = ctx.get(key)
    fn put(key, value) {
      effect ctx.insert(key, value)
      undo   ctx.remove(key)
    }
  }
}
"""
    ir = compile_source(source, "capture_ctx_3573.rvl")
    want = reference.emit(ir)
    assert "const ctx__ = host.Map.new()" in want
    assert "return ctx__.get(key)" in want
    got = emitted["emit_ts_src"](ir)
    assert got == want
    # the same document with a non-scaffolding capture name is unchanged
    ir2 = compile_source(source.replace("let ctx", "let cfg").replace("undo ctx", "undo cfg")
                         .replace("ctx.get", "cfg.get").replace("ctx.insert", "cfg.insert")
                         .replace("ctx.remove", "cfg.remove"), "capture_cfg.rvl")
    assert emitted["emit_ts_src"](ir2) == reference.emit(ir2)


def test_an_ordinary_service_key_carries_no_reserved_marker(
        emitted, reference, tmp_path):
    """The positive control for issue #2390: ordinary keys keep the bytes."""
    path = tmp_path / "ordinary.rvl"
    path.write_text(UNQUALIFIED_CONTROL)
    ir = compile_files([str(path)])
    got = emitted["emit_ts_src"](ir)
    assert "<<UNSUPPORTED" not in got
    assert got == reference.emit(ir)


def test_selfhosted_ts_emitter_output_header_and_helpers(emitted):
    """Beyond byte-identity, pin the scaffold shape the slice is responsible for:
    the generated-header comments, the runtime import, and the gated helpers a
    bounded-int / string document pulls in."""
    ir = compile_files([str(CORPUS_DIR / "arith.rvl")])
    src = emitted["emit_ts_src"](ir)
    assert src.startswith(
        "// Generated by revl backends/typescript/emit.py — do not edit.\n")
    assert "import { host } from '../runtime.ts'" in src
    assert "function revlI64(v: bigint): bigint {" in src
    assert "function revlI32(v: number): number {" in src
    assert "export function i64ops(a: bigint, b: bigint): bigint {" in src
    # a document with no string method must NOT carry the code-point helpers
    assert "function revlLen(" not in src
    strings = emitted["emit_ts_src"](compile_files([str(CORPUS_DIR / "strings.rvl")]))
    assert "function revlLen(" in strings


def test_selfhosted_ts_emitter_in_file_tests_pass(emitted):
    """The .rvl file's own `test` blocks run under the python backend."""
    tests = emitted.get("REVL_TESTS")
    assert tests and len(tests) >= 4, "expected the file's test blocks in REVL_TESTS"
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()


@pytest.mark.parametrize("side", ["reference", "selfhost"])
@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("reserved({class: 7n, class_: 9n})", "79"),
        ("mutable_record({class: 3n, class_: 9n})", "7"),
        ("mutable_list([1n, 2n, 3n])", "15"),
        ("immutable_list([4n])", "4"),
    ],
)
def test_destructuring_runtime(emitted, reference, tmp_path, side, expression, expected):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    ir = compile_files([str(CORPUS_DIR / "destructuring.rvl")])
    src = reference.emit(ir) if side == "reference" else emitted["emit_ts_src"](ir)
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(src + f"\nconsole.log(String({expression}));\n", encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == expected


@pytest.mark.parametrize("side", ["reference", "selfhost"])
def test_structural_assertion_runtime(emitted, reference, tmp_path, side):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    ir = compile_files([str(CORPUS_DIR / "property_edges.rvl")])
    # Keep the runtime probe function-only; component output is checked by the oracle.
    ir = {**ir, "components": [], "services": []}
    src = reference.emit(ir) if side == "reference" else emitted["emit_ts_src"](ir)
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(
        src + "\nconsole.log(list_equal() && record_equal());\n", encoding="utf-8"
    )
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "true"


@pytest.mark.parametrize("side", ["reference", "selfhost"])
@pytest.mark.parametrize(("insert_result", "expected"), [(False, ""), (True, "method,boot")])
def test_map_cas_inverse_result_and_capture(
    emitted, reference, tmp_path, side, insert_result, expected
):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    ir = compile_files([str(CORPUS_DIR / "cas_runtime.rvl")])
    src = reference.emit(ir) if side == "reference" else emitted["emit_ts_src"](ir)
    runtime = """
export const removals: string[] = []
const ledger = {
  insert_if_absent(_key: string, _value: bigint) { return INSERT_RESULT },
  remove(key: string) { removals.push(key) },
  drop() {},
}
export const host = {
  Map: { new() { return ledger } },
  applyConfigDefaults(_name: string, config: unknown) { return config },
}
export class Frame {
  begin = undefined
  drain = undefined
  constructor(_ctx: unknown, _name: string) {}
  bracket(_crossing: unknown, _method: string, dispose: () => void) { return dispose }
  // issue #2009: the reference emitter now arms the host-map write journal at a
  // bracket site and wraps the bracket's inverse in `Frame.guard`, so a stub
  // standing in for runtime.ts's `Frame` must carry both. Neither changes what
  // this probe asserts (`removals`, `returncode`); the real methods live in
  // backends/typescript/runtime.ts:1398 and its `guard`.
  journalBegin() {}
  guard(dispose: () => void) { return dispose }
}
export function record() {}
""".replace("INSERT_RESULT", str(insert_result).lower())
    (tmp_path / "runtime.ts").write_text(runtime, encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    probe = """
import { removals } from "../runtime.ts"
const disposers: Array<() => void> = []
const ctx: any = {
  effect(run: () => any) {
    const result = run()
    if (result && typeof result.next === "function") {
      for (const disposer of result) if (typeof disposer === "function") disposers.push(disposer)
    } else if (typeof result === "function") {
      disposers.push(result)
    }
  },
  provide(name: string, value: unknown) {
    this[name] = value
    return () => {}
  },
}
CasProvider.apply(ctx, {})
if (ctx.ops.run() !== 2n) throw new Error("method did not run")
for (const dispose of disposers.reverse()) dispose()
console.log(removals.join(","))
"""
    module.write_text(src + probe, encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == expected


# ---------------------------------------------------------------------------
# Deferred families stay LOUD (issue #1123).
#
# The self-host emitters' safety argument is that an unported construct answers
# with a named `<<UNSUPPORTED-...>>` marker rather than with silence: a marker is
# visible in the emitted bytes and is pinned here, while a section the port
# simply skips is invisible to the byte oracle and is counted as mirrored by
# tools/selfhost_coverage.py.
#
# In-file `test` and `lifecycle test` emission is ported now (issue #106) and
# held to byte agreement by CORPUS (`lifecycle_cache.rvl`, `opt_gaps_280.rvl`,
# `ref_externs.rvl`). `fault test` is the family left: the reference refuses the
# whole document, and the port names the section instead. The document lives in
# tests/fixtures/emit_ts_refusals/, where the line-coverage gate drives both
# halves over it; its refusal text is asserted here.
REFUSALS_DIR = ROOT / "tests" / "fixtures" / "emit_ts_refusals"


def test_a_fault_test_section_is_a_reference_refusal_and_a_named_port_marker(
        emitted, reference):
    """`fault test` runs on the python reference tier only (docs/fault-tests.md),
    so the reference TS emitter refuses the whole document by name. The port has
    no refusal channel — a pure self-host emitter fn cannot `fail` — so it names
    the section with a marker instead of dropping it."""
    ir = compile_files([str(REFUSALS_DIR / "fault_test_section.rvl")])
    with pytest.raises(reference.EmitError, match="fault tests do not lower"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-FAULT-TEST:probe>>" in emitted["emit_ts_src"](ir)


#: Issue #3431: function-local names the reference renames through
#: `_mangle_local` (`backends/typescript/emit.py`, issue #3179) because they
#: would shadow, inside the function, a JS global or an emitted helper the
#: emitted code reads bare, and the escape rung a module name ending in `_`
#: raises by one.
_LOCAL_FAMILY_DOCS = {
    "param_BigInt": (
        "pub fn big(BigInt: Int) -> Int = BigInt * 4611686018427387904\n",
        "big(BigInt_: bigint)"),
    "let_undefined": (
        "pub fn f(a: Int) -> Int {\n  let undefined = a + 1\n  return undefined\n}\n",
        "const undefined_ = "),
    "let_revlI64": (
        "pub fn add(a: Int, b: Int) -> Int {\n"
        "  let revlI64 = (x: Int) => 7\n  return a + b\n}\n",
        "const revlI64_ = "),
    "param_revlI64": (
        "pub fn g(revlI64: Int) -> Int = revlI64 + 1\n",
        "g(revlI64_: bigint)"),
    "param_undefined_": (
        "pub fn h(undefined_: Int) -> Int = undefined_ + 1\n",
        "h(undefined__: bigint)"),
    "rung_after_module_underscore": (
        "fn x_() -> Int = 1\npub fn k(BigInt: Int) -> Int = BigInt + x_()\n",
        "k(BigInt__: bigint)"),
    "keyword_rung_after_module_underscore": (
        "fn x_() -> Int = 1\npub fn m(a: Int) -> Int {\n"
        "  let ctx = a + x_()\n  return ctx\n}\n",
        "const ctx__ = "),
}


@pytest.mark.parametrize("doc", sorted(_LOCAL_FAMILY_DOCS))
def test_a_local_named_like_a_global_or_helper_is_renamed_like_the_reference(
        emitted, reference, doc):
    """Issue #3431: the port's `local_ident` takes the reference's local family
    and escape rung, so the two emitters agree byte for byte."""
    from revl import compile_source
    source, marker = _LOCAL_FAMILY_DOCS[doc]
    ir = compile_source(source)
    want = reference.emit(ir)
    assert marker in want
    assert emitted["emit_ts_src"](ir) == want


@pytest.mark.parametrize("side", ["reference", "selfhost"])
def test_a_parameter_named_BigInt_runs(emitted, reference, tmp_path, side):
    """Issue #3431: the parameter no longer hides the `BigInt.asIntN` of the
    checked Int multiply, so the emitted module runs and wraps to i64."""
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    from revl import compile_source
    ir = compile_source(_LOCAL_FAMILY_DOCS["param_BigInt"][0])
    src = reference.emit(ir) if side == "reference" else emitted["emit_ts_src"](ir)
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(src + "\nconsole.log(String(big(1n)));\n", encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "4611686018427387904"


def test_a_host_identifier_collision_is_refused_by_name(reference):
    """`tests/fixtures/emit_ts_refusals/host_identifier_collision.rvl`: a
    namespaced key and the unqualified key that already spells its mangled
    identifier are two DISTINCT wiring keys that must not land on one host
    identifier. This reference refuses to guess which one was meant."""
    ir = compile_files([str(REFUSALS_DIR / "host_identifier_collision.rvl")])
    with pytest.raises(reference.EmitError,
                       match="both spell the host identifier"):
        reference.emit(ir)


# issue #2353: documents the reference refuses for the whole tier, which the
# port used to answer with output carrying no `<<UNSUPPORTED` marker. An extern
# with no `@ts` body is named where the extern would be; a CALL to a
# `deferred` emission is named once per component and call.
NO_TS_BODY_REFUSALS = [
    ("examples/evolve_loop.rvl", "host_propose"),
    ("examples/placement/gate_provider.rvl", "host_gate_admit"),
    ("tests/fixtures/model_reach_crossing/ok_extern_block_value.rvl", "run_tool"),
    ("tests/fixtures/model_reach_crossing/ok_extern_no_block.rvl", "run_tool"),
    ("tests/fixtures/model_reach_crossing/ok_helper_no_block.rvl", "run_tool"),
    ("tests/fixtures/service_typed_params/ok_param_no_approval.rvl", "charge"),
    ("tests/fixtures/emit_wasm_refusals/ui_transaction_unit.rvl", "read_pane"),
]
DEFERRED_EMISSION_REFUSALS = [
    "tests/fixtures/deferred_reach/ok_emit_step.rvl",
    "tests/fixtures/deferred_reach/ok_emit_tail.rvl",
    "tests/fixtures/deferred_reach/ok_plain_value_in_fn_body.rvl",
] + [f"tests/fixtures/emit_{t}_refusals/deferred_emission_call.rvl"
     for t in ("go", "java", "rust", "ts", "wasm")]


@pytest.mark.parametrize("rel, extern", NO_TS_BODY_REFUSALS,
                         ids=[rel for rel, _ in NO_TS_BODY_REFUSALS])
def test_an_extern_with_no_ts_body_is_a_named_refusal(emitted, reference, rel, extern):
    ir = compile_files([str(ROOT / rel)])
    with pytest.raises(reference.EmitError,
                       match=f"extern `{extern}` has no @ts body"):
        reference.emit(ir)
    got = emitted["emit_ts_src"](ir)
    assert f"<<UNSUPPORTED-EXTERN-NO-TS-BODY:{extern}>>" in got


@pytest.mark.parametrize("rel", DEFERRED_EMISSION_REFUSALS)
def test_a_called_deferred_emission_is_a_named_refusal(emitted, reference, rel):
    ir = compile_files([str(ROOT / rel)])
    with pytest.raises(reference.EmitError,
                       match="Agent: `deferred` emission `deliver` needs a session owner"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-DEFERRED-EMISSION:Agent.deliver>>" in emitted["emit_ts_src"](ir)


def test_a_declared_but_uncalled_deferred_emission_is_not_named(emitted, reference,
                                                                tmp_path):
    """The refusal is call-site keyed on the reference: the same extern with
    nothing calling it emits, and the port agrees byte for byte."""
    src = (ROOT / "tests" / "fixtures" / "emit_ts_refusals"
           / "deferred_emission_call.rvl").read_text(encoding="utf-8")
    doc = tmp_path / "uncalled.rvl"
    doc.write_text(src.replace("{ emit deliver(sink, msg) }", "{ return }"))
    ir = compile_files([str(doc)])
    got = emitted["emit_ts_src"](ir)
    assert "<<UNSUPPORTED" not in got
    assert got == reference.emit(ir)


# issue #2367: the remaining reference refusals this port answered without an
# `<<UNSUPPORTED` marker. A `validated` crossing is named by declaration, a
# namespaced key whose host spelling another key already holds by key, and a
# required `Stream[T]` coeffect by its requirement.
REFUSAL_FIXTURES = ROOT / "tests" / "fixtures"
NAMED_REFUSALS = [
    *[(f"emit_{t}_refusals/validated_emission_operation.rvl",
       "needs the response-validation", "<<UNSUPPORTED-VALIDATED:Model.complete>>")
      for t in ("go", "java", "rust", "ts", "wasm")],
    *[(f"emit_{t}_refusals/host_identifier_collision.rvl",
       "both spell the", "<<UNSUPPORTED-HOST-KEY-COLLISION:acme::greeter>>")
      for t in ("go", "java", "py", "rust", "ts")],
    ("emit_rust_refusals/required_stream_coeffect.rvl",
     "a required `Stream\\[T\\]` coeffect", "<<UNSUPPORTED-REQUIRED-STREAM:Fulfiller.feed>>"),
    # issue #3127: a host-visible name in the module family is refused, not
    # renamed (a `pub fn` is called by its source name, a component is named
    # by the placement spec).
    ("emit_ts_refusals/pub_fn_module_name.rvl",
     "pub fn 'BigInt_' is spelled like a JS global",
     "<<UNSUPPORTED-PUB-FN-MODULE-NAME:BigInt_>>"),
    ("emit_ts_refusals/component_module_name.rvl",
     "component 'Promise' is spelled like a JS global",
     "<<UNSUPPORTED-COMPONENT-MODULE-NAME:Promise>>"),
]


@pytest.mark.parametrize("rel, refusal, marker", NAMED_REFUSALS,
                         ids=[rel for rel, _, _ in NAMED_REFUSALS])
def test_a_reference_refusal_is_named_by_the_port(emitted, reference, rel, refusal, marker):
    ir = compile_files([str(REFUSAL_FIXTURES / rel)])
    with pytest.raises(reference.EmitError, match=refusal):
        reference.emit(ir)
    assert marker in emitted["emit_ts_src"](ir)


def test_an_unvalidated_operation_is_not_named(emitted, reference, tmp_path):
    """The document without `validated` emits on the reference, and the port
    agrees byte for byte: the modifier alone carries the refusal."""
    src = (REFUSAL_FIXTURES / "emit_ts_refusals"
           / "validated_emission_operation.rvl").read_text(encoding="utf-8")
    doc = tmp_path / "unvalidated.rvl"
    doc.write_text(src.replace("emission validated fn", "emission fn"))
    ir = compile_files([str(doc)])
    got = emitted["emit_ts_src"](ir)
    assert "<<UNSUPPORTED" not in got
    assert got == reference.emit(ir)


@pytest.mark.parametrize("surface", [
    "{}", "{a: Int, b: Str}", "{a: {b: Int, c: List[Str]}, d: Bool}",
    "{function: Int}", "Map[Str, {x: Int, y: Int}]", "Opt[{a: Int}]",
    "({a: Int}) -> {b: Str}", "({a: Int, b: Str}) -> Int", "List[Opt[Int]]", "List[Result[Int, Str]]",
    "List[{a: Opt[Int]}]", "List[(Int) -> Opt[Str]]", "List[Map[Str, Opt[Int]]]",
])
def test_ts_type_matches_reference_on_structural_types_2297(emitted, reference, surface):
    """Issue #2297: the port's `ts_type` renders a structural record, and a list
    of a union, exactly as the reference `_ts_v3_type` does. The corpus document
    `block_arm_records.rvl` covers the lifted-arm signatures end to end."""
    assert emitted["ts_type"](surface) == reference._ts_v3_type(surface)


@pytest.mark.parametrize("surface, want", [
    ("List[Result[Int, Str]]",
     '({ kind: "Ok"; value: bigint } | { kind: "Err"; value: string })[]'),
    ("List[Opt[Str]]", "(string | undefined)[]"),
    ("List[Str]", "string[]"),
])
def test_v1_ts_type_parenthesises_a_union_list_element(emitted, reference, surface, want):
    """The service-signature path (`_ts_type`) wrote `List[Result[T, E]]` as
    `{...} | {...}[]`, an Ok or an array of Err, which `tsc` refuses against the
    array the method returns. It now parenthesises the element as the v3 path
    does, and the port agrees."""
    assert reference._ts_type(surface) == want
    assert emitted["ts_type_v1"](surface, []) == want


#: issue #3053: the lifecycle driver calls `plug`, `snapshotRuntime`,
#: `assertNoResidue` and `frameForCtx` on its own behalf, so the reference
#: imports them under the `$revl_` sigil the driver's locals already carry.
#: `$` is not in revl's identifier alphabet, so a lifecycle `let
#: snapshotRuntime = call ...` can no longer shadow the driver's earlier call;
#: before the fix that binding emitted `const snapshotRuntime` in the driver's
#: own scope and the call read its temporal dead zone. The port must carry the
#: same import aliases byte for byte.
_TS_LIFECYCLE_HELPERS = ("plug", "snapshotRuntime", "assertNoResidue", "frameForCtx")


def _a_lifecycle_binding(name: str) -> str:
    tail = "  abort\n" if name == "frameForCtx" else "  unload BoxC\n"
    return f"""service Box {{ fn label() -> Str }}

component BoxC provides box: Box {{
  provide box {{
    fn label() = "b"
  }}
}}

lifecycle test "bind {name}" {{
  load BoxC
  let {name} = call box.label()
  assert {name} == "b"
{tail}  assert no_residue
}}
"""


@pytest.mark.parametrize("name", _TS_LIFECYCLE_HELPERS)
def test_a_lifecycle_binding_named_like_a_runtime_helper_cannot_shadow_the_driver(
        emitted, reference, name):
    """issue #3053: the author's spelling stays untouched, the driver reads its
    `$revl_` alias, and the port emits the reference's bytes."""
    ir = compile_source(_a_lifecycle_binding(name))
    want = reference.emit(ir)
    got = emitted["emit_ts_src"](ir)
    assert got == want
    assert f"{name} as $revl_{name}" in want
    assert f"const {name} = $revl_root.box.label()" in got

