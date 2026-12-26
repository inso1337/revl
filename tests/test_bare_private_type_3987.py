"""Issue #3987: a non-`pub` TYPE of another module is refused on the bare-name
path exactly as on the named-import path, in every written annotation.

`use "m.rvl" { Hidden }` was already refused with "`Hidden` is module-private
in `m.rvl` and cannot be imported (G1)", and a non-`pub` fn/extern named bare
is refused the same way (issue #3004) — but the merged program flattened every
included module's type declarations into one table keyed by bare name, so a
consumer that imported only a fn could still write `let h: Hidden = { ... }`
against the module's private `Hidden`, in a `let` binding, a fn signature, a
record field, a service method, an extern, a component config, or any nested
generic argument. A bare type name that is another `use`d module's private
declaration now earns the G1 module-private diagnostic; `pub` names, a
module's own declarations, and the roots' shared privates resolve as before.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files  # noqa: E402

MODULE = (
    "type Hidden = { n: Int }\n"
    "\n"
    "pub type Pub = { n: Int }\n"
    "\n"
    "pub fn make() -> Int {\n"
    "  return 1\n"
    "}\n"
    "\n"
    "pub fn own() -> Int {\n"
    "  let h: Hidden = { n: 5 }\n"
    "  return h.n\n"
    "}\n"
)

PRIVATE = "`Hidden` is module-private in `m.rvl` and cannot be imported (G1)"


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    # the diagnostic names the module relative to the working directory, as
    # the named-import path does
    monkeypatch.chdir(tmp_path)


def _compile(tmp_path, consumer: str, module: str = MODULE):
    (tmp_path / "m.rvl").write_text(module)
    (tmp_path / "main.rvl").write_text(consumer)
    return compile_files([str(tmp_path / "main.rvl")])


def _refusal(tmp_path, consumer: str, module: str = MODULE) -> str:
    with pytest.raises(RevlError) as info:
        _compile(tmp_path, consumer, module)
    return str(info.value)


def test_let_annotation_in_a_test_block_is_module_private(tmp_path):
    """The issue's reproduction, verbatim: only `make` is imported, the test
    block annotates its binding with the module's private `Hidden`."""
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "\n"
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "  assert h.n == 5\n"
        "}\n"
    ))
    assert PRIVATE in message, message
    assert "pub type Hidden" in message, message


def test_fn_param_annotation_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "pub fn f(h: Hidden) -> Int { return 1 }\n"
    ))
    assert PRIVATE in message, message


def test_fn_return_annotation_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "pub fn f() -> Hidden { return { n: 1 } }\n"
    ))
    assert PRIVATE in message, message


def test_nested_generic_argument_is_module_private(tmp_path):
    """The private name one level down: `List[Hidden]` names it as surely as
    a bare `Hidden` does."""
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "pub fn f(xs: List[Hidden]) -> Int { return 1 }\n"
    ))
    assert PRIVATE in message, message


def test_record_field_annotation_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "type Wrap = { h: Hidden }\n"
        "pub fn f() -> Int { return 1 }\n"
    ))
    assert PRIVATE in message, message


def test_variant_case_payload_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "type W =\n"
        "    Has(Hidden)\n"
        "  | None\n"
        "pub fn f() -> Int { return 1 }\n"
    ))
    assert PRIVATE in message, message


def test_service_method_signature_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "service S {\n"
        "  fn get(h: Hidden) -> Int\n"
        "}\n"
        "pub fn f() -> Int { return 1 }\n"
    ))
    assert PRIVATE in message, message


def test_extern_signature_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "extern pure fn f(h: Hidden) -> Int\n"
        "  = @py { return 1 }\n"
    ))
    assert PRIVATE in message, message


def test_component_config_field_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "service S {\n"
        "  fn get() -> Int\n"
        "}\n"
        "component C provides s: S {\n"
        "  config { h: Hidden }\n"
        "  provide s {\n"
        "    fn get() = 1\n"
        "  }\n"
        "}\n"
    ))
    assert PRIVATE in message, message


def test_provide_method_annotation_is_module_private(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "service S {\n"
        "  fn get(h: Int) -> Int\n"
        "}\n"
        "component C provides s: S {\n"
        "  provide s {\n"
        "    fn get(h: Hidden) = 1\n"
        "  }\n"
        "}\n"
    ))
    assert PRIVATE in message, message


def test_event_type_named_in_an_annotation_is_module_private(tmp_path):
    """An `event` declaration's record half is a sibling private TypeDecl, so
    the event type is covered by the same rule."""
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        'test "t" {\n'
        '  let p: Placed = { id: "a" }\n'
        "  assert p.id == \"a\"\n"
        "}\n"
    ), module=(
        "event Placed(key: id) { id: Str }\n"
        "\n"
        "pub fn make() -> Int { return 1 }\n"
    ))
    assert "`Placed` is module-private in `m.rvl` and cannot be imported (G1)" \
        in message, message


