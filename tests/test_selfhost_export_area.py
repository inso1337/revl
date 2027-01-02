"""selfhost/export_area.rvl against src/revl/export_area.py and
src/revl/operator_text.py (issue #84, wave 2).

The self-host file is compiled by the reference, emitted through the python
backend and run; every function it ports is asked the same question as the
reference and must answer byte-equal. Inputs: the path spellings the existing
tests of the two modules use (export directories in canonical, upper and mixed
case, `..` and `.` parts, relative names, `<...>` placeholders, NFD names), the
repository's own file paths, and the declarations of the repository's `.rvl`
corpus parsed by the reference parser.

The reference folds case with NFC and `str.casefold`, which needs Unicode
tables the self-host lacks (#4083); `test_non_ascii_part_never_folds_to_export_part`
pins why `under_export_dir` is exact without them.
"""

from __future__ import annotations

import dataclasses
import os
import posixpath
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import export_area as ref  # noqa: E402
from revl import operator_text as opref  # noqa: E402
from revl.parser import Program  # noqa: E402

import test_selfhost_compile as compile_oracle  # noqa: E402


@pytest.fixture(scope="module")
def native() -> dict:
    return compile_oracle._exec_selfhost("selfhost/export_area.rvl")


CWD = "/work/proj"

PATHS = [
    "", ".", "..", "/", "//", "///", "a", "a/", "/a/b/", "a//b", "./a", "../a",
    "/../a", "//a/../b/./c//", "a/../../b", "../../x/.revl/export/y.rvl",
    ".revl/export/x.rvl", "/tmp/p/.revl/export/x.rvl", "/tmp/p/.revl/export",
    "/tmp/p/.revl/exported/x.rvl", "/tmp/p/.revl/x/export/y.rvl",
    "/tmp/p/.REVL/Export/x.rvl", "/tmp/p/.REVL/EXPORT/ops.rvl",
    "/tmp/p/.Revl/eXport/sub/deep.rvl", "/tmp/p/revl/export/x.rvl",
    "/tmp/p/.revl/export/../x.rvl", "/tmp/p/.revl/export/./x.rvl",
    "/tmp/p/.revl/../.revl/export/x.rvl", "/tmp/p/x/.revl/export/../../y.rvl",
    os.path.join("..", "..", ".REVL", "Export", "Manifest.json"),
    "/tmp/p/.revl/export/" + unicodedata.normalize("NFD", "p\u00f3licy.rvl"),
    "/tmp/p/.revl/export/p\u00f3licy.rvl", "/tmp/p/.r\u00e9vl/export/x.rvl",
    "/tmp/p/.revl/\u212aexport/x.rvl", "/tmp/p/.revl/expor\ufb05/x.rvl",
    "<stdin>", "/tmp/<memory>", "/tmp/p/.revl/export/<draft>", "dir/<x>/y.rvl",
    "/tmp/p/operator.rvl", "/tmp/p/.revl/export/sub/main.rvl",
]


def _corpus_paths() -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files"], check=True,
                         capture_output=True, text=True).stdout.split("\n")
    files = [line for line in out if line][::7]
    return files + [str(ROOT / f) for f in files[::5]]


ALL_PATHS = PATHS + _corpus_paths()


class TestExportAreaOracle:
    def test_constants(self, native):
        assert native["export_dir"]() == ref.EXPORT_DIR
        assert native["profiled_line"]() == ref.PROFILED_LINE
        assert native["profiled_flag"]() == ref.PROFILED_FLAG
        assert native["profiled_copy"]() == ref.PROFILED_COPY
        assert native["trusted_line"]() == ref.TRUSTED_LINE

    @pytest.mark.parametrize("offer", [True, False])
    def test_profiled_note(self, native, offer):
        rule = ref.CliRule(offer_flag=offer)
        assert native["profiled_note"](offer) == rule._profiled_line()

    def test_under_export_dir(self, native):
        diffs = [p for p in ALL_PATHS
                 if native["under_export_dir"](p) != ref.under_export_dir(p)]
        assert diffs == []

    def test_normpath_abspath_named(self, native, monkeypatch):
        monkeypatch.setattr(ref.os, "getcwd", lambda: CWD)
        diffs = []
        for p in ALL_PATHS:
            if native["normpath"](p) != posixpath.normpath(p):
                diffs.append(("normpath", p))
            if native["abspath"](p, CWD) != posixpath.abspath(p):
                diffs.append(("abspath", p))
            if native["named_in_export_area"](p, CWD) != ref.named_in_export_area(p):
                diffs.append(("named", p))
        assert diffs == []

    def test_basename_placeholder(self, native):
        diffs = [p for p in ALL_PATHS
                 if native["basename"](p) != posixpath.basename(p)
                 or native["is_placeholder"](p)
                 != posixpath.basename(p).startswith("<")]
        assert diffs == []

    def test_fold_ascii(self, native):
        ascii_paths = [p for p in ALL_PATHS if p.isascii()]
        assert [native["fold_ascii"](p) for p in ascii_paths] == [
            ref.fold(p) for p in ascii_paths]
        assert [native["is_ascii"](p) for p in ALL_PATHS] == [
            p.isascii() for p in ALL_PATHS]

    def test_non_ascii_part_never_folds_to_export_part(self):
        # A part with a non-ASCII character can fold to `.revl` or `export`
        # only if some non-ASCII character folds to ASCII text that is a
        # substring of one of them; none does, so `under_export_dir` needs no
        # Unicode tables. This pins the property against the running Python.
        hits = []
        for cp in range(0x80, 0x110000):
            if 0xD800 <= cp <= 0xDFFF:
                continue
            folded = ref.fold(chr(cp))
            if folded.isascii() and (folded in ".revl" or folded in "export"):
                hits.append(hex(cp))
        assert hits == []

    @pytest.mark.parametrize("paths,said", [
        ([], []), (["/b", "/a", "/b"], []), (["/b", "/a"], ["/a"]),
        (["/a"], ["/a"]), (["/x/.revl/export/z.rvl", "/x/.revl/export/a.rvl"], []),
    ])
    def test_say(self, native, paths, said, capsys):
        for template in (ref.TRUSTED_LINE, ref.PROFILED_LINE + ref.PROFILED_FLAG):
            rule = ref.CliRule()
            rule._said = set(said)
            rule._say(paths, template)
            printed = capsys.readouterr().err
            fresh = native["fresh_paths"](paths, said)
            line = native["say_line"](template, fresh)
            assert (line + "\n" if line else "") == printed

    def test_profile_choice(self, native):
        @dataclasses.dataclass
        class Prof:
            untrusted: bool

        for exported in (True, False):
            for prof in (None, Prof(False), Prof(True)):
                want = ref._profile_exported({"p": prof}, "AUTHOR",
                                             lambda _p: exported)["p"] == "AUTHOR"
                has = prof is not None
                untrusted = bool(prof and prof.untrusted)
                assert native["moves_to_author"](exported, has, untrusted) == want
                assert native["rule_applies"](has, untrusted) == \
                    ref.CliRule().applies(prof)


