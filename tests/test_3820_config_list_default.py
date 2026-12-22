"""issue #3820: a `List[T]` config field's default may be `[]` or a list of
scalar literals.

The config-default slot parsed only a scalar literal (`expected a literal,
found '['`), while a composition row already accepts `[literal, ...]`
(issue #3357). Now the default slot uses the same rule
(`Parser.row_config_value`), and the default is checked element-wise against
the declared `List[T]` at lowering (`lower._list_default_type`, mirroring
`composition._row_value_type` for rows), at BOTH config sites — a component's
`config` block and an extern's `config` block.

Nested lists and expressions stay refused (`expected a literal`), and a list
default on a non-list field is refused by the type check.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402

COMPONENT = """service Echo { fn get() -> Int }

component Tools provides e: Echo {
  config { allowed: %s }
  provide e {
    fn get() = 1
  }
}
"""

EXTERN = """extern pure fn store(k: Str) -> Str
  config { tags: %s }
= @py { return k }
"""


def _compile(src: str, tmp_path: Path):
    p = tmp_path / "t.rvl"
    p.write_text(src, encoding="utf-8")
    return compile_files([str(p)])


def _default_of(ir, owner_key):
    for c in (ir.get("components") or []) + (ir.get("externs") or []):
        if c.get("config"):
            for f in c["config"]:
                if f["name"] == owner_key:
                    return f.get("default")
    return "<missing>"


def test_empty_list_default_admits(tmp_path):
    ir = _compile(COMPONENT % "List[Str] = []", tmp_path)
    assert _default_of(ir, "allowed") == []


def test_list_of_scalar_literals_admits(tmp_path):
    ir = _compile(COMPONENT % 'List[Str] = ["a", "b"]', tmp_path)
    assert _default_of(ir, "allowed") == ["a", "b"]
    ir = _compile(COMPONENT % "List[Int] = [1, 2, -3]", tmp_path)
    assert _default_of(ir, "allowed") == [1, 2, -3]


def test_extern_config_list_default_admits(tmp_path):
    ir = _compile(EXTERN % 'List[Str] = ["default"]', tmp_path)
    assert _default_of(ir, "tags") == ["default"]


def test_element_checked_against_declared_type(tmp_path):
    with pytest.raises(Exception) as exc:
        _compile(COMPONENT % 'List[Int] = ["x"]', tmp_path)
    msg = str(exc.value)
    assert "config field `allowed` default" in msg
    assert "List[Int]" in msg and "List[Str]" in msg


def test_list_default_on_scalar_field_refused(tmp_path):
    with pytest.raises(Exception) as exc:
        _compile(COMPONENT % 'Str = ["x"]', tmp_path)
    assert "config field `allowed` default" in str(exc.value)


def test_nested_list_still_refused(tmp_path):
    with pytest.raises(Exception) as exc:
        _compile(COMPONENT % "List[List[Int]] = [[]]", tmp_path)
    assert "expected a literal" in str(exc.value)


def test_expression_in_list_still_refused(tmp_path):
    with pytest.raises(Exception) as exc:
        _compile(COMPONENT % "List[Int] = [1 + 1]", tmp_path)
    assert "expected a literal" in str(exc.value)


def test_scalar_default_unchanged(tmp_path):
    ir = _compile(COMPONENT % 'Str = "x"', tmp_path)
    assert _default_of(ir, "allowed") == "x"


def test_py_emit_carries_the_list_default(tmp_path):
    ir = _compile(COMPONENT % 'List[Str] = []' + "\n" + EXTERN % 'List[Str] = ["default"]', tmp_path)
    out = backend_emit_module("python").emit(ir)
    s = "\n".join(out.values()) if isinstance(out, dict) else str(out)
    assert "'tags': ['default']" in s
    assert "('allowed', 'List[Str]', [])" in s
