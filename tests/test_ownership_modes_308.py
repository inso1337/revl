"""Effect ownership modes, owned + borrowed v1 (roadmap item 308).

Exercises the three checks the design specifies (docs/design/308-effect-
ownership-modes.md):

  * R0 — an `acquire` return must be a NOMINAL OPAQUE HANDLE type (the taint
    base repair), with a `Unit` no-handle exemption for a lock-style acquire;
  * O1 — no hand-call of a declared inverse (a close) on a resource, in any
    body / undo / compensate position, with the mandatory own-undo exemption;
  * B1 — a borrowed resource does not escape its scope: the seven crossing
    clauses each have a refusing fixture, and the legitimate owner-holds-and-
    lends and pass-a-borrow-down patterns still admit.

The checks are additive: no new grammar, checker-only, and every fixture that
does NOT contain a genuine escape still admits.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.lower import _f9_reads_not_retains, _f9_walk  # noqa: E402

# A nominal opaque handle `Sock`, its inverse `close_sock`, and the acquire.
_BASE = (
    "type Sock = { fd: Int }\n"
    "extern pure fn close_sock(h: Sock) = @py { return None }\n"
    "extern acquire fn open_sock() -> Sock undo close_sock(result)"
    ' = @py { return {"fd": 1} }\n'
)


def _refuse(src: str) -> str:
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    return str(ei.value)


def _admit(src: str) -> None:
    compile_source(src, "t.rvl")


def _effect_steps(src: str) -> list:
    """The lowered `let-effect`/`effect` steps of a compiled program, so a test
    can assert what mode the IR carries."""
    doc = compile_source(src, "t.rvl")
    steps: list = []

    def walk(o):
        if isinstance(o, dict):
            if o.get("step") in ("let-effect", "effect"):
                steps.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(doc)
    return steps


# ---------------------------------------------------------------------------
# R0 — acquire returns are nominal opaque handle types
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ret", ["Int", "Str", "Bool", "Float"])
def test_r0_primitive_acquire_return_refused(ret):
    msg = _refuse(
        f"extern pure fn drop(h: {ret}) = @py {{ return None }}\n"
        f"extern acquire fn grab() -> {ret} undo drop(result) = @py {{ return 1 }}\n")
    assert "nominal opaque handle type" in msg
    assert "308" in msg and "R0" in msg


@pytest.mark.parametrize("ret", ["Result[Sock, Str]", "Opt[Sock]", "List[Sock]"])
def test_r0_structural_acquire_return_refused(ret):
    msg = _refuse(
        _BASE + f"extern acquire fn grab() -> {ret} undo close_sock(result)"
        " = @py { return None }\n")
    assert "nominal opaque handle type" in msg


def test_r0_nominal_handle_admits():
    _admit(_BASE + "component C { let s = effect open_sock() undo close_sock(s) }\n")


def test_r0_unit_lock_acquire_admits():
    # a lock-style acquire yields no handle value; `Unit` is exempt and does
    # not poison the taint base
    _admit(
        "extern pure fn unlock() = @py { return None }\n"
        "extern acquire fn lock() -> Unit undo unlock() = @py { return None }\n"
        "component C { effect lock() undo unlock() }\n")


# ---------------------------------------------------------------------------
# O1 — no hand-call of a declared inverse
# ---------------------------------------------------------------------------

def test_o1_own_undo_exemption_admits():
    # the acquiring binding's own undo naming its own inverse is admitted
    _admit(_BASE + "component C { let s = effect open_sock() undo close_sock(s) }\n")


def test_o1_borrower_close_refused():
    msg = _refuse(
        _BASE + "service S { fn shut(c: Sock) -> Int }\n"
        "component P provides s: S {\n"
        "  provide s { fn shut(c) { let x = close_sock(c)  return 1 } }\n"
        "}\n")
    assert "declared inverse" in msg and "borrowed" in msg
    assert "O1" in msg


def test_o1_owner_hand_close_refused():
    # the owner racing its own accumulator: a mid-session close of its own
    # handle in a body position (not the acquiring binding's own undo)
    msg = _refuse(
        _BASE + "service S { fn ping() -> Int }\n"
        "component P provides s: S {\n"
        "  let sock = effect open_sock() undo close_sock(sock)\n"
        "  provide s { fn ping() { let x = close_sock(sock)  return 1 } }\n"
        "}\n")
    assert "declared inverse" in msg


def test_o1_close_smuggled_into_unrelated_undo_refused():
    msg = _refuse(
        _BASE + "extern pure fn noop() = @py { return None }\n"
        "service S { fn shut(c: Sock) -> Int }\n"
        "component P provides s: S {\n"
        "  provide s { fn shut(c) { effect noop() undo close_sock(c)  return 1 } }\n"
        "}\n")
    assert "declared inverse" in msg or "cannot be placed in an `undo`" in msg


def test_o1_close_smuggled_into_compensate_refused():
    msg = _refuse(
        _BASE + "extern emission fn ping() = @py { return None }\n"
        "service S { emission fn go(c: Sock) }\n"
        "component P provides s: S {\n"
        "  provide s { fn go(c) { emit ping() compensate close_sock(c) } }\n"
        "}\n")
    assert "declared inverse" in msg or "compensate" in msg


# ---------------------------------------------------------------------------
# B1 — a borrow does not escape (one refusing fixture per clause)
# ---------------------------------------------------------------------------

def test_b1_clause1_store_into_activation_state_refused():
    msg = _refuse(
        _BASE + "service S { emission fn put(c: Sock) }\n"
        "component P provides s: S {\n"
        "  let slots = effect Map.new() undo slots.drop()\n"
        "  provide s { fn put(c) { effect slots.insert(\"k\", c) undo slots.remove(\"k\") } }\n"
        "}\n")
    assert "activation-level state" in msg and "borrowed" in msg


def test_b1_clause2_closure_capture_refused_owner_too():
    # clause 2 binds the OWNER too: capturing its own handle in a closure
    msg = _refuse(
        _BASE + "extern pure fn apply(f: () -> Int) -> Int = @py { return 0 }\n"
        "service S { fn ping() -> Int }\n"
        "component P provides s: S {\n"
        "  let sock = effect open_sock() undo close_sock(sock)\n"
        "  provide s { fn ping() { return apply(() => sock.fd) } }\n"
        "}\n")
    assert "captured by a closure" in msg


def test_b1_clause3_non_owner_return_refused():
    msg = _refuse(
        _BASE + "service S { fn take(c: Sock) -> Sock }\n"
        "component P provides s: S {\n"
        "  provide s { fn take(c) { return c } }\n"
        "}\n")
    assert "returned across a signature" in msg and "borrowed" in msg


def test_b1_clause3_keys_on_tainted_carrier_type():
    # a `Session` wrapping a `Sock` must not walk out unrefused
    msg = _refuse(
        _BASE + "type Session = { conn: Sock }\n"
        "extern pure fn wrap(c: Sock) -> Session = @py { return {\"conn\": c} }\n"
        "service S { fn take(c: Sock) -> Session }\n"
        "component P provides s: S {\n"
        "  provide s { fn take(c) { return wrap(c) } }\n"
        "}\n")
    assert "Session" in msg


def test_b1_clause4_carrier_insert_refused():
    msg = _refuse(
        _BASE + "type Box = { c: Sock }\n"
        "service S { emission fn put(c: Sock) }\n"
        "component P provides s: S {\n"
        "  let slots = effect Map.new() undo slots.drop()\n"
        "  provide s { fn put(c) { effect slots.insert(\"k\", { c: c }) undo slots.remove(\"k\") } }\n"
        "}\n")
    assert "borrowed" in msg  # caught as a carrier / activation-state store


def test_b1_clause5_borrow_in_undo_refused():
    msg = _refuse(
        _BASE + "extern pure fn touch(c: Sock) = @py { return None }\n"
        "service S { emission fn go(c: Sock) }\n"
        "component P provides s: S {\n"
        "  provide s { fn go(c) { effect touch(c) undo touch(c) } }\n"
        "}\n")
    assert "undo" in msg and "borrowed" in msg


def test_b1_clause5_owned_in_compensate_refused():
    # the compensate half binds OWNED values too (Phase-2 use-after-close)
    msg = _refuse(
        _BASE + "extern pure fn note(c: Sock) = @py { return None }\n"
        "extern emission fn ping() = @py { return None }\n"
        "service S { emission fn go() }\n"
        "component P provides s: S {\n"
        "  let sock = effect open_sock() undo close_sock(sock)\n"
        "  provide s { fn go() { emit ping() compensate note(sock) } }\n"
        "}\n")
    assert "compensate" in msg and "owned" in msg


def test_b1_clause5_borrow_in_witnessed_args_refused():
    msg = _refuse(
        _BASE + "type Wit = { ok: Bool }\n"
        "extern pure fn unmark(w: Wit) = @py { return None }\n"
        "extern witnessed[fs] fn mark(c: Sock) -> Result[Wit, Str] undo unmark(result)"
        ' = @py { return {"ok": True} }\n'
        "service S { fn ping() -> Int }\n"
        "component P provides s: S {\n"
        "  let sock = effect open_sock() undo close_sock(sock)\n"
        "  let w = effect mark(sock)\n"
        "  provide s { fn ping() { return 1 } }\n"
        "}\n")
    assert "witnessed" in msg


def test_b1_clause6_spawn_config_refused():
    msg = _refuse(
        _BASE + "service S { fn ping() -> Int }\n"
        "component Child provides s: S {\n"
        "  config { c: Sock }\n"
        "  provide s { fn ping() { return 1 } }\n"
        "}\n"
        "component Parent provides s2: S {\n"
        "  let sock = effect open_sock() undo close_sock(sock)\n"
        "  let kid = effect spawn Child with { c: sock } undo kid.dispose()\n"
        "  provide s2 { fn ping() { return 1 } }\n"
        "}\n")
    assert "spawn" in msg and "config" in msg


def test_b1_clause7_handoff_type_refused():
    msg = _refuse(
        _BASE + "type Sess = { conn: Sock }\n"
        "service S { fn ping() -> Int }\n"
        "component P provides s: S {\n"
        "  handoff s: Sess\n"
        "  provide s { fn ping() { return 1 } }\n"
        "}\n")
    assert "handoff" in msg


# ---------------------------------------------------------------------------
# additivity — the legitimate patterns still admit
# ---------------------------------------------------------------------------

def test_owner_holds_and_lends_admits():
    _admit(
        _BASE + "service S { fn get() -> Sock }\n"
        "component P provides s: S {\n"
        "  let sock = effect open_sock() undo close_sock(sock)\n"
        "  provide s { fn get() { return sock } }\n"
        "}\n")


def test_pass_a_borrow_down_a_call_chain_admits():
    _admit(
        _BASE + "fn touchit(c: Sock) -> Int { return 1 }\n"
        "service S { fn touch(c: Sock) -> Int }\n"
        "component P provides s: S {\n"
        "  provide s { fn touch(c) { return touchit(c) } }\n"
        "}\n")


# ---------------------------------------------------------------------------
# F9 — method-scope early release (the decision, and what enforces it)
# ---------------------------------------------------------------------------
#
# The design left F9 open behind a corpus count: if any program acquires at
# method scope, either an explicit-release surface lands or the form is refused.
# The count is ZERO general method-scope acquires — the language already refuses
# them — so the surface that matters is the one method-scope acquisition that
# yields a live handle, `spawn`, and it already releases early: the instance is
# a child fiber with its own nested teardown scope and `w.dispose()` unloads it
# now, with no new grammar. These tests pin the decision's three legs: the
# general form stays refused, the early release stays admitted, and the
# request-scoped handle may not outlive the request that spawned it.

_WORKER = (
    "service T { fn run() -> Int }\n"
    "component Worker provides task: T {\n"
    "  provide task { fn run() = 7 }\n"
    "}\n"
)


def _sup(body: str, *, activation: str = "", returns: str = "Int") -> str:
    return (_WORKER + f"service S {{ fn go() -> {returns} }}\n"
            "component Sup provides s: S {\n" + activation
            + "  provide s {\n    fn go() {\n" + body + "    }\n  }\n}\n")


_SPAWN = "      let w = effect spawn Worker with { } undo w.dispose()\n"


def test_f9_general_method_scope_acquire_stays_refused():
    """The F9 decision's first leg: a general acquire at method scope is
    refused, with a diagnostic naming the restructure. This is what makes the
    corpus count zero, and what keeps `spawn` the only handle-yielding
    method-scope acquisition F9 has to reason about."""
    msg = _refuse(_BASE + _sup(
        "      let h = effect open_sock() undo close_sock(h)\n"
        "      return 1\n"))
    assert "only `spawn` may be acquired inside a provide-method body" in msg
    assert "activation body" in msg


def test_f9_method_scope_spawn_admits():
    """The baseline: a request-scoped instance used inside its own method."""
    _admit(_sup(_SPAWN + "      return w.task.run()\n"))


def test_f9_explicit_early_release_admits():
    """The early-release surface itself, spelled with the grammar revl already
    had: `effect w.dispose() undo w.dispose()` unloads the child fiber NOW.
    Nothing new is needed for it, which is the F9 decision."""
    _admit(_sup(_SPAWN
                + "      let r = w.task.run()\n"
                + "      effect w.dispose() undo w.dispose()\n"
                + "      return r\n"))


def test_f9_instance_handle_returned_refused():
    msg = _refuse(_sup(_SPAWN + "      return w\n", returns="Instance[Worker]"))
    assert "request-scoped instance handle `w`" in msg
    assert "308" in msg and "F9" in msg


def test_f9_instance_handle_stored_into_activation_state_admits():
    """Issue #3974: storing a method-spawned handle into the component's OWN
    activation state (the owner pool) is admitted — the frame-adopted safety
    net lives exactly as long as that state, so the instance cannot outlive
    its holder. This is what lets a provide method replace a held resource:
    release the pooled handle early, spawn the replacement, park the new
    handle in the pool."""
    _admit(_sup(
        _SPAWN + '      effect cells.insert("k", w) undo cells.remove("k")\n'
                 "      return 1\n",
        activation="  let cells = effect Map.new() undo cells.drop()\n"))


def test_f9_instance_handle_in_carrier_argument_refused():
    """The owner-pool admission covers only the BARE handle as an argument of
    a host method call on an activation-scope host local; a handle nested in
    a carrier argument (`cells.insert("k", [w])`) still escapes and is
    refused."""
    msg = _refuse(_sup(
        _SPAWN + '      effect cells.insert("k", [w]) undo cells.remove("k")\n'
                 "      return 1\n",
        activation="  let cells = effect Map.new() undo cells.drop()\n"))
    assert "request-scoped instance handle `w`" in msg


def test_f9_instance_handle_closure_capture_refused():
    """An arrow's type erases what it closes over, so a closure reading the
    instance carries it across any signature — B1 clause 2's reasoning, applied
    to the handle B1 cannot see."""
    msg = _refuse(_sup(_SPAWN + "      let f = () => w.task.run()\n"
                              "      return f()\n"))
    assert "request-scoped instance handle `w`" in msg


def test_f9_instance_handle_in_carrier_refused():
    msg = _refuse(_sup(_SPAWN + "      let rec = { inst: w }\n"
                              "      return 1\n"))
    assert "request-scoped instance handle `w`" in msg


def test_f9_instance_handle_aliased_to_another_local_refused():
    """A plain alias is the cheapest escape of all: `alias` outlives nothing on
    its own, but the walk is a whitelist, so anything that is not one of the two
    read-only slots is refused rather than reasoned about."""
    msg = _refuse(_sup(_SPAWN + "      let alias = w\n"
                              "      return alias.task.run()\n"))
    assert "request-scoped instance handle `w`" in msg


def test_f9_instance_handle_in_a_list_literal_refused():
    msg = _refuse(_sup(_SPAWN + "      let xs = [w]\n      return 1\n"))
    assert "request-scoped instance handle `w`" in msg


def test_f9_activation_scope_spawn_owner_pool_admits():
    """The owner carve-out is untouched: a spawn at ACTIVATION scope is the
    component's own instance for its whole life, stored and lent per call."""
    _admit(_WORKER + "service S { fn go() -> Int }\n"
           "component Sup provides s: S {\n"
           "  let w = effect spawn Worker with { } undo w.dispose()\n"
           "  provide s { fn go() = w.task.run() }\n"
           "}\n")


