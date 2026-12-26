"""PERF-58: version() memoizes the pyproject.toml read (issue #4407).

`revl._version.version()` re-read and re-parsed pyproject.toml on every call,
including per MCP update request. The version is process-invariant, so the
blocking file I/O and TOML parse should happen at most once per `_PYPROJECT`
path. These tests count `Path.read_text` calls on the pyproject file across
repeated `version()` calls: without memoization every call re-reads; with it
only the first does.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def test_version_reads_pyproject_at_most_once_per_path(monkeypatch, tmp_path):
    """Repeated version() calls must not re-read the same pyproject.toml."""
    from revl import _version

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "revl"\nversion = "1.2.3"\n', encoding="utf-8")

    read_count = 0
    real_read_text = Path.read_text

    def counting_read_text(self, *args, **kwargs):
        nonlocal read_count
        if self == pyproject:
            read_count += 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    monkeypatch.setattr(_version, "_PYPROJECT", pyproject)

    v1 = _version.version()
    v2 = _version.version()
    v3 = _version.version()

    assert v1 == v2 == v3 == "1.2.3"
    assert read_count == 1, (
        f"version() read pyproject.toml {read_count} times across 3 calls; "
        f"memoization should limit it to 1")


def test_version_memoization_is_keyed_on_pyproject_path(monkeypatch, tmp_path):
    """Repointing _PYPROJECT at a different file must yield that file's version.

    The cache key is the path, so a test (or an embedding application) that
    swaps `_PYPROJECT` sees the new file rather than a stale cached value.
    """
    from revl import _version

    pyproject_a = tmp_path / "a" / "pyproject.toml"
    pyproject_a.parent.mkdir(parents=True)
    pyproject_a.write_text(
        '[project]\nname = "revl"\nversion = "1.0.0"\n', encoding="utf-8")

    pyproject_b = tmp_path / "b" / "pyproject.toml"
    pyproject_b.parent.mkdir(parents=True)
    pyproject_b.write_text(
        '[project]\nname = "revl"\nversion = "2.0.0"\n', encoding="utf-8")

    monkeypatch.setattr(_version, "_PYPROJECT", pyproject_a)
    assert _version.version() == "1.0.0"
    assert _version.version() == "1.0.0"

    monkeypatch.setattr(_version, "_PYPROJECT", pyproject_b)
    assert _version.version() == "2.0.0"
    assert _version.version() == "2.0.0"


def test_version_memoization_covers_metadata_fallback(monkeypatch, tmp_path):
    """The metadata fallback path is also memoized: no repeated distribution
    lookups when pyproject.toml is absent."""
    import importlib.metadata as md

    from revl import _version

    call_count = 0
    real_version = md.version

    def counting_version(name):
        nonlocal call_count
        if name == "revl":
            call_count += 1
        return real_version(name)

    monkeypatch.setattr(md, "version", counting_version)
    monkeypatch.setattr(_version, "_PYPROJECT", tmp_path / "nonexistent.toml")

    v1 = _version.version()
    v2 = _version.version()
    v3 = _version.version()

    assert v1 == v2 == v3
    assert call_count == 1, (
        f"metadata version() called {call_count} times across 3 calls; "
        f"memoization should limit it to 1")
