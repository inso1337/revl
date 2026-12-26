"""Fix #4256: record/list destructuring binds predeclared names without mangling.

`_lower_let_pattern_stmt` stored pattern names as written in the IR
(`"names": names`), while reads of those names go through
`_predeclared_mangle` (lower.py:8724). For a field named `eval`, the
binding was emitted as `eval` but reads as `eval_` — a NameError on py,
ReferenceError on ts, build failure on rust/java.

Regular `let` bindings already apply `_predeclared_mangle` to the IR name
(lower.py:7746). This fix applies the same mangling to `let_pattern` IR
names for both RecordPattern and ListPattern, while keeping `scope` and
`type_env` keyed by the unmangled name (matching regular `let`).

These tests verify:
1. The IR `let_pattern` step carries mangled names for predeclared fields.
2. Reads of destructured predeclared names use the same mangled spelling.
3. Non-predeclared names are unchanged (no-op for ordinary fields).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402


def _find_let_pattern(ir: dict, pattern_kind: str) -> dict | None:
    """Find the first let_pattern step of the given kind in the IR."""
    for fn in ir.get("functions", []):
        for step in fn.get("body", []):
            if (step.get("step") == "let_pattern"
                    and step.get("pattern") == pattern_kind):
                return step
    for component in ir.get("components", []):
        for fn in component.get("functions", []):
            for step in fn.get("body", []):
                if (step.get("step") == "let_pattern"
                        and step.get("pattern") == pattern_kind):
                    return step
    return None


def _find_var_reads(ir: dict) -> list[str]:
    """Collect all var-read names from the IR."""
    names = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("kind") == "var":
                names.append(node.get("name", ""))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(ir)
    return names


def test_record_destructure_predeclared_names_mangled_in_ir():
    """Record destructuring of `eval`/`arguments` produces mangled IR names."""
    source = """
type R = { eval: Int, arguments: Int }
fn f() -> Int {
  let r: R = { eval: 1, arguments: 2 }
  let { eval, arguments } = r
  return eval + arguments
}
"""
    ir = compile_source(source)
    step = _find_let_pattern(ir, "record")
    assert step is not None, "no record let_pattern step found"
    names = step["names"]
    # The IR names must be mangled (eval -> eval_, arguments -> arguments_)
    assert "eval_" in names, f"expected 'eval_' in IR names, got {names}"
    assert "arguments_" in names, f"expected 'arguments_' in IR names, got {names}"
    # The unmangled names must NOT appear
    assert "eval" not in names, f"unmangled 'eval' should not be in IR names: {names}"
    assert "arguments" not in names, f"unmangled 'arguments' should not be in IR names: {names}"


def test_record_destructure_reads_use_same_mangled_names():
    """Reads of destructured predeclared names use the same mangled spelling."""
    source = """
type R = { eval: Int, arguments: Int }
fn f() -> Int {
  let r: R = { eval: 1, arguments: 2 }
  let { eval, arguments } = r
  return eval + arguments
}
"""
    ir = compile_source(source)
    step = _find_let_pattern(ir, "record")
    assert step is not None
    ir_names = set(step["names"])
    var_reads = set(_find_var_reads(ir))
    # Every destructured name that is read must appear in var reads with
    # the SAME (mangled) spelling as the binding
    for name in ir_names:
        if name.endswith("_"):
            # This is a mangled predeclared name — its read must match
            assert name in var_reads, (
                f"binding '{name}' has no matching var read; "
                f"reads found: {var_reads}"
            )


def test_record_destructure_ordinary_names_unchanged():
    """Non-predeclared field names are NOT mangled (no-op)."""
    source = """
type R = { alpha: Int, beta: Int }
fn f() -> Int {
  let r: R = { alpha: 1, beta: 2 }
  let { alpha, beta } = r
  return alpha + beta
}
"""
    ir = compile_source(source)
    step = _find_let_pattern(ir, "record")
    assert step is not None
    names = step["names"]
    assert "alpha" in names, f"expected 'alpha' unchanged, got {names}"
    assert "beta" in names, f"expected 'beta' unchanged, got {names}"
    assert "alpha_" not in names, f"'alpha' should not be mangled: {names}"
    assert "beta_" not in names, f"'beta' should not be mangled: {names}"


def test_list_destructure_predeclared_names_mangled_in_ir():
    """List destructuring of predeclared names produces mangled IR names."""
    source = """
fn f(xs: List[Int]) -> Int {
  let [eval, arguments] = xs
  return eval + arguments
}
"""
    ir = compile_source(source)
    step = _find_let_pattern(ir, "list")
    assert step is not None, "no list let_pattern step found"
    names = step["names"]
    assert "eval_" in names, f"expected 'eval_' in IR names, got {names}"
    assert "arguments_" in names, f"expected 'arguments_' in IR names, got {names}"


def test_list_destructure_rest_predeclared_mangled():
    """List destructuring `...rest` with a predeclared name is mangled."""
    source = """
fn f(xs: List[Int]) -> Int {
  let [first, ...len] = xs
  return first
}
"""
    ir = compile_source(source)
    step = _find_let_pattern(ir, "list")
    assert step is not None
    rest = step.get("rest")
    # `len` is a host predeclared name — should be mangled to `len_`
    assert rest == "len_", f"expected rest='len_', got rest={rest!r}"


def test_source_inspection_applies_mangle():
    """Verify _predeclared_mangle is applied in _lower_let_pattern_stmt."""
    import inspect
    from revl.lower import _lower_let_pattern_stmt

    src = inspect.getsource(_lower_let_pattern_stmt)
    # Count occurrences of _predeclared_mangle in the function
    count = src.count("_predeclared_mangle")
    assert count >= 2, (
        f"expected at least 2 _predeclared_mangle calls in "
        f"_lower_let_pattern_stmt (record + list), got {count}"
    )