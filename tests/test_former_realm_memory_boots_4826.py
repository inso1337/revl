"""Former-realm memory survives in-process boots (issue #4826, part 1, D+A).

#2586/#4236 keeps each component's realm set as last admitted in
`Session._former_realms` past its withdrawal, so a later change cannot add
the name back outside the realms a realm-scoped rule selected it by. On the
unpatched base the memory is rebound to empty on every boot: `_boot`
(every load and every restore) and `_reset` (every unload, commit_confirm,
abort) both rebind it, and `fork_confirm` mints the branch as a fresh
`Session()` whose `restore(snap)` boot rebuilds the memory from the
snapshot's composition alone. So withdraw+commit, then any boot, then
re-add the name outside its former realm is ADMITTED on the wiped session:
the case-2 refusal #2586 added applies only while no boot intervenes.

The fix (Thomas's option D+A): (D) `_boot` and `_reset` keep resetting
`_history` but no longer rebind `_former_realms`, so the memory belongs to
the Session object and dies only with it (a fresh `Session`, i.e. a process
restart); (A) `fork_confirm` carries the parent's memory onto the branch
AFTER `branch.restore(snap)`, merged per key with the branch winning, so
the carry does not depend on `_boot` not rebinding.

These tests pin the bypass scenarios on the base (the refusal tests fail
there, the re-add admitted) and the fixed behavior under the patch. The
control pins the over-refusal side: a name the memory has never held must
still be admitted after a boot, on the base and under the fix alike. (The
re-add-inside-the-realm control lives at the check level in
test_realm_set_shrink_2586.py: at the scenario level the untrusted profile
forbids naming a realm in a source at all, item 334, so an untrusted
inside-realm re-add is refused earlier for that reason, not by the memory.)

The four scenario tests boot a composition and need the cordis-py runtime,
so they skip on a cordis-less interpreter (CI runs them); the `_reset` unit
test is runtime-free. The fork and restore scenarios bind a grant-all
operator: since PR #4831 (issue #4826 part 2) those verbs are fail-closed
with no operator bound, and the grant lets them through the dispatch gate
without changing the memory behavior under test. Run with the lane
interpreter and this worktree on PYTHONPATH:
  PYTHONPATH=<worktree>/src /Users/inso/Projects/revl/.venv/bin/python \\
      -m pytest tests/test_former_realm_memory_boots_4826.py -q
"""

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.mcp import server as server_mod  # noqa: E402
from revl.mcp.operator import Grant, Operator  # noqa: E402
from revl.mcp.session import Session  # noqa: E402
from test_realm_set_shrink_2586 import (  # noqa: E402
    APP, APP_KV2, SHARED_KV2, _assert_shrink_refused, needs_cordis)
from test_untrusted_requirer_realm_2585 import (  # noqa: E402
    _call, _edit, _messages)

ANCHOR = "component TenantBApp requires kv: Kv {"

# A minimal pair for the restore-door scenario: the composition at snapshot
# time must be realm-free, because the untrusted profile refuses an
# agent-supplied snapshot whose sources name a realm before the removal
# check is ever reached.
SERVICE = '''service Kv {
  fn get(k: Str) -> Opt[Str]
  fn set(k: Str, v: Str)
  fn unset(k: Str)
}

'''
VAULT_COMP = '''component Vault provides kv: Kv {
  isolate kv in realm("tenant_a")
  let store = effect Map.new() undo store.drop()
  provide kv {
    fn get(k) = store.get(k)
    fn set(k, v) {
      effect store.insert(k, v)
      undo   store.remove(k)
    }
    fn unset(k) = store.remove(k)
  }
}

'''
VAULT_NO_CLAUSE_COMP = VAULT_COMP.replace('  isolate kv in realm("tenant_a")\n', '')
BYSTANDER_COMP = '''component Bystander provides kv2: Kv {
  let store = effect Map.new() undo store.drop()
  provide kv2 {
    fn get(k) = store.get(k)
    fn set(k, v) {
      effect store.insert(k, v)
      undo   store.remove(k)
    }
    fn unset(k) = store.remove(k)
  }
}

'''
BYSTANDER_ANCHOR = "component Bystander provides kv2: Kv {"


@pytest.fixture(autouse=True)
def isolated_session(tmp_path, monkeypatch):
    """A fresh server SESSION per test, and the original one left behind.

    Under the D half of the fix the memory survives `unload` by design, so
    the module global must not carry one test's memory into the next test
    or file. The original object is restored, not replaced: importers that
    captured `SESSION` by value at collection (test_mcp_attempt_budget_2690.py)
    must keep holding the live global, the standing rule of
    test_replay_restores_server_session.py.
    """
    monkeypatch.chdir(tmp_path)
    old_authoring = server_mod.AUTHORING
    old_session = server_mod.SESSION
    server_mod.SESSION = Session()
    server_mod.set_authoring_trust(roots=(str(tmp_path),))
    yield tmp_path
    session = server_mod.SESSION
    if session.loaded and not getattr(session, "_frozen", False):
        session.unload()
    server_mod.SESSION = old_session
    server_mod.AUTHORING = old_authoring