def test_used_module_naming_another_used_modules_private_type(tmp_path):
    """The leak is not only root-to-used: a `use`d module that names a second
    `use`d module's private type in its own signature is refused too, and the
    diagnostic names the file that wrote the annotation."""
    (tmp_path / "b.rvl").write_text(
        "type Hidden = { n: Int }\n"
        "\n"
        "pub fn g() -> Int { return 1 }\n"
    )
    (tmp_path / "a.rvl").write_text(
        'use "b.rvl" { g }\n'
        "pub fn f(h: Hidden) -> Int { return g() }\n"
    )
    (tmp_path / "main.rvl").write_text(
        'use "a.rvl" { f }\n'
        "pub fn main() -> Int { return f({ n: 1 }) }\n"
    )
    with pytest.raises(RevlError) as info:
        compile_files([str(tmp_path / "main.rvl")])
    message = str(info.value)
    assert "`Hidden` is module-private in `b.rvl` and cannot be imported (G1)" \
        in message, message
    assert "a.rvl" in message, message


def test_own_module_reaches_its_own_private_type(tmp_path):
    """Control: the declaring module's own bodies keep naming their own
    private type, in signatures and bodies alike."""
    ir = _compile(tmp_path, (
        'use "m.rvl" { make, own }\n'
        'test "t" {\n'
        "  assert own() == 5\n"
        "  assert make() == 1\n"
        "}\n"
    ))
    assert "own" in {fn["name"] for fn in ir["functions"]}


def test_pub_type_still_resolves_by_bare_name(tmp_path):
    """Control: a `pub` type the consumer did not name in its `use` list
    still resolves by bare name, as on base — only NON-`pub` declarations are
    cut off."""
    ir = _compile(tmp_path, (
        'use "m.rvl" { make }\n'
        'test "t" {\n'
        "  let p: Pub = { n: 1 }\n"
        "  assert p.n == 1\n"
        "}\n"
    ))
    assert "Pub" in ir["types"]


def test_marked_pub_and_imported_by_name_compiles(tmp_path):
    """The remedy the diagnostic names: mark the type `pub type` and import
    it by name."""
    ir = _compile(tmp_path, (
        'use "m.rvl" { Hidden, make }\n'
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "  assert h.n == 5\n"
        "}\n"
    ), module=MODULE.replace("type Hidden", "pub type Hidden", 1))
    assert "Hidden" in ir["types"]


def test_named_import_refusal_is_unchanged(tmp_path):
    message = _refusal(tmp_path, (
        'use "m.rvl" { Hidden }\n'
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "  assert h.n == 5\n"
        "}\n"
    ))
    assert PRIVATE in message, message


def test_two_roots_share_their_own_privates_like_private_fns(tmp_path):
    """Control pinning the root semantics: two files compiled as roots are
    one composition, and a root's own private declarations stay shared with
    the other roots — exactly as a private fn is under issue #3004 (the
    fn/extern map leaves a root's declarations out the same way). Extending
    privacy across roots is a separate design change, not this fix."""
    (tmp_path / "a.rvl").write_text(
        "type Hidden = { n: Int }\n"
        "\n"
        "pub fn make() -> Int { return 1 }\n"
    )
    (tmp_path / "b.rvl").write_text(
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "  assert h.n == 5\n"
        "}\n"
    )
    ir = compile_files([str(tmp_path / "a.rvl"), str(tmp_path / "b.rvl")])
    assert "Hidden" in ir["types"]


def test_clashing_private_types_still_compile(tmp_path):
    """Control: two `use`d modules that each declare their own private `Ctx`
    keep compiling — each names its own, and the privacy pass renames the
    clashing pair apart as on base."""
    (tmp_path / "a.rvl").write_text(
        "type Ctx = { a: Int }\n"
        "\n"
        "pub fn fa(c: Ctx) -> Int { return c.a }\n"
    )
    (tmp_path / "b.rvl").write_text(
        "type Ctx = { b: Str }\n"
        "\n"
        "pub fn fb(c: Ctx) -> Str { return c.b }\n"
    )
    (tmp_path / "main.rvl").write_text(
        'use "a.rvl" { fa }\n'
        'use "b.rvl" { fb }\n'
        'test "t" {\n'
        "  assert fa({ a: 1 }) == 1\n"
        '  assert fb({ b: "x" }) == "x"\n'
        "}\n"
    )
    ir = compile_files([str(tmp_path / "main.rvl")])
    assert "fa" in {fn["name"] for fn in ir["functions"]}


def test_implicit_tparam_is_not_refused(tmp_path):
    """Control: an implicit type parameter (a single-uppercase name no module
    declares) is not a private type name and keeps working."""
    ir = _compile(tmp_path, (
        'use "m.rvl" { make }\n'
        "fn id(x: T) -> T { return x }\n"
        'test "t" {\n'
        "  assert id(1) == 1\n"
        "}\n"
    ))
    assert "id" in {fn["name"] for fn in ir["functions"]}


def test_explicit_tparam_collision_keeps_its_own_diagnostic(tmp_path):
    """Control: an explicit `[T]` that collides with a declared type is
    already refused by the tparam hygiene rule; the new check skips explicit
    parameters in their own signature, so that diagnostic is unchanged."""
    message = _refusal(tmp_path, (
        'use "m.rvl" { make }\n'
        "fn id[T](x: T) -> T { return x }\n"
    ), module=(
        "type T = { n: Int }\n"
        "\n"
        "pub fn make() -> Int { return 1 }\n"
    ))
    assert "type parameter `T` shadows a declared type" in message, message
