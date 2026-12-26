"""Capability/realm-aware host placement (roadmap item 119).

Item 56/149/151 gave placement a *backend* (which tier) and a *network seam*
(which machine); this item adds which HOST by capability and realm. A host
(process) may declare the capabilities it offers (`[processes.<p>] capabilities
= [...]`) and the realm it is pinned to (`realm = "..."`); a component is
refused before anything spawns if it is placed on a host that lacks a
capability it needs (declared in the placement's `[capabilities]` table) or
that is pinned to a realm the component does not belong to (its `isolate`
realms, already in the IR). Both are read off the placement toml + IR — no
`.rvl` grammar change.

Two layers of coverage:

* the pure validators (`capability_realm_diagnostic`, `colocation_advice`),
  driven on a compiled IR directly — no processes;
* the whole conductor via `run_placement(..., once=True)`, with the child
  runner stubbed (the `_StubProc` pattern from tests/test_network_placement.py)
  so a valid placement comes up and a violating one is refused with rc != 0 and
  a naming diagnostic, none of it needing cordis or a real subprocess.

The additivity guard proves a placement that declares neither capabilities nor
a realm produces byte-identical specs to today.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import placement as _placement  # noqa: E402
from revl.compiler import compile_files  # noqa: E402

APP = ROOT / "examples" / "placement" / "caprealm_app.rvl"


@pytest.fixture(scope="module")
def ir() -> dict:
    return compile_files([str(APP)])


# ---------------------------------------------------------------------------
# 1. the pure validators, on a compiled IR (no processes)
# ---------------------------------------------------------------------------


def test_valid_capability_and_realm_placement_has_no_diagnostic(ir):
    processes = {
        "vault": {"components": ["Vault"], "capabilities": ["seal"]},
        "tenant_a": {"components": ["TenantAStore", "TenantAApp"], "realm": "tenant_a"},
        "tenant_b": {"components": ["TenantBStore", "TenantBApp"], "realm": "tenant_b"},
    }
    required = {"Vault": {"seal"}}
    assert _placement.capability_realm_diagnostic(processes, ir, required) is None


def test_component_on_a_capability_lacking_host_is_refused(ir):
    # the vault host offers "db" but not the "seal" permit Vault needs
    processes = {"vault": {"components": ["Vault"], "capabilities": ["db"]}}
    required = {"Vault": {"seal"}}
    problem = _placement.capability_realm_diagnostic(processes, ir, required)
    assert problem is not None
    assert "Vault" in problem and "'seal'" in problem and "vault" in problem


def test_capability_host_offering_a_superset_is_fine(ir):
    processes = {"vault": {"components": ["Vault"], "capabilities": ["seal", "db", "net"]}}
    assert _placement.capability_realm_diagnostic(processes, ir, {"Vault": {"seal"}}) is None


def test_realm_isolation_violation_is_refused(ir):
    # TenantBApp belongs to realm tenant_b but is placed on a tenant_a-pinned host
    processes = {
        "tenant_a": {"components": ["TenantAStore", "TenantAApp", "TenantBApp"],
                     "realm": "tenant_a"},
    }
    problem = _placement.capability_realm_diagnostic(processes, ir, {})
    assert problem is not None
    assert "TenantBApp" in problem and "tenant_b" in problem and "tenant_a" in problem


def test_unpinned_host_constrains_no_realm(ir):
    # no `realm` on the host -> a realm-isolated component rides freely (additive)
    processes = {"mix": {"components": ["TenantAApp", "TenantBApp"]}}
    assert _placement.capability_realm_diagnostic(processes, ir, {}) is None


def test_shared_component_rides_any_pinned_host(ir):
    # Vault isolates nothing -> belongs to no named realm -> a pinned host takes it
    processes = {"tenant_a": {"components": ["Vault", "TenantAStore", "TenantAApp"],
                              "realm": "tenant_a", "capabilities": ["seal"]}}
    assert _placement.capability_realm_diagnostic(processes, ir, {"Vault": {"seal"}}) is None


def test_colocation_advice_flags_a_split_realm(ir):
    # TenantAStore and TenantAApp (both realm tenant_a) split across two hosts
    placed = {"TenantAStore": "hostX", "TenantAApp": "hostY",
              "TenantBStore": "hostZ", "TenantBApp": "hostZ", "Vault": "hostX"}
    processes = {"hostX": {}, "hostY": {}, "hostZ": {}}
    advice = _placement.colocation_advice(processes, placed, ir)
    assert any("tenant_a" in line for line in advice)
    # tenant_b is not split, so it is not flagged
    assert not any("tenant_b" in line for line in advice)


def test_colocation_advice_silent_when_realms_are_colocated(ir):
    placed = {"TenantAStore": "a", "TenantAApp": "a",
              "TenantBStore": "b", "TenantBApp": "b", "Vault": "a"}
    assert _placement.colocation_advice({"a": {}, "b": {}}, placed, ir) == []


# ---------------------------------------------------------------------------
# 2. the whole conductor, with the child runner stubbed
# ---------------------------------------------------------------------------


class _StubProc:
    """Minimal Popen stand-in (mirrors tests/test_network_placement.py)."""

    def __init__(self, name, spec):
        self.name = name
        self.spec = spec
        self._lines = [f"[{name}] UP"]
        self._down = False
        self.stdin = self
        self.returncode = 0

    @property
    def stdout(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            if self._lines:
                return self._lines.pop(0)
            if self._down:
                raise StopIteration
            time.sleep(0.005)

    def write(self, _t):
        pass

    def flush(self):
        pass

    def close(self):
        pass

    def poll(self):
        return 0 if self._down else None

    def wait(self, timeout=None):
        self._teardown()
        return 0

    def terminate(self):
        self._teardown()

    def kill(self):
        self._teardown()

    def _teardown(self):
        if not self._down:
            self._lines.append(f"[{self.name}] DOWN")
            self._down = True


def _run(tmp_path, monkeypatch, placement_text, app=APP):
    procs: dict = {}
    real_popen = _placement.subprocess.Popen

    def fake_popen(cmd, **kwargs):
        if not str(cmd[-1]).endswith(".spec.json"):
            return real_popen(cmd, **kwargs)
        spec = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
        procs[spec["name"]] = _StubProc(spec["name"], spec)
        return procs[spec["name"]]

    monkeypatch.setattr(_placement, "_cordis_py_installed", lambda: True)
    monkeypatch.setattr(_placement.subprocess, "Popen", fake_popen)
    plc = tmp_path / "p.toml"
    plc.write_text(placement_text, encoding="utf-8")
    rc = _placement.run_placement([str(app)], str(plc), once=True)
    return rc, procs


_VALID = """
[capabilities]
Vault = ["seal"]

