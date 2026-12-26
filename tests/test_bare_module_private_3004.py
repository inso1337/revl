"""Issue #3004: a non-`pub` top-level declaration of another module is refused
on the bare-name path exactly as on the named-import path.

`use "m.rvl" { raw }` was refused with "`raw` is module-private in `m.rvl` and
cannot be imported (G1)", but a consumer that imported only `E` from `m.rvl`
could still call `raw(1)` by bare name: fn bodies resolved externs against
every extern of the merged program, and `test` / `prop test` blocks and
components against every fn and extern of it. A bare name that is another
`use`d module's private declaration now earns the G1 module-private
diagnostic; `pub` names resolve as before.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files  # noqa: E402

MODULE = (
    "pub type E = { code: Str, message: Str }\n"
    "\n"
    "extern pure fn raw(n: Int) -> Str\n"
    "  = @py { return str(n) }\n"
    "\n"
    "pub extern pure fn shown(n: Int) -> Str\n"
    "  = @py { return str(n) }\n"
    "\n"
    "fn helper(n: Int) -> Int { return n + 1 }\n"
    "\n"
    "pub fn wrap(n: Int) -> Str { return raw(helper(n)) }\n"
    "\n"
    'test "the module reaches its own privates" {\n'
    '  assert raw(helper(1)) == "2"\n'
    "}\n"
)

PRIVATE = "`raw` is module-private in `m.rvl` and cannot be imported (G1)"


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    # the diagnostic names the module relative to the working directory, as
    # the named-import path does
    monkeypatch.chdir(tmp_path)


def _compile(tmp_path, consumer: str):
    (tmp_path / "m.rvl").write_text(MODULE)
    (tmp_path / "main.rvl").write_text(consumer)
    return compile_files([str(tmp_path / "main.rvl")])


def _refusal(tmp_path, consumer: str) -> str:
    with pytest.raises(RevlError) as info:
        _compile(tmp_path, consumer)
    return str(info.value)


def test_bare_call_in_a_test_block_is_module_private(tmp_path):
    """The issue's reproduction: only `E` is imported, `raw` is called bare."""
    message = _refusal(tmp_path, (
        'use "m.rvl" { E }\n'
        "\n"
        'test "raw is reachable without pub" {\n'
        '  assert raw(1) == "1"\n'
        "}\n"
    ))
    assert PRIVATE in message, message


def test_bare_call_in_a_fn_body_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { E }\n'
        'pub fn f() -> Str { return raw(1) }\n'
    ))
    assert PRIVATE in message, message


def test_bare_call_in_a_component_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { E }\n'
        "service S {\n"
        "  fn get() -> Str\n"
        "}\n"
        "component C provides s: S {\n"
        "  provide s {\n"
        "    fn get() = raw(1)\n"
        "  }\n"
        "}\n"
    ))
    assert PRIVATE in message, message


def test_bare_private_fn_in_a_test_block_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { E }\n'
        'test "t" {\n'
        "  assert helper(1) == 2\n"
        "}\n"
    ))
    assert "`helper` is module-private in `m.rvl` and cannot be imported (G1)" \
        in message, message


def test_named_import_refusal_is_unchanged(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { raw }\n'
        'pub fn f() -> Str { return raw(1) }\n'
    ))
    assert PRIVATE in message, message


def test_unimported_pub_names_still_resolve_by_bare_name(tmp_path):
    """Control: a `pub` extern the consumer did not name in its `use` list
    still resolves by bare name from a fn body, and a `pub` fn from a test, as
    on base (a fn body never saw an un-imported `pub fn`). Only NON-`pub` declarations
    are cut off here; requiring the import for a `pub` name is a separate,
    later change (follow-up to issue #3004), once downstream modules import
    what they call."""
    ir = _compile(tmp_path, (
        'use "m.rvl" { E }\n'
        'pub fn f() -> Str { return shown(1) }\n'
        'test "t" {\n'
        '  assert shown(1) == "1"\n'
        '  assert wrap(1) == "2"\n'
        "}\n"
    ))
    assert "f" in {fn["name"] for fn in ir["functions"]}


