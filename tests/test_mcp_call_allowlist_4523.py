"""`revl_call` invokes only operations the provided service declares (issue #4523).

`Session.call` dispatched with `getattr(service, method, ...)`. The provided
value is a live host object, so that reaches its dunders (`__class__`,
`__reduce__`, `__setattr__`, `__getattribute__`) and any helper it carries, and
a caller that names one runs it — in no-policy mode there is no later gate. The
reproducer constructed an instance via `__class__`, leaked `__dict__` via
`__reduce__`, and mutated the service via `__setattr__`.

The fix checks the method against the operations the service declares in the
IR (the same contract `check_args` reads for the arguments) before the attribute
is touched. These tests fail on the tree before the fix: the dunder calls run
(`ok` True) instead of being refused.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.mcp import server as server_mod  # noqa: E402
from revl.mcp.server import handle  # noqa: E402


def _call(tool: str, arguments: dict) -> dict:
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


# A pure provided operation: no emission, so no approval policy is engaged and
# the call reaches the dispatch in the default no-policy mode (the exposure).
SOURCE = """
service S { fn greet(name: Str) -> Str }
component C provides s: S {
  provide s { fn greet(name) = name }
}
"""


@pytest.fixture()
def loaded(tmp_path):
    deployed = tmp_path / "allowlist.rvl"
    deployed.write_text(SOURCE, encoding="utf-8")
    old_authoring = server_mod.AUTHORING
    server_mod.set_authoring_trust(roots=(str(tmp_path),))
    try:
        result = _call("revl_load", {"files": [str(deployed)]})
        assert result["ok"] is True, result
        yield
    finally:
        _call("revl_unload", {})
        server_mod.AUTHORING = old_authoring


@pytest.mark.skipif(
    __import__("importlib.util", fromlist=["util"]).find_spec("cordis") is None,
    reason="revl_call is proven against a live cordis-py composition")
class TestCallInvokeDeclaredOnly:
    def test_a_declared_operation_still_runs(self, loaded):
        result = _call("revl_call", {"key": "s", "method": "greet",
                                     "args": ["hi"]})
        assert result["ok"] is True, result
        assert result["result"] == "hi"

    @pytest.mark.parametrize("method,args", [
        ("__class__", []),
        ("__reduce__", []),
        ("__getattribute__", ["__dict__"]),
    ])
    def test_a_dunder_is_refused(self, loaded, method, args):
        result = _call("revl_call", {"key": "s", "method": method,
                                     "args": args})
        assert result["ok"] is False, \
            f"{method} was invoked instead of refused: {result}"
        assert "not a declared operation" in str(result.get("diagnostics"))
