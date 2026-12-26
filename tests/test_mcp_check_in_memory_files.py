"""revl_check over several in-memory files compiled together without `use`.

A program made of files that share one namespace (as `revl compile a.rvl
b.rvl` builds it) could only be checked through `files` on disk. These tests
check such a program from text alone.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.mcp import server as server_mod  # noqa: E402
from revl.mcp.server import handle  # noqa: E402

SERVICE = "service S { fn f(x: Str) -> Str }\n"
COMPONENT = "component C provides s: S { provide s { fn f(x) = x } }\n"


def _call(tool: str, arguments: dict) -> dict:
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


@pytest.fixture(autouse=True)
def clean_session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = server_mod.AUTHORING
    server_mod.set_authoring_trust(roots=(str(tmp_path),))
    yield
    if server_mod.SESSION.loaded:
        server_mod.SESSION.unload()
    server_mod.SESSION.pending_draft = None
    server_mod.SESSION.draft = None
    server_mod.AUTHORING = old


def test_files_named_only_in_modules_compile_together(tmp_path):
    result = _call("revl_check", {
        "files": ["a.rvl", "b.rvl"],
        "modules": {"a.rvl": SERVICE, "b.rvl": COMPONENT}})
    assert result["ok"] is True, result
    assert not (tmp_path / "a.rvl").exists()
    assert not (tmp_path / "b.rvl").exists()


def test_check_schema_says_files_can_be_in_memory():
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tool = next(t for t in response["result"]["tools"]
                if t["name"] == "revl_check")
    properties = tool["inputSchema"]["properties"]
    assert "compiled together" in properties["files"]["description"]
    assert "key of `modules`" in properties["files"]["description"]
    assert "`files` entry" in properties["modules"]["description"]
