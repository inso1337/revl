"""Issue #4396 (PERF-47): `revl_admit` defaults its `manifest` to the loaded
session, the same default `revl_plan` has.

Before the fix `_tool_admit` refused any call that did not carry the running
composition's compiled IR as `manifest`, even when this server held that
composition live: the caller had to round-trip the running IR through its own
context to admit against it. `revl_plan` already defaulted to `SESSION.ir`, and
`revl_ship` staged the same default for its admit stage; the standalone verb
now matches them. The cold-start refusal that remains, an explicit `manifest`
winning over the session, and the running IR staying untouched are pinned
beside the default.
"""

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.mcp import server  # noqa: E402
from revl.mcp.server import handle  # noqa: E402
from revl.mcp.session import Session  # noqa: E402

# The running composition: provides the `store` key through StoreImpl.
RUNNING = (
    "service Store { fn get(key: Str) -> Int }\n"
    "component StoreImpl provides store: Store {\n"
    "  provide store { fn get(key) = 1 }\n"
    "}\n"
)

# Provides the same `store` key under another component name: admitted against
# a composition with no `store` provider, refused with G2 against one that has
# StoreImpl. This is the discriminator that tells which manifest an admission
# ran against.
DUPLICATE = (
    "service Store { fn get(key: Str) -> Int }\n"
    "component StoreImpl2 provides store: Store {\n"
    "  provide store { fn get(key) = 2 }\n"
    "}\n"
)

# A composition that provides no `store` key.
OTHER = (
    "service Bench { fn weigh() -> Int }\n"
    "component BenchImpl provides bench: Bench {\n"
    "  provide bench { fn weigh() = 2 }\n"
    "}\n"
)


def _call(tool: str, arguments: dict) -> dict:
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


@pytest.fixture
def fresh_session():
    """A clean SESSION per test, restored afterwards: a composition this file
    loads must not leak into the next test (the issue #1021 hygiene rule), and
    the cold-start test needs a session that is genuinely empty."""
    before = server.SESSION
    session = Session()
    server.SESSION = session
    try:
        yield session
    finally:
        if session.loaded:
            _call("revl_unload", {})
        server.SESSION = before


def test_admit_without_manifest_defaults_to_the_loaded_session(fresh_session):
    """The PERF-47 fix: with a live composition held, `revl_admit` needs no
    `manifest` argument — it admits against `SESSION.ir`, as `revl_plan` does.
    The candidate provides `store`, which the loaded composition already
    provides, so the session default shows up as the G2 refusal an explicit
    manifest would also give."""
    assert _call("revl_load", {"source": RUNNING})["ok"] is True
    payload = _call("revl_admit", {"source": DUPLICATE})
    assert payload["ok"] is False and payload["admitted"] is False
    assert payload["diagnostics"][0]["code"] == "G2"


def test_admit_without_manifest_or_session_still_refuses(fresh_session):
    """Cold start: nothing loaded and no `manifest` — the usage refusal is
    unchanged, because admission is checked against what is already loaded."""
    payload = _call("revl_admit", {"source": DUPLICATE})
    assert payload["ok"] is False
    diagnostic = payload["diagnostics"][0]
    assert diagnostic["category"] == "usage"
    assert "manifest" in diagnostic["message"]
    assert "required" in diagnostic["message"]


def test_admit_explicit_manifest_wins_over_the_session(fresh_session):
    """An explicit `manifest` always wins over the session default, in both
    directions."""
    assert _call("revl_load", {"source": RUNNING})["ok"] is True
    # The session provides `store`; the explicit manifest does not, so the
    # duplicate provider is admitted — proof the explicit manifest, not the
    # session, was admitted against.
    admitted = _call("revl_admit", {"source": DUPLICATE,
                                    "manifest": compile_source(OTHER)})
    assert admitted["ok"] is True and admitted["admitted"] is True
    # The session provides no `store`; the explicit manifest does, so the same
    # candidate is refused with G2 — the explicit manifest wins again.
    assert _call("revl_unload", {})["ok"] is True
    assert _call("revl_load", {"source": OTHER})["ok"] is True
    refused = _call("revl_admit", {"source": DUPLICATE,
                                   "manifest": compile_source(RUNNING)})
    assert refused["ok"] is False and refused["admitted"] is False
    assert refused["diagnostics"][0]["code"] == "G2"


def test_admit_against_the_session_leaves_the_running_ir_untouched(fresh_session):
    """Admitting against the session default reads `SESSION.ir`; it must not
    mutate the running composition (the same promise `revl_plan` keeps)."""
    assert _call("revl_load", {"source": RUNNING})["ok"] is True
    before = copy.deepcopy(fresh_session.ir)
    _call("revl_admit", {"source": DUPLICATE})
    assert fresh_session.ir == before


def test_admit_schema_no_longer_requires_manifest(all_mcp_tools):
    """`tools/list` no longer marks `manifest` required on `revl_admit`; the
    property stays, documented as defaulting to the loaded session."""
    tools = {t["name"]: t
             for t in handle({"jsonrpc": "2.0", "id": 1,
                              "method": "tools/list"})["result"]["tools"]}
    schema = tools["revl_admit"]["inputSchema"]
    assert "manifest" in schema["properties"]
    assert "manifest" not in (schema.get("required") or [])