DEFAULTED = (
    "extern pure fn seed() -> Int\n"
    "  = @py { return 7 }\n"
    "\n"
    "fn base() -> Int { return 3 }\n"
    "\n"
    "pub fn f(x: Int = seed()) -> Int { return x }\n"
    "\n"
    "pub fn g(y: Int = base()) -> Int { return y }\n"
)


def test_a_default_resolves_in_the_callees_namespace(tmp_path):
    """A default expression belongs to the callee's module: `f(x: Int =
    seed())` with `seed` a private extern of m.rvl, and `g(y: Int = base())`
    with `base` a private fn of it, are callable with the argument omitted
    from a fn body, a test and a component of another module. The caller never
    names `seed` or `base`, so nothing module-private is reached."""
    (tmp_path / "m.rvl").write_text(DEFAULTED)
    (tmp_path / "main.rvl").write_text(
        'use "m.rvl" { f, g }\n'
        "pub fn h() -> Int { return f() + g() }\n"
        'test "t" {\n'
        "  assert f() + g() == 10\n"
        "}\n"
        "service S {\n"
        "  fn get() -> Int\n"
        "}\n"
        "component C provides s: S {\n"
        "  provide s {\n"
        "    fn get() = f() + g()\n"
        "  }\n"
        "}\n")
    ir = compile_files([str(tmp_path / "main.rvl")])
    assert "h" in {fn["name"] for fn in ir["functions"]}


def test_imported_pub_symbols_stay_callable_by_bare_name(tmp_path):
    """Control: a `pub` extern and a `pub` fn named in the `use` list are
    callable bare from a fn, a test and a component, and the imported module's
    own test still reaches that module's private `raw` and `helper`."""
    ir = _compile(tmp_path, (
        'use "m.rvl" { E, shown, wrap }\n'
        'pub fn f() -> Str { return shown(1).concat(wrap(1)) }\n'
        'test "t" {\n'
        '  assert shown(1) == "1"\n'
        '  assert wrap(1) == "2"\n'
        "}\n"
        "service S {\n"
        "  fn get() -> Str\n"
        "}\n"
        "component C provides s: S {\n"
        "  provide s {\n"
        "    fn get() = wrap(1)\n"
        "  }\n"
        "}\n"
    ))
    tests = {t["name"] for t in ir["tests"]}
    assert {"t", "the module reaches its own privates"} <= tests, tests


# issue #3987: the type twin of the #3004 checks above. A module-private
# `type` was usable by its bare name from another file — the privacy pass
# checks private fns and externs by name but not private types — while
# importing it by name is refused (G1).
TYPE_MODULE = (
    "type Hidden = { n: Int }\n"
    "\n"
    "pub type E = { code: Str }\n"
    "\n"
    "pub fn make() -> Hidden { return { n: 1 } }\n"
    "\n"
    "pub fn make_e() -> E { return { code: \"x\" } }\n"
    "\n"
    'test "the module reaches its own private type" {\n'
    "  let h: Hidden = { n: 2 }\n"
    "  assert h.n == 2\n"
    "}\n"
)

TYPE_PRIVATE = "`Hidden` is module-private in `m.rvl` and cannot be imported (G1)"


def _compile_types(tmp_path, consumer: str, module: str = TYPE_MODULE):
    (tmp_path / "m.rvl").write_text(module)
    (tmp_path / "main.rvl").write_text(consumer)
    return compile_files([str(tmp_path / "main.rvl")])


def _type_refusal(tmp_path, consumer: str, module: str = TYPE_MODULE) -> str:
    with pytest.raises(RevlError) as info:
        _compile_types(tmp_path, consumer, module)
    return str(info.value)


def test_bare_private_type_in_a_let_annotation_is_module_private(tmp_path):
    """The issue's reproduction: only `make` is imported, `Hidden` is named
    bare in the annotation."""
    message = _type_refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "  assert h.n == 5\n"
        "}\n"
    ))
    assert TYPE_PRIVATE in message, message
    assert "pub type Hidden" in message, message