def _f9_pool_call() -> dict:
    """The lowered shape of a host method call on a host local, as
    `_lower_component_pure_expr_node` emits it (lower.py: `{"kind": "call",
    "target": {"kind": "name", "id": <safe>}, "method": ..., "args": ...}`),
    with a bare handle `w` as the second argument — the owner-pool store."""
    return {"kind": "call", "target": {"kind": "name", "id": "cells"},
            "method": "insert",
            "args": [{"kind": "lit", "value": "k"}, {"kind": "name", "id": "w"}]}


def test_f9_owner_pool_args_slot_requires_the_map_family():
    """Hardening follow-up to #4325: the owner-pool `args` skip slot is added
    only when the receiver's `host_locals` family is `Map`, not for any host
    local. No compiling program reaches a non-Map store with a handle argument
    today — `Map` is the only family whose verb args are never type-compared
    (`_HOST_UNCOMPARED_ARG_FAMILIES`), so any other family's verb call refuses
    the handle at the type/arity check before the F9 walk runs — so the guard
    is pinned here at the lowerer level, on the syntactic case constructed
    directly: one call node, three receiver families."""
    call = _f9_pool_call()
    assert _f9_reads_not_retains(
        call, SimpleNamespace(host_locals={"cells": "Map"})) == {"target", "args"}
    assert _f9_reads_not_retains(
        call, SimpleNamespace(host_locals={"cells": "Subscription"})) == {"target"}
    assert _f9_reads_not_retains(
        call, SimpleNamespace(host_locals={})) == {"target"}


