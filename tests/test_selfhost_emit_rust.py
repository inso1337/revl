"""The self-hosted cordis-rs EMITTER (selfhost/emit_rust.rvl, roadmap item 191 —
Path B slice 1 for the Rust tier): compiled by revl, emitted through the python
backend, executed, and cross-checked BYTE-FOR-BYTE against the reference emitter
(backends/rust/emit.py's ``emit``) over a corpus of interchange-IR documents.

This has the exact shape of tests/test_selfhost_emit_py.py: two independent
implementations of one lowering — the reference Rust backend and its revl port —
are forced to agree, and the agreement is the strongest an emitter can be held
to on that corpus: the emitted Rust source must be identical to the last byte.
A divergence needs triage; either implementation can be wrong (item 429).

Every IR the frontend produces is ir_version 3, so the covered corpus is the
corner of the reference's v3 path (``_emit_v3`` -> ``_emit_v3_functions`` ->
``_render_expr`` / ``_v3_stmt``) that emits byte-identical with only the module
scaffold and the free-function bodies:

Covered subset (what emits byte-identical):
  * the module scaffold — ``_module_header(3)`` (banner, ``#![allow(..)]``,
    the ``use std::sync::Arc;`` / ``use cordis::Value;`` lines);
  * the v3 typed-core (slice 2) — ``_emit_v3_types`` (a record as a
    ``PartialEq``-deriving ``pub struct``, a variant as a serde-tagged
    ``pub enum``; a recursive case payload or record field at a containment
    cycle is ``Box``-indirected, and an unbuilt same-shape record twin lowers
    to ``pub type Twin = Canonical;``); record literals (``Struct { .. }`` with
    the by-value field clone) and field access; ADT construction
    (``Enum::Case`` / ``Enum::Case(arg)`` and the built-in Result/Option
    constructors); ``match`` over user variants (bind + nullary patterns, the ``_`` wildcard vs the
    appended ``unreachable!()``); user record/variant names in ``_rust_type``
    (``List[Point]`` -> ``Vec<Point>``); and the ``_V3Ctx`` type inference
    (``case_adt`` / ``case_payload`` / ``record_by_fields``);
  * ``_emit_v3_externs`` (issue 275) — each ``extern`` as a Rust ``fn`` carrying
    its verbatim ``@rs`` body, emitted BEFORE the free functions, plus the
    ``_V3Ctx.fn_returns`` seeding from the extern returns that types a ``let``
    bound to an extern call. A ``config``-schema extern and one with no ``@rs``
    body stay OUT (each takes a loud marker; the reference RAISES on the latter);
  * ``_emit_v3_functions`` — each module fn as a Rust ``fn`` with ``_rust_type``
    for scalar / ``List`` / ``Opt`` / ``Map`` / ``Result`` / user-type parameter
    and return types, ``pub`` visibility, and ``todo!()`` for an empty body;
  * ``_v3_stmt`` — let/assign (with the ``var_types`` seeding that drives
    by-value clone decisions), return, if/while/for, the bare-expr ``let _ =``,
    and assert;
  * ``_render_expr`` — lit, name, var (incl the ``Some``/``None``/``Ok``/``Err``
    constructors), bin (``??``, the bounded ``checked_add/sub/mul`` for
    Int/Int32, ``/`` as widened f64 true division, ``%``, comparisons,
    ``&&``/``||``, string ``+`` via ``format!``), un, the 2.0 ``callee``/``args``
    call with ``_by_value_arg`` cloning, the ``widen`` markers, index, list,
    maplit, the sync arrow, and non-float ``${..}`` interpolation;
  * the basic Str/List stdlib helpers and interprocedural read-only ``Str``
    borrowing, with owned public/callback signatures and closure captures;
    declared function types in parameter/return positions and nested-list
    loop bindings are covered by compiler-and-runtime ownership regressions.

Covered subset (slice 3, item 207) — the components/services + bridge surface:
  * ``_emit_service_traits`` — each ``service`` as a ``pub trait S: Send + Sync``
    with one ``&self`` method per op (scalar/generic param + return lowering);
  * ``_emit_component`` (the SIMPLE provider path only — no isolate/intercept and
    no effectful methods) — the empty provider ``struct``, its trait ``impl`` with
    a pure ``_pure_method_statements`` body, and the ``plugin_sync`` factory whose
    closure provisions each key via the ``provide`` body step (``Inject::none()``,
    no config application);
  * ``_emit_bridge`` — the whole erasure block a lone ``service`` forces: the
    ``_revl_rpc`` Unix-socket JSON-RPC preamble, a consumer ``S`Proxy`` + a
    provider ``_revl_dispatch_s`` per service (the SCALAR marshalling —
    ``String``/``i64``/``f64``/``bool``, the scalar-``Option`` return table, and
    ``()`` — via ``_bridge_arg_ser``/``_arg_extract``/``_ret_deser``/``_ret_ser``),
    and the fixed key/service/plugin/isolate/load routing tables over the provided
    keys.

Covered subset (slice 4, item 218) — the effectful/config/req component surface
(``_emit_component_new`` + the ``_emit_component_auto`` dispatch):
  * required services — the ``Inject::new([..])`` gate, the ``ctx.require::<Box<
    dyn S>>("key")?`` bindings, and the per-req ``Arc<Box<dyn S>>`` provider-
    struct capture read off ``self`` (``requires.rvl``);
  * method-body effects — a block-body ``emit`` STEP and an ``effect``/``undo``
    pair through ``self.ctx.effect(label, move || { .. })``, the
    ``ctx: Arc<cordis::Context>`` field, ``_method_undo_clones``, the item-101/114
    let-inference (a required-service call's declared return types the local so a
    later by-value use clones), and the ``drop`` -> ``drop_`` method rename
    (``effect_emit.rvl`` / ``effect_undo.rvl``);
  * component ``config`` — the ``<Comp>Config`` ``#[derive(Clone)]`` struct +
    ``Default``, the local ``let config = <C>Config { .. ..Default::default() }``
    application, the captured-config provide struct + the up-front
    ``__revl_provide_config`` clone, ``config.<field>`` -> ``self.config.<field>
    .clone()`` in a method, and the ``_revl_load`` typed-config construction from
    the JSON placement spec (``config.rvl`` / ``config_effect.rvl``);
  * the component-dialect expression kinds ``req``/``config``/``fn`` and the
    ``target``/``method`` call form, threaded through the shared renderer via the
    on-``ctx`` capture-rename map.

Deliberately OUT (excluded from the corpus, deferred to Rust Path B slice 5+):
the remaining ``_emit_component_new`` surfaces — timers / routers (``routes``),
``await``/``spawn``, ``isolate``/``intercept`` (and the realm placements
``_revl_realm``/``_revl_isolate_ctx`` non-empty arms), host ``let-effect`` binds
(``Pool``/``Map``/``Job``) and the item-114 host-Map undo-reclone, body-level
``effect``/``timer``/``fail``/``if`` steps, and the ``host``/``format``
component-dialect expression kinds; the host-object stubs (``Map``/``Pool``/
``Job``) and the timer/float/realm/spawn preamble helpers; and the
non-scalar bridge marshalling (Result/serde/``Vec<Value>``/opaque-``Value``
params and returns); functional record-update ``{r | f = e}`` (the
Rust reference itself *raises* on ``record_update`` — a structural exclusion, not
merely un-ported); the remaining stdlib families beyond the basic Str/List
helpers; the Value/serde erasure surface
(``_emit_bridge``, ``Pool``/``Map``/``Job`` host stubs); async coloring / spawn /
instances / realms; in-file ``test``/lifecycle-test emission; the
canonical Float->Str ``revl_ftoa`` (so float interpolation is excluded); the
escaping function types in unsupported container/field positions; the non-ASCII reaches of
``_string`` beyond the ASCII core; and ``let_pattern`` (the list form names a
temporary from the output-buffer length, which a second implementation cannot
reproduce).
"""

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))

