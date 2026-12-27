"""Issue #4492: `revl audit --diff` missed entire audit surfaces.

The drift gate (`audit_diff.drift` / `evaluate`) had differs for the crossing
set, reach, inverses, capability scopes, backends, bodies, recovery, registers
and cardinality - but none for the `routes`, `distributability`, `retention`,
`parallel_plan` surfaces or the extern `undo_idempotent` / `idempotency_key`
fields. A change to any of those exited 0 (no drift detected) even when it was
security-relevant. This file proves the gate now sees them.

Each test drives the PUBLIC gate (`evaluate` / `drift` / `widening_from_audits`)
with two audits and asserts the verdict. On the base commit the new buckets do
not exist and the gate does not read these surfaces, so every test here fails
(RED); with the differs landed it passes (GREEN).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.audit_diff import (  # noqa: E402
    audit_report, drift, evaluate, widening_from_audits)


def _audit(**surface) -> dict:
    """A minimal audit document carrying only the surfaces under test."""
    doc = {"manifest": {}, "boundary": {}, "externs": []}
    doc.update(surface)
    return doc


def _route(path="/x", method="GET", auth=None, caps=("store",)):
    r = {"method": method, "path": path, "op": "S.get", "component": "C",
         "capabilities": sorted(caps)}
    if auth:
        r["auth"] = auth
    return r


# --------------------------------------------------------------- F1: routes

def test_route_auth_removed_is_a_widening():
    prev = _audit(routes=[_route(auth="bearer")])
    new = _audit(routes=[_route()])
    result = evaluate(prev, new)
    assert result["routes_widened"] == ["route-auth-removed:GET:/x:S.get"]
    assert result["widened"] is True
    assert result["unacknowledged"] == ["route-auth-removed:GET:/x:S.get"]


def test_route_capabilities_widened_is_a_widening():
    prev = _audit(routes=[_route(caps=("store",))])
    new = _audit(routes=[_route(caps=("store", "admin"))])
    result = evaluate(prev, new)
    assert result["routes_widened"] == ["route-caps-widened:GET:/x:S.get"]
    assert result["widened"] is True


def test_route_added_is_a_widening():
    prev = _audit()
    new = _audit(routes=[_route(path="/new")])
    result = evaluate(prev, new)
    assert result["routes_widened"] == ["route-added:GET:/new:S.get"]
    assert result["widened"] is True


def test_route_safe_directions_do_not_gate():
    # auth gained, capabilities tightened, route removed: all narrowings.
    gained = evaluate(_audit(routes=[_route()]),
                      _audit(routes=[_route(auth="bearer")]))
    assert gained["widened"] is False
    assert gained["routes_tightened"] == ["route-auth-added:GET:/x:S.get"]
    tightened = evaluate(_audit(routes=[_route(caps=("store", "admin"))]),
                         _audit(routes=[_route(caps=("store",))]))
    assert tightened["widened"] is False
    assert tightened["routes_tightened"] == ["route-caps-tightened:GET:/x:S.get"]
    removed = evaluate(_audit(routes=[_route()]), _audit())
    assert removed["widened"] is False
    assert removed["routes_tightened"] == ["route-removed:GET:/x:S.get"]


def test_route_operation_change_is_add_and_remove():
    after_route = _route()
    after_route["op"] = "T.get"
    result = evaluate(_audit(routes=[_route()]),
                      _audit(routes=[after_route]))
    assert result["routes_widened"] == ["route-added:GET:/x:T.get"]
    assert result["routes_tightened"] == ["route-removed:GET:/x:S.get"]


def test_route_handler_change_is_a_widening():
    after_route = _route()
    after_route["component"] = "D"
    result = evaluate(_audit(routes=[_route()]),
                      _audit(routes=[after_route]))
    assert result["routes_widened"] == [
        "route-handler-changed:GET:/x:S.get"]
    assert result["widened"] is True


def test_routes_end_to_end_from_a_compiled_composition():
    no_route = _audit_report_of("""