def test_f9_owner_pool_store_on_a_non_map_family_is_refused():
    """The walk-level consequence of the family guard: with the receiver
    tagged a non-`Map` family the handle argument is no longer skipped, so the
    walk refuses it like any other escape; with `Map` it is admitted (the
    owner-pool store of issue #3974). Constructed at the lowerer level for the
    same reason as the slot test above."""
    call = _f9_pool_call()
    _f9_walk(call, {"w"}, SimpleNamespace(host_locals={"cells": "Map"},
                                          untrusted=False), "t.rvl", 1)
    with pytest.raises(RevlError) as ei:
        _f9_walk(call, {"w"},
                 SimpleNamespace(host_locals={"cells": "Subscription"},
                                 untrusted=False), "t.rvl", 1)
    assert "request-scoped instance handle `w`" in str(ei.value)


def test_f9_refusal_is_navigable_with_two_author_moves():
    """item 274: the refusal names fixes the author can enact where they stand
    — hand out a value, or hoist the spawn to activation scope."""
    with pytest.raises(RevlError) as ei:
        compile_source(_sup(_SPAWN + "      return w\n",
                            returns="Instance[Worker]"), "t.rvl")
    nav = ei.value.navigate
    assert nav["family"] == "ownership" and nav["refused"]["kind"] == "f9"
    actions = " ".join(alt["action"] for alt in nav["alternatives"])
    assert "VALUE" in actions and "ACTIVATION scope" in actions