CORPUS_DIR = ROOT / "tests" / "fixtures" / "emit_rust_corpus"
CORPUS = [
    "arith.rvl",     # bounded int/int32, / widening, %, comparisons, unary, ??
    "float_pub.rvl", # finite Float literals/arithmetic, Int->Float widening, pub fn
    "checked_div.rvl", # total checked division/modulo and Result matching
    "checked_arith.rvl",  # total checked_add/sub/mul (docs/arithmetic.md)
    "str_borrows.rvl",  # fixpoint signatures, owned boundaries, &str call sites
    "borrow_boundaries.rvl",  # callbacks, escaping captures, nested-list needles
    "borrow_shadowing.rvl",  # later/sibling bindings cannot hide function values
    "str_trim.rvl",  # Str.trim over the is_space set (issue #3361)
    "lengths.rvl",  # property length and scalar to_str, not just method length;
                    #   read-only List param borrow (`&[T]`) + call-site threading
                    #   (owned `&xs` and already-borrowed pass-through)
    "list_borrow_per_param.rvl",  # issue #2906: an escaping List param stays
                    #   owned while its read-only sibling is still lent
    "return_moves.rvl",  # issue #2905: a name read once in a `return` moves;
                    #   a second read or an arrow capture still clones
    "branch_edges.rvl",  # conditional targets, explicit widening, escape/void branches
    "component_edges.rvl",  # pure blocks, idempotence, scalar config/Option bridge
    "bitwise.rvl",  # Int32 bitwise & | ^ << >> and unary ~ (item 366, item 391 self-host port)
    "control.rvl",   # let/var/assign, if/else, while, for, bare-expr, assert
    "calls.rvl",     # free-function calls + the by-value clone / Copy-scalar split
    "strings.rvl",   # string `+` via format!, `${..}` interpolation, literals
    "lists.rvl",     # list literal, index, the sync arrow bound to a `let`
    "maps.rvl",      # the empty map literal and the Map/List generic type lowering
    "perf_shapes.rvl",  # item 437 — the `== "lit"` literal borrow, the `+`
                        #   self-append rewrite, and 437(d) the `==`/`!=`-operand
                        #   index borrow. 437 found NO fixture reached these
                        #   shapes, so the oracle stayed green over an unported
                        #   optimisation; this closes that (item 429)
    "perf_concat.rvl",  # issue #2468: the `concat` spelling of the 437(a)
                        #   self-append in a plain fn: `push_str` for a Str
                        #   receiver, `extend` for a List one, and the shapes the
                        #   rewrite declines.
    "perf_index.rvl",   # item 437d — a List index read in a read-only position
                        #   (an `==`/`!=` operand, a builtin receiver) borrows
                        #   rather than cloning the element; the owned `return`/
                        #   `let` cases keep the clone. No corpus fixture reached
                        #   the shape, so this closes the same 429 gap.
    "perf_field_index.rvl",  # item 437d — a FIELD read off a List index read
                        #   (`xs[i].kind == "lit"`, the shape the census found is
                        #   every remaining site) clones only the field, not the
                        #   whole element, and a read-only operand (`==`/`!=`, a
                        #   builtin receiver, an interpolation operand) strips even
                        #   that. Both tiers pinned so the port cannot fall behind
                        #   (item 429).
    "perf_arg_index.rvl",  # item 437d — a List index read in a `&str` builtin
                        #   ARGUMENT slot (`hay.startsWith(xs[i])`) borrows the
                        #   element place rather than cloning it; the owned
                        #   by-value free-fn argument keeps its clone. The
                        #   receiver/operand slots were already done; this pins
                        #   the argument slot on both tiers (item 429).
    "perf_iter.rvl",    # item 437f — a `for` iterable that is dead after the loop
                        #   MOVES instead of cloning. The self-host port never
                        #   cloned a for-iterable, so before the optimisation the
                        #   reference cloned and diverged here with no fixture to
                        #   catch it; this closes that 429 gap (the reused-but-live
                        #   clone lives in test_emit_rust.py — the port cannot
                        #   mirror it, so it cannot be a byte-agreement fixture).
    # slice 2 — the v3 typed-core:
    "records.rvl",   # record `type` -> `pub struct`, record literal + field clone,
                     #   field access, a record-typed field, List[Point] lowering
    "reserved_names.rvl",  # item 429(c): emitter-reserved names and underscore twins
    "variants.rvl",  # variant `type` -> serde-tagged `pub enum`, ADT construction
                     #   (nullary + payload), `match` (bind / nullary / `_` wildcard
                     #   vs `unreachable!()`), built-in Some/Ok coexisting
    # slice 3 (item 207) — the components/services + bridge surface:
    "service.rvl",       # one `service` trait + a simple-path provider component,
                         #   forcing the full `_emit_bridge` erasure block
    "services_multi.rvl",# two services, one component providing both — the bridge's
                         #   i64/bool/void marshalling and multi-provision routing
    # slice 4 (item 218) — the effectful/config/req component surface
    # (`_emit_component_new` + `_emit_component_auto` dispatch):
    "requires.rvl",      # required services on the SIMPLE path — the `Inject::new`
                         #   gate, `ctx.require` bindings, and the per-req struct
                         #   capture read off `self` in a pure method
    "effect_emit.rvl",   # a block-body `emit` STEP -> `_emit_component_new`: the
                         #   `ctx: Arc<cordis::Context>` field, the fire-and-forget
                         #   `let _ = self.store.write(..);`, and the req-call let
                         #   type inference driving the by-value clone
    "effect_undo.rvl",   # the revertible `effect`/`undo` pair — `method_undo_clones`,
                         #   the labelled `self.ctx.effect(.., move || { .. })`
                         #   registration, and the `drop` -> `drop_` method rename
    "config.rvl",        # component `config` on the SIMPLE path — `<Comp>Config`
                         #   struct + `Default` + application, the captured-config
                         #   provide struct, and the `_revl_load` typed construction
    "config_effect.rvl", # config + effectful: config capture in an effect body
                         #   (`self.config.banner.clone()`) + `__revl_provide_config`
    # item 217 — the v1 front-door: a components-ONLY document lowers to
    # `ir_version 1` (not v3), so it exercises the versioned `_module_header`
    # (version-1 banner + the SHORT `#![allow(dead_code, unused_variables)]`);
    # the covered service/comp body is byte-identical to the v3 path.
    "v1_components.rvl",
    # item 383 / 391 (self-host port) — the `.reduce` transform desugars to the
    # `list_reduce` free call; the rust tier lowers its `(A, T) -> A` param to
    # `impl Fn(i64, i64) -> i64` (the monomorphisable param position) + the arrow
    "transforms.rvl",
    # issue 275 / item 429 — the `_emit_v3_externs` section. No fixture declared
    # an `extern` before this one, so the oracle stayed GREEN while the self-host
    # emitted NO externs section at all (a silent drop, not a divergence: the
    # emitted module called `shout(..)` with no `fn shout` in it) and typed no
    # `let` from an extern's declared return (`tag(p)` where the reference emits
    # `tag(p.clone())`). An oracle catches divergence, not absence.
    "externs.rvl",
    # GHSA-mrqv-535q-jw3x A2 — a required-service method whose name is one the
    # smart pointer `Arc<Box<dyn Sv>>` implements (`clone`, `as_ref`, …) is
    # renamed by `_mname` (`clone` -> `clone_`) at the trait declaration, the
    # provider/proxy impls, the bridge dispatch, and the call sites, so the user
    # method is dispatched instead of the smart-pointer method. Byte-identical
    # across the reference and the self-host emitter.
    "smart_ptr_methods.rvl",
    # issue 1153 — the host-object and realm-placement corners. Neither shape
    # had a corpus document, so `#1149`'s 34/34 byte-agreement measurement was
    # VACUOUS on both: `emit_host_stubs` returned `[]` and the oracle agreed,
    # because nothing it compiled ever declared a host object, and the realm
    # placement match only ever emitted its `_ => ctx.clone()` fallthrough. An
    # oracle catches divergence, not absence (the same family as #1148's
    # transparent alias and #275's missing externs section).
    "comp_host_map.rvl",     # `let cache = effect Map.new() undo cache.drop()`:
                             #   the R1 live-resource counter, the `Map<V>` host
                             #   runtime, the `Arc<Map<V>>` provider field, the
                             #   `let-effect` acquisition prelude and its
                             #   `ctx.effect` inverse, and the host-Map call
                             #   convention (`get`/`remove` borrow the key)
    "comp_host_map_undo_local.rvl",  # a host-Map `insert(key, v)` whose undo
                             #   re-reads the moved body local `key`: the
                             #   `let key_undo = key.clone();` pre-clone (item
                             #   114, `_undo_reclone_locals`)
    "comp_let_binds_param_undo.rvl",  # issue #1723: `let key = k` before an
                             #   `effect ... undo` clones the parameter
                             #   (`let key = k.clone();`), as does `slot = v`;
                             #   a `let` of a body local stays a move
    "comp_opt_restore_undo_local.rvl",  # issue #1980: the admitted
                             #   restored-value inverse appends with `??`,
                             #   whose lowering consumes its left operand, and
                             #   its `undo` is a `match` that re-reads that
                             #   local (`let prev_undo = prev.clone();`,
                             #   `_acquire_moved_locals`)
    "comp_realm_isolate.rvl",# `isolate clock in realm("tenant_a")`: the
                             #   `_revl_realm` label-registry preamble and the
                             #   `ctx.isolate_with(..)` placement arm
    "comp_await_job.rvl",    # the activation-body `await` step and the
                             #   `plugin_async` + `|ctx, config| async move {`
                             #   lowering it forces on BOTH component paths, the
                             #   host async seam (`Job::run(..).await`) vs the
                             #   erased awaitable (a required-service call, item
                             #   131), the `host` component-dialect expression
                             #   kind, and the `Job` host stub — whose emitted
                             #   block was missing `pub struct Job;` itself.
                             #   No document awaited anything before this one.
    "comp_stream.rvl",       # the `Stream[T]` surface (item 130): the ~950-line
                             #   stream host runtime, the `subscribe` acquisition
                             #   with its policy/buffer operands, the `merge`
                             #   fan-in, the `filter`/`map`/`take` derived chain,
                             #   the blocking `await sub.next()`, and the
                             #   `every .. in` loop. No document subscribed to a
                             #   stream before this one, so all three were
                             #   measured vacuously at once. The typed-event
                             #   handler rides along: its contract line renders
                             #   the derived schema through python `json.dumps`
                             #   DEFAULTS, reproduced in pure revl.
    "comp_timer.rvl",       # the activation-body `timer` step (item 57): both
                             #   modes (`revl_schedule_every` / `_after`), the
                             #   per-timer required-service clone the `move`
                             #   firing closure needs, the derived cancellation
                             #   on the same `ctx.effect` ledger, the
                             #   per-COMPONENT counter, and the `uses_timer` gate
                             #   on the clock/scheduler preamble. No document
                             #   armed a timer before this one.
    "comp_body_steps.rvl",   # the activation-body steps other than `provide`:
                             #   the bare `effect`/`undo` bracket over a required
                             #   service, the fire-and-forget `emit`, and the
                             #   `if`/`else` guard whose arms `fail`. Before this
                             #   document every one of those arms emitted a
                             #   `<<UNSUPPORTED-comp-step>>` marker and the oracle
                             #   agreed, because no corpus document had a
                             #   component body step that was not a provision.
    "bridge_types.rvl",      # item 391: the bridge's marshalling beyond the scalars:
                             #   a std `Result` (return and argument, the canonical
                             #   `{"$kind","$value"}`), a List and a record through
                             #   serde, an `Opt[Float]` return
    "comp_str_builtin.rvl",  # issue #1734: the only Str builtins are in a component
                             #   (`concat` in a provide method, a sized `.length`),
                             #   so the `RevlStrOps` helper traits are emitted for it
    "in_file_tests.rvl",     # item 391: in-file `test` blocks as `#[test] fn`s, the
                             #   slug rules (snake, sanitised, digit prefix, bumped
                             #   against functions and each other), an empty body,
                             #   and #1734's tests half (a Str builtin only in a test)
    "by_value_reuse.rvl",    # item 391: the by-value reuse analysis: the
                             #   reused-name set, the reuse clones (scrutinee,
                             #   list element, branch tail, `let`, iterable),
                             #   the field and constructor clones, the moving
                             #   iterable, and the inference behind them
    "intercept_metadata.rvl",  # item 391: `intercept` metadata as a generated
                             #   struct and the `require_with` gate, and the
                             #   bridge tables over a key two realms provide
    "method_control_flow.rvl",  # item 391: control flow in a provide method
                             #   (issue #548): `if`/`else`, `while` + `break`,
                             #   `for` + `continue`, a guard beside an emit, and
                             #   an emit inside an arm (item 458)
    "teardown_compensate.rvl",  # item 391: the per-activation teardown
                             #   accumulator: `RevlTeardown` opened first and
                             #   committed last, an activation `emit ...
                             #   compensate` (on both provider paths) and a
                             #   provide method's one queued for phase 2
    "held_acquire_binds.rvl",  # issue #1931: an activation bind is held by
                             #   value as the type its acquisition evaluates to,
                             #   unless it is a shared resource (a host Map)
    "prelude_names.rvl",     # issue #1920: a service named `Box` takes the
                             #   type-name reservation (`Box_`), and a captured
                             #   `extern acquire` handle is held by value
    "component_keyword_name.rvl",  # issue #3404: a component `Box` whose
                             #   snake-case factory is the Rust keyword `box`
                             #   emits `box_()`; the lookup key stays `box`
    "reserved_type_names.rvl",  # issue #2328: a user record `Box` and variant
                             #   `Vec` take the type-name reservation (`Box_`,
                             #   `Vec_`) at every position they are spelled
    "recursive_variant.rvl",  # issue #2328 remaining slice (reference pass
                             #   #919): a recursive variant payload is
                             #   Box-indirected (`Node(Box<Tree>)`), E0072
    "recursive_record_field.rvl",  # issue #2328 remaining slice (reference
                             #   pass #919): `Option<T>` stores its payload
                             #   INLINE in Rust, so a field that recurses through
                             #   `Opt[Node]` is declared `Box<Option<Node>>`
    "twin_alias.rvl",        # issue #2328 remaining slice (reference alias:
                             #   item 268): an unbuilt same-shape record is a
                             #   `pub type Bind = Param;`, not a second struct
    "record_diamond.rvl",    # issue #2328 remaining slice: the diamond
                             #   A -> {B, C} -> D resolves through the
                             #   same-shape twin alias (item 268)
    "recursive_boxing.rvl",  # issue #2328 remaining slice (reference pass
                             #   #919): greedy selection, enum payload before
                             #   record field (BinN stays unboxed), the inline
                             #   Result wrapper, and two boxes on one owner (N)
    "keyword_keys.rvl",      # issue #1927: a requirement key that is a Rust
                             #   keyword (`box`) takes the mangled spelling as
                             #   an identifier, the surface key as a string
    # issue #1972 deliberately does NOT join
    # `../emit_py_corpus/ui_transaction_unit.rvl` here. That document's fourth
    # case is a computer-use extern that DECLARES `compensate`, which the
    # reference registers at every crossing; `selfhost/emit_rust.rvl` refuses it
    # with `<<UNSUPPORTED-declared-compensate>>` (issue #1592, recorded blind in
    # `selfhost_blind_spots.json`). Adding the document would make this oracle
    # red, so the UI transaction unit stays unported on this tier and
    # `class=emission` stays a recorded blind spot.
    "to_char.rvl",  # Int.to_char, the primitive behind str_char (issue #2285)
    # issue #2495: a generic function as a Rust generic with the bounds its
    # body needs, its calls bound from their arguments; issue #2496: a `Str`
    # call result, field or index in a `+`; issue #2497: a never-read `let`
    # of a bare `None` typed `Option<Value>`
    "generic_fn.rvl",
    "comp_provide_generic.rvl",  # issue #2495: a generic call in a provide method
    "comp_provide_generic_add.rvl",  # issue #2558: `+` over two generic calls there
    # issue #2558: the same call asked through `_v3_infer_type` rather than
    # `_v3_is_str`, which the `+` documents do not reach: a `let` in an
    # EFFECTFUL provide method is typed by `_provide_let_type`, so binding it to
    # a generic module call executes the inference arm's substitution branch.
    # A plain-return method with the same `let` measures nothing there, so the
    # effect bracket is what the document is for.
    "comp_provide_generic_let.rvl",
    "unread_empty_list.rvl",  # issue #2911: a `let` bound to an empty list no
                             #   later use reads or assigns is annotated
                             #   `Vec<()>`, so rustc is not left with `Vec<_>`
                             #   (E0282). The port carries the same rule.
    # issue #2494: a user generic variant as `pub enum Mb<T>`, `Mb<i64>` at
    # every use site and the substituted payload, with two parameters, a
    # phantom parameter (the hidden `PhantomData` case) and unpinned list
    # literals. The document the old port-gap pin was replaced by.
    "generic_variant.rvl",
    # issue #2494: the same variant on the component tier, in a service
    # signature and in provide methods
    "comp_provide_generic_variant.rvl",
    # issues #3159 and #3168: the helper namespace and the prelude constructors
    # at value positions (fns, externs, params, locals, binds, arrow params)
    "revl_namespace.rvl",
]


