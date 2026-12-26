"""The two remaining `os.killpg` sites stop the tree on Windows (issue #4031).

The pre-commit hook's wall-clock ceiling and the federation health probe used
to call `os.killpg` unguarded, so on Windows they ended in an AttributeError
instead of stopping the process tree. Both now go through `revl.proc_group`,
the same helper `revl test` uses. Each test removes `os.killpg` and stubs
`taskkill` so the Windows path runs on any host.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import federation_apply as F  # noqa: E402
from revl import proc_group as PG  # noqa: E402


def _fake_taskkill(monkeypatch, ran):
    """Stand in for taskkill: record the argv and end the leader like /F would."""
    def run(argv, **kwargs):
        ran.append(list(argv))
        if "/F" in argv:
            os.kill(int(argv[-1]), signal.SIGKILL)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(PG.subprocess, "run", run)


def test_federation_probe_timeout_uses_taskkill_without_killpg(monkeypatch):
    monkeypatch.delattr(os, "killpg")
    monkeypatch.setattr(os, "name", "nt")
    ran: list[list[str]] = []
    _fake_taskkill(monkeypatch, ran)
    result = F._run_probe([sys.executable, "-c", "import time; time.sleep(30)"],
                          str(ROOT), 0.5)
    assert result["ok"] is False and "did not finish" in result["reason"]
    assert ran and ran[-1][:3] == ["taskkill", "/F", "/T"]


def test_federation_probe_forced_taskkill_failure_kills_leader(monkeypatch):
    monkeypatch.delattr(os, "killpg")
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(PG.subprocess, "run", lambda argv, **kw:
                        subprocess.CompletedProcess(argv, 1, "", ""))
    started = time.monotonic()
    result = F._run_probe([sys.executable, "-c", "import time; time.sleep(30)"],
                          str(ROOT), 0.5)
    assert time.monotonic() - started < 10, "the leader was not ended"
    assert result["ok"] is False and "did not finish" in result["reason"]


@pytest.mark.skipif(sys.platform == "win32", reason="the hook runs under sh")
def test_hook_budget_runner_uses_taskkill_without_killpg(tmp_path):
    hook = (ROOT / "tools" / "hooks" / "pre-commit").read_text(encoding="utf-8")
    snippet = re.search(r'"\$PY" -c \'\n(.*?)\n\' "\$_budget"', hook, re.S).group(1)
    log = tmp_path / "ran.txt"
    driver = (
        "import os, signal, subprocess, sys\n"
                "del os.killpg\n"
        "def run(argv, **kw):\n"
        f"    open({str(log)!r}, 'a').write(' '.join(argv) + '\\n')\n"
        "    if '/F' in argv: os.kill(int(argv[-1]), signal.SIGKILL)\n"
        "    return subprocess.CompletedProcess(argv, 0, '', '')\n"
        "subprocess.run = run\n"
        "sys.argv = ['x', '0.5', sys.executable, '-c',\n"
        "            'import time; time.sleep(30)']\n"
        f"exec({snippet!r})\n")
    env = dict(os.environ, REVL_PG_ROOT=str(ROOT))
    done = subprocess.run([sys.executable, "-c", driver], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 124, done.stderr
    assert "taskkill /F /T /PID" in log.read_text(encoding="utf-8")
