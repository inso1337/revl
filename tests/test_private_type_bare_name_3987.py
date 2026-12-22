"""Issue #3987: a non-`pub` type of another module is refused on the bare-name
path exactly as on the named-import path.

`use "./m.rvl" { Hidden }` was refused with "`Hidden` is module-private in
`m.rvl` and cannot be imported (G1)", and a bare call of a private fn was
refused the same way (issue #3004), but `let h: Hidden = ...` in a file that
imported something else from `m.rvl`, or nothing at all, compiled: the merged
program keeps one flat type table. A type position that names another `use`d
module's private type now earns the same G1 diagnostic. A root module's
declaration stays the composition's own, a `pub` type resolves as before, and
a value of a private type still crosses files; only its name is refused.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files  # noqa: E402

MODULE = (
    "type Hidden = { n: Int }\n"
    "pub type Shown = { n: Int }\n"
    "type Box[T] = { v: T }\n"
    "pub type Crate[T] = { v: T }\n"
    "pub fn make() -> Int {\n"
    "  return 1\n"
    "}\n"
    "fn helper() -> Int {\n"
    "  return 2\n"
    "}\n"
    "pub fn mk() -> Hidden {\n"
    "  return { n: 5 }\n"
    "}\n"
    "pub fn n_of(h: Hidden) -> Int {\n"
    "  return h.n\n"
    "}\n"
    'test "the module names its own private type" {\n'
    "  let h: Hidden = mk()\n"
    "  assert n_of(h) == 5\n"
    "}\n"
)

# the issue's consumer, verbatim
ISSUE_MAIN = (
    'use "./m.rvl" { make }\n'
    'test "t" {\n'
    "  let h: Hidden = { n: 5 }\n"
    "  assert h.n == 5\n"
    "}\n"
)

# the issue's second shape: a file with no `use` at all
NO_USE = (
    'test "t" {\n'
    "  let h: Hidden = { n: 5 }\n"
    "  assert h.n == 5\n"
    "}\n"
)

PRIVATE = "`Hidden` is module-private in `m.rvl` and cannot be imported (G1)"


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    # the diagnostic names the module relative to the working directory, as
    # the named-import path does
    monkeypatch.chdir(tmp_path)


def _write(tmp_path, files: dict) -> None:
    (tmp_path / "m.rvl").write_text(MODULE)
    for name, text in files.items():
        (tmp_path / name).write_text(text)


def _compile(tmp_path, files: dict, roots=("main.rvl",)):
    _write(tmp_path, files)
    return compile_files([str(tmp_path / root) for root in roots])


def _refused(tmp_path, files: dict, roots=("main.rvl",)) -> RevlError:
    with pytest.raises(RevlError) as info:
        _compile(tmp_path, files, roots)
    return info.value


def test_bare_private_type_in_a_test_block_is_module_private(tmp_path):
    """The issue's program: only `make` is imported, `Hidden` is named bare."""
    err = _refused(tmp_path, {"main.rvl": ISSUE_MAIN})
    assert PRIVATE in str(err), str(err)
    assert err.code == "G1"
    assert err.line == 3
    assert "pub type Hidden" in (err.hint or ""), err.hint


def test_bare_private_type_in_a_file_with_no_use_is_module_private(tmp_path):
    """The issue's second shape: the naming file has no `use`; `m.rvl` joins
    the program through another root's import."""
    err = _refused(tmp_path, {
        "main.rvl": NO_USE,
        "via.rvl": 'use "./m.rvl" { make }\npub fn one() -> Int { return make() }\n',
    }, roots=("main.rvl", "via.rvl"))
    assert PRIVATE in str(err), str(err)
    assert err.code == "G1"
    assert Path(err.filename).name == "main.rvl"


