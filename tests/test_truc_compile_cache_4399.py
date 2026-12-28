"""Issue #4399 (PERF-50): truc's stage-0 compile is cached across invocations.

Every `truc` invocation verified the lock rows and then recompiled truc's
whole stage-0 composition before running any command, with no cache across
invocations. The verification is load-bearing and stays per-invocation — a
component whose bytes moved without the lock moving with them must refuse to
boot (`test_truc_bootstrap.py::test_drifting_component_bytes_refuse_to_boot`),
and no cache keyed on the lock alone may skip it. What is now cached is the
compile: the launcher routes it through the whole-compile cache
(`compile_cache.compile_for_truc`), keyed on the verified files, so a
repeated invocation over an unchanged package reads the IR back instead of
paying parse, check and lower again. The session boot still runs on every
invocation — it is live runtime state, not a function of the sources.

These tests hold the slice to its contract: a repeated invocation compiles
once and boots on the IR the cache serves, answering exactly what the first
boot answered; a drifted component still refuses to boot with a warm cache
(the verification, not the cache, is what refuses); a changed source is a
miss, never a stale hit; the memo answers what a cold compile gives; and the
cache off compiles cold every time, byte-identical to the pre-cache launcher.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TRUC = ROOT / "src" / "revl" / "truc"
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from revl import compile_cache  # noqa: E402
from revl import compiler as _compiler  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the launcher boots a live session — install the cordis-py runtime "
           "with `sh backends/python/setup.sh`",
)

_LEAF = 'pub fn double(n: Int) -> Int {\n  return n * 2\n}\n'


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A throwaway copy of truc's package directory with the launcher pointed
    at it and the cache rooted in the same tmp tree (the same shape
    `test_truc_bootstrap.py` uses), plus a counter on every compile."""
    from revl.truc import _launcher

    dst = tmp_path / "truc"
    shutil.copytree(TRUC, dst)
    monkeypatch.setattr(_launcher, "_HERE", dst)
    monkeypatch.setenv("REVL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("REVL_COMPILE_CACHE", raising=False)
    calls = {"compile": 0}
    real_compile = _compiler.compile_files

    def counting_compile(*args, **kwargs):
        calls["compile"] += 1
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(_compiler, "compile_files", counting_compile)
    return dst, tmp_path / "cache", calls


def _entries(cache: Path) -> list[Path]:
    directory = cache / "compile"
    if not directory.is_dir():
        return []
    return sorted(directory.glob("compile-*.json"))


@needs_cordis
def test_a_repeated_invocation_compiles_once(package, capsys):
    """End to end through the launcher: two invocations over an unchanged
    package pay one compile — the second boots on the IR the cache serves —
    where the pre-cache launcher paid one per invocation."""
    from revl.truc import _launcher

    _dst, cache, calls = package
    assert _launcher.main(["bogus-command"]) == 2
    first_out = capsys.readouterr().out
    assert "unknown command" in first_out
    assert calls["compile"] == 1
    assert len(_entries(cache)) == 1

    assert _launcher.main(["bogus-command"]) == 2
    second_out = capsys.readouterr().out
    assert calls["compile"] == 1, "the second invocation recompiled"
    assert len(_entries(cache)) == 1
    # the boot on the cached IR answers exactly what the cold boot answered
    assert second_out == first_out


@needs_cordis
def test_a_drifted_component_still_refuses_with_a_warm_cache(package, capsys):
    """The invariant the cache must not break: after a boot that populated
    the cache, a component whose bytes moved without the lock moving with
    them still refuses to boot — the verification runs before the cache is
    ever consulted, so the warm entry is never served for drifted bytes."""
    from revl.truc import _launcher

    dst, _cache, calls = package
    assert _launcher.main(["bogus-command"]) == 2
    capsys.readouterr()
    assert calls["compile"] == 1

    (dst / "components" / "planner.rvl").write_text("// tampered\n",
                                                    encoding="utf-8")
    assert _launcher.main(["bogus-command"]) == 70
    err = capsys.readouterr().err
    assert "refusing to boot" in err
    assert "hash drift" in err
    assert "components/planner.rvl" in err
    assert calls["compile"] == 1, "a drifted boot must never reach the compile"


@needs_cordis
def test_the_cache_off_compiles_cold_every_invocation(package, monkeypatch, capsys):
    """The fail-safe half: with `REVL_COMPILE_CACHE=off` the launcher is
    byte-identical to the pre-cache launcher — every invocation compiles and
    nothing is read or written."""
    from revl.truc import _launcher

    _dst, cache, calls = package
    monkeypatch.setenv("REVL_COMPILE_CACHE", "off")
    assert _launcher.main(["bogus-command"]) == 2
    first_out = capsys.readouterr().out
    assert _launcher.main(["bogus-command"]) == 2
    second_out = capsys.readouterr().out
    assert calls["compile"] == 2
    assert _entries(cache) == []
    assert second_out == first_out


def test_a_repeated_compile_for_truc_computes_once(tmp_path, monkeypatch):
    """Unit half, without a boot: the memoized entry point compiles once over
    unchanged sources and answers what a cold compile gives."""
    src = tmp_path / "src"
    src.mkdir()
    leaf = src / "leaf.rvl"
    leaf.write_text(_LEAF, encoding="utf-8")
    monkeypatch.setenv("REVL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("REVL_COMPILE_CACHE", raising=False)
    monkeypatch.chdir(src)
    calls = {"compile": 0}
    real_compile = _compiler.compile_files

    def counting_compile(*args, **kwargs):
        calls["compile"] += 1
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(_compiler, "compile_files", counting_compile)

    first = compile_cache.compile_for_truc(["leaf.rvl"])
    second = compile_cache.compile_for_truc(["leaf.rvl"])
    assert calls["compile"] == 1
    assert json.dumps(second) == json.dumps(first)
    assert json.dumps(first) == json.dumps(real_compile(["leaf.rvl"]))


def test_a_changed_source_is_a_miss(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    leaf = src / "leaf.rvl"
    leaf.write_text(_LEAF, encoding="utf-8")
    monkeypatch.setenv("REVL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("REVL_COMPILE_CACHE", raising=False)
    monkeypatch.chdir(src)
    calls = {"compile": 0}
    real_compile = _compiler.compile_files

    def counting_compile(*args, **kwargs):
        calls["compile"] += 1
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(_compiler, "compile_files", counting_compile)

    first = compile_cache.compile_for_truc(["leaf.rvl"])
    leaf.write_text(_LEAF.replace("n * 2", "n * 3"), encoding="utf-8")
    second = compile_cache.compile_for_truc(["leaf.rvl"])
    assert calls["compile"] == 2
    assert json.dumps(second) != json.dumps(first)
