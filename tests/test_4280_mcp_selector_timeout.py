"""Issue #4280: the MCP affected-test selector limit is 60 s, not 10 s.

The selector needs more than 10 s for many changes (a leaf module measures
~9-15 s), so `revl_affected_tests` answered FULL — "run the whole suite" —
for changes that have a targeted selection. The limit is now 60 s; a selector
that still outruns it fails safe to FULL with the reason, as before.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.mcp import server  # noqa: E402


def _call(paths):
    response = server.handle({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "revl_affected_tests", "arguments": {"paths": paths}},
    })
    return response["result"]["structuredContent"]


def _commit_repo(root):
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=root,
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "add", "."], cwd=root,
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "-m", "initial"], cwd=root,
                   capture_output=True, text=True, check=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A self-contained revl worktree with a fast selector (cf. #2799)."""
    root = tmp_path / "repo"
    (root / "src" / "revl").mkdir(parents=True)
    (root / "tools").mkdir()
    (root / "tests").mkdir()
    (root / "docs").mkdir()
    shutil.copyfile(ROOT / "tools" / "affected_tests.py",
                    root / "tools" / "affected_tests.py")
    shutil.copyfile(ROOT / "tools" / "selfhost_oracle_tests.json",
                    root / "tools" / "selfhost_oracle_tests.json")
    (root / "src" / "revl" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "revl" / "foo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_foo.py").write_text("import revl.foo\n", encoding="utf-8")
    (root / "docs" / "mcp-reference.md").write_text("# mcp\n", encoding="utf-8")
    _commit_repo(root)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(server, "_file_roots", lambda: (str(root),))
    return root


def _slow_program(seconds: float) -> str:
    """The selector program with a sleep prepended, so the child outruns a
    chosen limit while the selection logic itself stays the real one."""
    return (f"import time\ntime.sleep({seconds})\n"
            + server._AFFECTED_TESTS_SELECTOR_PROGRAM)


def test_the_selector_limit_is_sixty_seconds():
    assert server._AFFECTED_TESTS_SELECTOR_TIMEOUT == 60


def test_a_selector_over_the_limit_still_fails_safe_with_the_reason(
        repo, monkeypatch):
    """Outrunning the limit still answers FULL, naming the limit that bit."""
    monkeypatch.setattr(server, "_AFFECTED_TESTS_SELECTOR_TIMEOUT", 1)
    monkeypatch.setattr(server, "_AFFECTED_TESTS_SELECTOR_PROGRAM", _slow_program(2))

    result = _call(["src/revl/foo.py"])

    assert result["selection"]["full"] is True
    assert "timed out after 1 seconds" in result["selection"]["reason"]


def test_a_selector_taking_fifteen_seconds_gives_its_own_selection(
        repo, monkeypatch):
    """The issue's acceptance case: 15 s is over the old 10 s limit and under
    the new 60 s one, so the caller gets the targeted selection, not FULL.
    On the base the child is killed at 10 s and the answer is FULL."""
    monkeypatch.setattr(server, "_AFFECTED_TESTS_SELECTOR_PROGRAM", _slow_program(15))

    result = _call(["src/revl/foo.py"])

    assert result["selection"]["full"] is False, result
    assert "timed out" not in result["selection"]["reason"]
    assert "tests/test_foo.py" in result["selection"]["pytest"]
