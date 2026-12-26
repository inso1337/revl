"""The self-hosted cordis-py EMITTER (selfhost/emit_py.rvl, roadmap items
146/174/185 — Path B slices 1+2): compiled by revl, emitted through the python
backend, executed, and cross-checked BYTE-FOR-BYTE against the reference emitter
(backends/python/emit.py's ``emit``) over a corpus of interchange-IR documents.

This is the first proof that revl can emit ITSELF. It has the exact shape of
tests/test_selfhost_{lexer,parser,checker,lower}.py: two independent
implementations of one lowering — the reference backend and its revl port — are
forced to agree. Here the agreement is the strongest kind an emitter can be held
to: the emitted Python source must be identical to the last byte. The reference
is ground truth; any divergence is a defect in the slice.

Slice 2 (item 185) also rewrote the IR-navigation bridge: where slice 1 read the
IR through a bespoke ``@py`` accessor set (``g``/``gs``/``alist``/``at``/…),
navigation is now PURE revl through stdlib/value.rvl's ``value_*`` (item 180) —
a refactor of HOW the IR is read, proven by the function corpus staying
byte-identical. Only host formatting stays ``@py`` (``py_repr``/``newline``/
``mangle``/``snake``/``pascal``); record keys use value.rvl's ``value_keys``.

Covered subset (what emits byte-identical):
  * the FUNCTION-ONLY document — module scaffold, gated arithmetic preludes
    (i64/i32 traps, IEEE ``_revl_div``), and ``_emit_functions`` ->
    ``_fn_stmt`` -> ``_expr`` for the base surface: let/assign, return,
    if/while/for, expr, assert; lit, var, bin (incl ``??``, bounded ``+ - *``,
    ``/``, truncated ``%``), un, call, field, index, ternary-if, record, list,
    len, stdlib builtins, maplit, sync arrow, match, record-update, string
    interpolation, opt field/call;
  * COMPONENTS/SERVICES (item 185, the ``_ComponentEmitter``) — the populated
    SERVICES table; the conditional ``from runtime import`` line; per component
    the ``_<snake>_apply`` closure + plugin dict with the ``inject`` list; the
    effect accumulator (``effect``/``let-effect``/``fail``/``if``-guard/``emit``
    with saga ``compensate``); timers (``every``/``after`` ->
    ``schedule_*``/``.cancel()``); ``provide`` classes with sync methods; and
    the component-body expression dispatcher ``cexpr`` (``req``/``name``/method
    ``call`` and the un-specialized component arithmetic);
  * the MODULE DECLARATION surface (item 192, slice 3): type declarations
    (``_emit_types`` — record shape classes + sealed-variant classes, the
    forward-reference annotation quoting, and the ``_py_type`` surface->python
    map incl function types -> ``Callable``); the built-in Result (``Ok``/``Err``)
    classes with user-case shadowing; the canonical Float->Str (``_revl_ftoa``)
    helper gated by a float ``${…}`` interpolation; and host roots
    (``Map``/``Pool``/``Job``/``Stream``) in fn/test bodies pulled into the
    sorted ``from runtime import``. Item 391 adds the component-body ``host``
    call (``Map.new()``, ``Pool.open(..)``, ``Job.run(..)``,
    ``Stream.source()``) and its root import.

Slice 4 (item 206) adds three more byte-identical forms:
  * externs (``_emit_externs``) — ``def <name>(...)`` plus the verbatim ``@py``
    body run through stdlib/str.rvl's ``dedent`` (item 193's verified
    ``textwrap.dedent`` port) and a faithful ``str.splitlines()`` (the local
    ``splitlines`` drops the trailing empty a trailing ``\\n`` yields). This is
    also the item-193 duplication cull: the four string helpers slices 1-3
    hand-rolled (``trim``/``lstrip``/``last_index_of``/``ident_tokens``) are now
    ``use``d from str.rvl, and the slice-1-3 corpus staying byte-identical is the
    refactor's proof;
  * component ``config`` (``ConfigSchema``) — the ``_<SNAKE>_CONFIG =
    ConfigSchema([...])`` schema block, the ``ConfigSchema``-first sorted
    ``from runtime import``, the plugin dict ``'Config'`` key, and a
    ``config.<field>`` read lowering to ``_revl_config['field']``;
  * method-body ``effect`` / saga ``emit ... compensate`` — the per-request
    accumulator join ``_revl_frame.adopt(_revl_ctx.effect(<fn>, <label>))`` with
    the shared ``_counter`` threaded through the whole component (the
    ``_effect_N`` / ``_emit_N`` closure names and the ``{comp}.{provide}.{method}
    #{n}`` ``_label``).

Deliberately OUT (excluded from the corpus, deferred to Path B slice 5+):
the canonical ABI. Spawn/instances, async colouring (coloured fns, async
operations, the await-seed), destructuring ``let``, the activation-body
``await`` step and the in-file ``test`` / ``lifecycle test`` / ``fault test``
sections are ported since item 391. Realm placements (``isolate``/``intercept``/``routes``)
are ported since item 391's placement slice. Method-body ``let-effect`` is emitted (the
``_revl_frame.acquire`` form) but NOT cross-checked this slice: the surface admits
``spawn`` or result-declared host acquisitions there, whose ``cexpr`` lands in
slice 5; it rejects bound witnessed acquisitions. ``let_pattern``
(destructuring) is still unimplemented here but is no longer a *permanent*
exclusion: item 179 made the reference's destructure temp deterministic (a
per-``_Lines`` counter, not ``id(node)``), so a future slice can port it.

Item 429 expands the exact workload with existing-tree inputs and authored
cache-pure, witnessed/setup, inlining, Float, ADT, optional-field and component
expression edges. Every residual function and construct is classified in the
Python ledger entries with source sites and representative inputs. The boundary
tests below pin real exclusions separately; they are NOT positive CORPUS inputs.

Restored by item 317 (was OUT as of item 247, docs/design/teardown-contract.md):
``services_body.rvl`` exercises the ACTIVATION-BODY ``emit ... compensate ...``
saga. The py runtime flip (``backends/python/emit.py``'s ``_body_step``) emits
``yield _revl_frame.compensation(lambda: ...)`` — a first-class COMPENSATION
entry on ``Frame``'s shared LIFO stack, two-phase-abort aware — instead of the
old bare ``yield lambda: ...`` disposer. Item 317 ported the SAME change into
``selfhost/emit_py.rvl``'s ``body_step`` (the compensated-``emit`` branch), so
the two are byte-identical again and the fixture is back in the corpus.
``services_method_effects.rvl`` is unaffected and stays IN:
its PROVIDE-METHOD ``emit ... compensate ...`` (``_method_step``) is a
different, request-scoped feature (registered post-commit, governed by
``backends/python/replay.py``'s ``:back`` stepping) that this slice does not
touch.
"""

import copy
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))

from _boundary_witness import shared_witness_token_reason  # noqa: E402
from _builtin_cases import serve_builtin_cases  # noqa: E402