# ---------------------------------------------------------------------------
# F10 — the retaining-extern audit (report-only)
# ---------------------------------------------------------------------------

from revl.audit_diff import audit_report  # noqa: E402
from revl.resources import retention_surface  # noqa: E402


def _surface(src: str) -> list:
    ir = compile_source(src, "t.rvl")
    return retention_surface(ir.get("externs"), ir.get("types"),
                             ir.get("services"))


_USE = "extern pure fn use_sock(h: Sock) -> Int = @py { return 1 }\n"


def test_f10_lists_a_resource_typed_parameter_of_a_non_inverse_extern():
    rows = _surface(_BASE + _USE)
    assert rows == [{"kind": "extern", "callee": "use_sock", "class": "pure",
                     "param": "h", "index": 0, "type": "Sock",
                     "resource": "Sock"}]


def test_f10_excludes_the_declared_inverse():
    """`close_sock` takes a `Sock` too, but teardown calling it with the handle
    exactly once is the contract working, not a retention hazard."""
    assert [r["callee"] for r in _surface(_BASE + _USE)] == ["use_sock"]


def test_f10_follows_the_taint_closure_through_a_carrier_type():
    rows = _surface(_BASE + "type Session = { conn: Sock, tag: Str }\n"
                    "extern emission[net] fn register(s: Session) -> Int"
                    " = @py { return 1 }\n")
    assert rows == [{"kind": "extern", "callee": "register", "class": "emission",
                     "param": "s", "index": 0, "type": "Session",
                     "resource": "Session"}]


