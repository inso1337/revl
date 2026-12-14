"""issue #3455: per-name import aliasing, `use "m.rvl" { Header as HttpHeader }`.

Two imported modules that export the same type name could not be used
together: the alias form was a parse error ("expected ident, found 'as'") and
the bare form refused as a duplicate. With an alias on at least one of them,
both bind: the aliased import's declaration is renamed to the alias in the
merged namespace (the module-privacy pass's rename machinery), so the importer
refers to it by the alias and the unaliased import keeps the bare name. With
no alias the duplicate refusal is unchanged.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.parser import Parser  # noqa: E402

A_RVL = (
    "pub type Header = { name: Str, value: Str }\n"
    "pub fn make() -> Header { return { name: \"x\", value: \"y\" } }\n"
)
B_RVL = (
    "pub type Header = { len: Int }\n"
    "pub fn size() -> Header { return { len: 1 } }\n"
)


def _compile(tmp_path, monkeypatch, main: str, extra: dict[str, str] | None = None):
    monkeypatch.chdir(tmp_path)
    files = {"a.rvl": A_RVL, "b.rvl": B_RVL, "main.rvl": main}
    files.update(extra or {})
    for name, body in files.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    return compile_files(["main.rvl"])


def _refusal(tmp_path, monkeypatch, main: str,
             extra: dict[str, str] | None = None) -> str:
    with pytest.raises(RevlError) as err:
        _compile(tmp_path, monkeypatch, main, extra)
    return str(err.value)


def test_alias_syntax_parses_into_names_and_aliases():
    program = Parser(
        'use "./a.rvl" { Header as HttpHeader, size }\n', "t.rvl").parse()
    use = program.uses[0]
    assert use.names == ["Header", "size"]
    assert use.aliases == {"Header": "HttpHeader"}


def test_two_same_named_types_import_when_one_is_aliased(tmp_path, monkeypatch):
    _compile(tmp_path, monkeypatch, (
        'use "./a.rvl" { Header, make }\n'
        'use "./b.rvl" { Header as HttpHeader, size }\n'
        "pub fn f() -> Int {\n"
        "  let h: Header = make()\n"
        "  let g: HttpHeader = size()\n"
        "  return h.name.length() + g.len\n"
        "}\n"
    ))


def test_both_imports_aliased(tmp_path, monkeypatch):
    _compile(tmp_path, monkeypatch, (
        'use "./a.rvl" { Header as AHeader, make }\n'
        'use "./b.rvl" { Header as BHeader, size }\n'
        "pub fn f() -> Int {\n"
        "  let h: AHeader = make()\n"
        "  let g: BHeader = size()\n"
        "  return h.name.length() + g.len\n"
        "}\n"
    ))


def test_alias_binds_in_a_signature(tmp_path, monkeypatch):
    _compile(tmp_path, monkeypatch, (
        'use "./a.rvl" { Header as HttpHeader }\n'
        "pub fn value_of(h: HttpHeader) -> Str { return h.value }\n"
    ))


def test_duplicate_refusal_stays_without_alias(tmp_path, monkeypatch):
    message = _refusal(tmp_path, monkeypatch, (
        'use "./a.rvl" { Header }\n'
        'use "./b.rvl" { Header }\n'
        "pub fn f() -> Int { return 1 }\n"
    ))
    # issue #3831: the file that imports both is the one refused, and told how
    assert message.endswith(
        "main.rvl:2: `Header` is imported from ./a.rvl on line 1 and from "
        "./b.rvl on line 2; give one of them another name in its `use` list: "
        "`Header as OtherHeader`"), message


def test_duplicate_alias_in_one_use_list_refused(tmp_path, monkeypatch):
    message = _refusal(tmp_path, monkeypatch, (
        'use "./a.rvl" { make as X, Header as X }\n'
        "pub fn f() -> Int { return 1 }\n"
    ))
    assert "`X` is bound twice in this `use` list" in message, message


def test_alias_of_module_private_name_keeps_g1(tmp_path, monkeypatch):
    message = _refusal(tmp_path, monkeypatch, (
        'use "./a.rvl" { helper as H }\n'
        "pub fn f() -> Int { return 1 }\n"
    ), extra={"a.rvl": A_RVL + "fn helper() -> Int { return 2 }\n"})
    assert "`helper` is module-private in `a.rvl` and cannot be imported (G1)" in message, message


def test_service_import_cannot_be_aliased(tmp_path, monkeypatch):
    message = _refusal(tmp_path, monkeypatch, (
        'use "./s.rvl" { Store as Db }\n'
        "pub fn f() -> Int { return 1 }\n"
    ), extra={"s.rvl": "service Store { fn put(k: Str) }\n"})
    assert "a service import cannot be aliased" in message, message


def test_alias_colliding_with_a_local_type_is_a_duplicate(tmp_path, monkeypatch):
    # issue #3831: the alias is this file's word and renames no declaration,
    # so the clash is reported in this file, where both are written
    message = _refusal(tmp_path, monkeypatch, (
        'use "./b.rvl" { Header as HttpHeader }\n'
        "pub type HttpHeader = { z: Int }\n"
        "pub fn f() -> Int { return 1 }\n"
    ))
    assert ("`HttpHeader` is imported from ./b.rvl on line 1 and declared on "
            "line 2; rename one of them") in message, message