def _load_reference_emit():
    """The reference emitter, loaded by path so we compare against the exact
    file this slice mirrors (not whatever `revl` re-exports)."""
    spec = importlib.util.spec_from_file_location(
        "rsemit_reference", ROOT / "backends" / "rust" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_emitted() -> dict:
    """Compile selfhost/emit_rust.rvl, emit python, exec it. The file's component
    wrapper makes the emitted module `from runtime import …`; the pure emitter
    functions under test never touch it, so a lazy stub suffices (as in the
    other self-host stage tests)."""
    ir = compile_files([str(ROOT / "selfhost" / "emit_rust.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "rsemit_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_emit_rust.py", "exec"), namespace)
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
    """The self-hosted emitter's Rust output == the reference's, byte-for-byte,
    for every interchange-IR document in the covered subset."""
    ir = compile_files([str(CORPUS_DIR / rel)])
    want = reference.emit(ir)
    got = emitted["emit_rust_src"](ir)
    assert got == want, (
        f"self-hosted emitter diverged from the reference on {rel}\n"
        f"--- lengths ref={len(want)} got={len(got)} ---"
    )


def test_unread_empty_list_emitter_matches_reference(emitted, reference, tmp_path):
    """An unread empty list stays byte-identical in the self-hosted Rust port."""
    source = tmp_path / "unread_empty_list.rvl"
    source.write_text(
        "pub fn unused() -> Int {\n  let values = []\n  return 1\n}\n",
        encoding="utf-8",
    )
    ir = compile_files([str(source)])
    want = reference.emit(ir)
    got = emitted["emit_rust_src"](ir)
    assert "let values: Vec<()> = vec![];" in got
    assert got == want


def test_list_ops_prelude_splits_the_partialeq_bound(emitted, reference):
    """`revl_index_of` is the only `Vec<T>` op needing `T: PartialEq`, so it
    lives in its own `RevlListSearchOps` trait while the size/copy ops
    (`length`/`slice`/`concat`/`push`) require only `T: Clone`. That split is
    what lets a `Vec<Value>` — `cordis::Value` is `Clone` but NOT `PartialEq`,
    the self-host emitter's own `List[Any]` case — still `.revl_length()`
    (#106/#98). A single `impl<T: Clone + PartialEq> RevlListOps` rejected the
    whole `Vec<Value>` outright, so the emitted crate could not `cargo build`.
    Emitted self-host prelude and reference prelude must agree, and both must
    carry the split shape, not the old fused bound."""
    ir = compile_files([str(CORPUS_DIR / "lengths.rvl")])
    src = emitted["emit_rust_src"](ir)
    assert src == reference.emit(ir)
    # The PartialEq-free ops carry only `Clone`, so a non-PartialEq element
    # type reaches them:
    assert "impl<T: Clone> RevlListOps<T> for Vec<T> {" in src
    assert "impl<T: Clone> RevlListOps<T> for [T] {" in src
    # `index_of` — the one comparing op — is isolated behind the PartialEq bound:
    assert "trait RevlListSearchOps<T> {" in src
    assert "impl<T: Clone + PartialEq> RevlListSearchOps<T> for Vec<T> {" in src
    assert "impl<T: Clone + PartialEq> RevlListSearchOps<T> for [T] {" in src
    # The old fused bound must be gone from the list-ops trait (`RevlListOps`
    # never re-acquires `PartialEq`):
    assert "impl<T: Clone + PartialEq> RevlListOps<T>" not in src
    # `revl_index_of` is no longer declared inside the `RevlListOps` trait:
    list_ops = src[src.index("trait RevlListOps<T>"):src.index("trait RevlListSearchOps")]
    assert "revl_index_of" not in list_ops
    assert "fn revl_length" in list_ops


def test_str_borrow_fixpoint_and_owned_boundaries(emitted, reference):
    ir = compile_files([str(CORPUS_DIR / "str_borrows.rvl")])
    borrow = emitted["compute_str_param_borrows"](ir["functions"])
    assert {name: frozenset(slots) for name, slots in borrow.items()} == (
        reference._compute_str_param_borrows(ir["functions"]))
    for name in ("forward", "middle", "count", "even", "odd", "append", "calls"):
        assert borrow[name] == [0], name
    for name in ("own_forward", "own_middle", "alias", "owned_list",
                 "external", "public_count", "public_boundary"):
        assert borrow[name] == [], name
    assert borrow["list_find"] == [1]
    src = emitted["emit_rust_src"](ir)
    for fragment in (
        "fn forward(s: &str)", "fn own_forward(s: String)",
        "pub fn public_count(s: String)", "return forward(&s);",
        "return middle(s);", "return own_middle(s);",
    ):
        assert fragment in src
    assert "forward(&local)" in src
    assert 'forward("ß")' in src
    assert 'forward(&show("é"))' in src
    assert "xs.revl_index_of(&needle.to_string())" in src
    assert 's.revl_index_of("é")' in src
    assert 'xs.revl_index_of(&String::from("é"))' in src
    assert "out.push_str(s);" in src


@pytest.mark.parametrize("rel", ["calls.rvl", "strings.rvl", "perf_shapes.rvl"])
def test_str_borrow_requires_function_stdlib_use(emitted, reference, rel):
    ir = compile_files([str(CORPUS_DIR / rel)])
    borrow = emitted["compute_str_param_borrows"](ir["functions"])
    assert all(not slots for slots in borrow.values())
    assert {name: frozenset(slots) for name, slots in borrow.items()} == (
        reference._compute_str_param_borrows(ir["functions"]))


def test_str_borrow_escape_propagates_through_recursive_cycle(emitted, reference):
    ir = compile_files([str(CORPUS_DIR / "str_borrows.rvl")])
    count = next(fn for fn in ir["functions"] if fn["name"] == "count")
    count["body"] = [{"step": "return", "expr": {"kind": "var", "name": "s"}}]
    got = emitted["compute_str_param_borrows"](ir["functions"])
    assert {name: frozenset(slots) for name, slots in got.items()} == (
        reference._compute_str_param_borrows(ir["functions"]))
    for name in ("forward", "middle", "count", "even", "odd", "calls"):
        assert got[name] == [], name


def test_str_borrow_calls_from_component_methods(emitted, reference):
    ir = compile_files([str(CORPUS_DIR / "service.rvl")])
    helpers = compile_files([str(CORPUS_DIR / "str_borrows.rvl")])
    ir["functions"] += [fn for fn in helpers["functions"] if fn["name"] in ("count", "show")]
    method = ir["components"][0]["body"][0]["methods"][0]
    method["body"][0]["expr"] = {
        "kind": "fn", "name": "show", "args": [{"kind": "name", "id": "who"}]}
    got = emitted["emit_rust_src"](ir)
    assert got == reference.emit(ir)
    assert "show(&who)" in got


def test_str_borrow_callback_and_capture_boundaries(emitted, reference):
    ir = compile_files([str(CORPUS_DIR / "borrow_boundaries.rvl")])
    got = emitted["compute_str_param_borrows"](ir["functions"])
    assert {name: frozenset(slots) for name, slots in got.items()} == (
        reference._compute_str_param_borrows(ir["functions"]))
    for name in ("count", "apply", "maker", "forwarded_maker"):
        assert got[name] == [], name
    assert got["read"] == got["constant_maker"] == [0]
    assert got["nested_find"] == got["deep_find"] == [1]

    ir = compile_files([str(CORPUS_DIR / "borrow_shadowing.rvl")])
    got = emitted["compute_str_param_borrows"](ir["functions"])
    assert {name: frozenset(slots) for name, slots in got.items()} == (
        reference._compute_str_param_borrows(ir["functions"]))
    assert got["later_count"] == got["sibling_count"] == []
    assert got["local_count"] == [0]


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
@pytest.mark.parametrize("backend", ["reference", "selfhost"])
def test_str_borrow_boundaries_build_and_run(emitted, reference, tmp_path, backend):
    ir = compile_files([str(CORPUS_DIR / rel) for rel in
                        ("borrow_boundaries.rvl", "borrow_shadowing.rvl",
                         "lengths.rvl", "branch_edges.rvl",
                         "list_borrow_per_param.rvl", "return_moves.rvl")])
    src = (reference.emit(ir) if backend == "reference"
           else emitted["emit_rust_src"](ir))
    bench = _load_bench_rust()
    reason = bench.rust_runtime_reason()
    if reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {reason}")
    (tmp_path / "src").mkdir()
    (tmp_path / "Cargo.toml").write_text(
        reference.cargo_toml("revl_borrow_boundaries"), encoding="utf-8")
    (tmp_path / "src" / "main.rs").write_text(src + r"""
fn main() {
    assert_eq!(alias_count(), 3);
    assert_eq!(callback_count(), 4);
    let captured = maker(String::from("abc"));
    assert_eq!(captured(), 3);
    assert_eq!(captured(), 3);
    assert_eq!(forwarded_maker(String::from("four"))(), 4);
    assert_eq!(constant_maker("ignored")(), 7);
    let xs = vec![vec![String::from("no"), String::from("yes")]];
    assert_eq!(nested_find(xs.clone(), "yes"), 1);
    assert_eq!(nested_find(xs.clone(), "missing"), -1);
    assert_eq!(deep_find(vec![xs], "yes"), 1);
    assert_eq!(nested_find(vec![], "yes"), -1);
    assert_eq!(later_shadow(), 3);
    assert_eq!(sibling_shadow(false), 4);
    assert_eq!(sibling_shadow(true), 0);
    assert_eq!(local_shadow(), 5);
    assert_eq!(lengths_report(vec![1, 2]), 3);
    assert_eq!(scan_all(vec![10, 20, 30]), 60);
    assert_eq!(probe_literal(), 5);
    assert_eq!(scalar_text(-12), "-12");
    assert_eq!(tally_report(vec!["a".into()]), 11);
    assert_eq!(count_until_blank(vec!["a".into(), "".into(), "b".into()], vec!["s".into()]), 1);
    assert_eq!(edge_wide(3), 3.0);
    assert_eq!(edge_wider(4), 4);
    assert_eq!(edge_bytes(vec![1, 2]), vec![1, 2]);
    edge_bare();
    assert_eq!(edge_escaped(), r#""\\n\r\t"#);
    assert_eq!(edge_field(true, EdgeCell { text: "a".into() },
                         EdgeCell { text: "b".into() }), "a");
    assert_eq!(edge_index(false), 2);
    assert_eq!(edge_coalesce(true, None, Some(3)), 0);
    assert_eq!(edge_coalesce(false, None, Some(3)), 3);
    assert_eq!(edge_direct(4), 5);
    assert!(edge_borrow(true, "pre".into(), "other".into()));
    assert_eq!(edge_self_reference("x".into()), "prefixxx");
}
""", encoding="utf-8")
    result = bench._cargo("run", tmp_path, "--quiet")
    assert result.returncode == 0, result.stdout + result.stderr


def test_host_map_undo_reclones_a_moved_body_local(emitted, reference):
    # item 114: `insert(key, v)` moves the body local `key`, so the undo must
    # read a clone taken before the acquire. The port used to read `key` itself.
    ir = compile_files([str(CORPUS_DIR / "comp_host_map_undo_local.rvl")])
    src = emitted["emit_rust_src"](ir)
    clone = src.index("let key_undo = key.clone();")
    assert clone < src.index("let _ = self.store.insert(key, v.clone());")
    assert "store_undo.remove(&key_undo)" in src
    assert "remove(&key)" not in src


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
@pytest.mark.parametrize("backend", ["reference", "selfhost"])
def test_host_map_undo_local_builds_and_runs(emitted, reference, tmp_path, backend):
    ir = compile_files([str(CORPUS_DIR / "comp_host_map_undo_local.rvl")])
    src = (reference.emit(ir) if backend == "reference"
           else emitted["emit_rust_src"](ir))
    bench = _load_bench_rust()
    reason = bench.rust_runtime_reason()
    if reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {reason}")
    (tmp_path / "src").mkdir()
    (tmp_path / "Cargo.toml").write_text(
        reference.cargo_toml("revl_host_map_undo_local"), encoding="utf-8")
    (tmp_path / "src" / "main.rs").write_text(src + r"""
fn main() {
    let root = cordis::Context::new();
    let cfg = serde_json::json!({"Slots": {}});
    let f = _revl_load(&root, "slots", &cfg).expect("load Slots");
    f.try_wait().expect("Slots is ACTIVE");
    let cache = root.require::<Box<dyn Cache>>("cache").expect("cache is ACTIVE");
    assert_eq!(cache.put(String::from("a"), String::from("1")), "1");
    drop(cache);
    f.dispose().expect("unload Slots");
    assert_eq!(REVL_LIVE_HOST_RESOURCES.with(|c| c.get()), 0);
}
""", encoding="utf-8")
    result = bench._cargo("run", tmp_path, "--quiet")
    assert result.returncode == 0, result.stdout + result.stderr


_S = {"kind": "var", "name": "s"}
_LIT = {"kind": "lit", "value": "text"}
_LEN = {"kind": "len", "target": _S}
_READ = {"kind": "call", "callee": {"kind": "var", "name": "read"}, "args": [_S]}


@pytest.mark.parametrize("node,safe", [
    (_S, False),
    ({"kind": "name", "id": "s"}, False),
    ({"kind": "req", "name": "s"}, False),
    (_LEN, True),
    ({"kind": "builtin", "method": "length", "target": _S}, True),
    *[({"kind": "builtin", "method": method, "target": _LIT, "args": [_S]}, True)
      for method in ("concat", "indexOf", "split", "join", "startsWith", "endsWith")],
    *[({"kind": "builtin", "method": method, "target": _LIT, "args": [_S]}, False)
      for method in ("push", "set", "lookup", "has", "remove", "length", "unknown")],
    *[({"kind": "bin", "op": op, "left": _S, "right": _LIT}, safe)
      for op, safe in (("==", True), ("!=", True), ("+", True),
                       ("<", False), ("??", False))],
    ({"kind": "interp", "parts": [["expr", _S]]}, True),
    ({"kind": "list", "items": [_S]}, False),
    ({"kind": "list", "items": [_LEN]}, True),
    ({"kind": "record", "fields": [["label", _S]]}, False),
    ({"kind": "adt", "case": "Box", "args": [_S]}, False),
    ({"kind": "field", "target": _S, "name": "label"}, False),
    ({"kind": "index", "target": _S, "index": 0}, False),
    ({"kind": "un", "op": "!", "operand": _S}, False),
    ({"kind": "arrow", "params": [], "body": _S}, False),
    ({"kind": "arrow", "params": [], "body": _LEN}, False),
    ({"kind": "arrow", "params": [], "body": _READ}, False),
    ({"kind": "arrow", "params": [], "body": _LIT}, True),
    ({"kind": "arrow", "params": [], "body": {
        "kind": "arrow", "params": [], "body": _LEN}}, False),
    ({"kind": "if", "cond": True, "then": _S, "else": _LIT}, False),
    ({"kind": "if", "cond": True, "then": _LEN, "else": _LEN}, True),
    ({"step": "let", "name": "alias", "value": _S}, False),
    ({"step": "assign", "name": "alias", "value": _S}, False),
    ({"step": "assert", "expr": _S}, False),
    ({"step": "while", "cond": True, "body": [{"step": "return", "expr": _S}]}, False),
    ({"step": "for", "iterable": [], "body": [{"step": "expr", "expr": _LEN}]}, True),
    (_READ, True),
    ({"kind": "fn", "name": "read", "args": [_S]}, True),
    ({"kind": "call", "callee": {"kind": "name", "id": "read"}, "args": [_S]}, False),
    ({"kind": "call", "callee": {"kind": "var", "name": "extern"}, "args": [_S]}, False),
    ({"kind": "call", "target": {"kind": "req", "name": "svc"},
      "method": "read", "args": [_S]}, False),
    ({"kind": "future-shape", "nested": [[{"value": _S}]]}, False),
    ({"kind": "future-shape", "nested": [[{"value": _LEN}]]}, True),
    ({"kind": "builtin", "method": "length", "target": {"kind": "list", "items": [_S]}}, False),
])
def test_str_borrow_escape_slots_match_reference(emitted, reference, node, safe):
    functions = [
        {"name": "probe", "params": [{"name": "s", "type": "Str"}], "body": [node]},
        {"name": "read", "params": [{"name": "s", "type": "Str"}], "body": [_LEN]},
    ]
    got = emitted["compute_str_param_borrows"](functions)
    assert got["probe"] == ([0] if safe else [])
    assert {name: frozenset(slots) for name, slots in got.items()} == (
        reference._compute_str_param_borrows(functions))


def test_str_borrow_owned_conversion_safety_net(emitted, reference):
    ctx = {"vt": {"s": "Str"}, "fr": {}, "ca": {}, "cp": {}, "rbf": {},
           "rn": {}, "fb": {"read": [0]}, "bp": {"s": "1"}}
    refctx = reference._V3Ctx({}, [], [])
    refctx.var_types = ctx["vt"]
    refctx.borrowed_params = {"s"}
    refctx.fn_borrow = {"read": frozenset({0})}
    for node, rendered in ((_S, "s"), ({"kind": "name", "id": "s"}, "s"),
                           ({"kind": "req", "name": "s"}, "s")):
        assert emitted["by_value_arg"](node, rendered, ctx) == (
            reference._by_value_arg(node, rendered, refctx)) == "s.to_string()"
        assert emitted["borrow_str_arg"](node, rendered, ctx) == (
            reference._borrow_str_arg(node, rendered, refctx)) == "s"
    node = {"kind": "if", "cond": {"kind": "lit", "value": True},
            "then": _S, "else": _LIT}
    assert emitted["render_expr"](node, ctx) == reference._render_expr(node, refctx)
    assert emitted["render_expr"]({"kind": "fn", "name": "read", "args": [_S]}, ctx) == "read(s)"


def test_selfhosted_mangle_covers_both_reserved_sets(emitted, reference):
    reserved = reference._RUST_RESERVED | reference._EMITTER_RESERVED
    for word in sorted(reserved):
        ladder = [word + "_" * depth for depth in range(4)]
        images = [emitted["rs_mangle"](name) for name in ladder]
        assert images == [name + "_" for name in ladder], word
        assert images == [reference._mangle(name) for name in ladder], word
        assert len(set(images)) == len(ladder), word
        assert not set(images) & reserved, word
    for name in ("value", "value_", "context", "rooted", "_ctx", "_"):
        assert emitted["rs_mangle"](name) == reference._mangle(name) == name


def test_selfhosted_emitter_reserved_names_at_declarations_and_uses(emitted):
    src = emitted["emit_rust_src"](
        compile_files([str(CORPUS_DIR / "reserved_names.rvl")]))
    assert "fn plugin_(root_: i64, root__: i64) -> ReservedNames {" in src
    assert "fn plugin__(ctx_: i64, ctx__: i64) -> i64 {" in src
    assert "let root_ = plugin_(ctx_, ctx__);" in src
    for name in ("ctx", "config", "root", "plugin"):
        for suffix in ("_", "__"):
            assert f"    {name}{suffix}: i64," in src
            assert f"{name}{suffix}:" in src.split("return ReservedNames {", 1)[1]
            assert f"root_.{name}{suffix}" in src
    for declaration in ("let ctx_ = root_;", "let ctx__ = root__;",
                        "let config__ = ctx__;"):
        assert declaration in src


def test_selfhosted_emitter_unbuilt_same_shape_record_is_a_twin_alias(emitted, reference):
    """issue #2797 item 1: the document the differential survey flagged. The
    reference emits ONE canonical struct per field->type shape and lowers an
    unbuilt same-shape twin (`UnusedCell`, same shape as `Cell`) to
    `pub type UnusedCell = Cell;`; materializing it as a second struct was the
    silent divergence.

    The document lives in another tier's corpus, and the gate crate's admit
    oracle reads this module's `CORPUS` as basenames of `emit_rust_corpus/`, so
    it is NOT added there: this test compares the whole document byte for byte
    itself."""
    ir = compile_files(
        [str(ROOT / "tests" / "fixtures" / "emit_java_corpus" / "branch_shapes.rvl")])
    src = emitted["emit_rust_src"](ir)
    assert src == reference.emit(ir)
    assert "pub struct Cell {" in src
    assert "pub type UnusedCell = Cell;" in src
    assert "pub struct UnusedCell" not in src


def test_selfhosted_emitter_checked_arith_read_matches_reference(emitted, reference):
    """The checked_add/sub/mul forms bound by a let and matched (docs/arithmetic.md).

    The document lives in the python tier's corpus, byte-identical to the copy
    this tier used to carry; the gate crate's admit oracle reads this module's
    `CORPUS` as basenames of `emit_rust_corpus/`, so it is NOT added there:
    this test compares the whole document byte for byte itself."""
    ir = compile_files(
        [str(ROOT / "tests" / "fixtures" / "emit_py_corpus" / "checked_arith_read.rvl")])
    assert emitted["emit_rust_src"](ir) == reference.emit(ir)


# issue #3873: a record literal's field values take the reference's per-field
# rule (`_record_field_value`): a concrete value boxed into an erased `Any`
# field, a value wrapped for a recursive `Box` field, and the reduced derive
# set of an item carrying the erased value. No corpus document reaches either
# field case, so the documents live here.
_RECORD_FIELD_VALUE_SRC = """\
type Slot = { tag: Str, v: Any }
type Holder = { inner: Slot, n: Int }
type Shape = Dot(Any) | Empty
type Node = { label: Str, next: Opt[Node] }

pub fn slot_int(n: Int) -> Slot {
  return { tag: "i", v: n }
}

pub fn slot_str(s: Str) -> Slot {
  return { tag: "s", v: s }
}

pub fn slot_float(x: Float) -> Slot {
  return { tag: "f", v: x }
}

pub fn slot_bool() -> Slot {
  return { tag: "b", v: true }
}

pub fn holder(n: Int) -> Holder {
  let s: Slot = { tag: "h", v: n }
  return { inner: s, n: n }
}

pub fn leaf(label: Str) -> Node {
  return { label: label, next: None }
}

pub fn link(label: Str, tail: Node) -> Node {
  return { label: label, next: Some(tail) }
}
"""


def _record_field_value_ir(tmp_path):
    doc = tmp_path / "record_field_value.rvl"
    doc.write_text(_RECORD_FIELD_VALUE_SRC, encoding="utf-8")
    return compile_files([str(doc)])


def test_selfhosted_emitter_record_field_value_matches_reference(emitted, reference, tmp_path):
    ir = _record_field_value_ir(tmp_path)
    src = emitted["emit_rust_src"](ir)
    assert src == reference.emit(ir)
    assert 'Slot { tag: String::from("i"), v: Value::new(serde_json::Value::from(n)) }' in src
    assert "v: Value::new(match serde_json::Number::from_f64(x) {" in src
    assert "Value::new(serde_json::Value::from(true))" in src
    assert "next: Box::new(None)" in src and "next: Box::new(Some(tail))" in src
    assert "#[derive(Clone, Debug)]\npub struct Holder {" in src
    assert "// no serde derive: the variant carries the erased `Value`" in src


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
@pytest.mark.parametrize("backend", ["reference", "selfhost"])
def test_record_field_value_builds_and_runs(emitted, reference, tmp_path, backend):
    ir = _record_field_value_ir(tmp_path)
    src = (reference.emit(ir) if backend == "reference"
           else emitted["emit_rust_src"](ir))
    bench = _load_bench_rust()
    reason = bench.rust_runtime_reason()
    if reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {reason}")
    crate = tmp_path / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        reference.cargo_toml("revl_record_field_value_3873"), encoding="utf-8")
    (crate / "src" / "main.rs").write_text(src + r"""
fn read(s: &Slot) -> serde_json::Value {
    (*s.v.clone().downcast::<serde_json::Value>().unwrap()).clone()
}

fn main() {
    assert_eq!(read(&slot_int(7)), serde_json::json!(7));
    assert_eq!(read(&slot_str(String::from("a"))), serde_json::json!("a"));
    assert_eq!(read(&slot_float(1.5)), serde_json::json!(1.5));
    assert_eq!(read(&slot_bool()), serde_json::json!(true));
    assert_eq!(read(&holder(3).inner), serde_json::json!(3));
    let list = link(String::from("a"), leaf(String::from("b")));
    assert_eq!((*list.next).as_ref().unwrap().label, "b");
}
""", encoding="utf-8")
    result = bench._cargo("run", crate, "--quiet")
    assert result.returncode == 0, result.stdout + result.stderr


def test_selfhosted_emitter_output_scaffold(emitted):
    """A byte-identical output is trivially valid Rust source; pin the scaffold
    and a representative body detail so a regression in the header or the
    checked-arithmetic lowering surfaces here, not only in the byte diff."""
    ir = compile_files([str(CORPUS_DIR / "arith.rvl")])
    src = emitted["emit_rust_src"](ir)
    assert src.startswith(
        "//! Generated by the revl cordis-rs backend (ir_version 3): do not edit.")
    assert "use cordis::Value;" in src
    assert '.checked_add(b).expect("revl: Int overflow")' in src
    assert src.endswith("}\n")


def test_selfhosted_emitter_typed_core_scaffold(emitted):
    """Pin the typed-core surface (slice 2): a record lowers to a
    ``PartialEq``-deriving ``pub struct``, a variant to a serde-tagged
    ``pub enum``, an ADT case to ``Enum::Case``, and a wildcard-free ``match``
    grows the ``unreachable!()`` fallthrough — so a regression in any of these
    surfaces here, not only in the byte diff."""
    rec = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "records.rvl")]))
    assert "pub struct Point {" in rec
    assert "#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]" in rec
    # issue #2905: a name the `return` reads once moves into its field
    assert "Named { label: s, at: p }" in rec
    var = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "variants.rvl")]))
    assert '#[serde(tag = "$kind", content = "$value")]' in var
    assert "pub enum Tree {" in var
    assert "return Tree::Leaf;" in var
    assert "Tree::Node(v) => v," in var
    assert "_ => unreachable!()," in var


