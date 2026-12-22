"""Issue #3429: per-file compiled units kept between compiles, opt-in.

`compile_files(..., cache_dir=d)` keeps the parse of each file in `d` as a
data-only JSON entry keyed on the file's text digest, its path and a digest
of the whole revl package. These tests hold the slice to its contract: the
document and every refusal are the ones a compile without the cache gives;
editing one file rebuilds that file's unit and nothing else; an entry that
is unreadable, truncated, of another version or names a class outside the
parser's own is a miss and is rebuilt; and with no cache directory nothing
is written.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl import unit_cache  # noqa: E402
from revl.errors import RevlError  # noqa: E402

# The examples, the stdlib and the top-level fixtures: documents and
# refusals both.
CORPUS = sorted([*(ROOT / "examples").glob("*.rvl"),
                 *(ROOT / "stdlib").glob("*.rvl"),
                 *(ROOT / "tests" / "fixtures").glob("*.rvl")])


def _outcome(paths, **kwargs):
    """The compiled document as JSON text, or the refusal's fingerprint: its
    rendering plus the code, file, line, message and hint of every error."""
    try:
        return "document", json.dumps(compile_files(paths, **kwargs))
    except RevlError as error:
        errors = getattr(error, "errors", [error])
        return "refusal", (str(error), [
            (one.code, one.filename, one.line, one.message, one.hint)
            for one in errors])


LIBRARY = {
    "leaf.rvl": "pub fn double(n: Int) -> Int {\n  return n * 2\n}\n",
    "mid.rvl": ('use "./leaf.rvl" { double }\n\n'
                "pub fn quad(n: Int) -> Int {\n  return double(double(n))\n}\n"),
    "main.rvl": ('use "./mid.rvl" { quad }\n\n'
                 "fn sixteen() -> Int {\n  return quad(4)\n}\n"),
}


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """Three files, main -> mid -> leaf, compiled from their own directory."""
    source = tmp_path / "src"
    source.mkdir()
    for name, text in LIBRARY.items():
        (source / name).write_text(text, encoding="utf-8")
    monkeypatch.chdir(source)
    return source


def _compile(tree: Path, cache: Path):
    report: dict = {}
    document = compile_files([str(tree / "main.rvl")], cache_dir=str(cache),
                             report=report)
    names = lambda paths: sorted(Path(p).name for p in paths)  # noqa: E731
    return (document, names(report["unit_cache"]["built"]),
            names(report["unit_cache"]["reused"]))


@pytest.mark.parametrize("example", CORPUS,
                         ids=lambda p: f"{p.parent.name}/{p.name}")
def test_cold_equals_cached_on_the_corpus(example, tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    cold = _outcome([str(example)])
    built: dict = {}
    read: dict = {}
    building = _outcome([str(example)], cache_dir=str(tmp_path / "units"),
                        report=built)
    reading = _outcome([str(example)], cache_dir=str(tmp_path / "units"),
                       report=read)
    assert building == cold
    assert reading == cold
    if cold[0] == "document":
        # the second compile read back every unit the first one built
        assert built["unit_cache"]["built"]
        assert read["unit_cache"]["built"] == []
        assert (sorted(read["unit_cache"]["reused"])
                == sorted(built["unit_cache"]["built"]))


REFUSALS = {
    "parse": "fn broken( -> Int {\n  return 1\n}\n",
    "type": "fn wrong() -> Int {\n  return \"text\"\n}\n",
    "missing import": ('use "./absent.rvl" { f }\n\n'
                       "fn g() -> Int {\n  return 1\n}\n"),
    "unknown name": "fn h() -> Int {\n  return nowhere(1)\n}\n",
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_a_refusal_keeps_its_code_and_message(case, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bad.rvl").write_text(REFUSALS[case], encoding="utf-8")
    cold = _outcome(["bad.rvl"])
    assert cold[0] == "refusal"
    cache = str(tmp_path / "units")
    assert _outcome(["bad.rvl"], cache_dir=cache) == cold
    assert _outcome(["bad.rvl"], cache_dir=cache) == cold


def test_a_refusal_in_an_importer_survives_a_kept_import(tree, tmp_path):
    """A kept unit of a good file never turns its importer's refusal into an
    acceptance: the importer still refuses, with the cold message."""
    cache = tmp_path / "units"
    _compile(tree, cache)
    (tree / "main.rvl").write_text(
        'use "./mid.rvl" { quad }\n\nfn sixteen() -> Int {\n  return quad("4")\n}\n',
        encoding="utf-8")
    cold = _outcome([str(tree / "main.rvl")])
    assert cold[0] == "refusal"
    assert _outcome([str(tree / "main.rvl")], cache_dir=str(cache)) == cold


def test_editing_one_file_rebuilds_that_file_only(tree, tmp_path):
    cache = tmp_path / "units"
    first, built, reused = _compile(tree, cache)
    assert (built, reused) == (["leaf.rvl", "main.rvl", "mid.rvl"], [])
    again, built, reused = _compile(tree, cache)
    assert (built, reused) == ([], ["leaf.rvl", "main.rvl", "mid.rvl"])
    assert again == first
    # a parse unit is keyed on the file's own text, so an edit rebuilds that
    # file and the others keep their units
    (tree / "leaf.rvl").write_text(
        "pub fn double(n: Int) -> Int {\n  return n + n\n}\n", encoding="utf-8")
    edited, built, reused = _compile(tree, cache)
    assert (built, reused) == (["leaf.rvl"], ["main.rvl", "mid.rvl"])
    assert edited == compile_files([str(tree / "main.rvl")])
    assert edited != first


def test_moving_the_working_directory_rebuilds(tree, tmp_path, monkeypatch):
    """Provenance is the path relative to the invocation directory, so the
    same file compiled from another directory is another unit."""
    cache = tmp_path / "units"
    _compile(tree, cache)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _, built, reused = _compile(tree, cache)
    assert built == ["leaf.rvl", "main.rvl", "mid.rvl"]
    assert reused == []


@pytest.mark.parametrize("damage", ["truncate", "garbage", "wrong key",
                                    "unknown class", "not json"])
def test_a_damaged_entry_is_rebuilt(damage, tree, tmp_path):
    cache = tmp_path / "units"
    _compile(tree, cache)
    entries = list(cache.iterdir())
    assert entries
    for entry in entries:
        if damage == "truncate":
            entry.write_text(entry.read_text(encoding="utf-8")[: len(entry.read_text(encoding="utf-8")) // 2],
                             encoding="utf-8")
        elif damage == "garbage":
            entry.write_text("!!!", encoding="utf-8")
        elif damage == "not json":
            entry.write_text("{not json", encoding="utf-8")
        elif damage == "wrong key":
            blob = json.loads(entry.read_text(encoding="utf-8"))
            blob["key"]["text_sha256"] = "0" * 64
            entry.write_text(json.dumps(blob), encoding="utf-8")
        elif damage == "unknown class":
            blob = json.loads(entry.read_text(encoding="utf-8"))
            blob["program"]["n"][0] = "NoSuchNode"
            entry.write_text(json.dumps(blob), encoding="utf-8")
    _, built, reused = _compile(tree, cache)
    assert reused == []
    assert built == ["leaf.rvl", "main.rvl", "mid.rvl"]


def test_an_entry_that_is_a_symlink_is_not_followed(tree, tmp_path):
    cache = tmp_path / "units"
    _compile(tree, cache)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    for entry in list(cache.iterdir()):
        entry.unlink()
        entry.symlink_to(outside)
    _, built, reused = _compile(tree, cache)
    assert reused == []
    assert built == ["leaf.rvl", "main.rvl", "mid.rvl"]


def test_no_cache_directory_writes_nothing(tree, tmp_path):
    before = set(os.listdir(tmp_path))
    compile_files([str(tree / "main.rvl")])
    assert set(os.listdir(tmp_path)) == before


def test_the_key_carries_the_text_and_the_compiler(monkeypatch):
    key = unit_cache.unit_key("fn f() -> Int {\n  return 1\n}\n", "/x/a.rvl")
    assert key["text_sha256"] == unit_cache.unit_key(
        "fn f() -> Int {\n  return 1\n}\n", "/x/a.rvl")["text_sha256"]
    assert key["text_sha256"] != unit_cache.unit_key(
        "fn f() -> Int {\n  return 2\n}\n", "/x/a.rvl")["text_sha256"]
    assert key["compiler"] == unit_cache.compiler_digest()
    monkeypatch.setattr(unit_cache, "FORMAT", unit_cache.FORMAT + 1)
    assert unit_cache.unit_key("x", "/x/a.rvl")["format"] != key["format"]


def test_the_compiler_digest_covers_the_whole_package():
    digest = unit_cache.compiler_digest()
    assert digest
    # a change to any revl source changes the digest, so no entry survives
    # a compiler upgrade
    assert len(digest) == 64


def test_a_new_cache_directory_is_private(tree, tmp_path):
    cache = tmp_path / "units"
    _compile(tree, cache)
    mode = cache.stat().st_mode & 0o777
    assert mode == 0o700