CORPUS_DIR = ROOT / "tests" / "fixtures" / "emit_py_corpus"
CORPUS = [
    # function-only documents (slice 1); still byte-exact after the value_*
    # navigation rewrite (slice 2, item 185) — the refactor's own proof
    "arith.rvl",       # bounded int/int32, division/modulo, comparisons, unary
    "bitwise.rvl",  # Int32 bitwise & | ^ << >> and unary ~ (item 366, item 391 self-host port)
    "strings.rvl",     # the stdlib string builtins and `${…}` interpolation
    "control.rvl",     # while/for/if, match (Some/None/wildcard), sync arrow
    "records.rvl",     # record literal, functional record update, list literal
    "direct_reads.rvl",  # issue #3407: direct reads of records built here, dispatch kept elsewhere
    "optionals.rvl",   # optional-call chaining (opt receiver)
    "mixed.rvl",       # a cross-section of the above in three functions
    "user_names_like_temps.rvl",  # user locals spelled like emitter temporaries (issue #2913)
    "extern_param_names.rvl",  # an inline extern body's parameters keep their spelling (issue #3604)
    "chains.rvl",  # long chains of any operators written flat, both renderers (issues #3403, #4248)
    # component/service documents (slice 2, item 185)
    "services_basic.rvl",    # SERVICES table, req/provide, effect accumulator, a provide method
    "services_timers.rvl",   # every/after timers -> schedule_* import + cancel inverses
    "services_methods.rvl",  # provide methods: params, un-specialized bin, builtin, ternary
    "services_body.rvl",     # let-effect, if-guard + fail, activation-body saga `emit ... compensate` (Frame.compensation, item 317)
    # item 436 F3 / item 429 exit (3): the corpus reached the FN-body match
    # (control/mixed/result) but never the COMPONENT one, so `cmatch_branch`'s
    # binder decision had no oracle over it. Added FAILING FIRST, and the
    # component half of F3's binder-free arms was the divergence it caught.
    "services_match.rvl",    # a match in a provide-method body: the body-IS-the-bind, unread-bind and read-bind arms, over an ADT and an Opt
    # issue #2715 review: a mixed Int/Float equality in a PROVIDE-METHOD body.
    # The component renderer's `widen` branch is separate from the module-fn
    # `_expr` and no corpus document reached it (the statement ledger saw the
    # two new lines as uncovered), while `cexpr` ignored the marker entirely.
    # Both operand orders and `!=` are covered, so a one-sided fix cannot pass.
    # It sits in `tests/noncensus_corpus/` because it is an emitter-oracle
    # document, not a breadth program: keeping it out of the census directories
    # leaves the committed census program set unchanged.
    "../../noncensus_corpus/services_int_float_equality.rvl",
    # issue #721 / item 458: provide-method CONTROL FLOW (`if`/`else`/`while`/
    # `for`/`break`/`continue`, items 548 and 681), which is the shape a
    # ternary-chained dispatch migrates to once the hoist helpers come out. The
    # corpus reached a provide-method `if` exactly once before this document
    # (shadowing_near_misses.rvl: one arm, no else, no emission, no loop) and
    # reached a method `while`/`for`/`break`/`continue` not at all, so
    # `_method_control` had no oracle over it. Added FAILING FIRST — the port
    # answered `<<UNSUPPORTED-METHODSTEP:if>>` three times over and dropped
    # every route the document declares.
    "services_control_flow.rvl",
    # a VALUE-position emission in a provide-method body (`return emit f(x)`,
    # `let r = emit f(x)`, a reassignment, and one in each `if` arm). The
    # marker leaves no trace on the IR node, so both emitters read the extern's
    # class and fire an `emission` extern through `_revl_extern_emit`. Added
    # FAILING FIRST: both rendered a bare call the recorder never saw.
    "services_value_emission.rvl",
    # a `${…}` template in a provide-method body: the COMPONENT-path `format`
    # node (a fn body lowers `${…}` to `interp` instead), emitted as
    # `_revl_fmt('<template>', args)` with `fmt as _revl_fmt` pulled into the
    # `from runtime import` line. The self-host `cexpr` had no `format` site
    # (it rendered `<<UNSUPPORTED-CEXPR:format>>`) and dropped the import — the
    # `kind=format` py-tier emitter gap the coverage ledger recorded. Covers a
    # single name arg, two args, the A4 literal-`$` escape, and a `bin` arg.
    "services_interp.rvl",
    # item 391: a host builtin in a component body (`kind=host`): `Map.new()`,
    # `Pool.open(..)`, `Job.run(..)` in effect/undo/compensate position, and
    # (its own document, because selfhost/lower.rvl does not lower it) a bare
    # `Stream.source()`, with each root in the sorted `from runtime import`.
    # The port answered `<<UNSUPPORTED-CEXPR:host>>`, the only marker on 242
    # documents in the whole-tree survey. Both added FAILING FIRST. A
    # replay-declaring `Stream.source()` is still refused by name, see
    # test_a_declared_stream_replay_is_named_not_dropped below.
    "services_host.rvl",
    "services_host_stream.rvl",
    # item 391: component shapes the port used to DROP without a marker (a
    # divergence the host marker had been hiding). Each is ported now:
    #   emit_py_placement.rvl - a routed require read in a provide method (the
    #     `_revl_route_<key>` proxy, the router class, `realm_label`), plain
    #     `isolate` placements, the commutative/idempotent service-table
    #     flags, and method inverses that pin a reassigned `var` by value;
    #   realm_intercept.rvl - the dict-form inject an `intercept` declares;
    #   async_effects.rvl - the `'async': True` table flag, and awaited
    #     effect/let-effect/emit steps in an `async def` activation body;
    #   cas_runtime.rvl - the result-guarded `Map.cas` undo, in an activation
    #     body and in a provide method (with a pinned capture);
    #   erase_receipt.rvl - the compensation an emission extern declares on
    #     itself (item 254), registered after the fire.
    # All failed first against the port that dropped them.
    "../emit_py_placement.rvl",
    "../emit_ts_corpus/realm_intercept.rvl",
    "../emit_ts_corpus/async_effects.rvl",
    "../emit_ts_corpus/cas_runtime.rvl",
    "../erase_receipt.rvl",
    # item 391: the last py byte divergences in the whole-tree survey, each
    # added FAILING FIRST against the port that diverged on it:
    #   emit_py_builtin_shadow.rvl - a user `fn len` / `fn bytes` and the
    #     `len_`/`sorted_` ladder. The port escaped Python keywords only, so
    #     its `def len` rebound the builtin every emitted `.length()` calls:
    #     `count([1, 2, 3])` answered 99 (test_builtin_shadowing_* below runs
    #     it). It sits beside emit_py_corpus/ because selfhost/lower.rvl does
    #     not reproduce the frontend's own renaming of these names, which
    #     tests/test_selfhost_lower_ir.py (which globs that directory) would
    #     report as a lower gap;
    #   maps.rvl - the #957 `Map` subscript through `_revl_map_index`;
    #   extern_config.rvl - a config extern's `_revl_extern_config` helper and
    #     its `_revl_config` first local;
    #   stdlib/fs.rvl - an extern carrying a host `ref` opens the module's
    #     `import inspect` / `_REVL_REFS` header.
    "../emit_py_builtin_shadow.rvl",
    "maps.rvl",
    "extern_config.rvl",
    "../../../stdlib/fs.rvl",
    # item 391: the activation-body `await` step and the in-file test sections,
    # the two largest refused families in the whole-tree py survey (59 and 37
    # documents refused for nothing else). Each document below failed against
    # the port that named these instead of emitting them:
    #   components_await.rvl - `await <expr>` plus the A1 iteration yield, in
    #     the `async def` body it forces;
    #   fuzz_go_e6afacd3.rvl - plain `test` blocks: the `REVL_TESTS` section;
    #   uxprobe2_jobs.rvl - plain and lifecycle tests in one document: the
    #     lifecycle harness, the `asyncio` import, `_REVL_IDEMPOTENT`, and the
    #     load/call/unload/assert/`assert no residue` driver steps;
    #   advance.rvl - a lifecycle `advance` (the clock coeffect and its import);
    #   model_store_sqlite.rvl - a lifecycle `abort` (the session-commit owner);
    #   uxprobe2_fault.rvl - the `REVL_FAULT_TESTS` manifest.
    "../emit_ts_corpus/components_await.rvl",
    "../../../examples/regressions/fuzz_go_e6afacd3.rvl",
    "../../../examples/uxprobe2_jobs.rvl",
    "../../../backends/go/scenarios/advance.rvl",
    "../../../examples/model_store_sqlite.rvl",
    "../../../examples/uxprobe2_fault.rvl",
    #   emit_py_test_sections.rvl - the section shapes those documents leave
    #     out: empty test bodies, `load ... with`, a bound call through an
    #     `idempotent` provider (the `_REVL_IDEMPOTENT` map), a fault test's
    #     config.
    "../emit_py_test_sections.rvl",
    # issue #2378: a lifecycle `load` of a component whose activation holds a
    # `fail` (the `_REVL_ACTIVATION_FAILS` table and the load check).
    "../emit_py_activation_fail.rvl",
    # item 391: the await-seed (item 92), the async-coloured timer (item 170)
    # and destructuring `let` (item 179), each refused by name before:
    #   async_colour.rvl - coloured `async def` fns awaiting each other, an
    #     async extern, an async-typed parameter, and an awaited match arm;
    #   async_arrow_arg.rvl - async arrows: a coroutine tail call stays the
    #     plain lambda, a sync body goes through `_revl_as_async`;
    #   async_module_local.rvl - an async local in a coloured fn;
    #   services_async.rvl - `async def` provide operations awaiting async
    #     service operations through their required keys;
    #   async_arrow_emission.rvl - an async provide operation passing an async
    #     arrow over a required key's emission;
    #   async_timer.rvl - a timer body reaching an async operation: the
    #     in-flight window, the task spawn and the cancelling inverse;
    #   destructure.rvl, destructuring.rvl - record and list `let` patterns,
    #     the rest binding, and the section's destructure counter.
    "async_colour.rvl",
    "async_arrow_arg.rvl",
    "../emit_ts_corpus/async_module_local.rvl",
    "../emit_ts_corpus/services_async.rvl",
    "../emit_ts_corpus/async_arrow_emission.rvl",
    "../../../examples/async_timer.rvl",
    "destructure.rvl",
    "../emit_ts_corpus/destructuring.rvl",
    #   emit_py_async_shapes.rvl - the async shapes those leave out: the
    #     `_revl_as_async` lift, awaited match binders (and the walrus-temp
    #     exception), an `await` statement, an awaited host-extern emission and
    #     an awaited match in an async operation, and an async timer that
    #     mixes an inline sync emission with a spawned async one.
    "../emit_py_async_shapes.rvl",
    # item 391: instance-parametric components (docs/design-v2-instances.md),
    # refused by name before: `spawn` plugs a child instance and returns its
    # handle (`spawn as _revl_spawn`), `instance-get` reads a provision off the
    # handle. spawn.rvl and instance_get.rvl are the minimal shapes,
    # accessor.rvl reads two provisions off two handles, tenant_attenuation.rvl
    # spawns two attenuated workers.
    "../emit_ts_corpus/spawn.rvl",
    "../emit_ts_corpus/instance_get.rvl",
    "../../../backends/go/scenarios/accessor.rvl",
    "../../../examples/tenant_attenuation.rvl",
    # emit_py_spawn_shapes.rvl: a two-key spawn (a realm tuple of more than one
    # entry) and an async operation emitted off a spawn handle, awaited.
    "../emit_py_spawn_shapes.rvl",
    # item 391: the item-130 stream surface, refused by name before at both of
    # its boundaries (the `subscribe` acquisition and the `every ... in` loop).
    # streams.rvl holds the policy, `buffer`/`drain`, `merge` fan-in, the
    # derived-stage chain and a typed-event handler; stream_130.rvl and
    # stream_event_130.rvl are the go tier's scenarios, stream.rvl the rust
    # one, comp_stream.rvl a subscription on a required stream.
    "streams.rvl",
    "../../../backends/go/testdata/stream_130.rvl",
    "../../../backends/go/testdata/stream_event_130.rvl",
    "../../../backends/rust/scenarios/stream.rvl",
    "../emit_rust_corpus/comp_stream.rvl",
    # item 391: a `deferred` emission (item 245) is enqueued on the session's
    # deferral queue, never fired at the call site; the port refused it by
    # name at both sites before. deferred_emission_call.rvl is the tree's
    # provide-method shape (every tier's refusal fixture holds the same code).
    # emit_py_deferred_shapes.rvl adds the activation-body site, the item-440
    # `keyed` and `declared` registers, and a deferred extern beside one that
    # fires through the `extern_emit` seam.
    "../emit_ts_refusals/deferred_emission_call.rvl",
    "../emit_py_deferred_shapes.rvl",
    # emit_py_deferred_register.rvl: the item-440 `keyed` and `declared`
    # registers on the enqueue (an inline test until #1651 let the self-host
    # gate read the `idempotent` modifier).
    "../emit_py_deferred_register.rvl",
    # Reference fixes followed by the port. emit_py_map_remove_nested.rvl
    # (issue #1632): a `Map.remove` whose receiver carries a `:=` temp is
    # evaluated through a lambda. emit_py_stream_builtin_bind.rvl (issue
    # #1646): an `every ... in` item named after a builtin is renamed once.
    "../emit_py_map_remove_nested.rvl",
    "../emit_py_stream_builtin_bind.rvl",
    # item 391: a call to a `validated` operation (item 257) goes through the
    # validate-on-response seam over the settled response, with the module's
    # item-513 grammar registry; the port refused it by name before.
    # validated_emission_operation.rvl is the tree's plain shape (every tier's
    # refusal fixture holds the same code); emit_py_validated_shapes.rvl adds a
    # tagged-union response, a record whose wire schema is rewritten, an async
    # operation awaited inside the seam (from an async provide method and from
    # an activation-body `await emit`, issue #1647), the provide-method site and an
    # uncalled validated operation that is still registered.
    "../emit_ts_refusals/validated_emission_operation.rvl",
    "../emit_py_validated_shapes.rvl",
    # Reference fix followed by the port, issue #1589: a timer firing registers
    # the compensation an emitted extern declares (`compensation_method`).
    "../emit_py_timer_compensate.rvl",
    # module-level declaration surface (slice 3, item 192)
    "types.rvl",       # `_emit_types`: record shape + variant classes, forward-ref quoting, gated `typing` import, `_py_type` (incl fn types)
    # docs/design/457 slice T1: the wellformed DECLARED-TYPE shapes, all legal.
    # The new gate phase is the reason this document exists — it can fail in the
    # accepting direction as easily as in the refusing one, and a rejection
    # fixture proves nothing about that half.
    "declared_type_shapes.rvl",
    "result.rvl",      # built-in Result (Ok/Err) classes, gated by a match on Ok/Err
    "floats.rvl",      # `_revl_ftoa` canonical Float->Str, gated by a float `${…}` interpolation
    # issue #721 — `%` on Float is its own helper here, because IEEE gives it a
    # VALUE at a zero divisor (NaN) where the Int `%` faults, and python's own
    # `%` raises there. Shared with the go corpus, which needs the same shapes.
    "../emit_go_corpus/float_rem.rvl",
    # item 548 / PR #703 (self-host port item 391): a Float `.to_str()` renders
    # through the canonical `_revl_ftoa`, byte-identical to a `${aFloat}`
    # interpolation. The frontend tags the builtin `recv: "Float"`; the emitter
    # had no site for the tag (`str(x)` for every receiver) and did not pull in
    # the helper for a to_str-only program — the `recv=Float` self-host gap the
    # coverage ledger recorded. No interpolation here, so the Float `to_str` is
    # the sole `_revl_ftoa` trigger; an Int `to_str` in the same fn stays
    # tag-less. Added FAILING FIRST (item 429 exit (3)).
    "float_to_str.rvl",
    "hostroots.rvl",   # host roots (Map/Pool/Job) in a fn body -> the sorted `from runtime import`
    # externs / config / method-body effects (slice 4, item 206)
    "externs.rvl",              # `_emit_externs`: verbatim `@py` body via stdlib/str.rvl::dedent (item 193) + splitlines
    "services_config.rvl",      # component `config`/`ConfigSchema`: schema block, ConfigSchema-first import, `Config` key, `config.<field>` read
    # item 550 (issues #1915/#1923): two names the config and type surfaces
    # spell that no earlier document did — a config field named after a Python
    # KEYWORD (the schema tuple's first element is a runtime dict KEY, so the
    # mangling every other identifier takes made the schema demand a field the
    # `load … with {…}` plug site never supplied) and a record field typed
    # `Value`, the NAMED erased-dynamic builtin that is never a DECLARED type
    # and so cannot be quoted as a forward reference. Added FAILING FIRST: the
    # port's `py_type` `Value` arm was unreached by all 70 prior documents,
    # which is what the line-coverage ledger reported.
    "keyword_config_value_field.rvl",
    "keyword_provision_key_3538.rvl",  # issue #3538: a keyword provision key is read by getattr
    "services_method_effects.rvl",  # method-body `effect` + saga `emit ... compensate`: the `_revl_frame.adopt` accumulator + `_label`/`_effect_N`/`_emit_N` counter
    "method_effect_coalesce.rvl",  # issue #3304: `adopt_bracket` for an absolute table inverse, `adopt` for a computed key
    "method_effect_withdraw.rvl",  # issue #3304: `adopt_remove` for a `remove` that restores a named value, `adopt` for a computed value or key
    # item 383 / 391 (self-host port) — the `.map`/`.filter`/`.reduce` transforms
    # desugar (frontend) to `list_map`/`list_filter`/`list_reduce` free calls; the
    # py tier lowers the function-value params, arrow args, and `f(x)` calls.
    "transforms.rvl",
    # item 421 F6 / item 429(d): the declared-`Secret[T]` markings the EMITTED
    # program carries at both ends: `@_revl_secret_result` on a `Secret[T]`-
    # returning extern (the origin, where a confidential value enters the value
    # world) and `_revl_mark_secret(...)` at the head of a provide method whose
    # service declares that param `Secret[T]` (the receiver), plus both names in
    # the sorted `from runtime import`. Added as a family that FAILED FIRST
    # (item 429 exit (3)/(5)): the corpus carried no `Secret[` at all, so the
    # oracle was green while the self-host emitted a program that DOES NOT
    # REDACT, a security divergence and not a parity nicety.
    "secrets.rvl",
    # item 421 F6 / item 256 §7: the declaration positions `secrets.rvl` does not
    # reach — a nested `Result[Secret[Str], Str]` extern return, a `Secret[T]`
    # module-fn parameter, an `Opt[Secret[Str]]` service parameter and, the one
    # this emitter had no site for at all, a `Secret[T]` COMPONENT CONFIG FIELD
    # (`_revl_ConfigSchema([...], secret=[...])`). Added to the corpus FIRST and
    # red on the missing `secret=[...]` argument, per item 429's standing rule:
    # the frontend (`selfhost/lower.rvl`) stamps a config field's `secret`, and an
    # emitter with no site for the stamp emits a schema the runtime cannot redact
    # from.
    "secrets_nested.rvl",
    # item 233 / 276 (self-host port per item 429(d)): the ASCII classification
    # builtins and `codepoint_at`. Added FIRST and red — `selfhost/emit_py.rvl`
    # rendered `<<UNSUPPORTED-BUILTIN:is_digit>>` for every one of them. No
    # corpus document called them, so the oracle was green while the self-host
    # could not emit a program that classifies a character, `selfhost/lexer.rvl`
    # (which calls all five) included.
    "classify.rvl",
    # docs/arithmetic.md's total division forms: the `_revl_checked_*` preamble
    # helpers and the `Ok`/`Err` gate they need. `selfhost/lower.rvl` already
    # lowered these as `builtin` nodes — the gap was emission-only, and invisible
    # for the same reason: nothing in the corpus divided totally.
    "checked_div.rvl",
    # docs/arithmetic.md's total checked_add/sub/mul: the per-form helper
    # and the Result they build, on every tier that holds this document.
    "checked_arith.rvl",
    # The same forms bound by a `let` and matched, with no `Result` in a signature.
    "checked_arith_read.rvl",
    # item 189: the Value dot-accessors. Byte-identical BY CONSTRUCTION on this
    # tier (the redirect happens in the frontend, so the emitter sees a plain
    # call) — the document is here so the emit oracle pins that property, while
    # tests/test_selfhost_lower_ir.py, which globs this directory, is the oracle
    # that actually sees the frontend gap.
    "value_accessors.rvl",
    # TAGGED ADT construction (`Ok`/`Err` and user variant cases). `result.rvl`
    # only MATCHES on Ok/Err and nothing in the corpus built a variant, so both
    # oracles agreed trivially while the self-host emitted
    # `<<UNSUPPORTED-EXPR:adt>>` and lowered every constructor as a call of a
    # function that does not exist — the self-host could not compile a program
    # that BUILDS a Result. Added red on both stages.
    "adt.rvl",
    "cache_pure.rvl",
    "witnessed.rvl",
    # item 421 F6 / item 243: the declared `Secret[T]` on a witnessed INVERSE's
    # parameter — the receiving end of the confidentiality `secrets.rvl` spells
    # at the producing end, and the only spelling that separates `secret_witness`
    # from `secret_return`. The py tier redacts by VALUE at the recorder, so both
    # sites that register the witness (the activation-body step and the
    # provide-method step) need this document; added FAILING FIRST, the port
    # emitted neither the registration nor the `mark_secret` import.
    "witnessed_secret.rvl",
    # item 243: the same receiver-position spelling with the witnessed extern
    # DECLARED BUT NEVER INVOKED. The reference adds the `mark_secret` import at
    # the emit site, so no registration means no import; the port's import line
    # is written before any body is rendered, so it has to walk the bodies to ask
    # the same question. Added FAILING FIRST against a gate keyed on the extern
    # table, which imported `mark_secret` where the reference did not.
    "witnessed_secret_unused.rvl",
    "branches.rvl",
    "inline.rvl",
    # item 306: the `arm_body_mentions` / `arm_body_is_bind` binder-scan
    # branches the corpus reached only through value-read binders — the
    # conservative object-KEY retention, the exhausted-LIST walk and the
    # `Some`/`None`-binder short-circuit. Each was emitted on both sides but run
    # by no document, so the byte-agreement oracle graded them trivially (#306).
    "match_binder_scan.rvl",
    # Whole-tree differential survey's greedy joint-line selection: each input
    # reaches a distinct branch on at least one side, with no copied fixtures.
    "../../../backends/typescript/tests/fixtures/fr1_loop.rvl",
    "../emit_go_corpus/control.rvl",
    "../../../backends/typescript/tests/fixtures/unique_writes.rvl",
    "../../../examples/v3_step_scheduler.rvl",
    "../../../backends/typescript/tests/fixtures/conformance.rvl",
    "../../../backends/typescript/tests/fixtures/fr3_json_int.rvl",
    "../emit_wasm_corpus/builtins.rvl",
    "../policy_agents.rvl",
    "../../../bench/codegen/go/probe2.rvl",
    "../../../bench/results/rerun-deepseek-v4-pro-20260826/12-replicator/v2/attempt-1.rvl",
    "../../../examples/java_match.rvl",
    "../../../backends/go/scenarios/emitted/timer/timer.rvl",
    "../emit_ts_corpus/unique_writes.rvl",
    "../emit_wasm_corpus/forloop.rvl",
    "../../../backends/typescript/tests/fixtures/str_scan.rvl",
    "../../../bench/codegen/python/programs/maps.rvl",
    "../../../src/revl/truc/components/cli.rvl",
    "../emit_rust_corpus/reserved_names.rvl",
    "../emit_rust_corpus/calls.rvl",
    # issue #1972: the computer-use UI transaction unit (item 522 slice 3,
    # issue #1369) — the one document that declares a computer-use capability,
    # so the one that holds the `ui_transaction` scope, the crossing marker on
    # each computer-use extern, the `compensate` thunk, the async unit, and a
    # method that reaches a crossing through a module `fn` and must get NO
    # scope (the IR marks it `"unit": "ui"`; the reference derivation does not).
    # NOT joined by the rust and java oracles: each records the construct this
    # document needs as an open gap (`selfhost_blind_spots.json`), and those two
    # oracle modules say why in their own `CORPUS` comment.
    "ui_transaction_unit.rvl",
    "to_char.rvl",  # Int.to_char, the primitive behind str_char (issue #2285)
    "list_index_guard.rvl",  # the inline List-index guard, every spelling (issue #2902)
    # issue #3611: `decode`/`encode` hand the runtime codec the record/variant
    # table their type reaches; an emitter oracle outside the census directories
    "../../noncensus_corpus/codec_decode_encode.rvl",
]