def test_selfhosted_emitter_extern_section(emitted):
    """issue 275: the externs section EXISTS, is emitted between the types and the
    free functions (the reference's `_emit_v3` order), splices the `@rs` body
    verbatim, mangles a Rust-keyword name, and seeds the `let` inference with the
    extern's declared return so a by-value use clones.

    The byte-agreement case above already covers all of this; this pins the
    individual surfaces so a regression names itself instead of arriving as an
    opaque byte diff — and so the SECTION's absence, the actual 275 defect, can
    never again be invisible to a green oracle."""
    src = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "externs.rvl")]))
    assert "fn shout(s: String) -> String {\n    s.to_uppercase()\n}" in src
    assert "fn impl_(n: i64) -> bool {" in src          # the _mangle rename
    assert "fn noop(tag: String) -> () {\n    // (empty @rs body)\n}" in src
    assert "fn twice(a: i64, b: i64) -> i64 {\n    let t = a + b;\n        t * 2\n}" in src
    assert "fn pick(xs: Vec<i64>, i: i64) -> Option<i64> {" in src
    assert "fn nudge(p: Point, dx: i64) -> Point {" in src
    # section order: types, then externs, then the free functions
    assert src.index("pub struct Point") < src.index("fn shout(")
    assert src.index("fn shout(") < src.index("fn relabel(")
    # the extern-seeded `let` inference (the E0382 half of 275)
    assert "let moved = nudge(p.clone(), 1i64);" in src
    # the extern-typed `up` clones where it is reused, and moves on its
    # last read in the `return` (issue #2905)
    assert "let _ = noop(up.clone());" in src
    assert "return shout(up);" in src
    assert "<<UNSUPPORTED" not in src and "EXTERN-NO-RS-BODY" not in src