def test_f10_lists_a_service_method_parameter():
    """A service implemented across a bridge runs host-side, so its declared
    parameters are the same frontier an extern's are."""
    rows = _surface(_BASE + "service Keep { fn hold(h: Sock) -> Int }\n")
    assert rows == [{"kind": "service-method", "callee": "Keep.hold",
                     "class": "plain", "param": "h", "index": 0,
                     "type": "Sock", "resource": "Sock"}]


def test_f10_absent_from_the_audit_of_a_handle_free_composition():
    """Conditional presence: a composition that declares no resource type has a
    byte-identical audit document."""
    ir = compile_source(
        "service S { fn go() -> Int }\n"
        "component C provides s: S { provide s { fn go() = 1 } }\n", "t.rvl")
    assert "retention" not in audit_report(ir)


def test_f10_present_in_the_audit_when_a_handle_reaches_a_non_inverse():
    ir = compile_source(
        _BASE + _USE + "service S { fn go() -> Int }\n"
        "component C provides s: S {\n"
        "  let h = effect open_sock() undo close_sock(h)\n"
        "  provide s { fn go() = use_sock(h) }\n"
        "}\n", "t.rvl")
    assert [r["callee"] for r in audit_report(ir)["retention"]] == ["use_sock"]


def test_f10_is_report_only_and_refuses_nothing():
    """The whole point: a retaining extern is NOT refusable — the declaration
    does not say "retains" — so every row above is a listed hazard, never a
    rejected program."""
    _admit(_BASE + _USE + "service S { fn go() -> Int }\n"
           "component C provides s: S {\n"
           "  let h = effect open_sock() undo close_sock(h)\n"
           "  provide s { fn go() = use_sock(h) }\n"
           "}\n")