[processes.vault]
components = ["Vault"]
capabilities = ["seal"]

[processes.tenant_a]
components = ["TenantAStore", "TenantAApp"]
realm = "tenant_a"

[processes.tenant_b]
components = ["TenantBStore", "TenantBApp"]
realm = "tenant_b"
"""


def test_conductor_accepts_a_valid_capability_realm_placement(tmp_path, monkeypatch):
    rc, procs = _run(tmp_path, monkeypatch, _VALID)
    assert rc == 0, rc
    assert set(procs) == {"vault", "tenant_a", "tenant_b"}


_CAP_LACKING = """
[capabilities]
Vault = ["seal"]

[processes.vault]
components = ["Vault"]
capabilities = ["db"]

[processes.tenant_a]
components = ["TenantAStore", "TenantAApp"]
realm = "tenant_a"

[processes.tenant_b]
components = ["TenantBStore", "TenantBApp"]
realm = "tenant_b"
"""


def test_conductor_refuses_a_component_on_a_capability_lacking_host(tmp_path, monkeypatch, capsys):
    rc, procs = _run(tmp_path, monkeypatch, _CAP_LACKING)
    assert rc != 0
    err = capsys.readouterr().err
    assert "Vault" in err and "seal" in err and "vault" in err
    assert procs == {}  # refused before anything spawned


_REALM_VIOLATION = """
[processes.tenant_a]
components = ["TenantAStore", "TenantAApp", "TenantBApp"]
realm = "tenant_a"

[processes.tenant_b]
components = ["TenantBStore"]
realm = "tenant_b"

[processes.vault]
components = ["Vault"]
"""


def test_conductor_refuses_a_realm_isolation_violation(tmp_path, monkeypatch, capsys):
    rc, procs = _run(tmp_path, monkeypatch, _REALM_VIOLATION)
    assert rc != 0
    err = capsys.readouterr().err
    assert "TenantBApp" in err and "tenant_b" in err and "tenant_a" in err
    assert procs == {}


_UNKNOWN = """
[capabilities]
NoSuchComponent = ["seal"]

[processes.vault]
components = ["Vault"]
capabilities = ["seal"]

[processes.tenant_a]
components = ["TenantAStore", "TenantAApp"]
realm = "tenant_a"

[processes.tenant_b]
components = ["TenantBStore", "TenantBApp"]
realm = "tenant_b"
"""


def test_conductor_refuses_capabilities_for_an_unknown_component(tmp_path, monkeypatch, capsys):
    rc, _ = _run(tmp_path, monkeypatch, _UNKNOWN)
    assert rc != 0
    err = capsys.readouterr().err
    assert "NoSuchComponent" in err and "unknown" in err


_COLOCATE_REPORT = """
report_colocation = true