@pytest.mark.parametrize("consumer", [
    # a fn signature, inside a generic
    'use "./m.rvl" { make }\n'
    "pub fn f(hs: List[Hidden]) -> Int { return make() }\n",
    # a fn return type
    'use "./m.rvl" { make }\n'
    "pub fn f() -> Opt[Hidden] { return None }\n",
    # a field of the consumer's own type
    'use "./m.rvl" { make }\n'
    "pub type Wrap = { inner: Hidden }\n",
    # a `let` annotation in a fn body
    'use "./m.rvl" { make }\n'
    "pub fn f() -> Int {\n"
    "  let h: Hidden = { n: make() }\n"
    "  return h.n\n"
    "}\n",
    # a service operation and the component that provides it
    'use "./m.rvl" { make }\n'
    "service S {\n"
    "  fn get(h: Hidden) -> Int\n"
    "}\n",
    # an arrow's written parameter type
    'use "./m.rvl" { make }\n'
    "pub fn f() -> Int {\n"
    "  let g = (h: Hidden) => h.n\n"
    "  return make()\n"
    "}\n",
    # an extern signature
    'use "./m.rvl" { make }\n'
    "pub extern pure fn e(h: Hidden) -> Int = @py { return 1 }\n",
    # a case payload
    'use "./m.rvl" { make }\n'
    "pub type W = A(Hidden) | B\n",
    # a `decode` target
    'use "./m.rvl" { make }\n'
    "pub fn f(v: Value) -> Int {\n"
    "  let h = decode Hidden from v\n"
    "  return make()\n"
    "}\n",
    # a component config field
    'use "./m.rvl" { make }\n'
    "service S {\n"
    "  fn get() -> Int\n"
    "}\n"
    "component C provides s: S {\n"
    "  config { h: Hidden }\n"
    "  provide s {\n"
    "    fn get() = make()\n"
    "  }\n"
    "}\n",
    # a provide method's body
    'use "./m.rvl" { make }\n'
    "service S {\n"
    "  fn get(n: Int) -> Int\n"
    "}\n"
    "component C provides s: S {\n"
    "  provide s {\n"
    "    fn get(n: Int) -> Int {\n"
    "      let h: Hidden = { n: n }\n"
    "      return h.n\n"
    "    }\n"
    "  }\n"
    "}\n",
], ids=["fn_param", "fn_return", "type_field", "let_in_fn", "service_op", "arrow_param",
        "extern_sig", "case_payload", "decode", "component_config", "provide_method"])
def test_bare_private_type_in_every_type_position(tmp_path, consumer):
    err = _refused(tmp_path, {"main.rvl": consumer})
    assert PRIVATE in str(err), str(err)
    assert err.code == "G1"


BOX_PRIVATE = "`Box` is module-private in `m.rvl` and cannot be imported (G1)"


@pytest.mark.parametrize("consumer", [
    'use "./m.rvl" { make }\n'
    "pub fn f(b: Box[Int]) -> Int { return make() }\n",
    'use "./m.rvl" { make }\n'
    "pub fn f(bs: List[Box[Int]]) -> Int { return make() }\n",
    'use "./m.rvl" { make }\n'
    "pub type Al = Box[Int]\n",
], ids=["fn_param", "nested", "alias"])
def test_bare_private_generic_type_is_module_private(tmp_path, consumer):
    """A private type that takes arguments is named by its head: `Box[Int]`
    names `Box` whatever it is applied to."""
    err = _refused(tmp_path, {"main.rvl": consumer})
    assert BOX_PRIVATE in str(err), str(err)
    assert err.code == "G1"
    assert "pub type Box" in (err.hint or ""), err.hint


def test_bare_private_type_in_a_prop_test_parameter_is_module_private(tmp_path):
    """A generated input's declared type is a type position."""
    err = _refused(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        'prop test "p" (h: Hidden) {\n'
        "  assert h.n == h.n\n"
        "}\n"
    )})
    assert PRIVATE in str(err), str(err)
    assert err.code == "G1"
    assert err.line == 2


@pytest.mark.parametrize("rhs", [
    "List[Hidden]", "Opt[Hidden]", "Hidden?", "(Hidden) -> Int",
    "Map[Str, List[Hidden]]",
], ids=["list", "opt", "question", "fn_type", "nested"])
def test_bare_private_type_in_an_alias_is_module_private(tmp_path, rhs):
    """`type Al = List[Hidden]` is an alias: its right-hand side is a type
    position, so the consumer cannot rename the private type into reach."""
    err = _refused(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        f"pub type Al = {rhs}\n"
        "pub fn f() -> Int { return make() }\n"
    )})
    assert PRIVATE in str(err), str(err)
    assert err.code == "G1"
    assert err.line == 2


def test_generic_controls_keep_their_verdict(tmp_path):
    """Control: an un-imported `pub` generic still resolves, the consumer's
    own generic of the private one's name is its own, and an alias of a `pub`
    type and a one-case variant are not touched."""
    _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        "pub fn f(c: Crate[Int]) -> Int { return c.v + make() }\n"
    )})
    _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        "type Box[T] = { w: T }\n"
        "pub fn f(b: Box[Int]) -> Int { return b.w + make() }\n"
    )})
    _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make, Shown }\n'
        "pub type Shows = List[Shown]\n"
        "pub type Unit = Done\n"
        "pub fn f(xs: Shows) -> Unit { return Done }\n"
        'prop test "p" (s: Shown, n: Int) {\n'
        "  assert s.n + n == n + s.n\n"
        "}\n"
    )})