# ---------------------------------------------------------------------------
# Slice 3a (issue #96) — `transfer` stays RESERVED; `shared` is now ADMITTED
# ---------------------------------------------------------------------------
#
# The roadmap deferred SHARED + TRANSFER to a later tier "[contextual keywords
# reserved]". Slice 3a reserved both markers at the acquire-binding position;
# the shared slice (S1, issue #96) FLIPS `shared` from reserved-refusal to
# admission (see the "Slice 3b — shared" section below), while `transfer` stays
# reserved (it moves the bracket across a realm/process seam and needs the WAL
# to move processes — not a v1 afterthought).


def test_slice3a_transfer_marker_is_still_reserved():
    msg = _refuse(
        _BASE
        + "component C { let s = effect transfer open_sock() undo close_sock(s) }\n"
    )
    assert "`transfer` ownership mode is reserved for a later tier" in msg
    assert "not implemented in v1" in msg
    # the reason is named, not a generic parse error
    assert "moves the bracket" in msg
    assert "expected a statement" not in msg


@pytest.mark.parametrize("mode", ["shared", "transfer"])
def test_slice3a_marker_is_contextual_binding_name_still_admits(mode):
    """`shared` / `transfer` are CONTEXTUAL keywords: only the marker position
    (`effect <mode> <ident…>`) is special. A plain acquire with no marker still
    admits, so the reservation adds no new grammar."""
    _admit(
        _BASE
        + "component C { let s = effect open_sock() undo close_sock(s) }\n"
    )