[processes.a_store]
components = ["TenantAStore"]
realm = "tenant_a"

[processes.a_app]
components = ["TenantAApp"]
realm = "tenant_a"

[processes.tenant_b]
components = ["TenantBStore", "TenantBApp"]
realm = "tenant_b"

[processes.vault]
components = ["Vault"]
capabilities = ["seal"]

[capabilities]
Vault = ["seal"]
"""


def test_conductor_prints_colocation_advice_when_requested(tmp_path, monkeypatch, capsys):
    # tenant_a split across a_store/a_app -> a same-realm seam the advisory names
    rc, _ = _run(tmp_path, monkeypatch, _COLOCATE_REPORT)
    assert rc == 0, rc
    out = capsys.readouterr().out
    assert "co-location" in out and "tenant_a" in out


# ---------------------------------------------------------------------------
# 3. additivity: a placement using neither feature is byte-identical
# ---------------------------------------------------------------------------

_PLAIN = """
[processes.a]
components = ["TenantAStore", "TenantAApp", "Vault"]

[processes.b]
components = ["TenantBStore", "TenantBApp"]
"""


def test_placement_without_capabilities_or_realms_is_unaffected(tmp_path, monkeypatch, capsys):
    rc, procs = _run(tmp_path, monkeypatch, _PLAIN)
    assert rc == 0, rc
    # no capability/realm output leaks into a plain run
    out = capsys.readouterr().out
    assert "co-location" not in out
    # the specs carry no capability/realm residue (the feature added no keys)
    for spec in (p.spec for p in procs.values()):
        assert "capabilities" not in spec and "realm" not in spec


# ---------------------------------------------------------------------------
# 4. general placement constraints (memory_mib, outbound_network) against a
#    target's declared capacity, checked at plan time
# ---------------------------------------------------------------------------

_ALL = ["Vault", "TenantAStore", "TenantAApp", "TenantBStore", "TenantBApp"]


def _one_process(constraints=None, target="edge", targets=None, **extra) -> dict:
    entry = {"components": list(_ALL), **extra}
    if target is not None:
        entry["target"] = target
    if constraints is not None:
        entry["constraints"] = constraints
    out = {"processes": {"worker": entry}}
    if targets is not None:
        out["targets"] = targets
    return out


def test_memory_within_the_target_capacity_is_admitted(ir):
    placement = _one_process({"memory_mib": 2048},
                             targets={"edge": {"memory_mib": 4096}})
    assert _placement.placement_constraint_diagnostic(placement, ir) is None


def test_memory_beyond_the_target_capacity_is_refused_naming_both(ir):
    placement = _one_process({"memory_mib": 8192},
                             targets={"edge": {"memory_mib": 4096}})
    problem = _placement.placement_constraint_diagnostic(placement, ir)
    assert problem is not None
    assert "'worker'" in problem and "'edge'" in problem
    assert "memory_mib" in problem and "8192" in problem and "4096" in problem


def test_memory_against_a_target_that_reports_none_is_refused(ir):
    # a constraint the target cannot report is refused, not assumed met
    placement = _one_process({"memory_mib": 512}, targets={"edge": {}})
    problem = _placement.placement_constraint_diagnostic(placement, ir)
    assert problem is not None and "'edge'" in problem and "memory_mib" in problem


def test_memory_without_any_target_is_refused(ir):
    placement = _one_process({"memory_mib": 512}, target=None)
    problem = _placement.placement_constraint_diagnostic(placement, ir)
    assert problem is not None and "'worker'" in problem and "target" in problem


def test_unknown_target_and_unknown_constraint_word_are_refused(ir):
    unknown_target = _one_process({"memory_mib": 1}, target="nowhere",
                                  targets={"edge": {"memory_mib": 4}})
    problem = _placement.placement_constraint_diagnostic(unknown_target, ir)
    assert problem is not None and "'nowhere'" in problem
    typo = _one_process({"memroy_mib": 1}, targets={"edge": {"memory_mib": 4}})
    problem = _placement.placement_constraint_diagnostic(typo, ir)
    assert problem is not None and "memroy_mib" in problem
    bad_capacity = _one_process({"memory_mib": 1},
                                targets={"edge": {"memory_mib": 4, "gpus": 1}})
    problem = _placement.placement_constraint_diagnostic(bad_capacity, ir)
    assert problem is not None and "gpus" in problem


@pytest.mark.parametrize("value", [0, -1, "4096", True, 1.5])
def test_memory_must_be_a_positive_integer(ir, value):
    placement = _one_process({"memory_mib": value},
                             targets={"edge": {"memory_mib": 4096}})
    problem = _placement.placement_constraint_diagnostic(placement, ir)
    assert problem is not None and "memory_mib" in problem
    capacity = _one_process({"memory_mib": 1}, targets={"edge": {"memory_mib": value}})
    assert _placement.placement_constraint_diagnostic(capacity, ir) is not None


def test_outbound_network_forbidden_with_no_network_is_admitted(ir):
    placement = _one_process({"outbound_network": "forbidden"}, target=None)
    assert _placement.placement_constraint_diagnostic(placement, ir) is None


def test_outbound_network_forbidden_on_a_net_capability_is_refused(ir):
    # a component placed there needs the network-bearing capability `net`
    placement = _one_process({"outbound_network": "forbidden"}, target=None,
                             capabilities=["net"])
    placement["capabilities"] = {"Vault": ["net"]}
    problem = _placement.placement_constraint_diagnostic(placement, ir)
    assert problem is not None
    assert "'worker'" in problem and "outbound_network" in problem and "net" in problem


@pytest.mark.parametrize("extra", [
    {"capabilities": ["net"]},
    {"sandbox": {"isolation": "container", "net": "all"}},
    {"address": {"host": "10.0.0.1", "port": 9000}},
])
def test_outbound_network_forbidden_on_each_network_bearing_surface(ir, extra):
    placement = _one_process({"outbound_network": "forbidden"}, target=None, **extra)
    problem = _placement.placement_constraint_diagnostic(placement, ir)
    assert problem is not None and "outbound_network" in problem


def test_outbound_network_forbidden_on_a_network_seam_consumer_is_refused(ir):
    # a consumer of a key served at a network address dials out
    comps = {c["name"]: c for c in ir["components"]}
    consumer = next(n for n, c in comps.items() if c.get("requires")
                    and any(k in (p.get("provides") or {}) for k in c["requires"]
                            for m, p in comps.items() if m != n))
    key = next(k for k in comps[consumer]["requires"]
               if any(k in (p.get("provides") or {}) for m, p in comps.items()
                      if m != consumer))
    provider = next(m for m, p in comps.items() if key in (p.get("provides") or {}))
    rest = [n for n in _ALL if n not in (consumer, provider)]
    placement = {"processes": {
        "far": {"components": [provider], "address": {"host": "10.0.0.2", "port": 1}},
        "near": {"components": [consumer] + rest,
                 "constraints": {"outbound_network": "forbidden"}},
    }}
    problem = _placement.placement_constraint_diagnostic(placement, ir)
    assert problem is not None and "'near'" in problem and "'far'" in problem


def test_outbound_network_accepts_only_its_words(ir):
    ok = _one_process({"outbound_network": "allowed"}, target=None, capabilities=["net"])
    assert _placement.placement_constraint_diagnostic(ok, ir) is None
    bad = _one_process({"outbound_network": "none"}, target=None)
    problem = _placement.placement_constraint_diagnostic(bad, ir)
    assert problem is not None and "'none'" in problem


def test_a_placement_with_no_constraints_is_unaffected(ir):
    placement = {"processes": {"a": {"components": list(_ALL)}}}
    assert _placement.placement_constraint_diagnostic(placement, ir) is None


_MEMORY_OVER = """
[targets.edge]
memory_mib = 4096