def test_bare_private_type_in_a_fn_signature_is_module_private(tmp_path):
    message = _type_refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "pub fn f(h: Hidden) -> Hidden { return h }\n"
    ))
    assert TYPE_PRIVATE in message, message


def test_bare_private_type_nested_in_a_generic_annotation_is_module_private(
        tmp_path):
    message = _type_refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        'test "t" {\n'
        "  let hs: List[Hidden] = []\n"
        "  assert hs == []\n"
        "}\n"
    ))
    assert TYPE_PRIVATE in message, message


def test_bare_private_type_in_a_record_field_is_module_private(tmp_path):
    message = _type_refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "type W = { h: Hidden }\n"
    ))
    assert TYPE_PRIVATE in message, message


def test_bare_private_type_in_an_alias_rhs_is_module_private(tmp_path):
    """An alias right-hand side is stored as the case NAME (`type W =
    List[Hidden]`), not in an annotation field, so it needs its own check."""
    message = _type_refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "type W = List[Hidden]\n"
    ))
    assert TYPE_PRIVATE in message, message


def test_own_private_type_in_own_signature_still_compiles(tmp_path):
    """Control: m.rvl's `pub fn make() -> Hidden` names its OWN private type,
    and a consumer that calls `make()` and lets the type be inferred never
    names it, so both compile as on base."""
    ir = _compile_types(tmp_path, (
        'use "m.rvl" { make }\n'
        'test "t" {\n'
        "  let h = make()\n"
        "  assert h.n == 1\n"
        "}\n"
    ))
    assert "t" in {t["name"] for t in ir["tests"]}


def test_pub_type_still_resolves_by_bare_name(tmp_path):
    """Control: a `pub` type resolves bare whether or not the consumer named
    it in its `use` list, exactly as a `pub` fn does (#3004)."""
    ir = _compile_types(tmp_path, (
        'use "m.rvl" { make_e }\n'
        'test "t" {\n'
        "  let e: E = { code: \"y\" }\n"
        "  assert e.code == \"y\"\n"
        "}\n"
    ))
    assert "t" in {t["name"] for t in ir["tests"]}


def test_named_import_of_a_private_type_is_still_refused(tmp_path):
    message = _type_refusal(tmp_path, (
        'use "m.rvl" { Hidden }\n'
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "}\n"
    ))
    assert TYPE_PRIVATE in message, message


def test_two_roots_share_their_private_types(tmp_path):
    """Control: two files compiled as roots are ONE composition, so a root's
    private type stays visible to the other root — the same rule a private
    `fn` lives under (#3004 keeps root declarations shared). Hiding them
    would be a change to the composition model, not this fix."""
    (tmp_path / "m.rvl").write_text(TYPE_MODULE)
    (tmp_path / "other.rvl").write_text(
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "  assert h.n == 5\n"
        "}\n")
    ir = compile_files([str(tmp_path / "other.rvl"), str(tmp_path / "m.rvl")])
    assert "t" in {t["name"] for t in ir["tests"]}


def test_generic_type_parameter_is_not_a_private_type(tmp_path):
    """Control: `type Box[T] = { v: T }` binds its own parameter; another
    module's private type of the same name must not be mistaken for it."""
    module = (
        "type T = { n: Int }\n"
        "\n"
        "pub fn make() -> Int { return 1 }\n"
    )
    ir = _compile_types(tmp_path, (
        'use "m.rvl" { make }\n'
        "type Box[T] = { v: T }\n"
        'test "t" {\n'
        "  let b: Box[Int] = { v: 3 }\n"
        "  assert b.v == 3\n"
        "}\n"
    ), module)
    assert "t" in {t["name"] for t in ir["tests"]}


def test_explicit_tparam_collision_keeps_its_own_diagnostic(tmp_path):
    """Control: an explicit `[T]` colliding with another module's private
    type was already refused as shadowing a declared type; the new check
    skips explicit parameters so that diagnostic is unchanged."""
    module = (
        "type T = { n: Int }\n"
        "\n"
        "pub fn make() -> Int { return 1 }\n"
    )
    message = _type_refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "pub fn f[T](x: T) -> T { return x }\n"
    ), module)
    assert "type parameter `T` shadows a declared type" in message, message
