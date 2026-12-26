"""PERF-75: rust/go runtime reason probes are memoized per process (issue #4426).

`rust_runtime_reason()` ran `cargo generate-lockfile --offline` on every call
even when the staged `Cargo.lock` exists, and `go_runtime_reason()` rebuilt its
resolve probe (fresh temp dir, written go.mod/go.sum, offline then possibly
networked `go build`) on every call. Both are now cached at module level: the
probe runs at most once per process, matching the pattern `test.py` already
uses for the go probe.

These tests count calls to the underlying probe functions across repeated
`*_runtime_reason()` invocations: without the cache every call re-probes; with
it only the first does.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import run_go, run_rust  # noqa: E402


def _reset_cache(module, monkeypatch):
    """Reset the module-level cache so each test starts fresh.
    No-op on base where the cache does not exist."""
    if hasattr(module, "_UNSET"):
        cache_name = ("_rust_reason_cache" if module is run_rust
                      else "_go_reason_cache")
        monkeypatch.setattr(module, cache_name, module._UNSET)


def test_rust_runtime_reason_cached(monkeypatch):
    """Repeated rust_runtime_reason() calls run the resolve probe at most once."""
    _reset_cache(run_rust, monkeypatch)

    probe_count = 0
    real_generate = run_rust._placement.rust_generate_lockfile

    class _FakeResult:
        returncode = 0
        stderr = ""
        stdout = ""

    def counting_generate(*args, **kwargs):
        nonlocal probe_count
        probe_count += 1
        return _FakeResult()

    monkeypatch.setattr(run_rust._placement, "rust_generate_lockfile", counting_generate)
    monkeypatch.setattr(run_rust.shutil, "which", lambda name: "/usr/bin/cargo")

    r1 = run_rust.rust_runtime_reason()
    r2 = run_rust.rust_runtime_reason()
    r3 = run_rust.rust_runtime_reason()

    assert r1 is None and r2 is None and r3 is None
    assert probe_count == 1, (
        f"rust_generate_lockfile called {probe_count} times across 3 "
        f"rust_runtime_reason() calls; caching should limit it to 1")


def test_go_runtime_reason_cached(monkeypatch):
    """Repeated go_runtime_reason() calls run the resolve probe at most once."""
    _reset_cache(run_go, monkeypatch)

    probe_count = 0
    real_probe = run_go._resolve_probe

    def counting_probe(tmpd):
        nonlocal probe_count
        probe_count += 1
        return (True, "")

    monkeypatch.setattr(run_go, "_resolve_probe", counting_probe)
    monkeypatch.setattr(run_go.shutil, "which", lambda name: "/usr/bin/go")

    r1 = run_go.go_runtime_reason()
    r2 = run_go.go_runtime_reason()
    r3 = run_go.go_runtime_reason()

    assert r1 is None and r2 is None and r3 is None
    assert probe_count == 1, (
        f"_resolve_probe called {probe_count} times across 3 "
        f"go_runtime_reason() calls; caching should limit it to 1")


def test_rust_runtime_reason_cache_stores_failure_reason(monkeypatch):
    """A failure reason string is also cached: the probe does not re-run."""
    _reset_cache(run_rust, monkeypatch)

    probe_count = 0

    class _FakeResult:
        returncode = 1
        stderr = "error: failed to resolve"
        stdout = ""

    def counting_generate(*args, **kwargs):
        nonlocal probe_count
        probe_count += 1
        return _FakeResult()

    monkeypatch.setattr(run_rust._placement, "rust_generate_lockfile", counting_generate)
    monkeypatch.setattr(run_rust.shutil, "which", lambda name: "/usr/bin/cargo")

    r1 = run_rust.rust_runtime_reason()
    r2 = run_rust.rust_runtime_reason()
    r3 = run_rust.rust_runtime_reason()

    assert r1 == r2 == r3
    assert r1 is not None  # a failure reason, not None
    assert probe_count == 1, (
        f"rust_generate_lockfile called {probe_count} times across 3 "
        f"rust_runtime_reason() calls for a failure; caching should limit it to 1")


def test_go_runtime_reason_cache_stores_failure_reason(monkeypatch):
    """A failure reason string is also cached: the probe does not re-run."""
    _reset_cache(run_go, monkeypatch)

    probe_count = 0

    def counting_probe(tmpd):
        nonlocal probe_count
        probe_count += 1
        return (False, "go resolve failed")

    monkeypatch.setattr(run_go, "_resolve_probe", counting_probe)
    monkeypatch.setattr(run_go.shutil, "which", lambda name: "/usr/bin/go")

    r1 = run_go.go_runtime_reason()
    r2 = run_go.go_runtime_reason()
    r3 = run_go.go_runtime_reason()

    assert r1 == r2 == r3 == "go resolve failed"
    assert probe_count == 1, (
        f"_resolve_probe called {probe_count} times across 3 "
        f"go_runtime_reason() calls for a failure; caching should limit it to 1")