def test_selfhosted_emitter_component_bridge_scaffold(emitted):
    """Pin the components/services surface (slice 3, item 207): a ``service``
    lowers to a ``Send + Sync`` trait, the simple-path component to an empty
    provider struct + trait impl + ``plugin_sync`` factory, and the erasure
    surface a lone service forces — the ``_revl_rpc`` preamble, a ``S`Proxy``
    consumer, a ``_revl_dispatch_s`` provider, and the routing tables — so a
    regression in any of these surfaces here, not only in the byte diff."""
    src = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "service.rvl")]))
    assert "pub trait Greeter: Send + Sync {" in src
    assert "    fn greet(&self, who: String) -> String;" in src
    assert "struct HelloGreeting {\n}" in src
    assert "impl Greeter for HelloGreeting {" in src
    assert "pub fn hello() -> cordis::PluginHandle {" in src
    assert 'let greeting_box: Box<dyn Greeter> = Box::new(HelloGreeting {  });' in src
    # the bridge erasure block (a lone service is enough to fire it)
    assert "// ---- interop bridge (generated; docs/interop-bridge.md) ----" in src
    assert "pub struct GreeterProxy { pub socket: String, pub key: String }" in src
    assert "fn _revl_dispatch_greeter(svc: &dyn Greeter, method: &str," in src
    assert '"greeting" => Some("Greeter"),' in src
    assert '"hello" => Some(hello()),' in src
    # no deferred-feature marker leaked into a covered-subset output
    assert "<<UNSUPPORTED" not in src and "<<NONE>>" not in src


_BRIDGE_KEYWORD_PARAMS = """
service S { fn add(impl: Int, ref: Int, mod: Int) -> Int }

component C provides s: S {
  provide s {
    fn add(impl, ref, mod) = impl + ref + mod
  }
}
"""


def _bridge_keyword_params_ir(tmp_path):
    source = tmp_path / "bridge_keyword_params_3415.rvl"
    source.write_text(_BRIDGE_KEYWORD_PARAMS, encoding="utf-8")
    return compile_files([str(source)])


def test_selfhosted_bridge_proxy_escapes_keyword_params(emitted, reference, tmp_path):
    """The bridge proxy declaration and its argument vector share the
    `value_ident` spelling used by service traits and provide methods."""
    ir = _bridge_keyword_params_ir(tmp_path)
    want = reference.emit(ir)
    got = emitted["emit_rust_src"](ir)

    assert got == want
    assert "fn add(&self, impl_: i64, ref_: i64, mod_: i64) -> i64 {" in got
    assert (
        'vec![serde_json::json!(impl_), serde_json::json!(ref_), '
        'serde_json::json!(mod_)]'
    ) in got


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
def test_bridge_keyword_params_compile_under_cargo(reference, tmp_path):
    """Compile the emitted module with rustc through Cargo; raw Rust keywords
    in either the proxy declaration or argument vector are rejected."""
    ir = _bridge_keyword_params_ir(tmp_path)
    source = reference.emit(ir)
    crate = tmp_path / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        reference.cargo_toml("revl_bridge_keyword_params_3415"), encoding="utf-8"
    )
    (crate / "src" / "lib.rs").write_text(source, encoding="utf-8")
    result = subprocess.run(
        ["cargo", "build", "--quiet"], cwd=crate, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr[-4000:]


def test_selfhosted_emitter_effectful_component_scaffold(emitted):
    """Pin the effectful/config/req surface (slice 4, item 218): the
    `_emit_component_new` path (effect/undo, `emit`, the `ctx: Arc<Context>`
    capture, the required-service `Inject` gate) and the `config` surface
    (`<Comp>Config` struct/Default/application + the captured provide struct +
    the `_revl_load` typed construction) — so a regression in any of these
    surfaces here, not only in the byte diff."""
    # required services on the simple path
    req = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "requires.rvl")]))
    assert 'cordis::Inject::new(["assistant", "compiler"]),' in req
    assert 'let assistant = ctx.require::<Box<dyn Model>>("assistant")?;' in req
    assert "struct EvolverEvolve {\n    assistant: Arc<Box<dyn Model>>," in req
    assert "self.compiler.propose(self.assistant.complete(goal.clone()))" in req
    # a block-body emit -> _emit_component_new (the ctx field + fire-and-forget)
    eff = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "effect_emit.rvl")]))
    assert "    ctx: Arc<cordis::Context>,\n}" in eff
    assert "let v = self.store.read(k.clone());" in eff
    assert "let _ = self.store.write(k.clone().clone(), v.clone());" in eff
    assert "Box::new(SvcApi { store: store.clone(), ctx: Arc::new(ctx.clone()) })" in eff
    # the revertible effect/undo pair + the drop -> drop_ rename
    und = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "effect_undo.rvl")]))
    assert "let res_undo = self.res.clone();" in und
    assert "let id_undo = id.clone();" in und
    assert "let _ = self.res.drop_(id.clone().clone());" in und
    assert ('let _ = self.ctx.effect("Worker.run.effect.1", '
            "move || { res_undo.grab(id_undo.clone()); Ok(()) });") in und
    # component config on the simple path (struct/Default/application/_revl_load)
    cfg = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "config.rvl")]))
    assert "#[derive(Clone)]\nstruct HelloConfig {" in cfg
    assert "impl Default for HelloConfig {" in cfg
    assert 'prefix: String::from("hi, "),' in cfg
    assert "cordis::plugin_sync::<HelloConfig, _>(" in cfg
    assert "let __revl_provide_config = config.clone();" in cfg
    assert 'let _c = config.get("Hello").cloned().unwrap_or(serde_json::Value::Null);' in cfg
    assert ('prefix: _c.get("prefix").and_then(|v| v.as_str()).map(|s| s.to_string())'
            '.unwrap_or_else(|| String::from("hi, ")),') in cfg
    # config read inside an effectful body renders self.config.<field>.clone()
    cfe = emitted["emit_rust_src"](compile_files([str(CORPUS_DIR / "config_effect.rvl")]))
    assert "let full = format!(\"{}{}\", self.config.banner.clone(), prompt);" in cfe
    assert "    config: AssistantConfig,\n    ctx: Arc<cordis::Context>,\n}" in cfe
    # no deferred-feature marker leaked into any covered-subset output
    for src in (req, eff, und, cfg, cfe):
        assert "<<UNSUPPORTED" not in src and "<<NONE>>" not in src


