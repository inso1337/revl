"""PERF-72: _node_version probe is memoized per process (issue #4420).

`revl run --backend ts` probed `node --version` in a subprocess on every call
to `_node_version()`, including skip paths that only wanted the version answer.
The version is now cached at module level: the subprocess probe runs at most
once per process.

These tests count calls to `_childproc.run` across repeated `_node_version()`
invocations: without the cache every call spawns a subprocess; with it only
the first does.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import run_ts  # noqa: E402


def _reset_cache(monkeypatch):
    """Reset the module-level cache so each test starts fresh.
    No-op on base where the cache does not exist."""
    if hasattr(run_ts, "_UNSET"):
        monkeypatch.setattr(run_ts, "_node_version_cache", run_ts._UNSET)


def test_node_version_cached_per_process(monkeypatch):
    """Repeated _node_version() calls spawn the probe subprocess at most once."""
    _reset_cache(monkeypatch)

    call_count = 0
    real_run = run_ts._childproc.run

    class _FakeProbe:
        stdout = "v23.6.0\n"

    def counting_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return _FakeProbe()

    monkeypatch.setattr(run_ts._childproc, "run", counting_run)

    v1 = run_ts._node_version()
    v2 = run_ts._node_version()
    v3 = run_ts._node_version()

    assert v1 == v2 == v3 == (23, 6)
    assert call_count == 1, (
        f"_childproc.run called {call_count} times across 3 _node_version() "
        f"calls; caching should limit it to 1")


def test_node_version_cache_stores_none(monkeypatch):
    """A broken/absent node (None result) is also cached: the probe does not
    re-run on every call."""
    _reset_cache(monkeypatch)

    call_count = 0
    real_run = run_ts._childproc.run

    def counting_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise OSError("node not found")

    monkeypatch.setattr(run_ts._childproc, "run", counting_run)

    v1 = run_ts._node_version()
    v2 = run_ts._node_version()
    v3 = run_ts._node_version()

    assert v1 is None and v2 is None and v3 is None
    assert call_count == 1, (
        f"_childproc.run called {call_count} times across 3 _node_version() "
        f"calls for a broken node; caching should limit it to 1")


def test_ts_runtime_reason_uses_cached_version(monkeypatch):
    """ts_runtime_reason() calls _node_version() but the subprocess probe runs
    only once across multiple ts_runtime_reason() calls."""
    _reset_cache(monkeypatch)

    call_count = 0
    real_run = run_ts._childproc.run

    class _FakeProbe:
        stdout = "v23.6.0\n"

    def counting_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return _FakeProbe()

    monkeypatch.setattr(run_ts._childproc, "run", counting_run)
    monkeypatch.setattr(run_ts.shutil, "which", lambda name: "/usr/bin/node")

    # First call probes; second call uses the cache
    run_ts.ts_runtime_reason()
    run_ts.ts_runtime_reason()
    run_ts.ts_runtime_reason()

    assert call_count == 1, (
        f"_childproc.run called {call_count} times across 3 "
        f"ts_runtime_reason() calls; caching should limit it to 1")