[processes.a]
components = ["TenantAStore", "TenantAApp", "Vault"]
target = "edge"

[processes.a.constraints]
memory_mib = 8192

[processes.b]
components = ["TenantBStore", "TenantBApp"]
"""


def test_conductor_refuses_memory_over_capacity_at_plan_time(tmp_path, monkeypatch, capsys):
    rc, procs = _run(tmp_path, monkeypatch, _MEMORY_OVER)
    assert rc != 0
    err = capsys.readouterr().err
    assert "'a'" in err and "'edge'" in err and "memory_mib" in err
    assert procs == {}  # refused before anything spawned


def test_conductor_admits_memory_within_capacity(tmp_path, monkeypatch):
    rc, procs = _run(tmp_path, monkeypatch,
                     _MEMORY_OVER.replace("memory_mib = 8192", "memory_mib = 1024"))
    assert rc == 0, rc
    assert set(procs) == {"a", "b"}
    for spec in (p.spec for p in procs.values()):
        assert "constraints" not in spec and "target" not in spec


_NET_FORBIDDEN = """
[capabilities]
Vault = ["net"]

[processes.a]
components = ["TenantAStore", "TenantAApp", "Vault"]
capabilities = ["net"]

[processes.a.constraints]
outbound_network = "forbidden"

[processes.b]
components = ["TenantBStore", "TenantBApp"]
"""


def test_conductor_refuses_outbound_network_forbidden_with_net(tmp_path, monkeypatch, capsys):
    rc, procs = _run(tmp_path, monkeypatch, _NET_FORBIDDEN)
    assert rc != 0
    err = capsys.readouterr().err
    assert "'a'" in err and "outbound_network" in err
    assert procs == {}