# ---------------------------------------------------------------------------
# Slice 3b (issue #96) — `shared`: the compile-time admission + guards
# ---------------------------------------------------------------------------
#
# The reserved marker flips to admission. `shared` is admitted ONLY at an
# acquire binding that yields a resource handle; the acquiring frame is holder
# #1 (an owner of its own handle for its own frame, so the O1 own-undo exemption
# and the B1 owner carve-out apply). The runtime consequence — the declared
# inverse bound to the count's zero crossing, the crash reclaim — lives in
# `revl.liveness_confirm` (the primitive, #631) and `revl.recovery` (the
# `shared-reclaim-fence`); these tests pin the FRONTEND wiring.


def test_shared_admitted_at_acquire_binding():
    # the slice-3a reserved-refusal is gone: `effect shared` now compiles
    _admit(
        _BASE
        + "component C { let s = effect shared open_sock() undo close_sock(s) }\n"
    )


def test_shared_marker_carried_on_the_lowered_step():
    # the mode reaches the IR so the emitters and the recover/audit surfaces
    # can see it; a plain (owned) acquire carries no `mode` key, so a non-shared
    # program's IR is byte-identical to before.
    steps = _effect_steps(
        _BASE
        + "component C { let s = effect shared open_sock() undo close_sock(s) }\n"
    )
    assert steps and steps[0].get("mode") == "shared"

    owned = _effect_steps(
        _BASE
        + "component C { let s = effect open_sock() undo close_sock(s) }\n"
    )
    assert owned and "mode" not in owned[0]


def test_shared_only_at_an_acquire_binding_unbound_refused():
    # a shared handle is a COUNTED holder, so the acquiring frame must NAME it;
    # `effect shared …` with no binding is refused (the marker is admitted only
    # at an acquire BINDING).
    msg = _refuse(
        _BASE
        + "component C { effect shared open_sock() undo close_sock(result) }\n"
    )
    assert "must be bound" in msg and "COUNTED holder" in msg


def test_shared_on_a_non_resource_acquire_refused():
    # a `shared` marker on an acquire that yields no handle (a lock-style
    # `-> Unit`) has nothing to count and is refused (there is no shared
    # teardown for a value with no resource identity).
    msg = _refuse(
        "extern pure fn unlock() = @py { return None }\n"
        "extern acquire fn lock() -> Unit undo unlock() = @py { return None }\n"
        "component C { let s = effect shared lock() undo unlock() }\n"
    )
    assert "requires a resource handle" in msg


def test_shared_acquiring_frame_is_owner_holds_and_lends_admits():
    # holder #1 (the acquiring frame) is an OWNER of its own handle: it may hold
    # it in its own activation state and lend it per provide call, exactly the
    # owned-mode pool pattern.
    _admit(
        _BASE + "service S { fn get() -> Sock }\n"
        "component P provides s: S {\n"
        "  let sock = effect shared open_sock() undo close_sock(sock)\n"
        "  provide s { fn get() { return sock } }\n"
        "}\n")


def test_shared_own_undo_exemption_admits():
    # the acquiring binding's own `undo` naming its own inverse is admitted for
    # `shared` exactly as for `owned` — that undo IS the bracket being created,
    # not a hand-close.
    _admit(
        _BASE
        + "component C { let s = effect shared open_sock() undo close_sock(s) }\n"
    )


def test_shared_hand_close_refused_use_after_release_at_compile_time():
    # revl has no explicit-release surface, so the ONLY release of a shared
    # handle is teardown at the zero crossing. A body-position hand-call of the
    # declared inverse — the shape that would manufacture a use-after-release —
    # is refused by O1 for a shared handle just as for an owned one.
    msg = _refuse(
        _BASE + "service S { fn ping() -> Int }\n"
        "component P provides s: S {\n"
        "  let sock = effect shared open_sock() undo close_sock(sock)\n"
        "  provide s { fn ping() { let x = close_sock(sock)  return 1 } }\n"
        "}\n")
    assert "declared inverse" in msg


def test_shared_borrower_close_refused():
    # a borrower that receives a (shared) handle and hand-closes it is refused:
    # a holder never runs the inverse directly; the count's zero crossing does.
    msg = _refuse(
        _BASE + "service S { fn shut(c: Sock) -> Int }\n"
        "component P provides s: S {\n"
        "  provide s { fn shut(c) { let x = close_sock(c)  return 1 } }\n"
        "}\n")
    assert "declared inverse" in msg and "O1" in msg
