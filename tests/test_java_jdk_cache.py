"""PERF-73: Java JDK probe is memoized per process (issue #4422).

`run_java` called `java_runtime_reason()` (which internally runs
`_working_jdk_bin()` and `_accepts_release21`) and then called
`_working_jdk_bin()` a second time. Each probe spawns `/usr/libexec/java_home`
and runs `javac -version`/`java -version` (full JVM boots) for every candidate
bin dir — up to ~15 JVM boots per probe, paid twice per run. Both
`_working_jdk_bin()` and `java_runtime_reason()` are now cached at module
level: the probe runs at most once per process.

These tests count calls to `_responds` (the JVM-booting probe) across repeated
 invocations: without the cache every call re-probes; with it only the first does.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import run_java  # noqa: E402


def _reset_cache(monkeypatch):
    """Reset the module-level caches so each test starts fresh.
    No-op on base where the caches do not exist."""
    if hasattr(run_java, "_UNSET"):
        monkeypatch.setattr(run_java, "_working_jdk_bin_cache", run_java._UNSET)
        monkeypatch.setattr(run_java, "_java_reason_cache", run_java._UNSET)


def test_working_jdk_bin_cached(monkeypatch, tmp_path):
    """Repeated _working_jdk_bin() calls probe the JVM at most once."""
    _reset_cache(monkeypatch)

    probe_count = 0
    real_responds = run_java._responds

    def counting_responds(exe):
        nonlocal probe_count
        probe_count += 1
        return real_responds(exe)

    monkeypatch.setattr(run_java, "_responds", counting_responds)

    # Create a fake JDK bin dir with javac and java that "exist"
    fake_bin = tmp_path / "jdk" / "bin"
    fake_bin.mkdir(parents=True)
    (fake_bin / "javac").touch()
    (fake_bin / "java").touch()

    monkeypatch.setattr(run_java.os, "environ", {"JAVA_HOME": str(fake_bin.parent)})

    r1 = run_java._working_jdk_bin()
    count_after_first = probe_count
    r2 = run_java._working_jdk_bin()
    r3 = run_java._working_jdk_bin()
    count_after_all = probe_count

    assert r1 == r2 == r3
    assert count_after_first > 0, "first call should probe"
    assert count_after_all == count_after_first, (
        f"_responds called {count_after_all} times total, {count_after_first} "
        f"after the first call; caching should prevent additional probes")


def test_java_runtime_reason_cached(monkeypatch, tmp_path):
    """Repeated java_runtime_reason() calls probe at most once."""
    _reset_cache(monkeypatch)

    probe_count = 0
    real_responds = run_java._responds

    def counting_responds(exe):
        nonlocal probe_count
        probe_count += 1
        return real_responds(exe)

    monkeypatch.setattr(run_java, "_responds", counting_responds)

    fake_bin = tmp_path / "jdk" / "bin"
    fake_bin.mkdir(parents=True)
    (fake_bin / "javac").touch()
    (fake_bin / "java").touch()

    monkeypatch.setattr(run_java.os, "environ", {"JAVA_HOME": str(fake_bin.parent)})

    r1 = run_java.java_runtime_reason()
    count_after_first = probe_count
    r2 = run_java.java_runtime_reason()
    r3 = run_java.java_runtime_reason()
    count_after_all = probe_count

    assert r1 == r2 == r3
    assert count_after_all == count_after_first, (
        f"_responds called {count_after_all} times total, {count_after_first} "
        f"after the first call; caching should prevent additional probes")


def test_working_jdk_bin_cache_stores_none(monkeypatch):
    """A None result (no JDK found) is also cached."""
    _reset_cache(monkeypatch)

    probe_count = 0

    def counting_responds(exe):
        nonlocal probe_count
        probe_count += 1
        return False

    monkeypatch.setattr(run_java, "_responds", counting_responds)
    monkeypatch.setattr(run_java.os, "environ", {})
    monkeypatch.setattr(run_java.shutil, "which", lambda name: None)

    r1 = run_java._working_jdk_bin()
    count_after_first = probe_count
    r2 = run_java._working_jdk_bin()
    r3 = run_java._working_jdk_bin()
    count_after_all = probe_count

    assert r1 is None and r2 is None and r3 is None
    assert count_after_all == count_after_first, (
        f"_responds called {count_after_all} times total, {count_after_first} "
        f"after the first call; None results should also be cached")


def test_run_java_calls_working_jdk_bin_once(monkeypatch, tmp_path):
    """run_java calls java_runtime_reason() then _working_jdk_bin(); with
    caching, the second call is a cache hit and does not re-probe."""
    _reset_cache(monkeypatch)

    probe_count = 0
    real_responds = run_java._responds

    def counting_responds(exe):
        nonlocal probe_count
        probe_count += 1
        return real_responds(exe)

    monkeypatch.setattr(run_java, "_responds", counting_responds)

    fake_bin = tmp_path / "jdk" / "bin"
    fake_bin.mkdir(parents=True)
    (fake_bin / "javac").touch()
    (fake_bin / "java").touch()

    monkeypatch.setattr(run_java.os, "environ", {"JAVA_HOME": str(fake_bin.parent)})

    # Simulate what run_java does: java_runtime_reason() then _working_jdk_bin()
    run_java.java_runtime_reason()
    count_after_reason = probe_count
    run_java._working_jdk_bin()
    count_after_second = probe_count

    assert count_after_second == count_after_reason, (
        f"_responds called {count_after_second} times total, {count_after_reason} "
        f"after java_runtime_reason(); the second _working_jdk_bin() call "
        f"should be a cache hit")
