"""The self-hosted unit cache (selfhost/unit_cache.rvl, wave 2 of the
self-host rewrite, #84): compiled by revl, emitted through the python backend,
executed, and cross-checked BYTE-FOR-BYTE against the reference
(src/revl/unit_cache.py, issue #3429).

Class: oracle. The reference stays until the reference wave deletes it.

What is held equal, per compile unit: the entry key, the entry file name, the
written entry record and the hit/miss decision on reading an entry back, for
the entry as written and for every damaged variant
tests/test_compiled_units_3429.py makes (truncated, garbage, not JSON, wrong
key, unknown class) plus a few the decoder must also refuse. The corpus is
the one tests/test_compiled_units_3429.py compiles (examples, stdlib, the
top-level fixtures), its three-file library, and a sample of the self-host's
own compile units. The compiler digest is held equal over the real package.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl import parser as revl_parser  # noqa: E402
from revl import unit_cache  # noqa: E402
from revl._version import version as revl_version  # noqa: E402

CORPUS = sorted([*(ROOT / "examples").glob("*.rvl"),
                 *(ROOT / "stdlib").glob("*.rvl"),
                 *(ROOT / "tests" / "fixtures").glob("*.rvl"),
                 *(ROOT / "selfhost" / name for name in
                   ("types.rvl", "lexer.rvl", "emit_codec.rvl"))])

LIBRARY = {
    "leaf.rvl": "pub fn double(n: Int) -> Int {\n  return n * 2\n}\n",
    "mid.rvl": ('use "./leaf.rvl" { double }\n\n'
                "pub fn quad(n: Int) -> Int {\n  return double(double(n))\n}\n"),
    "main.rvl": ('use "./mid.rvl" { quad }\n\n'
                 "fn sixteen() -> Int {\n  return quad(4)\n}\n"),
}


@pytest.fixture(scope="module")
def emitted() -> dict:
    ir = compile_files([str(ROOT / "selfhost" / "unit_cache.rvl")])
    spec = importlib.util.spec_from_file_location(
        "unit_cache_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime_dir = str(ROOT / "backends" / "python")
    added = runtime_dir not in sys.path
    if added:
        sys.path.insert(0, runtime_dir)
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_unit_cache.py", "exec"), namespace)
    finally:
        if added:
            sys.path.remove(runtime_dir)
    return namespace


CLASSES = {name: sorted(fields) for name, fields in unit_cache._REQUIRED.items()}
FROZEN = sorted(name for name, cls in unit_cache._NODE_CLASSES.items()
                if cls.__hash__ is not None)


def _damaged(blob: str) -> dict[str, str]:
    """Every damage tests/test_compiled_units_3429.py applies, and more."""
    entry = json.loads(blob)
    out = {"as written": blob, "truncate": blob[: len(blob) // 2],
           "garbage": "!!!", "not json": "{not json", "empty": ""}

    def edit(name, change):
        copy = json.loads(blob)
        change(copy)
        out[name] = json.dumps(copy)

    edit("wrong key", lambda e: e["key"].__setitem__("text_sha256", "0" * 64))
    edit("unknown class", lambda e: e["program"]["n"].__setitem__(0, "NoSuchNode"))
    edit("format as float", lambda e: e["key"].__setitem__("format", 1.0))
    edit("format as true", lambda e: e["key"].__setitem__("format", True))
    edit("extra key member", lambda e: e["key"].__setitem__("x", 1))
    edit("no program", lambda e: e.pop("program"))
    edit("not a program", lambda e: e.__setitem__("program", [1, 2]))
    edit("lacks a field", lambda e: e["program"]["n"][1].pop("filename"))
    edit("identity table set", lambda e: e["program"]["n"][1].__setitem__(
        "decl_files", {"d": [["a", 1]]}))
    edit("bad reference", lambda e: e["program"]["n"][1].__setitem__(
        "decl_files", {"r": 99999999}))
    edit("bool reference", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"r": True}))
    edit("two tags", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"t": [], "f": []}))
    edit("unknown tag", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"q": []}))
    edit("unhashable member", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"f": [[1]]}))
    edit("unhashable key", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"d": [[{"s": []}, 1]]}))
    edit("hashable tuple key", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"d": [[{"t": [1, "a"]}, 1]]}))
    edit("node member", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"f": [json.loads(json.dumps(e["program"]))]}))
    edit("bad pair", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"d": [[1]]}))
    # record_provenance runs on every decoded program; a raise there is a miss
    edit("decl_files null", lambda e: e["program"]["n"][1].__setitem__("decl_files", None))
    edit("decl_files list", lambda e: e["program"]["n"][1].__setitem__("decl_files", []))
    edit("components int", lambda e: e["program"]["n"][1].__setitem__("components", 5))
    edit("components of int", lambda e: e["program"]["n"][1].__setitem__("components", [1]))
    edit("fn_decls of str", lambda e: e["program"]["n"][1].__setitem__("fn_decls", ["x"]))
    # a frozen node whose field does not hash, met again by reference in a
    # frozenset: the Program is object 0, `filename` (its first attribute)
    # the list numbered 1, the node 2
    assert next(iter(entry["program"]["n"][1])) == "filename"
    derivation = {"n": ["Derivation", {"kind": "a", "source": "b", "line": [1]}]}
    edit("frozen node by reference", lambda e: e["program"]["n"][1].__setitem__(
        "filename", [derivation, {"f": [{"r": 2}]}]))
    edit("frozen node inline", lambda e: e["program"]["n"][1].__setitem__(
        "filename", {"f": [derivation]}))
    del entry
    return out


def _reference_hit(tmp_path: Path, text: str, key: dict) -> bool:
    entry = tmp_path / "entry.json"
    entry.write_text(text, encoding="utf-8")
    return unit_cache._read_entry(str(entry), key) is not None


def _check_unit(emitted, tmp_path, text: str, abs_path: str) -> None:
    key = unit_cache.unit_key(text, abs_path)
    got = emitted["unit_key"](text, abs_path, unit_cache.compiler_digest(), os.getcwd())
    assert dict(got) == key
    assert emitted["unit_key_json"](got) == json.dumps(key, sort_keys=True)
    assert emitted["entry_name"](got) == unit_cache._entry_name(key)
    try:
        program = revl_parser.Parser(text, abs_path).parse()
        encoded = unit_cache._Encoder().value(program)
    except Exception:  # noqa: BLE001 - the reference writes nothing
        return
    blob = json.dumps({"key": key, "program": encoded}, separators=(",", ":"))
    assert emitted["entry_record"](got, json.loads(blob)["program"]) == blob
    for name, variant in _damaged(blob).items():
        want = _reference_hit(tmp_path, variant, key)
        size = len(variant.encode("utf-8"))
        assert emitted["entry_hit"](variant, size, got, CLASSES, FROZEN) == want, name


@pytest.mark.parametrize("unit", CORPUS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_unit_key_record_and_decision_match(emitted, tmp_path, monkeypatch, unit):
    monkeypatch.chdir(ROOT)
    _check_unit(emitted, tmp_path, unit.read_text(encoding="utf-8"), str(unit.resolve()))


@pytest.mark.parametrize("name", sorted(LIBRARY))
def test_the_library_units_match_from_another_directory(emitted, tmp_path, monkeypatch, name):
    source = tmp_path / "src" / "ünï"
    source.mkdir(parents=True)
    path = source / name
    path.write_text(LIBRARY[name], encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _check_unit(emitted, tmp_path, LIBRARY[name], str(path))


def test_a_written_entry_is_a_hit(emitted, tmp_path, monkeypatch):
    """The decision is not vacuous: an entry as written is read back."""
    monkeypatch.chdir(ROOT)
    unit = ROOT / "examples" / sorted(p.name for p in (ROOT / "examples").glob("*.rvl"))[0]
    text = unit.read_text(encoding="utf-8")
    key = unit_cache.unit_key(text, str(unit))
    got = emitted["unit_key"](text, str(unit), unit_cache.compiler_digest(), os.getcwd())
    program = revl_parser.Parser(text, str(unit)).parse()
    blob = json.dumps({"key": key, "program": unit_cache._Encoder().value(program)},
                      separators=(",", ":"))
    assert _reference_hit(tmp_path, blob, key)
    assert emitted["entry_hit"](blob, len(blob.encode()), got, CLASSES, FROZEN)
    too_big = unit_cache.MAX_ENTRY_BYTES + 1
    assert not emitted["entry_hit"](blob, too_big, got, CLASSES, FROZEN)


def test_a_nesting_past_the_depth_cap_is_a_port_only_miss(emitted, tmp_path, monkeypatch):
    """Past the port's depth cap the decision is a miss (the unit is rebuilt)
    where the reference, under its raised recursion limit, reads it back. A
    miss costs a parse; a hit would risk a stale unit, so the port never
    answers one it cannot vouch for."""
    monkeypatch.chdir(ROOT)
    unit = ROOT / "examples" / sorted(p.name for p in (ROOT / "examples").glob("*.rvl"))[0]
    text = unit.read_text(encoding="utf-8")
    key = unit_cache.unit_key(text, str(unit))
    got = emitted["unit_key"](text, str(unit), unit_cache.compiler_digest(), os.getcwd())
    program = unit_cache._Encoder().value(revl_parser.Parser(text, str(unit)).parse())
    program["n"][1]["filename"] = "<deep>"  # spliced below: 3.11's json.dumps recurses
    blob = json.dumps({"key": key, "program": program}, separators=(",", ":"))
    assert blob.count('"<deep>"') == 1
    blob = blob.replace('"<deep>"', "[" * 2000 + "1" + "]" * 2000)
    assert _reference_hit(tmp_path, blob, key)
    assert emitted["entry_hit"](blob, len(blob.encode()), got, CLASSES, FROZEN) is False


def test_a_long_chain_is_written_and_reused(tmp_path):
    text = "fn main() -> Int {\n  return " + " + ".join(["1"] * 400) + "\n}\n"
    cache = unit_cache.UnitCache(str(tmp_path / "cache"))
    for _ in range(2):
        cache.parse(text, str(tmp_path / "a.rvl"))
    assert (len(cache.built), len(cache.reused)) == (1, 1)


def test_a_very_deep_corrupt_entry_is_a_miss_not_a_crash(tmp_path):
    entry = tmp_path / "entry.json"
    entry.write_text('{"a":' * 1_000_000 + "1" + "}" * 1_000_000, encoding="utf-8")
    # 3.12 bounds json's recursion itself, and only for stacks above 1 MB
    stack = 512 * 1024 if sys.version_info < (3, 12) else 0
    code = ("import sys, threading; from revl import unit_cache; out = []; "
            f"threading.stack_size({stack}); t = threading.Thread(target=lambda: "
            "out.append(unit_cache._read_entry(sys.argv[1], {}))); "
            "t.start(); t.join(); sys.exit(out != [None])")
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    assert subprocess.run([sys.executable, "-c", code, str(entry)], env=env).returncode == 0


def test_the_compiler_digest_matches_over_the_package(emitted):
    files = []
    for path in unit_cache._package_sources():
        with open(path, "rb") as handle:
            files.append({"path": path, "text": handle.read().decode("utf-8")})
    got = emitted["compiler_digest"](revl_version(), sys.version, unit_cache._PACKAGE_DIR,
                                     files, os.getcwd())
    assert got == unit_cache.compiler_digest()


@pytest.mark.parametrize("text", ["", "plain", 'q"b\\s', "tab\tnl\ncr\rbs\bff\f",
                                  "\x00\x1f\x7f", "é€", "\U0001F600", "\u2028"])
def test_the_json_string_spelling_matches(emitted, text):
    assert emitted["json_quote"](text) == json.dumps(text)


@pytest.mark.parametrize("path,start", [
    ("/a/b/c", "/a"), ("/a/b", "/a/b"), ("/a/x", "/a/b/c"), ("/", "/a/b"),
    ("/a//b/./c/../d", "/a"), ("rel/x", "/w"), ("../up", "/w/v"), ("/a", "rel"),
    ("//net/x", "/a"),
])
def test_the_relative_path_matches(emitted, path, start):
    assert emitted["rel_path"](path, start, "/w/v") == os.path.relpath(
        os.path.join("/w/v", path) if not path.startswith("/") else path,
        os.path.join("/w/v", start) if not start.startswith("/") else start)