# Issue #1734, the `tests` half: a document whose only Str builtin is inside an
# in-file `test` block. The reference emits the `RevlStrOps` helper traits for
# it (`_uses_stdlib` walks `tests`), and so must the port. The port does not
# emit in-file tests themselves (a named `UNSUPPORTED-TEST` marker, a separate
# surface), so this is not a byte-agreement case; what it pins is the preamble
# decision, which the component half's corpus document cannot reach.
TEST_ONLY_STR_SRC = """fn twice(n: Int) -> Int = n * 2

test "a Str builtin only in a test" {
  assert "ab".concat("c").length() == 3
  assert twice(2) == 4
}
"""


def test_a_str_builtin_only_in_a_test_still_emits_the_helper_traits(
        emitted, reference, tmp_path):
    path = tmp_path / "test_only_str.rvl"
    path.write_text(TEST_ONLY_STR_SRC)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_rust_src"](ir)
    assert "trait RevlStrOps {" in want and "impl RevlStrOps for str {" in want
    assert "trait RevlStrOps {" in got and "impl RevlStrOps for str {" in got
    # the port emits in-file tests (item 391), so the whole document agrees
    assert got == want


def test_selfhosted_emitter_in_file_tests_pass(emitted):
    """The .rvl file's own `test` blocks run under the python backend."""
    tests = emitted.get("REVL_TESTS")
    assert tests and len(tests) >= 3, "expected the file's test blocks in REVL_TESTS"
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()


# --------------------------------------------------------------------------
# item 266 — the rust self-host BUILDS and RUNS end to end.
#
# The tests above hold the emitter to BYTE-EXACT emit against the reference.
# The item-266 lesson (docs/v2.0-roadmap.md) is that byte-exact emit does NOT
# prove the emitted rust BUILDS or RUNS: with 267/268/269 landed every self-host
# stage EMITTED to rust, yet a full `cargo build` of the lexer crate still failed
# with 8x E0382 (item 270, missing `.clone()` for a reused non-Copy `String`),
# and parser/checker/lower hit further gaps (item 278). With 270 + 277 + 278
# landed the full native pipeline builds and runs; this gate stops that from
# SILENTLY regressing back to an emit-only check.
#
# It reuses the item-266 end-to-end harness verbatim (tools/bench_selfhost_rust.py
# — emit -> assemble a cargo bin -> `cargo build --release` -> RUN over the
# corpus), so a green here is the same build+run the roadmap says is verified,
# not a re-implementation that could drift. It is gated LOUDLY: `cargo` absent,
# or a cordis-rs runtime that does not resolve, skips with the reason rather than
# passing vacuously.


def _load_bench_rust():
    """Load tools/bench_selfhost_rust.py by path (it inserts src/ + tools/ on
    sys.path at import, exactly as running the tool does)."""
    spec = importlib.util.spec_from_file_location(
        "bench_selfhost_rust_gate", ROOT / "tools" / "bench_selfhost_rust.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(
    shutil.which("cargo") is None,
    reason="cargo not installed: cannot gate the rust self-host BUILD (item 266)",
)
def test_selfhost_stages_cargo_build_and_run(tmp_path):
    """item 266: every buildable self-host stage EMITS to rust, `cargo build`s,
    and RUNS its corpus to completion — the proof that the native self-host is
    real, not just byte-exact emit. Reuses the verified item-266 harness so a
    green is the harness's own emit->build->run; a residual build error (an
    uncovered clone case or any other) fails here loudly instead of hiding
    behind the byte-exact emit tests.

    Loud gate: if the cordis-rs runtime does not resolve (the same honesty gate
    tests/test_run_rust.py's `needs_cordis_rs` and the harness itself skip on),
    this skips with the reason rather than passing vacuously."""
    bench = _load_bench_rust()

    reason = bench.rust_runtime_reason()
    if reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {reason}")

    stages = bench.stages()
    buildable = [s for s in stages if s.kind == "str_in"]
    assert buildable, "expected the str_in self-host stages (lexer/parser/checker/lower)"

    for stage in buildable:
        res = bench._build_stage(stage, tmp_path)
        assert res.status == "ok", (
            f"self-host stage {stage.name!r} did not build+run natively "
            f"(item 266 regression):\n{res.reason}"
        )
        # status=="ok" means it emitted, cargo-built, ran, and printed a median.
        assert res.build_ms is not None and res.run_ms is not None, stage.name

    # emit_py does not emit to rust yet. Its host externs carry @rs bodies since
    # #3143, so it no longer stops at `py_repr`; it stops at a record literal the
    # rust tier cannot type (#2899). Pin that it is an HONEST skip, not a silent
    # build regression, so this stays a documented boundary rather than rot.
    emit_py = next((s for s in stages if s.name == "emit_py"), None)
    assert emit_py is not None
    res = bench._build_stage(emit_py, tmp_path)
    assert res.status == "unmeasured"
    assert "has no @rs body" not in res.reason, res.reason
    assert "cannot emit to rust" in res.reason or "IR" in res.reason, res.reason


# --------------------------------------------------------------------------
# item 146 / issue #98 Stage 4 — the rust EMITTER builds AS RUST.
#
# The item-266 gate above builds the four FRONTEND stages (lexer/parser/checker/
# lower). The emitter tail was the half that did not build: with every
# host-formatting extern in selfhost/emit_rust.rvl carrying an `@rs` body and
# stdlib/value.rvl's `@rs` accessors present, the module EMITTED to rust and then
# failed `cargo build` with nine E0308s, all one class -- a concrete value
# reaching the opaque `Value` slot that `Any` erases to, with no boxing written
# at the crossing. docs/selfhost-compile.md named that residue as the blocker
# under "Compiling `emit_rust.rvl` itself to rust", and crates/revl-gate's own
# `compile_to` cites it as why Stage 4 has no native emitter to call.
#
# Nine sites, four crossings: an argument whose type the emitter could not infer
# (a `let` bound to a stdlib method call), a `return` into a declared `-> Any`,
# an `Opt[Any] ?? <scalar>` default, and a `List[Any]` argument. This gate holds
# the result: the rust emitter, emitted to rust, compiles. Byte-exact emit does
# not prove it (the item-266 lesson), so the build is run, not inferred.
#
# It is a BUILD gate. The RUN gate is the next test.


@pytest.mark.skipif(
    shutil.which("cargo") is None,
    reason="cargo not installed: cannot gate the rust emitter BUILD (item 146)",
)
def test_the_rust_emitter_builds_as_rust(reference, tmp_path):
    """selfhost/emit_rust.rvl emitted to rust `cargo build`s clean.

    Loud gate: a cordis-rs runtime that does not resolve skips with the reason
    rather than passing vacuously, the same honesty gate the item-266 build uses.
    """
    bench = _load_bench_rust()
    runtime_reason = bench.rust_runtime_reason()
    if runtime_reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {runtime_reason}")

    # The reference REFUSES an extern with no `@rs` body by name rather than
    # emitting a bodyless one, so this call is itself the first half of the gate.
    module = reference.emit(
        compile_files([str(ROOT / "selfhost" / "emit_rust.rvl")]))

    crate = tmp_path / "selfhost_emit_rust_native"
    (crate / "src").mkdir(parents=True, exist_ok=True)
    (crate / "src" / "lib.rs").write_text(module, encoding="utf-8")
    (crate / "Cargo.toml").write_text(
        reference.cargo_toml("revl_selfhost_emit_rust"), encoding="utf-8")

    built = bench._cargo("build", crate)
    assert built.returncode == 0, (
        "selfhost/emit_rust.rvl does not build as rust (item 146 / #98 Stage 4 "
        "regression):\n" + (built.stderr or built.stdout or "").strip()[-3000:])


# ---------------------------------------------------------------------------
# The deferred in-file test section stays LOUD (issue #1123).
#
# The self-host emitters' safety argument is that an unported construct answers
# with a named `<<UNSUPPORTED-...>>` marker rather than with silence: a marker is
# visible in the emitted bytes and is pinned here, while a section the port
# simply skips is invisible to the byte oracle (no corpus document on any tier
# carries a test section) and is counted as mirrored by
# tools/selfhost_coverage.py.
#
# In-file `test` / `fault test` / `lifecycle test` emission was deferred out of
# every self-host slice, and all six ports used to emit NOTHING for it; each then
# emitted one named marker per test, per section. This port now emits a plain
# `test` block (item 391, the corpus document in_file_tests.rvl holds it to byte
# agreement), so what stays marked here is the lifecycle and fault sections.