def _annotations() -> list[str]:
    import revl.parser as parser_mod  # noqa: PLC0415

    out = set()
    for obj in vars(parser_mod).values():
        if dataclasses.is_dataclass(obj) and isinstance(obj, type):
            out.update(str(f.type) for f in dataclasses.fields(obj))
    out.update(["tuple[str, int]", "tuple[str,int]", "tuple[str ,\tint]",
                "list[tuple[str, int]] | None", "tuple[int]", "tuple[, int]",
                "tuple[str, int ]", "tuple[str, Int]", "tuple[a, tuple[b, int]]",
                "tuple[str, list[int]]", "xtuple[s, int]", "tuple[s,  int]x"])
    return sorted(out)


def _corpus_programs():
    sources = sorted((ROOT / "examples").rglob("*.rvl"))[:40]
    programs = []
    for path in sources:
        text = path.read_text(encoding="utf-8")
        program = opref._parse(text, path.name)
        if program is not None:
            programs.append((path, text, program))
    return programs


class TestOperatorTextOracle:
    def test_position_field_and_decl_lists(self, native):
        names = [f.name for f in dataclasses.fields(Program)]
        names += ["line", "end_line", "lines", "line_no", "start_line_x"]
        for name in names:
            assert native["position_field"](name) == opref._position_field(name)
        for f in dataclasses.fields(Program):
            assert native["is_decl_list"](f.name) == (f.name in opref._DECL_LISTS)

    def test_line_tuple(self, native):
        diffs = [a for a in _annotations()
                 if native["line_tuple"](a) != bool(opref._LINE_TUPLE.search(a))]
        assert diffs == []

    def test_trusted_indices_on_corpus(self, native):
        programs = _corpus_programs()
        assert len(programs) >= 10
        checked = 0
        for i, (path, text, agent) in enumerate(programs):
            # against itself, against its neighbour, and against itself with
            # its declarations doubled and its first line moved down
            others = [text, programs[(i + 1) % len(programs)][1], text + "\n" + text]
            for operator_text in others:
                want = opref.trusted_indices(text, operator_text, path.name)
                operator = opref._parse(operator_text, path.name)
                if operator is None:
                    assert want == {}
                    continue
                for name in opref._DECL_LISTS:
                    keys_a = [repr(opref.shape(x)) for x in getattr(agent, name)]
                    keys_o = [repr(opref.shape(x)) for x in getattr(operator, name)]
                    got = native["trusted_matches"](keys_a, keys_o)
                    assert frozenset(got) == want[name], (path, name)
                    assert got == sorted(got)
                    kept = native["delta_indices"](len(keys_a), got)
                    delta = opref.delta_program(agent, want)
                    assert [getattr(agent, name)[k] for k in kept] == \
                        getattr(delta, name)
                    checked += 1
        assert checked > 0

    def test_trusted_matches_multiset(self, native):
        cases = [([], []), (["a"], []), ([], ["a"]), (["a", "a"], ["a"]),
                 (["a", "b", "a"], ["a", "a", "c"]), (["x", "y"], ["y", "x"])]
        for agent, operator in cases:
            available = {}
            for k in operator:
                available[k] = available.get(k, 0) + 1
            want = []
            for index, k in enumerate(agent):
                if available.get(k, 0) > 0:
                    available[k] -= 1
                    want.append(index)
            assert native["trusted_matches"](agent, operator) == want
