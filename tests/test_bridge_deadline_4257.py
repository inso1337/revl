"""Fix #4257: bridge connect retries honor BRIDGE_DEADLINE_MS.

The Python bridge's `_connect`/`_connect_tcp`/`_connect_endpoint` retried
the connect a fixed 100 times at 50 ms (a 5 s window) regardless of the
seam deadline. On a loaded machine a provider needing longer to start made
the first call fail. The TypeScript bridge reads `BRIDGE_DEADLINE_MS` but
its connect loop was also hardcoded at 100 attempts.

The fix adds `_default_connect_attempts(delay)`, which reads
`BRIDGE_DEADLINE_MS` and computes the retry count from it
(`deadline_ms / (delay * 1000)`), falling back to the historical 100 when
the env var is absent or invalid. The three connect functions now default
`attempts` to `None` and resolve it through this helper, so every caller
that relied on the default picks up the env var automatically.

These tests verify:
1. Without the env var, the default is 100 (unchanged behavior).
2. With `BRIDGE_DEADLINE_MS` set, attempts scale with the deadline.
3. Invalid values fall back to 100.
4. Explicit `attempts` arguments still override the env var.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

from bridge import _connect, _connect_endpoint, _default_connect_attempts  # noqa: E402


def test_default_attempts_without_env_var(monkeypatch):
    """Without BRIDGE_DEADLINE_MS, the default is 100 (unchanged)."""
    monkeypatch.delenv("BRIDGE_DEADLINE_MS", raising=False)
    assert _default_connect_attempts(0.05) == 100


def test_default_attempts_with_deadline(monkeypatch):
    """With BRIDGE_DEADLINE_MS set, attempts scale with the deadline."""
    monkeypatch.setenv("BRIDGE_DEADLINE_MS", "30000")
    # 30000ms / (0.05s * 1000) = 600 attempts
    assert _default_connect_attempts(0.05) == 600


def test_default_attempts_with_small_deadline(monkeypatch):
    """A deadline shorter than one delay still gives at least 1 attempt."""
    monkeypatch.setenv("BRIDGE_DEADLINE_MS", "10")
    # 10ms / 50ms = 0.2 → max(1, 0) = 1
    assert _default_connect_attempts(0.05) == 1


def test_default_attempts_invalid_env_var(monkeypatch):
    """An invalid BRIDGE_DEADLINE_MS falls back to 100."""
    monkeypatch.setenv("BRIDGE_DEADLINE_MS", "not-a-number")
    assert _default_connect_attempts(0.05) == 100


def test_default_attempts_zero_deadline(monkeypatch):
    """A zero deadline falls back to 100."""
    monkeypatch.setenv("BRIDGE_DEADLINE_MS", "0")
    assert _default_connect_attempts(0.05) == 100


def test_default_attempts_negative_deadline(monkeypatch):
    """A negative deadline falls back to 100."""
    monkeypatch.setenv("BRIDGE_DEADLINE_MS", "-5000")
    assert _default_connect_attempts(0.05) == 100


def test_default_attempts_different_delay(monkeypatch):
    """Attempts scale inversely with the delay."""
    monkeypatch.setenv("BRIDGE_DEADLINE_MS", "10000")
    # 10000ms / (0.1s * 1000) = 100 attempts
    assert _default_connect_attempts(0.1) == 100
    # 10000ms / (0.01s * 1000) = 1000 attempts
    assert _default_connect_attempts(0.01) == 1000


def test_explicit_attempts_override_env_var(monkeypatch):
    """An explicit attempts argument overrides BRIDGE_DEADLINE_MS."""
    monkeypatch.setenv("BRIDGE_DEADLINE_MS", "30000")
    # _connect with explicit attempts=3 should try exactly 3 times,
    # not the 600 the env var would give. We verify by connecting to a
    # nonexistent socket and counting via the exception timing.
    import socket
    import time

    path = "/tmp/nonexistent-bridge-test-sock"
    start = time.monotonic()
    try:
        _connect(path, attempts=3, delay=0.01)
        raise AssertionError("should have raised")
    except (FileNotFoundError, ConnectionRefusedError, ConnectionError):
        pass
    elapsed = time.monotonic() - start
    # 3 attempts × 0.01s = ~0.03s, well under the 0.6s that 600 attempts
    # at 0.01s would take. Generous bound for CI noise.
    assert elapsed < 0.5, f"took {elapsed:.2f}s — explicit attempts not honored"


def test_source_inspection_has_helper():
    """Verify the helper and env var reading are present."""
    import inspect
    import bridge

    src = inspect.getsource(bridge)
    assert "_default_connect_attempts" in src
    assert "BRIDGE_DEADLINE_MS" in src
    assert "os.environ.get" in src