LIFECYCLE_TEST_SRC = """service Ping { fn ping() -> Int }
component P provides p: Ping {
  provide p { fn ping() = 1 }
}
lifecycle test "probe" {
  load P
  assert true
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

@pytest.mark.parametrize("source, reference_token, port_token", [
    pytest.param(LIFECYCLE_TEST_SRC, "fn revl_lifecycle_probe() {",
                 "<<UNSUPPORTED-TEST:probe>>", id="lifecycle-tests"),
])
def test_deferred_test_sections_are_named(emitted, reference, tmp_path, source,
                                          reference_token, port_token):
    """These witnesses are not byte-agreement CORPUS; a port closes the reason."""
    path = tmp_path / "boundary.rvl"
    path.write_text(source)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir), emitted["emit_rust_src"](ir)
    assert reference_token in want
    assert port_token in got
    assert got != want, "boundary is stale: move its witness into CORPUS"


def test_a_fault_test_section_is_a_reference_refusal_and_a_named_port_marker(
        emitted, reference, tmp_path):
    """`fault test` runs on the python reference tier only (docs/fault-tests.md),
    so this reference emitter refuses the whole document by name. The port has no
    refusal channel - a pure self-host emitter fn cannot `fail` - so it names the
    section with a marker instead of dropping it."""
    path = tmp_path / "fault.rvl"
    path.write_text(FAULT_TEST_SRC)
    ir = compile_files([str(path)])
    with pytest.raises(reference.EmitError, match="fault tests do not lower"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-FAULT-TEST:probe>>" in emitted["emit_rust_src"](ir)


# item 130 (issue #81): the stream surface this port NOW carries — the two
# markers this section used to pin are CLOSED by issue 1153.
# ---------------------------------------------------------------------------
#
# `<<UNSUPPORTED-stream-host>>` and `<<UNSUPPORTED-comp-step:stream-iter>>` stood in for the
# stream HOST RUNTIME and the iteration step: the reference lowered the whole
# `Stream[T]` surface and the Path B port named what it did not carry, so a crate
# agreeing with the oracle could never be agreeing vacuously. Issue 1153 ported
# both, so the witness cannot stand any more ("the port no longer emits
# `<<UNSUPPORTED-stream-host>>`: the boundary has moved"), and it is not deleted
# quietly, because the reason it existed is the reason it is now replaced by a
# STRONGER claim rather than a weaker one: the port does not merely emit
# something, it emits the reference's bytes. If either marker ever comes back,
# this reddens.


def test_the_stream_surface_is_carried_byte_for_byte(emitted, reference):
    """The tree's own stream scenario agrees with the reference byte for byte —
    `Stream::subscribe(`, `Stream::contract(` and the `revl_stream_record` host
    sink among the bytes, where the port used to emit the two markers
    above instead. The corpus document for the same surface, `comp_stream.rvl`,
    reaches only the EMITTER half of this oracle (the native frontend refuses it
    — see `NATIVE_GATE_GAPS` in tests/test_selfhost_compile.py), so this document
    stays pinned here, beside the enumerated corpus."""
    ir = compile_files([str(ROOT / "backends" / "go" / "testdata"
                            / "stream_event_130.rvl")])
    want = reference.emit(ir)
    got = emitted["emit_rust_src"](ir)
    for token in ("Stream::subscribe(", "Stream::contract(",
                  "revl_stream_record"):
        assert token in want, f"the reference no longer emits {token}"
        assert token in got, f"the port dropped {token}"
    assert got == want
    for marker in ("<<UNSUPPORTED-stream-host>>", "<<UNSUPPORTED-comp-step:stream-iter>>"):
        assert marker not in got, f"{marker} is back: the boundary reopened"


# item 130 §4.5 / §6b (issue #81): the two stream surfaces the REFERENCE refuses
# on this tier, and which this port answered in silence.
# ---------------------------------------------------------------------------
#
# The section above pins the surface the port CARRIES. These two pin the
# surfaces it does not, and they are the sharper half: what the port dropped
# here was ITSELF A REFUSAL. A tier limit the reference states in an `EmitError`
# came back from its port as a crate that looks complete, which is the same
# shape as #1130 and #1183 and the one direction the byte-agreement oracle
# exists to rule out. There is no byte agreement to protect in either case --
# the reference emits nothing at all -- so the marker is free.

_REPLAY_DOC = """
component C {
  let src = effect Stream.source() replay(4) undo src.close()
  let sub = subscribe src replay(2) undo sub.close()
  await sub.next()
}
"""

_COEFFECT_DOC = """
event OrderCreated(key: order_id) { order_id: Str, quantity: Int }
service Ship { emission fn dispatch(id: Str) }