@pytest.fixture
def grant_all_operator(isolated_session):
    """Bind a grant-all operator for the tests that drive fork/restore
    through dispatch.

    Issue #4826 part 2 (PR #4831, merged): `revl_fork`, `revl_fork_confirm`
    and `revl_restore` are fail-closed with no operator bound
    (`operator.FAIL_CLOSED_VERBS = {"fork", "restore"}`; `revl_load` and
    `revl_unload` are deliberately not in it), so those calls are refused at
    the dispatch gate before reaching the memory logic this file pins. The
    grant-all operator reproduces the pre-change effective behavior (every
    verb allowed) for all the other verbs these tests call, the pattern
    test_persistence.py uses; the gate is orthogonal to the memory wipe:
    with the grant the fork/restore proceeds and, unpatched, the boot still
    forgets. `Session.operator` is set only in `__init__`, so the binding
    survives the unload and restore boots on the same session object; the
    fork branch mints with no operator, and the post-fork `revl_change`
    calls are ungated anyway (edit is not fail-closed).
    """
    session = server_mod.SESSION
    saved = session.operator
    session.operator = Operator("test", (Grant(("*",), ("*",), True),))
    yield
    session.operator = saved


def _load_tenants(tmp_path, record=False):
    path = tmp_path / "tenants.rvl"
    shutil.copy(ROOT / "examples" / "tenants.rvl", path)
    arguments = {"files": [str(path)]}
    if record:
        arguments["record"] = True
    result = _call("revl_load", arguments)
    assert result["ok"] is True, result
    return path


def _write_minimal(tmp_path):
    """Comp A (vault.rvl): Vault in tenant_a plus Bystander in the shared
    realm. Comp B (bystander.rvl): Bystander alone, realm-free."""
    a = tmp_path / "vault.rvl"
    a.write_text(SERVICE + VAULT_COMP + BYSTANDER_COMP)
    b = tmp_path / "bystander.rvl"
    b.write_text(SERVICE + BYSTANDER_COMP)
    return a, b


def _running_names():
    return {c["name"] for c in (server_mod.SESSION.ir or {}).get("components", [])}


def _withdraw_and_commit(path, block):
    withdrawn = _call("revl_change", {"edit": _edit(
        path, {"anchor": block, "replacement": ""})})
    assert withdrawn["ok"] is True, withdrawn
    committed = _call("revl_change", {"commit": True})
    assert committed.get("swapped") is True, committed


def _readd_app_outside(path):
    """The case-2 candidate of #2586: TenantAApp back by name with no realm
    clause, plus a shared-realm provider of the key it now requires."""
    return _edit(path, {"anchor": ANCHOR,
                        "replacement": SHARED_KV2 + APP_KV2 + ANCHOR})


def _readd_vault_outside(path):
    return _edit(path, {"anchor": BYSTANDER_ANCHOR,
                        "replacement": VAULT_NO_CLAUSE_COMP + BYSTANDER_ANCHOR})


def _boot_unload_load(tmp_path, path):
    """Boot path 1 helper: unload, then load the variant without the
    withdrawn block, into the same Session object."""
    unloaded = _call("revl_unload", {"force": True})
    assert unloaded.get("unloaded") is True, unloaded
    variant = tmp_path / "tenants_noapp.rvl"
    variant.write_text(path.read_text(encoding="utf-8").replace(APP, ""))
    reloaded = _call("revl_load", {"files": [str(variant)]})
    assert reloaded["ok"] is True, reloaded
    return variant


@needs_cordis
def test_withdraw_then_unload_load_then_readd_outside_is_refused(
        isolated_session):
    """Boot path 1 (same Session object): unload + load. `_reset` and `_boot`
    both rebind the memory on the base, so the re-add is admitted there."""
    path = _load_tenants(isolated_session)
    assert server_mod.AUTHORING.profile() is not None  # the untrusted author
    _withdraw_and_commit(path, APP)
    assert "TenantAApp" in server_mod.SESSION._former_realms
    variant = _boot_unload_load(isolated_session, path)
    assert "TenantAApp" not in _running_names()
    proposed = _call("revl_change", {"edit": _readd_app_outside(variant)})
    _assert_shrink_refused(proposed, variant, "TenantAApp", pointed=False)
    committed = _call("revl_change", {"commit": True})
    assert not committed.get("swapped"), committed
    assert "TenantAApp" not in _running_names()