def test_private_type_two_uses_away_is_module_private(tmp_path):
    """A module reached only through another module's `use` keeps its private
    type to itself too."""
    err = _refused(tmp_path, {
        "mid.rvl": 'use "./m.rvl" { make }\npub fn one() -> Int { return make() }\n',
        "main.rvl": 'use "./mid.rvl" { one }\n'
                    "pub fn f(h: Hidden) -> Int { return one() }\n",
    })
    assert PRIVATE in str(err), str(err)


def test_named_import_refusal_is_unchanged(tmp_path):
    """Control: the named import keeps its own refusal, at the `use` line."""
    err = _refused(tmp_path, {"main.rvl": (
        'use "./m.rvl" { Hidden }\n'
        'test "t" {\n'
        "  let h: Hidden = { n: 5 }\n"
        "  assert h.n == 5\n"
        "}\n"
    )})
    assert PRIVATE in str(err), str(err)
    assert err.line == 1


def test_bare_private_fn_refusal_is_unchanged(tmp_path):
    """Control: the private fn of the same module, called bare."""
    err = _refused(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        'test "t" {\n'
        "  assert helper() == 2\n"
        "}\n"
    )})
    assert "`helper` is module-private in `m.rvl` and cannot be imported (G1)" \
        in str(err), str(err)


def test_the_declaring_module_names_its_own_private_type(tmp_path):
    """Control: `m.rvl` itself, as a root and as a used module."""
    _write(tmp_path, {})
    compile_files([str(tmp_path / "m.rvl")])
    _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        "pub fn f() -> Int { return make() }\n"
    )})


def test_a_value_of_a_private_type_still_crosses_files(tmp_path):
    """Control: a `pub fn` may return a private type and take one back. The
    consumer holds the value without naming the type, as on base."""
    ir = _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { mk, n_of }\n'
        "pub fn f() -> Int {\n"
        "  let h = mk()\n"
        "  return n_of(h) + h.n\n"
        "}\n"
        'test "t" {\n'
        "  assert f() == 10\n"
        "}\n"
    )})
    assert "f" in {fn["name"] for fn in ir["functions"]}


def test_pub_type_resolves_imported_or_not(tmp_path):
    """Control: a `pub` type is named after an import, and an un-imported
    `pub` type still resolves by bare name, as an un-imported `pub fn` does
    (issue #3004 left that to a later change)."""
    _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { Shown }\n'
        "pub fn f(s: Shown) -> Int { return s.n }\n"
    )})
    _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        "pub fn f(s: Shown) -> Int { return s.n + make() }\n"
    )})


def test_a_consumer_declares_its_own_type_of_the_same_name(tmp_path):
    """Control: the consumer's own `Hidden` is its own; the privacy pass
    already keeps the two apart."""
    _compile(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        "type Hidden = { label: Str }\n"
        "pub fn f(h: Hidden) -> Str { return h.label }\n"
        "pub fn g() -> Int { return make() }\n"
    )})


def test_a_type_parameter_of_the_same_name_keeps_its_own_refusal(tmp_path):
    """Control: a declared type parameter is not a reference to the other
    module's type, so it keeps the refusal it had on base (a type parameter
    may not take the name of a declared type) and is not reported as an
    import of a private one."""
    err = _refused(tmp_path, {"main.rvl": (
        'use "./m.rvl" { make }\n'
        "pub fn first[Hidden](xs: List[Hidden], d: Hidden) -> Hidden {\n"
        "  return xs.get(0).unwrap_or(d)\n"
        "}\n"
        "pub fn g() -> Int { return make() }\n"
    )})
    assert "type parameter `Hidden` shadows a declared type" in str(err), str(err)


def test_root_modules_share_their_private_types_as_they_share_fns(tmp_path):
    """Control: two files compiled as roots are one composition (issue #3004:
    a root's declaration is the composition's own, never an import). A private
    fn of one root is called from the other, and a private type follows the
    same rule."""
    _compile(tmp_path, {"main.rvl": (
        'test "t" {\n'
        "  assert helper() == 2\n"
        "}\n"
    )}, roots=("main.rvl", "m.rvl"))
    _compile(tmp_path, {"main.rvl": NO_USE}, roots=("main.rvl", "m.rvl"))
