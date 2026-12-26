"""Issue #3508 item 3: `revl test` reuses the compile between calls.

`revl test` keys the compiled result — the IR, and separately the emitted
module of a tier — by a hash of every source the compilation read, the
compiler's own digest and the flags that change the output. These tests hold
the slice to its contract: a repeated call over unchanged sources skips the
compile and the emit and answers the one a cold call gives; a changed file
— named on the command line, pulled in by a `use`, or merely added to a
directory a resolution searches — is a miss, never a stale hit; a refusal is
compiled (and refused) every time and stored never; `REVL_COMPILE_CACHE=off`
reads and writes nothing; and the cache lives per user under `REVL_CACHE_DIR`
or the XDG default, never inside the project.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_cache  # noqa: E402
from revl import compiler as _compiler  # noqa: E402
from revl.__main__ import main  # noqa: E402

LEAF = 'pub fn double(n: Int) -> Int {\n  return n * 2\n}\n'
MID = ('use "./leaf.rvl" { double }\n\n'
       'pub fn quad(n: Int) -> Int {\n  return double(double(n))\n}\n')
MAIN = ('use "./mid.rvl" { quad }\n\n'
        'test "quad two" {\n  assert quad(2) == 8\n}\n')


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A main -> mid -> leaf group in its own directory, with the cache
    rooted in a per-test directory and every compile counted."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "leaf.rvl").write_text(LEAF, encoding="utf-8")
    (src / "mid.rvl").write_text(MID, encoding="utf-8")
    (src / "main.rvl").write_text(MAIN, encoding="utf-8")
    cache = tmp_path / "cache"
    monkeypatch.setenv("REVL_CACHE_DIR", str(cache))
    monkeypatch.delenv("REVL_COMPILE_CACHE", raising=False)
    monkeypatch.chdir(src)
    calls = {"compile": 0, "emit": 0}
    real_compile = _compiler.compile_files

    def counting_compile(*args, **kwargs):
        calls["compile"] += 1
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(_compiler, "compile_files", counting_compile)
    return src, cache, calls


def _run(*argv) -> int:
    return main(["test", *argv])


def _entries(cache: Path, prefix: str) -> list[Path]:
    directory = cache / "compile"
    if not directory.is_dir():
        return []
    return sorted(directory.glob(prefix + "-*.json"))


def test_a_repeated_call_skips_the_compile_and_the_emit(project, capsys):
    src, cache, calls = project
    assert _run("main.rvl") == 0
    assert "[py] pass: 1 test(s) passed" in capsys.readouterr().out
    assert calls["compile"] == 1
    assert len(_entries(cache, "compile")) == 1
    assert len(_entries(cache, "emit")) == 1

    # the second call over unchanged sources: same verdict, no compile
    assert _run("main.rvl") == 0
    out = capsys.readouterr().out
    assert "[py] pass: 1 test(s) passed" in out
    assert calls["compile"] == 1

    # and the emit was served from the cache too: a third call with the
    # emitter forced to count proves the emitted module was read back
    import revl.test as test_mod

    real_emitter = test_mod._emitter

    def counting_emitter(backend):
        module = real_emitter(backend)
        real_emit = module.emit

        def emit(*args, **kwargs):
            calls["emit"] += 1
            return real_emit(*args, **kwargs)

        module.emit = emit
        return module

    test_mod._emitter = counting_emitter
    try:
        assert _run("main.rvl") == 0
        assert calls["emit"] == 0
    finally:
        test_mod._emitter = real_emitter


def test_the_cached_ir_is_the_one_a_cold_compile_gives(project):
    src, cache, calls = project
    assert _run("main.rvl") == 0
    cached = compile_cache.lookup_compile(
        compile_cache.compile_key(["main.rvl"], {"taint_strict": False,
                                                 "bind_realm": ""}))
    cold = _compiler.compile_files(["main.rvl"])
    assert cached is not None
    assert json.dumps(cached) == json.dumps(cold)


def test_a_changed_named_file_is_a_miss(project, capsys):
    src, cache, calls = project
    assert _run("main.rvl") == 0
    (src / "main.rvl").write_text(
        MAIN.replace('test "quad two"', 'test "quad five"'), encoding="utf-8")
    assert _run("main.rvl") == 0
    assert "quad five" in capsys.readouterr().out
    assert calls["compile"] == 2


def test_a_changed_used_file_is_a_miss(project, capsys):
    """The file was not named on the command line; the entry's recorded reads
    are what make the change a miss."""
    src, cache, calls = project
    assert _run("main.rvl") == 0
    (src / "leaf.rvl").write_text(
        LEAF.replace("return n * 2", "return n * 3"), encoding="utf-8")
    assert _run("main.rvl") == 1  # quad(2) is now 12, the test fails
    assert "FAIL quad two" in capsys.readouterr().out
    assert calls["compile"] == 2


def test_a_file_added_to_a_searched_directory_is_a_miss(project):
    """A new file could win a `use` resolution without changing any file the
    compile read; the recorded directory listings make it a miss."""
    src, cache, calls = project
    assert _run("main.rvl") == 0
    (src / "shadow.rvl").write_text(LEAF, encoding="utf-8")
    assert _run("main.rvl") == 0
    assert calls["compile"] == 2


def test_a_refusal_is_never_stored(project, capsys):
    src, cache, calls = project
    (src / "bad.rvl").write_text("fn broken( {\n", encoding="utf-8")
    assert _run("bad.rvl") == 1
    first = capsys.readouterr().err
    assert _run("bad.rvl") == 1
    assert capsys.readouterr().err == first
    assert calls["compile"] == 2
    assert _entries(cache, "compile") == []


def test_the_cache_off_reads_and_writes_nothing(project, monkeypatch, capsys):
    src, cache, calls = project
    monkeypatch.setenv("REVL_COMPILE_CACHE", "off")
    assert _run("main.rvl") == 0
    assert _run("main.rvl") == 0
    capsys.readouterr()
    assert calls["compile"] == 2
    assert not (cache / "compile").exists() or not any(
        (cache / "compile").iterdir())


def test_the_key_carries_the_import_path_and_the_flags(project, monkeypatch):
    src, cache, calls = project
    base = compile_cache.compile_key(["main.rvl"], {"taint_strict": False,
                                                    "bind_realm": ""})
    monkeypatch.setenv("REVL_IMPORT_PATH", "/some/where")
    other_path = compile_cache.compile_key(["main.rvl"], {"taint_strict": False,
                                                          "bind_realm": ""})
    other_flags = compile_cache.compile_key(["main.rvl"], {"taint_strict": True,
                                                           "bind_realm": ""})
    assert base != other_path != other_flags
    assert base["compiler"] == other_path["compiler"]


def test_a_changed_compiler_invalidates_every_entry(project, monkeypatch):
    src, cache, calls = project
    assert _run("main.rvl") == 0
    assert len(_entries(cache, "compile")) == 1
    monkeypatch.setattr(compile_cache, "compiler_digest", lambda: "a-new-compiler")
    assert compile_cache.lookup_compile(
        compile_cache.compile_key(["main.rvl"], {"taint_strict": False,
                                                 "bind_realm": ""})) is None
    assert _run("main.rvl") == 0
    assert calls["compile"] == 2


def test_a_damaged_entry_is_a_miss_and_is_rebuilt(project):
    src, cache, calls = project
    assert _run("main.rvl") == 0
    entry = _entries(cache, "compile")[0]
    entry.write_text("{not json", encoding="utf-8")
    assert _run("main.rvl") == 0
    assert calls["compile"] == 2
    # the rebuilt entry is whole again and serves the next call
    entry = _entries(cache, "compile")[0]
    json.loads(entry.read_text(encoding="utf-8"))
    assert _run("main.rvl") == 0
    assert calls["compile"] == 2


def test_an_entry_that_is_a_symlink_is_not_followed(project):
    src, cache, calls = project
    assert _run("main.rvl") == 0
    entry = _entries(cache, "compile")[0]
    target = entry.with_suffix(".planted")
    target.write_text("{}", encoding="utf-8")
    entry.unlink()
    entry.symlink_to(target)
    assert _run("main.rvl") == 0
    assert calls["compile"] == 2


def test_the_emitted_key_carries_the_tier_and_the_ir():
    ir = {"components": [], "tests": [{"name": "t"}]}
    key = compile_cache.emitted_key("python", ir, {})
    other_tier = compile_cache.emitted_key("go", ir, {})
    other_ir = compile_cache.emitted_key("python", {"components": []}, {})
    assert key != other_tier and key != other_ir
    assert key["backend"] == "python"
    assert key["ir_sha256"]


def test_note_and_lookup_emitted_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("REVL_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("REVL_COMPILE_CACHE", raising=False)
    key = compile_cache.emitted_key("python", {"a": 1}, {})
    assert compile_cache.lookup_emitted(key) is None
    compile_cache.note_emitted(key, "the emitted module")
    assert compile_cache.lookup_emitted(key) == "the emitted module"
    # a non-JSON result is emitted fresh every call, never stored
    odd = compile_cache.emitted_key("python", {"a": 2}, {})
    compile_cache.note_emitted(odd, object())
    assert compile_cache.lookup_emitted(odd) is None


def test_a_different_working_directory_is_a_different_key(project, monkeypatch):
    src, cache, calls = project
    here = compile_cache.compile_key(["main.rvl"], {})
    monkeypatch.chdir(src / "..")
    there = compile_cache.compile_key([str(src / "main.rvl")], {})
    assert here != there


def test_the_file_order_is_part_of_the_key(project):
    src, cache, calls = project
    forward = compile_cache.compile_key(["main.rvl", "mid.rvl"], {})
    backward = compile_cache.compile_key(["mid.rvl", "main.rvl"], {})
    assert forward != backward