@needs_cordis
def test_withdraw_then_fork_confirm_then_readd_on_branch_is_refused(
        isolated_session, grant_all_operator):
    """Boot path 2 (fresh Session mint): fork/fork_confirm. The branch is a
    new `Session()` whose `restore(snap)` boot rebuilds the memory from the
    snapshot alone on the base, so the re-add is admitted there. Fork
    requires recording on (`_timeline` refuses otherwise), so the load
    records. The grant-all operator lets the fail-closed fork verbs through
    the dispatch gate (issue #4826 part 2); the memory wipe it pins is
    orthogonal to that gate."""
    path = _load_tenants(isolated_session, record=True)
    _withdraw_and_commit(path, APP)
    assert "TenantAApp" in server_mod.SESSION._former_realms
    forked = _call("revl_fork", {"at": -1, "component": "TenantBApp"})
    assert forked["ok"] is True, forked
    confirmed = _call("revl_fork_confirm", {"hash": forked["hash"]})
    assert confirmed.get("forked") is True, confirmed
    branch = server_mod.SESSION
    assert branch._session_id == confirmed["branch"]  # the door rebinding
    assert "TenantAApp" not in _running_names()
    proposed = _call("revl_change", {"edit": _readd_app_outside(path)})
    _assert_shrink_refused(proposed, path, "TenantAApp", pointed=False)
    committed = _call("revl_change", {"commit": True})
    assert not committed.get("swapped"), committed
    assert "TenantAApp" not in _running_names()
    # the carry itself: the branch holds the parent's memory of the withdrawn
    # name, not just the snapshot composition's sets
    assert "TenantAApp" in branch._former_realms


@needs_cordis
def test_withdraw_then_snapshot_restore_then_readd_outside_is_refused(
        isolated_session, grant_all_operator):
    """Boot path 3 (same Session object, restore door): snapshot, unload,
    `revl_restore` replays admission into the same session object. On the
    base both the unload's `_reset` and the restore's `_boot` rebind the
    memory, so the re-add is admitted there. The grant-all operator lets the
    fail-closed restore verb through the dispatch gate (issue #4826 part 2);
    the binding survives the unload and restore boots on this session object."""
    a, _b = _write_minimal(isolated_session)
    assert _call("revl_load", {"files": [str(a)]})["ok"] is True
    _withdraw_and_commit(a, VAULT_COMP)
    assert "Vault" in server_mod.SESSION._former_realms
    snap = _call("revl_snapshot", {})
    assert snap["ok"] is True, snap
    unloaded = _call("revl_unload", {"force": True})
    assert unloaded.get("unloaded") is True, unloaded
    restored = _call("revl_restore", {"snapshot": snap["snapshot"]})
    assert restored["ok"] is True, restored
    assert "Vault" not in _running_names()
    proposed = _call("revl_change", {"edit": _readd_vault_outside(a)})
    _assert_shrink_refused(proposed, a, "Vault", pointed=False)
    committed = _call("revl_change", {"commit": True})
    assert not committed.get("swapped"), committed
    assert "Vault" not in _running_names()


@needs_cordis
def test_unknown_name_readd_after_boot_is_admitted(isolated_session):
    """Over-refusal control: the memory must refuse only names it remembers.
    A component name never admitted in this session adds fine after a boot,
    on the base and under the fix alike."""
    path = _load_tenants(isolated_session)
    _withdraw_and_commit(path, APP)
    variant = _boot_unload_load(isolated_session, path)
    # `Newcomer` was never admitted here: no memory entry, no refusal.
    newcomer = ('component Newcomer requires kv2: Kv {\n'
                '  effect kv2.set("who", "alice") undo kv2.unset("who")\n'
                '}\n')
    proposed = _call("revl_change", {"edit": _edit(
        variant, {"anchor": ANCHOR, "replacement": SHARED_KV2 + newcomer + ANCHOR})})
    assert proposed["ok"] is True, _messages(proposed)
    assert proposed.get("admitted") is not False, proposed


def test_reset_preserves_former_realm_memory_unit():
    """The teardown half of the preservation, without a runtime: `_reset`
    must not rebind the memory #2586 keeps past a withdrawal, while the
    generation history still restarts (an undo target does not survive a
    boot). Fails on the base, where `_reset` rebinds both."""
    session = Session()
    session._former_realms = {"Vault": frozenset({"tenant_a"})}
    session._history = [{"generation": 1}]
    session._reset()
    assert session._former_realms == {"Vault": frozenset({"tenant_a"})}
    assert session._history == []