service S { fn get() -> Str }
component C provides s: S { provide s { fn get() = "x" } }
""", "no_route.rvl")
    with_route = _audit_report_of("""
service S {
  route get "/x"
  fn get() -> Str
}
component C provides s: S { provide s { fn get() = "x" } }
""", "with_route.rvl")
    assert not (no_route.get("routes") or [])
    assert with_route["routes"]
    delta = drift(no_route, with_route)
    assert delta["routes_widened"] == ["route-added:GET:/x:S.get"]
    assert evaluate(no_route, with_route)["widened"] is True


def _audit_report_of(source: str, name: str) -> dict:
    return audit_report(compile_source(source, name))


def test_duplicate_path_auth_removed_is_a_widening():
    before = _audit_report_of("""
service S { route get \"/x\" fn get(bearer: Bearer) -> Str }
service T { route get \"/x\" fn get() -> Str }
component C provides s: S { provide s { fn get(bearer) = \"s\" } }
component D provides t: T { provide t { fn get() = \"t\" } }
""", "duplicate_before.rvl")
    after = _audit_report_of("""
service S { route get \"/x\" fn get() -> Str }
service T { route get \"/x\" fn get() -> Str }
component C provides s: S { provide s { fn get() = \"s\" } }
component D provides t: T { provide t { fn get() = \"t\" } }
""", "duplicate_after.rvl")
    assert len(before["routes"]) == 2
    result = evaluate(before, after)
    assert result["routes_widened"] == [
        "route-auth-removed:GET:/x:S.get"]
    assert result["widened"] is True


# --------------------------------------------------- F2: distributability

def test_distributability_address_space_bound_to_transport_safe_is_a_widening():
    prev = _audit(distributability={"S": {"verdict": "address-space-bound",
                                          "reasons": ["get: not async fn"],
                                          "resources": []}})
    new = _audit(distributability={"S": {"verdict": "transport-safe",
                                         "reasons": [], "resources": []}})
    result = evaluate(prev, new)
    assert result["distributability_widened"] == [
        "distributability:S:transport-safe"]
    assert result["widened"] is True


def test_distributability_reverse_is_a_safe_tightening():
    bound = _audit(distributability={"S": {"verdict": "address-space-bound",
                                           "reasons": [], "resources": []}})
    safe = _audit(distributability={"S": {"verdict": "transport-safe",
                                          "reasons": [], "resources": []}})
    result = evaluate(safe, bound)
    assert result["widened"] is False
    assert result["distributability_tightened"] == [
        "distributability:S:address-space-bound"]


def test_distributability_end_to_end_from_a_compiled_composition():
    sync = _audit_report_of("""
service S { fn get() -> Str }
component C provides s: S { provide s { fn get() = "x" } }
""", "sync.rvl")
    asynchronous = _audit_report_of("""
service S { async fn get() -> Str }
component C provides s: S { provide s { async fn get() = "x" } }
""", "async.rvl")
    assert sync["distributability"]["S"]["verdict"] == "address-space-bound"
    assert asynchronous["distributability"]["S"]["verdict"] == "transport-safe"
    delta = drift(sync, asynchronous)
    assert delta["distributability_widened"] == [
        "distributability:S:transport-safe"]
    assert evaluate(sync, asynchronous)["widened"] is True


# ------------------------------------------------------------ F3: retention

def _retention_row(resource="fs", callee="store", index=0):
    return {"kind": "extern", "callee": callee, "class": "emission",
            "param": "h", "index": index, "type": "Handle",
            "resource": resource}


def test_retention_point_added_is_a_widening():
    result = evaluate(_audit(), _audit(retention=[_retention_row()]))
    assert result["retention_widened"] == ["retention-added:extern:store:0"]
    assert result["widened"] is True


def test_retention_resource_changed_is_a_widening():
    result = evaluate(_audit(retention=[_retention_row(resource="fs")]),
                      _audit(retention=[_retention_row(resource="db")]))
    assert result["retention_widened"] == ["retention-changed:extern:store:0"]
    assert result["widened"] is True


def test_retention_point_removed_is_a_safe_tightening():
    result = evaluate(_audit(retention=[_retention_row()]), _audit())
    assert result["widened"] is False
    assert result["retention_tightened"] == ["retention-removed:extern:store:0"]


# ------------------------------------------- F4: extern idempotency fields

def test_undo_idempotent_dropped_is_a_widening():
    prev = _audit(externs=[{"name": "dep", "undo_idempotent": True}])
    new = _audit(externs=[{"name": "dep"}])
    result = evaluate(prev, new)
    assert result["externs_idempotency_widened"] == ["undo-idempotency-lost:dep"]
    assert result["widened"] is True


def test_idempotency_key_changed_is_a_widening():
    prev = _audit(externs=[{"name": "dep", "idempotency_key": "k1"}])
    new = _audit(externs=[{"name": "dep", "idempotency_key": "k2"}])
    result = evaluate(prev, new)
    assert result["externs_idempotency_widened"] == [
        "idempotency-key-changed:dep"]
    assert result["widened"] is True


def test_idempotency_key_removed_is_a_widening():
    prev = _audit(externs=[{"name": "dep", "idempotency_key": "k1"}])
    new = _audit(externs=[{"name": "dep"}])
    result = evaluate(prev, new)
    assert result["externs_idempotency_widened"] == [
        "idempotency-key-removed:dep"]
    assert result["widened"] is True


def test_idempotency_gained_is_a_safe_tightening():
    prev = _audit(externs=[{"name": "dep"}])
    new = _audit(externs=[{"name": "dep", "undo_idempotent": True,
                           "idempotency_key": "k1"}])
    result = evaluate(prev, new)
    assert result["widened"] is False
    assert result["externs_idempotency_tightened"] == [
        "idempotency-key-added:dep", "undo-idempotency-gained:dep"]


# --------------------------------------- F5: parallel_plan (report-only)

def test_parallel_plan_change_is_reported_but_does_not_gate():
    prev = _audit(parallel_plan={"W": [{"group": [0, 1]}]})
    new = _audit(parallel_plan={"W": [{"group": [0, 1, 2]}]})
    result = evaluate(prev, new)
    assert result["parallel_plan_changed"] == ["parallel-plan:W"]
    assert result["widened"] is False
    assert result["unacknowledged"] == []


# ------------------------------------------------------- shared gate shape

def test_widening_from_audits_exposes_the_new_camel_case_keys():
    widening = widening_from_audits(
        _audit(), _audit(routes=[_route(path="/n")]))
    assert widening["routesWidened"] == ["route-added:GET:/n:S.get"]
    assert widening["widened"] is True
    # the pre-existing keys are still present and empty for this pair
    assert widening["backendsAdded"] == []
    assert widening["scopesWidened"] == []


def test_a_stable_pair_stays_clean_across_every_new_bucket():
    stable = _audit(routes=[_route(auth="bearer")],
                    distributability={"S": {"verdict": "transport-safe",
                                            "reasons": [], "resources": []}},
                    retention=[_retention_row()],
                    externs=[{"name": "dep", "undo_idempotent": True}],
                    parallel_plan={"W": [{"group": [0, 1]}]})
    result = evaluate(stable, stable)
    assert result["widened"] is False
    assert result["unacknowledged"] == []
    for bucket in ("routes_widened", "routes_tightened",
                   "distributability_widened", "distributability_tightened",
                   "retention_widened", "retention_tightened",
                   "externs_idempotency_widened",
                   "externs_idempotency_tightened", "parallel_plan_changed"):
        assert result[bucket] == [], bucket


def test_a_new_bucket_is_acknowledged_through_the_accept_path():
    prev = _audit(routes=[_route(auth="bearer")])
    new = _audit(routes=[_route()])
    token = "route-auth-removed:GET:/x:S.get"
    assert evaluate(prev, new)["widened"] is True
    acknowledged = evaluate(prev, new, accepted={token})
    assert acknowledged["widened"] is False
    assert acknowledged["unacknowledged"] == []
    assert acknowledged["acknowledged"] == [token]
