"""Issue #3395: `compile_source(..., closed_world=True)`.

`compile_source` reads nothing from the disk when it is bare. With `manifest=`
or `modules=` a `use` the in-memory sources do not answer is resolved from the
disk (beside the source's path, then the search path and the stdlib).
`closed_world=True` makes the in-memory sources the whole world: such a `use`
is refused with the bare call's message and nothing is read, whichever
directory or search-path entry the `use` names.
"""

from __future__ import annotations

import builtins

import pytest

from revl import compile_files, compile_source
from revl.errors import RevlError

STDLIB_USE = 'use "stdlib/shell.rvl" { sh }\nfn one() -> Int { return 1 }\n'
OTHER = {"x.rvl": "pub fn two() -> Int { return 2 }"}
BARE_LINE = "`use` declarations need `modules=` (in-memory sources) or " \
            "compile_files with a real source path"

RUNNING = """\
service Echo { fn ping() -> Int }
component Old provides e: Echo { provide e { fn ping() = 1 } }
"""


def _refusal(text, filename="game.rvl", **how) -> tuple[str, dict]:
    seen: dict = {}
    with pytest.raises(RevlError) as err:
        compile_source(text, filename, report=seen, **how)
    return str(err.value), seen


def test_default_still_reads_the_disk_for_an_unanswered_use():
    seen: dict = {}
    compile_source(STDLIB_USE, "game.rvl", modules=OTHER, report=seen)
    assert any(p.endswith("stdlib/shell.rvl") for p in seen["disk_reads"])


def test_modules_closed_world_refuses_with_the_bare_message():
    bare, _ = _refusal(STDLIB_USE)
    closed, seen = _refusal(STDLIB_USE, modules=OTHER, closed_world=True)
    assert BARE_LINE in bare and BARE_LINE in closed
    assert not seen.get("disk_reads")


def test_manifest_closed_world_refuses_and_reads_nothing():
    running = compile_source(RUNNING, "run.rvl")
    seen: dict = {}
    with pytest.raises(RevlError) as err:
        compile_source(STDLIB_USE, "game.rvl", manifest=running,
                       closed_world=True, report=seen)
    assert BARE_LINE in str(err.value)
    assert not seen.get("disk_reads")
    # the same text without the flag reads the stdlib from the disk
    again: dict = {}
    compile_source(STDLIB_USE, "game.rvl", manifest=running, report=again)
    assert again["disk_reads"]


def test_a_use_the_sources_answer_still_compiles_without_a_disk_read():
    text = 'use "x.rvl" { two }\nfn one() -> Int { return two() }\n'
    seen: dict = {}
    doc = compile_source(text, "game.rvl", modules=OTHER, closed_world=True,
                         report=seen)
    assert doc is not None
    assert not seen["disk_reads"]


def test_manifest_closed_world_compiles_a_text_without_a_use():
    running = compile_source(RUNNING, "run.rvl")
    new = RUNNING.replace("return 1", "return 2")
    seen: dict = {}
    doc = compile_source(new, "run.rvl", manifest=running, closed_world=True,
                         report=seen)
    assert [c["name"] for c in doc["components"]] == ["Old"]
    assert not seen["disk_reads"]


def test_a_relative_use_beside_the_key_is_not_read_from_disk(tmp_path):
    # a real file beside the caller-named key would answer the `use` by default
    (tmp_path / "x.rvl").write_text("pub fn two() -> Int { return 2 }\n")
    text = 'use "x.rvl" { two }\nfn one() -> Int { return two() }\n'
    path = str(tmp_path / "game.rvl")
    seen: dict = {}
    compile_source(text, path, modules={"y.rvl": "pub fn z() -> Int { return 3 }"},
                   report=seen)
    assert seen["disk_reads"]
    shut: dict = {}
    with pytest.raises(RevlError) as err:
        compile_source(text, path, modules={"y.rvl": "pub fn z() -> Int { return 3 }"},
                       closed_world=True, report=shut)
    assert BARE_LINE in str(err.value)
    assert not shut.get("disk_reads")


def test_no_module_file_is_opened(monkeypatch):
    opened: list[str] = []
    real = builtins.open

    def spy(file, *args, **kwargs):
        if str(file).endswith(".rvl"):
            opened.append(str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    with pytest.raises(RevlError):
        compile_source(STDLIB_USE, "game.rvl", modules=OTHER, closed_world=True)
    assert opened == []


def test_compile_files_closed_world_refuses_a_root_outside_the_sources(tmp_path):
    root = tmp_path / "a.rvl"
    root.write_text("fn one() -> Int { return 1 }\n")
    with pytest.raises(RevlError, match="not among the in-memory sources"):
        compile_files([str(root)], sources={str(tmp_path / "b.rvl"): ""},
                      closed_world=True)


def test_compile_files_closed_world_refuses_an_unanswered_use(tmp_path):
    root = str(tmp_path / "a.rvl")
    seen: dict = {}
    with pytest.raises(RevlError) as err:
        compile_files([root], sources={root: STDLIB_USE}, closed_world=True,
                      report=seen)
    assert BARE_LINE in str(err.value)
    assert not seen.get("disk_reads")


def test_an_import_path_entry_is_not_read(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "x.rvl").write_text("pub fn two() -> Int { return 2 }\n")
    monkeypatch.setenv("REVL_IMPORT_PATH", str(lib))
    text = 'use "x.rvl" { two }\nfn one() -> Int { return two() }\n'
    other = str(tmp_path / "elsewhere" / "game.rvl")
    seen: dict = {}
    compile_source(text, other, modules={"y.rvl": "pub fn z() -> Int { return 3 }"},
                   report=seen)
    assert seen["disk_reads"]
    with pytest.raises(RevlError) as err:
        compile_source(text, other,
                       modules={"y.rvl": "pub fn z() -> Int { return 3 }"},
                       closed_world=True)
    assert BARE_LINE in str(err.value)


def test_an_unanswered_use_inside_a_supplied_module_is_refused():
    text = 'use "x.rvl" { two }\nfn one() -> Int { return two() }\n'
    modules = {"x.rvl": 'use "stdlib/shell.rvl" { sh }\n'
                        "pub fn two() -> Int { return 2 }\n"}
    seen: dict = {}
    with pytest.raises(RevlError) as err:
        compile_source(text, "game.rvl", modules=modules, closed_world=True,
                       report=seen)
    assert BARE_LINE in str(err.value)
    assert "x.rvl" in str(err.value)
    assert not seen.get("disk_reads")


def test_a_supplied_stdlib_spelling_answers_the_use():
    text = 'use "stdlib/tiny.rvl" { one }\nfn two() -> Int { return one() }\n'
    seen: dict = {}
    compile_source(text, "game.rvl",
                   modules={"stdlib/tiny.rvl": "pub fn one() -> Int { return 1 }"},
                   closed_world=True, report=seen)
    assert not seen["disk_reads"]
