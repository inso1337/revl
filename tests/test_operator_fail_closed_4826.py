"""issue #4826: fork and restore gate FAIL-CLOSED when no operator is bound.

Thomas's decision on #4826: `revl_fork`/`revl_fork_confirm`/`revl_restore`
must require an operator decision even when no operator profile is bound.
Both verbs boot a fresh session whose former-realm memory starts empty (a
fork branch via `Session()` + `restore`; a restore via `persist.restore` ->
`Session.load` -> `_boot`), so an ungated call mints a continuation that has
forgotten every realm a withdrawn component was last admitted in: the #2586
case-2 G9 realm-shrink bypass across a fork/restore boot. With no profile
bound there is no operator to decide, so the call is refused with a clear
reason instead of running ungated. With a profile bound, the ordinary
`may fork on ...` / `may restore on ...` grant flow is unchanged.

`revl_load` is deliberately NOT fail-closed here: a load boots only into an
empty session, and every path to an empty session (a fresh `Session`, or
`_reset` from unload/teardown) already empties `_former_realms`, so a cold
load has no former-realm memory left to destroy. It does not reach the same
doors with memory at stake.

Everything here is runtime-free: a refused verb never runs past the gate, and
the bound-operator cases stop at the decision or at the handler's own
nothing-is-loaded refusal.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.mcp import server  # noqa: E402
from revl.mcp.operator import decide, parse_profile  # noqa: E402

COMPOSITION = """
service Cache { fn get(k: Str) -> Opt[Str] }
component TenantACache provides ca: Cache {
  isolate ca in realm("tenant_a")
  let s = effect Map.new() undo s.drop()
  provide ca { fn get(k) = s.get(k) }
}
"""

FORK_TOOLS = ["revl_fork", "revl_fork_confirm"]


class _FakeSession:
    """Enough of a session for the gate: it reads only `ir` and `operator`."""

    def __init__(self, ir, operator):
        self.ir = ir
        self.operator = operator


def _no_operator():
    return _FakeSession(None, None)


def _message_of(decision) -> str:
    return decision.message or ""


# ------------------------------------------- no operator bound: refused


@pytest.mark.parametrize("tool", FORK_TOOLS)
def test_fork_verbs_are_refused_with_no_operator_bound(tool):
    d = decide(_no_operator(), tool, {"at": 1})
    assert d.gated and not d.allowed
    message = _message_of(d)
    assert tool in message
    assert "no operator profile is bound" in message
    assert "fail-closed" in message
    assert "--operator-profile" in message          # the remedy
    assert "may fork on" in message                 # the grant to ask for


def test_restore_is_refused_with_no_operator_bound():
    d = decide(_no_operator(), "revl_restore", {"snapshot": {"sources": {}}})
    assert d.gated and not d.allowed
    message = _message_of(d)
    assert "revl_restore" in message
    assert "no operator profile is bound" in message
    assert "may restore on" in message


def test_load_is_not_fail_closed():
    """revl_load keeps today's ungated no-operator behaviour: a cold load
    boots into an empty session, whose former-realm memory is necessarily
    empty already, so it has nothing left to destroy (see the module
    docstring). Pinning the boundary of the #4826 change."""
    d = decide(_no_operator(), "revl_load", {"source": COMPOSITION})
    assert d.gated is False


# ------------------------------------------- a bound profile: unchanged flow


def test_bound_operator_with_a_fork_grant_is_allowed():
    operator = parse_profile("operator alice may fork on *").get("alice")
    sess = _FakeSession(compile_source(COMPOSITION), operator)
    for tool in FORK_TOOLS:
        d = decide(sess, tool, {"at": 1})
        assert d.gated and d.allowed, (tool, d.message)
        assert d.operator == "alice" and d.verb == "fork"


def test_bound_operator_without_a_fork_grant_is_refused_by_the_grant_flow():
    """The refusal comes from the ordinary grant flow, not the no-operator
    one: a bound operator who lacks the grant is refused exactly as before
    the #4826 change."""
    operator = parse_profile("operator alice may snapshot on *").get("alice")
    sess = _FakeSession(compile_source(COMPOSITION), operator)
    d = decide(sess, "revl_fork", {"at": 1})
    assert d.gated and not d.allowed
    assert "no operator profile is bound" not in _message_of(d)


def test_bound_operator_with_a_restore_grant_is_allowed():
    """A restore whose snapshot names no sources derives an undecidable
    target set, which the gate fails closed on to the whole composition: only
    a literal `may restore on *` authorizes it, exactly as before #4826."""
    operator = parse_profile("operator alice may restore on *").get("alice")
    sess = _FakeSession(compile_source(COMPOSITION), operator)
    d = decide(sess, "revl_restore", {})
    assert d.gated and d.allowed, d.message
    assert d.verb == "restore"


# ------------------------------------------- through the server dispatch


def _call(tool: str, arguments: dict) -> dict:
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


@pytest.fixture
def no_operator_bound():
    """The server session with no operator profile bound, restored after."""
    saved = server.SESSION.operator
    server.SESSION.operator = None
    yield server.SESSION
    server.SESSION.operator = saved


@pytest.mark.parametrize("tool", FORK_TOOLS + ["revl_restore"])
def test_dispatch_refuses_the_verb_before_the_handler_runs(tool, no_operator_bound):
    """The gate runs before the handler: the refusal is the operator one, not
    the handler's own diagnostic (a fork_confirm with no pending fork would
    otherwise say 'no fork is pending'; a restore with no snapshot would say
    'provide a snapshot')."""
    arguments = {"revl_fork": {"at": 1},
                 "revl_fork_confirm": {"hash": "sha256:x"},
                 "revl_restore": {}}[tool]
    payload = _call(tool, arguments)
    assert payload["ok"] is False
    assert payload.get("authorized") is False
    assert payload["authority"]["allowed"] is False
    assert payload["authority"]["verb"] == ("restore" if tool == "revl_restore"
                                             else "fork")
    message = " ".join(d.get("message", "") for d in payload["diagnostics"])
    assert "no operator profile is bound" in message, message
    assert tool in message


def test_dispatch_with_a_bound_operator_and_grant_reaches_the_handler(no_operator_bound):
    """With a profile bound and the grant held, the gate allows and the
    handler's own diagnostic answers: a fork on an empty session refuses with
    'nothing is loaded', not with an operator refusal. The bound flow is
    unchanged."""
    server.SESSION.operator = parse_profile(
        "operator alice may fork on *").get("alice")
    payload = _call("revl_fork", {"at": 1})
    message = " ".join(d.get("message", "") for d in payload["diagnostics"])
    assert "no operator profile is bound" not in message, message
    assert payload["ok"] is False          # the handler refused: nothing loaded
    assert "nothing is loaded" in message or "no fork" in message.lower() or \
        payload.get("authorized") is not False, payload
