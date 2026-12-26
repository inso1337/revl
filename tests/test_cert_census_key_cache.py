"""PERF-56: _census_key git-state probe is memoized per harness path (issue #4405).

`_census_key` ran `git rev-parse HEAD` plus a full `git status --porcelain
-uall` worktree scan (two subprocesses) on every call, even when the census
result itself was already cached in `_CENSUS_RUNS`. The key is now memoized
per harness path: the two git subprocesses run at most once per path.

These tests count calls to `_childproc.run` across repeated `_census_key`
invocations for the same harness: without the cache every call spawns two git
subprocesses; with it only the first does.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import cert  # noqa: E402


def _reset_cache(monkeypatch):
    """Reset the module-level cache so each test starts fresh.
    No-op on base where the cache does not exist."""
    if hasattr(cert, "_CENSUS_KEYS"):
        monkeypatch.setattr(cert, "_CENSUS_KEYS", {})


def test_census_key_cached_per_harness_path(monkeypatch, tmp_path):
    """Repeated _census_key() calls for the same harness spawn git at most once."""
    _reset_cache(monkeypatch)

    call_count = 0
    real_run = cert._childproc.run

    class _FakeProc:
        returncode = 0
        stdout = "abc123\n"
        stderr = ""

    def counting_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return _FakeProc()

    monkeypatch.setattr(cert._childproc, "run", counting_run)

    harness = tmp_path / "harness.py"
    harness.touch()

    k1 = cert._census_key(harness)
    count_after_first = call_count
    k2 = cert._census_key(harness)
    k3 = cert._census_key(harness)
    count_after_all = call_count

    assert k1 == k2 == k3
    assert k1 is not None
    assert count_after_first == 2, "first call should spawn 2 git subprocesses"
    assert count_after_all == count_after_first, (
        f"_childproc.run called {count_after_all} times total, "
        f"{count_after_first} after the first call; caching should prevent "
        f"additional git subprocesses")


def test_census_key_cache_keyed_on_harness_path(monkeypatch, tmp_path):
    """Different harness paths have independent cache entries."""
    _reset_cache(monkeypatch)

    call_count = 0
    real_run = cert._childproc.run

    class _FakeProc:
        returncode = 0
        stdout = "abc123\n"
        stderr = ""

    def counting_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return _FakeProc()

    monkeypatch.setattr(cert._childproc, "run", counting_run)

    harness_a = tmp_path / "a" / "harness.py"
    harness_a.parent.mkdir(parents=True)
    harness_a.touch()
    harness_b = tmp_path / "b" / "harness.py"
    harness_b.parent.mkdir(parents=True)
    harness_b.touch()

    cert._census_key(harness_a)
    count_a1 = call_count
    cert._census_key(harness_a)
    count_a2 = call_count
    cert._census_key(harness_b)
    count_b1 = call_count
    cert._census_key(harness_b)
    count_b2 = call_count

    assert count_a2 == count_a1, "second call for harness_a should be cached"
    assert count_b1 > count_a2, "first call for harness_b should spawn git"
    assert count_b2 == count_b1, "second call for harness_b should be cached"


def test_census_key_cache_stores_none(monkeypatch, tmp_path):
    """A None result (outside a git worktree) is also cached."""
    _reset_cache(monkeypatch)

    call_count = 0
    real_run = cert._childproc.run

    def counting_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise OSError("not a git repository")

    monkeypatch.setattr(cert._childproc, "run", counting_run)

    harness = tmp_path / "harness.py"
    harness.touch()

    k1 = cert._census_key(harness)
    count_after_first = call_count
    k2 = cert._census_key(harness)
    k3 = cert._census_key(harness)
    count_after_all = call_count

    assert k1 is None and k2 is None and k3 is None
    assert count_after_all == count_after_first, (
        f"_childproc.run called {count_after_all} times total, "
        f"{count_after_first} after the first call; None results should also "
        f"be cached")