component Fulfiller requires feed: Stream[OrderCreated], ship: Ship {
  on OrderCreated as e { emit ship.dispatch(e.order_id) }
}
"""


def _refused_doc(tmp_path, source: str, reference):
    path = tmp_path / "doc.rvl"
    path.write_text(source)
    ir = compile_files([str(path)])
    with pytest.raises(reference.EmitError) as excinfo:
        reference.emit(ir)
    return ir, str(excinfo.value)


def test_a_replay_declaration_the_reference_refuses_is_named_here_too(
        emitted, reference, tmp_path):
    """§4.5: a provider-declared backlog, refused on this tier because the
    recovery surface that makes the claim worth anything is the WAL's.

    The port carried markers for both ends of it already -- `<<UNSUPPORTED-host-
    replay>>` at the declaration and `<<UNSUPPORTED-stream-replay>>` at the request --
    and neither could ever fire: both were spelled `value_bool(value_field(node,
    "replay"))`, and a replay declaration is a RECORD in the interchange IR
    (`{"count": 4}`, `{"cursor": "orders"}`), never a bool. So the port answered
    a document the reference refuses by name with a 29,022-byte crate that
    emitted a subscription and silently dropped the backlog -- delivering only
    live items and calling it replay, which is the exact divergence the
    reference's refusal text names.
    """
    ir, message = _refused_doc(tmp_path, _REPLAY_DOC, reference)
    assert "a stream `replay(…)` is not lowered" in message, (
        "the reference no longer refuses replay by name: this case has moved"
    )
    got = emitted["emit_rust_src"](ir)
    assert "<<UNSUPPORTED-host-replay>>" in got, "the provider's declaration"
    assert "Stream::subscribe(" not in got, (
        "the port emitted a subscription for a document the reference refuses"
    )


def test_the_consumer_side_replay_request_is_named_on_its_own(
        emitted, reference, tmp_path):
    """The request half, reached on its own so the declaration's marker cannot
    stand in for it. A provider with no declared backlog is a frontend error, so
    the request is reached here through a REQUIRED stream, whose declaration
    lives on the requirement (§6c) rather than on a local acquisition."""
    source = """
    event OrderCreated(key: order_id) { order_id: Str, quantity: Int }
    service Ship { emission fn dispatch(id: Str) }
    component C requires feed: Stream[OrderCreated] replay(4), ship: Ship {
      let sub = subscribe feed replay(2) undo sub.close()
      on OrderCreated as e in sub { emit ship.dispatch(e.order_id) }
    }
    """
    ir, message = _refused_doc(tmp_path, source, reference)
    assert "not lowered" in message
    got = emitted["emit_rust_src"](ir)
    assert "<<UNSUPPORTED-stream-replay>>" in got, (
        "the `subscribe` request's own marker: `render_subscribe` read the "
        "declaration with `value_bool` and could never report it"
    )


def test_a_required_stream_coeffect_the_reference_refuses_is_named_here_too(
        emitted, reference, tmp_path):
    """§6b: a requirement resolves against a SERVICE on this tier, and a
    `Stream[T]` is not one.

    The port used to splice the declared type into the requirement's type
    position verbatim, so a 42,857-byte crate came out carrying `Box<dyn
    Stream[OrderCreated]>` -- not a Rust type, not anything, and emitted with no
    diagnostic, so the failure landed in cargo rather than here.
    """
    ir, message = _refused_doc(tmp_path, _COEFFECT_DOC, reference)
    assert "a required `Stream[T]` coeffect is not lowered" in message, (
        "the reference no longer refuses the coeffect by name"
    )
    got = emitted["emit_rust_src"](ir)
    assert "<<UNSUPPORTED-REQUIRED-STREAM:Fulfiller.feed>>" in got
    assert "Box<dyn Stream[OrderCreated]>" not in got, (
        "the literal declared type is back in the requirement's type position"
    )


def test_the_required_stream_marker_is_scoped_to_the_stream_requirement(
        emitted, reference, tmp_path):
    """The non-vacuity control: an ordinary service requirement on the same
    program keeps its own type in the same positions, so the marker above is the
    stream's and not every requirement's. Passes before the change too."""
    ir, _ = _refused_doc(tmp_path, _COEFFECT_DOC, reference)
    got = emitted["emit_rust_src"](ir)
    assert "Box<dyn Ship>" in got, "the service requirement is untouched"
    assert "<<UNSUPPORTED-REQUIRED-STREAM:Fulfiller.ship>>" not in got


# --------------------------------------------------------------------------
# item 146 / issue #98 Stage 4 — the rust EMITTER RUNS as rust, and its output
# is the reference's, byte for byte.
#
# The gate above proves the emitted emitter COMPILES. It does not prove it runs:
# that is the same item-266 lesson one level up, and it bit exactly here. What
# stood between compiling and running was the emitter's parameter: it takes the
# interchange IR as an `Any`, which erases to the opaque `cordis::Value`, and no
# `main` can spell one of those.
#
# The constructor for that slot already shipped — `stdlib/json.rvl::json_parse`,
# whose `@rs` body boxes a `serde_json::Value` into a `cordis::Value`, the same
# representation stdlib/value.rvl's `@rs` accessors downcast back out. What was
# missing was the COMPOSITION: a revl document that hands one to the other
# (tools/bench_selfhost_rust.py's `driver_document`), so the emitter becomes a
# Str -> Str filter a generated `main` can drive. No hand-written rust
# participates: the driver is revl, compiled by the reference rust backend like
# any other document.
#
# Two levels are gated, because they fail differently:
#   * the EMITTER — IR document in, rust source out, over the whole byte-exact
#     corpus above. This is the emitter under its own oracle's inputs, run
#     natively instead of under CPython.
#   * the WHOLE CHAIN — revl source in, rust source out, with `lower_to_ir`
#     ahead of the emitter. That is what `selfhost/compile.rvl::compile_to` is on
#     the py tier; compile.rvl itself cannot be emitted to rust (it `use`s
#     emit_py.rvl, whose CPython-only `py_repr` extern has no `@rs` body), so the
#     rust-tier chain is spelled over the one emitter that does build as rust.
#
# NON-VACUITY: each gate also checks that the comparison it just passed is
# capable of failing, by corrupting a single byte of the expectation. A byte
# comparison that cannot fail is not evidence.


def _one_byte_corrupted(text: str) -> str:
    """`text` with exactly one byte changed, at its midpoint."""
    at = len(text) // 2
    swap = "X" if text[at] != "X" else "Y"
    return text[:at] + swap + text[at + 1:]


@pytest.mark.skipif(
    shutil.which("cargo") is None,
    reason="cargo not installed: cannot gate the rust emitter RUN (item 146)",
)
def test_the_rust_emitter_runs_as_rust_and_matches_the_reference(
        reference, tmp_path):
    """selfhost/emit_rust.rvl, emitted to rust and RUN, emits the reference's
    bytes for every document in the byte-exact corpus.

    Loud gate: a cordis-rs runtime that does not resolve skips with the reason
    rather than passing vacuously.
    """
    bench = _load_bench_rust()
    runtime_reason = bench.rust_runtime_reason()
    if runtime_reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {runtime_reason}")

    binary, built = bench.build_ir_driver_binary(
        "selfhost/emit_rust.rvl", "emit_rust_src",
        tmp_path / "emit_rust_driver", "revl_emit_rust_driver")
    assert binary is not None, (
        "the json_parse IR driver for selfhost/emit_rust.rvl did not build:\n"
        + (built.stderr or built.stdout or "").strip()[-3000:])

    for rel in CORPUS:
        ir = compile_files([str(CORPUS_DIR / rel)])
        want = reference.emit(ir)
        run = subprocess.run([str(binary)], input=json.dumps(ir), text=True,
                             capture_output=True, timeout=300)
        assert run.returncode == 0, (
            f"the native rust emitter exited nonzero on {rel}:\n"
            + (run.stderr or "").strip()[-2000:])
        assert run.stdout == want, (
            f"the NATIVE rust emitter diverged from the reference on {rel}\n"
            f"--- lengths ref={len(want)} got={len(run.stdout)} ---")

    # non-vacuity: the same comparison, against an expectation off by one byte.
    ir = compile_files([str(CORPUS_DIR / CORPUS[0])])
    got = subprocess.run([str(binary)], input=json.dumps(ir), text=True,
                         capture_output=True, timeout=300).stdout
    corrupted = _one_byte_corrupted(reference.emit(ir))
    assert len(corrupted) == len(got) and corrupted != got, (
        "the byte comparison above cannot fail — it is a tautology, not evidence")


@pytest.mark.skipif(
    shutil.which("cargo") is None,
    reason="cargo not installed: cannot gate the native rust chain (item 146)",
)
def test_the_whole_native_chain_runs_as_rust_and_matches_the_reference(
        reference, tmp_path):
    """revl SOURCE in, rust source out, entirely as a rust binary: `lower_to_ir`
    + `json_parse` + `emit_rust_src`, all native, byte-for-byte the reference
    compile. This is `selfhost/compile.rvl::compile_to(source, "rust")` on the
    native tier.

    The corpus is the subset tests/test_selfhost_compile.py already holds the
    native chain to byte-exact under CPython (its RUST_FUNCTION_DOCS +
    RUST_COMPONENT_DOCS): the documents where the NATIVE `lower_to_ir` and the
    native emitter agree with the reference end to end. The rest of the
    byte-exact emitter corpus is excluded here for the same reason it is excluded
    there — the native IR producer, not the emitter, is the frontier.
    """
    bench = _load_bench_rust()
    runtime_reason = bench.rust_runtime_reason()
    if runtime_reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {runtime_reason}")

    binary, built = bench.build_ir_driver_binary(
        "selfhost/emit_rust.rvl", "emit_rust_src",
        tmp_path / "native_chain_driver", "revl_native_chain_driver",
        whole_chain=True)
    assert binary is not None, (
        "the native SOURCE -> rust driver did not build:\n"
        + (built.stderr or built.stdout or "").strip()[-3000:])

    documents = [
        # RUST_FUNCTION_DOCS
        "arith.rvl", "control.rvl", "lists.rvl", "strings.rvl", "variants.rvl",
        "float_pub.rvl",
        # RUST_COMPONENT_DOCS
        "service.rvl", "services_multi.rvl", "requires.rvl", "effect_emit.rvl",
        "effect_undo.rvl", "config.rvl", "config_effect.rvl",
    ]
    for rel in documents:
        path = CORPUS_DIR / rel
        run = subprocess.run([str(binary)], input=path.read_text(encoding="utf-8"),
                             text=True, capture_output=True, timeout=300)
        assert run.returncode == 0, (
            f"the native chain exited nonzero on {rel}:\n"
            + (run.stderr or "").strip()[-2000:])
        assert not run.stdout.startswith("REFUSED|"), (
            f"the native gate refused {rel} on the rust tier: "
            f"{run.stdout[:120]!r}")
        want = reference.emit(compile_files([str(path)]))
        assert run.stdout == want, (
            f"the NATIVE chain diverged from the reference compile on {rel}\n"
            f"--- lengths ref={len(want)} got={len(run.stdout)} ---")

    # non-vacuity, as above.
    path = CORPUS_DIR / documents[0]
    got = subprocess.run([str(binary)], input=path.read_text(encoding="utf-8"),
                         text=True, capture_output=True, timeout=300).stdout
    corrupted = _one_byte_corrupted(reference.emit(compile_files([str(path)])))
    assert len(corrupted) == len(got) and corrupted != got, (
        "the byte comparison above cannot fail — it is a tautology, not evidence")


# item 560 / issue #1914: the one key pair the injective mangling cannot split
# ---------------------------------------------------------------------------
# `tests/fixtures/emit_rust_refusals/host_identifier_collision.rvl` is the only
# input that reaches the namespaced branch of the mangling and the refusal arm of
# `_check_host_keys`, so `tools/selfhost_line_coverage.py` drives both halves
# over it. Its refusal text is asserted here.
_COLLISION_DOC = (ROOT / "tests" / "fixtures" / "emit_rust_refusals"
                  / "host_identifier_collision.rvl")


def test_a_host_identifier_collision_is_refused_by_name(reference):
    """A namespaced key and the unqualified key that already spells its mangled
    identifier are two DISTINCT wiring keys that must not land on one host
    identifier. The reference refuses to guess which one was meant, by name."""
    ir = compile_files([str(_COLLISION_DOC)])
    with pytest.raises(reference.EmitError,
                       match="both spell the Rust identifier"):
        reference.emit(ir)


# issue #2353: documents the reference refuses for the whole tier, which the
# port used to answer with output carrying no `<<UNSUPPORTED` marker. An extern
# with no `@rs` body is named where the extern would be; a CALL to a
# `deferred` emission is named once per component and call.
NO_RS_BODY_REFUSALS = [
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


@pytest.mark.parametrize("rel, extern", NO_RS_BODY_REFUSALS,
                         ids=[rel for rel, _ in NO_RS_BODY_REFUSALS])
def test_an_extern_with_no_rs_body_is_a_named_refusal(emitted, reference, rel, extern):
    ir = compile_files([str(ROOT / rel)])
    with pytest.raises(reference.EmitError,
                       match=f"extern `{extern}` has no @rs body"):
        reference.emit(ir)
    got = emitted["emit_rust_src"](ir)
    assert f"<<UNSUPPORTED-EXTERN-NO-RS-BODY:{extern}>>" in got


@pytest.mark.parametrize("rel", DEFERRED_EMISSION_REFUSALS)
def test_a_called_deferred_emission_is_a_named_refusal(emitted, reference, rel):
    ir = compile_files([str(ROOT / rel)])
    with pytest.raises(reference.EmitError,
                       match="Agent: `deferred` emission `deliver` needs a session owner"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-DEFERRED-EMISSION:Agent.deliver>>" in emitted["emit_rust_src"](ir)


def test_a_declared_but_uncalled_deferred_emission_is_not_named(emitted, reference,
                                                                tmp_path):
    """The refusal is call-site keyed on the reference: the same extern with
    nothing calling it emits, and the port agrees byte for byte."""
    src = (ROOT / "tests" / "fixtures" / "emit_rust_refusals"
           / "deferred_emission_call.rvl").read_text(encoding="utf-8")
    doc = tmp_path / "uncalled.rvl"
    doc.write_text(src.replace("{ emit deliver(sink, msg) }", "{ return }"))
    ir = compile_files([str(doc)])
    got = emitted["emit_rust_src"](ir)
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
    # issue #2911: an empty list literal nothing pins is refused by name
    # instead of emitting `Vec<_>` for rustc to reject (E0282).
    ("emit_rust_refusals/untyped_empty_list.rvl",
     "an untyped empty list literal needs an element type",
     "<<UNSUPPORTED-EMPTY-LIST-TYPE:values>>"),
    # issue #2911: the nested shape, where every item of the literal is itself
    # empty, so no sibling carries the inner `vec![]`'s element type.
    ("emit_rust_refusals/nested_empty_list.rvl",
     "an untyped nested empty list literal needs an element type",
     "<<UNSUPPORTED-EMPTY-LIST-TYPE:xs>>"),
    # issue #2494: a payload-less case of a generic variant that nothing pins
    # and nothing reads later is refused by name; without a later read rustc
    # has no type argument to infer (E0282).
    ("emit_rust_refusals/unpinned_generic_variant.rvl",
     "has no type argument for T",
     "<<UNSUPPORTED-GENERIC-VARIANT-UNBOUND:Nn>>"),
]


@pytest.mark.parametrize("rel, refusal, marker", NAMED_REFUSALS,
                         ids=[rel for rel, _, _ in NAMED_REFUSALS])
def test_a_reference_refusal_is_named_by_the_port(emitted, reference, rel, refusal, marker):
    ir = compile_files([str(REFUSAL_FIXTURES / rel)])
    with pytest.raises(reference.EmitError, match=refusal):
        reference.emit(ir)
    assert marker in emitted["emit_rust_src"](ir)


def test_a_routed_require_is_named_until_the_router_is_ported(emitted, reference):
    """The port must not emit an ordinary require after dropping its route."""
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_py_placement.rvl")])
    expected = reference.emit(ir)
    actual = emitted["emit_rust_src"](ir)

    assert "struct RevlRouterRouterWorker" in expected
    assert "struct RevlRouterRouterWorker" not in actual
    # Exactly one marker, for the routed require; the plain `require` in the
    # same fixture (Counter.ledger) is not routed and gets none.
    assert actual.count("<<UNSUPPORTED-ROUTED-REQUIRE") == 1
    assert actual.count("<<UNSUPPORTED-ROUTED-REQUIRE:Router.worker>>") == 1
    assert "Counter.ledger" not in actual


def test_an_unvalidated_operation_is_not_named(emitted, reference, tmp_path):
    """The document without `validated` emits on the reference, and the port
    agrees byte for byte: the modifier alone carries the refusal."""
    src = (REFUSAL_FIXTURES / "emit_rust_refusals"
           / "validated_emission_operation.rvl").read_text(encoding="utf-8")
    doc = tmp_path / "unvalidated.rvl"
    doc.write_text(src.replace("emission validated fn", "emission fn"))
    ir = compile_files([str(doc)])
    got = emitted["emit_rust_src"](ir)
    assert "<<UNSUPPORTED" not in got
    assert got == reference.emit(ir)


# issue #2408: the reference refuses a deferred call, a `validated` crossing
# and a host-key collision before it looks at the fault tests, so a document
# that trips one of them and a fault test must surface that refusal's marker
# first on the port, not the fault-test or in-file test marker.
RUST_REFUSED_BEFORE_A_FAULT_TEST = [
    ("deferred_emission_call.rvl", "deferred", "<<UNSUPPORTED-DEFERRED-EMISSION:"),
    ("validated_emission_operation.rvl", "needs the response-validation",
     "<<UNSUPPORTED-VALIDATED:"),
    ("host_identifier_collision.rvl", "both spell the",
     "<<UNSUPPORTED-HOST-KEY-COLLISION:"),
]


@pytest.mark.parametrize("name, refusal, first", RUST_REFUSED_BEFORE_A_FAULT_TEST,
                         ids=[n for n, _, _ in RUST_REFUSED_BEFORE_A_FAULT_TEST])
def test_a_refusal_before_a_fault_test_keeps_the_reference_order(
        emitted, reference, tmp_path, name, refusal, first):
    src = (REFUSAL_FIXTURES / "emit_rust_refusals" / name).read_text(encoding="utf-8")
    doc = tmp_path / "with_fault_test.rvl"
    doc.write_text(src + "\n" + FAULT_TEST_SRC)
    ir = compile_files([str(doc)])
    with pytest.raises(reference.EmitError, match=refusal):
        reference.emit(ir)
    markers = re.findall(r"<<UNSUPPORTED-[A-Z-]+:", emitted["emit_rust_src"](ir))
    assert "<<UNSUPPORTED-FAULT-TEST:" in markers, markers
    assert markers[0] == first, markers


# issue #2494: the enum payload's type scope is keyed by the RAW parameter
# names, as the reference's is; only the declared `<..>` list and the phantom
# markers are mangled. Keying the scope by the mangled names rendered a payload
# naming a reserved Rust type (`type Rs[String] = Odd(String)`) as `Value`.
def test_a_generic_variant_parameter_named_a_reserved_type_keeps_its_payload(
        emitted, reference, tmp_path):
    doc = tmp_path / "reserved_param.rvl"
    doc.write_text(
        "type Rs[String] = Odd(String) | Ever\n"
        "fn one() -> Rs[Int] { return Odd(1) }\n"
        "fn un(r: Rs[Int]) -> Int {\n"
        "  return match r {\n"
        "    Odd(x) => x,\n"
        "    Ever => 0,\n"
        "  }\n"
        "}\n")
    ir = compile_files([str(doc)])
    want = reference.emit(ir)
    assert "pub enum Rs<String_> {" in want
    assert "Odd(String_)," in want
    assert emitted["emit_rust_src"](ir) == want