def _load_reference_emit():
    """The reference emitter, loaded by path so we compare against the exact
    file this slice mirrors (not whatever `revl` re-exports)."""
    spec = importlib.util.spec_from_file_location(
        "pyemit_reference", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_emitted() -> dict:
    """Compile selfhost/emit_py.rvl, emit python, exec it. The file's component
    wrapper makes the emitted module `from runtime import …`; the pure emitter
    functions under test never touch it, so a lazy stub suffices (as in the
    other self-host stage tests)."""
    ir = compile_files([str(ROOT / "selfhost" / "emit_py.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_emit_py.py", "exec"), namespace)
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
def test_selfhosted_emitter_is_byte_identical(emitted, reference, rel):
    """The self-hosted emitter's Python output == the reference's, byte-for-byte,
    for every interchange-IR document in the covered subset."""
    ir = compile_files([str(CORPUS_DIR / rel)])
    want = reference.emit(ir)
    got = emitted["emit_py_src"](ir)
    assert got == want, (
        f"self-hosted emitter diverged from the reference on {rel}\n"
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
    ir = compile_files([str(CORPUS_DIR / "branches.rvl")])
    legacy = _legacy_assert_ir(ir, keep_file=keep_file, keep_line=keep_line)
    want = reference.emit(legacy)
    got = emitted["emit_py_src"](legacy)
    assert got == want


def test_selfhosted_emitter_output_is_executable_python(emitted, reference):
    """A byte-identical output is trivially valid, but pin it: the emitted
    module for a corpus program compiles and its functions run."""
    ir = compile_files([str(CORPUS_DIR / "arith.rvl")])
    src = emitted["emit_py_src"](ir)
    ns: dict = {}
    exec(compile(src, "arith_emitted.py", "exec"), ns)
    assert ns["i64ops"](3, 4) == 3 + 4 - 3 * 4
    assert ns["divmod"](7, 2) == (
        7 // 2 + 7 // 2 + 7 // 2 + 7 % 2 + 7 % 2  # all same sign here
    )


def _run_chain(emit, source, *args):
    namespace: dict = {}
    exec(compile(emit(compile_source(source, "chain.rvl")), "chain.py", "exec"), namespace)
    return namespace["chain"](*args)


@pytest.mark.parametrize("operands, ty, arg, want", [
    pytest.param("x" + " / x" * 120, "Float", 2.0, 2.0 ** -119, id="div-120"),
    pytest.param("x" + " % 13 % 11 % 7" * 80, "Int", -1000, -1, id="rem-240"),
    pytest.param("x" + " == x" * 240, "Bool", True, True, id="eq-240"),
])
def test_a_long_chain_from_the_port_loads_and_runs(emitted, operands, ty, arg, want):
    """issue #4248: nested, CPython refuses each of these with `too many nested
    parentheses`; `/` at about 100 operators, the other two at 200."""
    source = f"fn chain(x: {ty}) -> {ty} = {operands}\n"
    assert _run_chain(emitted["emit_py_src"], source, arg) == want


# issue #4266: the `chain` node dropped the `interp_type` of the operator it
# replaced, so from 17 operands on a template printed python's `True`. The
# 16-operand cases (no chain node) and the compared one (its head stays a `bin`)
# never lost it: they pin the shapes beside the one that did.
@pytest.mark.parametrize("side", ["reference", "port"])
@pytest.mark.parametrize("shape", [
    f"{op}-{n}" for op in ("&&", "||") for n in (16, 17, 40)] + ["compared"])
def test_a_bool_chain_in_a_template_prints_the_revl_spelling(emitted, reference, side, shape):
    emit = reference.emit if side == "reference" else emitted["emit_py_src"]
    op, _, n = shape.partition("-")
    text = f" {op} ".join(["p"] * int(n)) if n else "p" + " == p" * 20
    source = "fn chain(p: Bool) -> Str { return `${" + text + "}` }\n"
    assert _run_chain(emit, source, True) == "true"
    assert _run_chain(emit, source, False) == "false"


def test_selfhosted_emitter_optional_chains_run(emitted):
    """Item 436's category-(i) hole, closed: `optionals.rvl` used to prove
    byte-agreement on `s?.length()` while NOTHING executed it, and both sides
    were emitting `(s).length()`, which raises `AttributeError` on a str. The
    corpus case now RUNS. It also pins the single-evaluation contract: a `??`
    left operand and a `?.` receiver are evaluated once, and the temp a nested
    chain in an ARGUMENT binds does not clobber the one above it."""
    ir = compile_files([str(CORPUS_DIR / "optionals.rvl")])
    src = emitted["emit_py_src"](ir)
    ns: dict = {}
    exec(compile(src, "optionals_emitted.py", "exec"), ns)
    assert ns["call_chain"]("abc") == 3
    assert ns["call_chain"](None) is None
    assert ns["call_chain2"]("ab") == "ab!"
    assert ns["call_chain2"](None) is None
    assert ns["defaulted"]({"k": "hit"}, "k", "fallback") == "hit"
    assert ns["defaulted"]({}, "k", "fallback") == "fallback"
    # `join` renders its argument before the receiver, so a shared temp here
    # would read the argument's value as the receiver
    assert ns["joined"]({"k": ["a", "b"]}, "k", "+") == "a+b"
    assert ns["joined"]({"k": ["a", "b"]}, "k", None) == "a-b"
    assert ns["joined"]({}, "k", "+") is None


def test_selfhosted_cache_pure_functions_execute_through_memo_wrapper(emitted):
    ir = compile_files([str(CORPUS_DIR / "cache_pure.rvl")])
    ns: dict = {}
    exec(compile(emitted["emit_py_src"](ir), "cache_pure_emitted.py", "exec"), ns)
    assert ns["twice"](4) == 8
    assert ns["cached_record"]({"x": 2, "y": 5}) == 7
    assert "_revl_uncached_twice" in ns
    assert ns["twice"] is not ns["_revl_uncached_twice"]


def test_inline_templates_preserve_argument_evaluation(emitted):
    ir = compile_files([str(CORPUS_DIR / "inline.rvl")])
    source = emitted["emit_py_src"](ir)
    ns = {}
    exec(compile(source, "inline_emitted.py", "exec"), ns)
    calls = []

    def next_value():
        calls.append(len(calls) + 1)
        return calls[-1]

    assert ns["run_inline"](4, next_value) == 23
    assert calls == [1, 2, 3, 4]
    assert ns["pure_arguments"]([1, 2]) == 7
    assert "a = next_()" in source
    assert "b = twice_inline(next_())" in source
    assert "c = ignores(next_())" in source
    assert "d = conditional_only(next_())" in source
    assert "return recursive_inline(x)" in source
    assert ns["guarded"](-1) == 0
    assert ns["guarded"](99) == 10
    assert ns["eager_calls"](5) == 5


def test_inline_callable_shadowing_is_rejected(tmp_path):
    from revl.lower import RevlError

    path = tmp_path / "shadowed.rvl"
    path.write_text("fn identity(x: Int) -> Int { return x }\n"
                    "fn shadowed(identity: (Int) -> Int) -> Int { return identity(3) }")
    with pytest.raises(RevlError, match="a module function of that name is in scope"):
        compile_files([str(path)])


def test_record_fields_and_component_expressions_execute(emitted, monkeypatch):
    class Frame:
        begin = drain = None

        def __init__(self, ctx, name):
            pass

        def install(self, body):
            list(body())

    runtime = types.ModuleType("runtime")
    runtime.Frame = Frame
    monkeypatch.setitem(sys.modules, "runtime", runtime)
    ir = compile_files([str(CORPUS_DIR / "branches.rvl")])
    ns = {}
    exec(compile(emitted["emit_py_src"](ir), "branches_emitted.py", "exec"), ns)
    services = {}
    ctx = types.SimpleNamespace(provide=lambda key: None, set=services.__setitem__)
    ns["ValuesProvider"]["apply"](ctx, {})
    shapes = services["values"]
    for record in ({}, types.SimpleNamespace(), None):
        assert ns["read_optional"](record) is None
        assert shapes.read_optional(record) is None
    for record in ({"value": 3}, types.SimpleNamespace(value=3)):
        assert ns["read_optional"](record) == 3
        assert shapes.read_optional(record) == 3
    assert shapes.length([1, 2]) == 2
    assert shapes.block_match(3) == 7
    assert shapes.block_match(None) == 0
    assert shapes.parse("12") == 12
    assert shapes.parse(None) is None
    assert type(ns["widen_float"](3)) is float


def test_witnessed_effects_register_each_success_once(emitted, monkeypatch):
    ir = compile_files([str(CORPUS_DIR / "witnessed.rvl")])
    source = emitted["emit_py_src"](ir)
    frames = []

    class Frame:
        begin = drain = None

        def __init__(self, ctx, name):
            self.name = name
            self.entries = []
            frames.append(self)

        def install(self, body):
            list(body())

        def transactional(self, inverse, witness, **kwargs):
            self.entries.append(("activation", inverse, witness, kwargs))

        def transactional_method(self, inverse, witness, **kwargs):
            self.entries.append(("method", inverse, witness, kwargs))

    runtime = types.ModuleType("runtime")
    runtime.Frame = Frame
    # issue #1932: `Ok`/`Err` are no longer written into the emitted module —
    # it imports them from the shared runtime — so the stub serves the real
    # classes rather than a second copy.
    serve_builtin_cases(runtime)
    # issue #1504: a witnessed extern carries the E-Stop gate; no halt here
    runtime.estop_gated = lambda name: (lambda fn: fn)
    monkeypatch.setitem(sys.modules, "runtime", runtime)
    ns = {}
    exec(compile(source, "witnessed_emitted.py", "exec"), ns)
    acquired, restored = [], []

    def stash(path):
        acquired.append(path)
        if path == "fail":
            return ns["Err"]({"code": "missing"})
        return ns["Ok"]({"path": path, "ordinal": len(acquired)})

    ns.update(stash=stash, unstash=restored.append)
    services = {}
    ctx = types.SimpleNamespace(provide=lambda key: None, set=services.__setitem__)
    ns["Stasher"]["apply"](ctx, {})
    ns["MethodStasher"]["apply"](ctx, {})
    services["stashing"].save("success")
    services["stashing"].save("fail")
    assert acquired == ["payload", "second", "activation", "success", "success", "fail", "fail"]
    assert [len(frame.entries) for frame in frames] == [2, 3]
    assert [entry[0] for entry in frames[1].entries] == ["activation", "method", "method"]
    for frame in frames:
        for mode, inverse, witness, kwargs in frame.entries:
            # item 872: the DECLARED `witnessed[fs]` set rides on every
            # registration, activation or method, which is what the recorder
            # turns into the step's `scope`.
            want = {"scope": {"caps": ["fs"]},
                    # issue #1369: the named inverse, its arguments evaluated
                    # against the `Ok` witness, for the WAL descriptor.
                    "call": {"receiver": None, "method": "unstash",
                             "args": [witness]}}
            if mode == "activation":
                want.update(undo_idempotent=True, register="declared")
            assert kwargs == want
            inverse(witness)
    assert [witness["ordinal"] for witness in restored] == [1, 2, 3, 4, 5]
    assert "saved = _revl_wit2" in source
    assert "_revl_wit3 = stash(path)" in source


@pytest.mark.parametrize("body, message", [
    ('component C { if (true) { effect stash("x") } }',
     "only `fail` .* may appear in a component guard"),
    ('service S { emission fn save() }\n'
     'component C provides s: S { provide s { fn save() {'
     ' let saved = effect stash("x") } } }',
     "only `spawn`"),
])
def test_witnessed_source_boundaries_are_frontend_rejections(tmp_path, body, message):
    from revl.lower import RevlError

    source = (CORPUS_DIR / "witnessed.rvl").read_text(encoding="utf-8").split("component Stasher")[0]
    path = tmp_path / "witnessed_boundary.rvl"
    path.write_text(source + body)
    with pytest.raises(RevlError, match=message):
        compile_files([str(path)])


def test_selfhosted_emitter_lowers_components_and_services(emitted):
    """Beyond byte-identity: a component/service document actually drives the
    slice-2 path — the emitted module populates SERVICES and COMPONENTS and its
    plugin dict / apply closure exec cleanly (with the runtime stubbed)."""
    ir = compile_files([str(CORPUS_DIR / "services_basic.rvl")])
    src = emitted["emit_py_src"](ir)
    assert "def _backing_apply(_revl_ctx, _revl_config):" in src
    assert "yield _revl_ctx.provide('health')" in src
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    prev = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        ns: dict = {}
        exec(compile(src, "services_basic_emitted.py", "exec"), ns)
    finally:
        if had:
            sys.modules["runtime"] = prev
        else:
            del sys.modules["runtime"]
    assert set(ns["SERVICES"]) == {"Store", "Health"}
    assert set(ns["COMPONENTS"]) == {"Backing", "Reader"}
    assert ns["Backing"]["inject"] == ["store"]
    assert ns["Reader"]["inject"] == ["store"]


def test_selfhosted_emitter_in_file_tests_pass(emitted):
    """The .rvl file's own `test` blocks run under the python backend."""
    tests = emitted.get("REVL_TESTS")
    assert tests and len(tests) >= 4, "expected the file's test blocks in REVL_TESTS"
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()


# The service-wide `commutative` flag is a line of its own in the SERVICES table.
# It is not a CORPUS document: the self-host gate refuses `commutative service`
# ("unexpected declaration"), which the gate/reference census would report as a
# false reject for any file under a census directory.
COMMUTATIVE_SERVICE_SRC = """commutative service Tally {
  commutative emission fn add(n: Int)
  fn total() -> Int
}
component Books provides tally: Tally {
  let cells = effect Map.new() undo cells.drop()
  provide tally {
    fn add(n) {
      effect cells.insert("n", n) undo cells.remove("n")
    }
    fn total() = 0
  }
}
"""


def test_selfhosted_emitter_renders_a_commutative_service(emitted, reference, tmp_path):
    path = tmp_path / "commutative.rvl"
    path.write_text(COMMUTATIVE_SERVICE_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    assert "    'Tally': {\n        'commutative': True,\n" in want
    assert got == want


# The builtin-shadow guard is a VALUE property, not only a byte one: run the
# port's module and ask for the length the user's `fn len` would hijack.
def test_builtin_shadowing_leaves_the_emitted_length_alone(emitted):
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_py_builtin_shadow.rvl")])
    namespace: dict = {}
    exec(compile(emitted["emit_py_src"](ir), "builtin_shadow.py", "exec"), namespace)
    assert namespace["count"]([1, 2, 3]) == 3
    assert namespace["len_"]([1, 2, 3]) == 99
    assert namespace["total"]([1, 2, 3]) == 17


# Capability-bound secrets (item 256 Slice 1) on an emission extern. Not a
# CORPUS document: the self-host gate refuses the top-level `secret ... for`
# declaration ("unexpected token at top level"), which the gate/reference
# census would report as a false reject for any census-directory document.
EXTERN_SECRETS_SRC = """secret openai_key for model.complete
extern emission[model.complete] fn complete(p: Str) -> Str = @py { return p + openai_key[:0] }
extern emission[model.complete] fn embed(p: Str) -> Str = @py {
  return p
}
extern pure fn note(p: Str) -> Str = @py { return p }
"""


def test_selfhosted_emitter_binds_an_extern_secret(emitted, reference, tmp_path):
    path = tmp_path / "secrets.rvl"
    path.write_text(EXTERN_SECRETS_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    assert want.count("openai_key = _revl_secret('openai_key')") == 2
    assert got == want


# A `@py ref` extern with no inline body is a lazy import thunk in the
# reference (item 396 option B). The port refuses it by name rather than emit a
# `def ... pass` that would return None for every call.
def test_a_py_ref_extern_is_named_not_emitted_empty(emitted, reference, tmp_path):
    host = tmp_path / "host"
    host.mkdir()
    (host / "engine.py").write_text("def do_engine(x):\n    return x\n")
    path = tmp_path / "ref.rvl"
    path.write_text('extern pure fn engine(x: Str) -> Str\n'
                    '    = @py ref do_engine from "host/engine.py"\n')
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    assert "from host.engine import do_engine as _f" in want
    assert "<<UNSUPPORTED-EXTERN:py-ref engine>>" in got
    assert "def engine(" not in got
    reason = shared_witness_token_reason(want, "<<UNSUPPORTED-EXTERN:py-ref engine>>")
    assert reason is None, reason


@pytest.mark.parametrize("fixture, marker", [
    ("extern_param_keyword.rvl", "<<UNSUPPORTED-EXTERN:param f from keyword>>"),
    ("extern_param_scaffolding.rvl",
     "<<UNSUPPORTED-EXTERN:param g _revl_config scaffolding>>"),
])
def test_an_inline_extern_parameter_the_reference_refuses_is_marked_by_the_port(
        emitted, fixture, marker):
    """The port has no refusal channel: where the reference refuses an inline
    extern's parameter by name (issue #3604), it answers a named marker."""
    ir = compile_files([str(REFUSALS_DIR / fixture)])
    got = emitted["emit_py_src"](ir)
    assert marker in got
    assert "def f(" not in got and "def g(" not in got


# A `Stream.source()` that DECLARES its replay backlog (item 130 §4.5) is the
# one `host` shape the port still refuses. The reference renders the
# declaration as a keyword argument (`_replay_kwarg`); the port answers the
# named `host` marker rather than emitting the bare call, which would drop the
# backlog silently. It cannot be a CORPUS document yet: the self-host gate
# refuses the `replay(...)` clause with G1, so the gate/reference census would
# report a false reject for any file under a census directory. Hence the
# inline source, which pins both replay shapes.
STREAM_REPLAY_SRC = """component Backlog {
  let src = effect Stream.source() replay(8) undo src.close()
}
component Durable {
  let src = effect Stream.source() replay(from: "orders") undo src.close()
}
"""


def test_a_declared_stream_replay_is_named_not_dropped(emitted, reference, tmp_path):
    path = tmp_path / "replay.rvl"
    path.write_text(STREAM_REPLAY_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    for declared in ("src = Stream.source(replay={'count': 8})",
                     "src = Stream.source(replay={'cursor': 'orders'})"):
        assert declared in want
        assert declared not in got
    assert "src = Stream.source()" not in got
    assert got.count("<<UNSUPPORTED-CEXPR:host>>") == 2
    reason = shared_witness_token_reason(want, "<<UNSUPPORTED-CEXPR:host>>")
    assert reason is None, reason


# The consumer half of item 130 §4.5: a `subscribe` that ASKS for a backlog.
# The reference appends a `replay=` keyword to the subscribe call; the port
# answers a named marker rather than the bare call, which would subscribe live
# and drop the requested backlog silently. A plain subscription of a source
# that declares a backlog is still emitted: the refusal is the request, not the
# source. Inline for the reason the source declaration above is: the self-host
# gate refuses the `replay(...)` clause.
SUBSCRIBE_REPLAY_SRC = """component Backlog {
  let src = effect Stream.source() replay(8) undo src.close()
  let sub = subscribe src replay(2) undo sub.close()
}
component Durable {
  let src = effect Stream.source() replay(from: "orders") undo src.close()
  let sub = subscribe src replay(from: "orders") undo sub.close()
}
component Live {
  let live = effect Stream.source() replay(8) undo live.close()
  let sub = subscribe live undo sub.close()
}
"""


def test_a_subscribe_replay_request_is_named_not_dropped(emitted, reference, tmp_path):
    path = tmp_path / "subscribe_replay.rvl"
    path.write_text(SUBSCRIBE_REPLAY_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    for asked in ("replay={'count': 2}", "replay={'cursor': 'orders'}"):
        assert f"Stream.subscribe(src, 'error', _revl_ctx, {asked})" in want
        assert asked not in got
    assert "Stream.subscribe(src, 'error', _revl_ctx)" not in got
    assert got.count("<<UNSUPPORTED-CEXPR:subscribe>>") == 2
    plain = "sub = Stream.subscribe(live, 'error', _revl_ctx)"
    assert plain in want and plain in got
    reason = shared_witness_token_reason(want, "<<UNSUPPORTED-CEXPR:subscribe>>")
    assert reason is None, reason


# A `validated` operation with a `retry` budget (item 257 Slice 2). The
# reference re-fires the completion through `_revl_validate_retry` and threads
# the item-121 completion site through it; the port carries neither, so it
# names the crossing rather than emitting the plain one-attempt seam, which
# would drop the budget silently. The plain seam beside it is still emitted.
VALIDATED_RETRY_SRC = """service Model {
  emission validated retry 2 fn complete(h: Str) -> Str
  emission validated fn once(h: Str) -> Str
}
component Agent requires model: Model {
  emit model.complete("p")
  emit model.once("q")
}
"""


def test_a_validated_retry_budget_is_named_not_dropped(emitted, reference, tmp_path):
    path = tmp_path / "validated_retry.rvl"
    path.write_text(VALIDATED_RETRY_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    assert "_revl_validate_retry(lambda: _revl_ctx.model.complete('p'), 2," in want
    assert "model.complete('p')" not in got
    assert got.count("<<UNSUPPORTED-CEXPR:__validated__>>") == 1
    once = "_revl_validate(_revl_ctx.model.once('q'), {'type': 'string'}, 'Agent', None, 'Model.once')"
    assert once in want and once in got
    reason = shared_witness_token_reason(want, "<<UNSUPPORTED-CEXPR:__validated__>>")
    assert reason is None, reason


# ---------------------------------------------------------------------------
# The in-file test sections (issue #1123, then item 391).
#
# The ports used to emit NOTHING for in-file `test` / `lifecycle test` /
# `fault test` sections, then one named marker per test. The py port now emits
# all three sections byte-for-byte; these minimal sources keep each section's
# smallest shape pinned beside the CORPUS documents that carry the larger ones.
IN_FILE_TEST_SRC = 'fn f() -> Bool { return true }\ntest "probe" { assert f() }'

LIFECYCLE_TEST_SRC = """service Ping { fn ping() -> Int }
component P provides p: Ping {
  provide p { fn ping() = 1 }
}
lifecycle test "probe" {
  load P
  assert true
}
"""

# issue #3513: a `&&` chain that crosses a line, in a lifecycle body. Each
# operand is its own assert, and the driver renders it as a plain test does:
# the chain on one line, the operand that was false, both sides of a comparison.
LIFECYCLE_CHAIN_SRC = """service Ping { fn ping() -> Int }
component P provides p: Ping {
  provide p { fn ping() = 1 }
}
lifecycle test "probe" {
  load P
  let n = call p.ping()
  assert n > 0 && n == 1 &&
    n < 2
}
"""

FAULT_TEST_SRC = """service Ping { fn ping() -> Int }
component P provides p: Ping {
  let scratch = effect Map.new() undo scratch.drop()
  provide p { fn ping() = 1 }
}
fault test "probe" for P {
  fail at step 1
  assert no residue
}
"""

from test_py_comment_only_blocks_2284 import COMPONENT_CASES, FN_CASES  # noqa: E402

COMMENT_ONLY_CASES = {**FN_CASES, **COMPONENT_CASES}


# issue #2284: a block whose body holds only a comment lowers to no steps (or,
# for a `@py` extern, to comment lines only); both emitters close it with `pass`.
@pytest.mark.parametrize("name", sorted(COMMENT_ONLY_CASES))
def test_comment_only_blocks_agree(emitted, reference, tmp_path, name):
    path = tmp_path / f"{name}.rvl"
    path.write_text(COMMENT_ONLY_CASES[name])
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    compile(want, f"{name}.py", "exec")
    assert got == want


@pytest.mark.parametrize("source, reference_token", [
    pytest.param(IN_FILE_TEST_SRC, "REVL_TESTS.append(('probe', _revl_test_0))", id="in-file-tests"),
    pytest.param(LIFECYCLE_TEST_SRC, "sections.rvl:7: assert true\"", id="lifecycle-tests"),
    pytest.param(LIFECYCLE_CHAIN_SRC,
                 "sections.rvl:8: assert n > 0 && n == 1 && n < 2\\n  failed: n < 2\""
                 " + '\\n  left  = ' + repr(_revl_lhs)",
                 id="lifecycle-assert-chain"),
    pytest.param(FAULT_TEST_SRC, "REVL_FAULT_TESTS = [", id="fault-tests"),
])
def test_in_file_test_sections_agree(emitted, reference, tmp_path, source, reference_token):
    path = tmp_path / "sections.rvl"
    path.write_text(source)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    assert reference_token in want
    assert got == want


# issue #3139: a user `fn test_<i>` beside a test block. The generated test
# function took the module-scope name `test_<i>`, so the later `def` replaced
# the user's function and a host calling the `pub fn` by its source name ran
# the test body and got None. Both emitters now name the generated function
# `_revl_test_<i>`, inside the `_revl*` namespace `_ident` refuses a user
# identifier from entering; REVL_TESTS registration is unchanged in shape.
CLASH_TEST_SRC = ('pub fn test_0() -> Int = 41\n'
                  'pub fn answer() -> Int = test_0() + 1\n'
                  'test "first" { assert answer() == 42 }\n')

CLASH_LIFECYCLE_SRC = ('pub fn test_0() -> Int = 41\n'
                       'service Box { fn n() -> Int }\n'
                       'component BoxC provides box: Box {\n'
                       '  provide box {\n'
                       '    fn n() = 1\n'
                       '  }\n'
                       '}\n'
                       'lifecycle test "life" {\n'
                       '  load BoxC\n'
                       '  let k = call box.n()\n'
                       '  assert k == 1\n'
                       '  unload BoxC\n'
                       '}\n')


def test_generated_test_name_cannot_replace_a_user_fn(emitted, reference, tmp_path):
    path = tmp_path / "clash3139.rvl"
    path.write_text(CLASH_TEST_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    assert got == want
    lines = want.splitlines()
    assert sum(1 for l in lines if l.startswith("def test_0(")) == 1
    assert any(l.startswith("def _revl_test_0():") for l in lines)
    ns: dict = {}
    exec(compile(want, "<clash3139>", "exec"), ns)
    assert ns["test_0"]() == 41
    assert ns["answer"]() == 42
    (name, fn), = ns["REVL_TESTS"]
    assert name == "first"
    assert fn.__name__ == "_revl_test_0"
    fn()


def test_generated_lifecycle_test_name_cannot_replace_a_user_fn(emitted, reference, tmp_path):
    path = tmp_path / "clash3139life.rvl"
    path.write_text(CLASH_LIFECYCLE_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_py_src"](ir)
    assert got == want
    lines = want.splitlines()
    assert sum(1 for l in lines if l.startswith("def test_0(")) == 1
    assert any(l.startswith("def _revl_test_0():") for l in lines)
    assert "REVL_TESTS.append(('life', _revl_test_0))" in want


# item 560 / issue #1914: the one key pair the injective mangling cannot split
# ---------------------------------------------------------------------------
# `tests/fixtures/emit_py_refusals/host_identifier_collision.rvl` is the only
# input that reaches the namespaced branch of the mangling and the refusal arm of
# `_check_host_keys`, so `tools/selfhost_line_coverage.py` drives both halves
# over it. Its refusal text is asserted here.
REFUSALS_DIR = ROOT / "tests" / "fixtures" / "emit_py_refusals"


def test_a_host_identifier_collision_is_refused_by_name(reference):
    """A namespaced key and the unqualified key that already spells its mangled
    identifier are two DISTINCT wiring keys that must not land on one host
    identifier. The reference refuses to guess which one was meant, by name."""
    ir = compile_files([str(REFUSALS_DIR / "host_identifier_collision.rvl")])
    with pytest.raises(reference.EmitError,
                       match="both mangle to the Python identifier"):
        reference.emit(ir)


def test_a_pub_fn_spelled_like_an_emitter_temporary_is_refused_by_name(reference):
    """A host calls a pub fn by its own name, so the rename that lifts a user
    name off an emitter temporary cannot apply to it (issue #2913)."""
    ir = compile_files([str(REFUSALS_DIR / "pub_fn_temp_name.rvl")])
    with pytest.raises(reference.EmitError,
                       match="pub fn '_run' is spelled like the python emitter "
                             "temporary '_run'"):
        reference.emit(ir)


def test_an_inline_extern_keyword_parameter_is_refused_by_name(reference):
    """An inline `@py` body names its parameters itself, so one Python cannot
    bind is refused rather than renamed away from the body's spelling
    (issue #3604)."""
    ir = compile_files([str(REFUSALS_DIR / "extern_param_keyword.rvl")])
    with pytest.raises(reference.EmitError,
                       match="extern `f` parameter 'from' is a Python keyword"):
        reference.emit(ir)


# issue #2688: a declared ceiling is enforced or refused, never silently
# promised. A local wrapper the runtime meter cannot attribute exactly is
# refused at emit time by name. The two fixtures below are what
# `tools/selfhost_line_coverage.py` drives the refusal arms over, so they are
# not corpus documents (the reference REFUSES them, so there is no reference
# byte text to agree with) and their refusal text is pinned here.

def test_a_ceiling_wrapper_shape_is_refused_by_name(reference):
    """A payload-transforming, multi-call, looped, conditional or recursive
    wrapper would leave `net(calls=1)` under- or over-charged, so the reference
    refuses the document and names the capability and the shape."""
    ir = compile_files([str(REFUSALS_DIR / "ceiling_wrapper_shapes.rvl")])
    with pytest.raises(reference.CeilingUnattributable,
                       match=r"declared ceiling on `net\(calls=1\)`[^`]*"
                             r"payload-transforming call"):
        reference.emit(ir)


def test_a_value_position_ceiling_wrapper_is_refused_by_name(reference):
    """`let a = emit go("a")` never reaches `extern_emit`, so the meter cannot
    see it at all; the reference refuses the value-position wrapper by name."""
    ir = compile_files([str(REFUSALS_DIR / "ceiling_value_position_wrapper.rvl")])
    with pytest.raises(reference.CeilingUnattributable,
                       match=r"declared ceiling on `net\(calls=1\)`[^`]*"
                             r"value-position emission"):
        reference.emit(ir)
