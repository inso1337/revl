"""Stable sort by key (issue #4146, stdlib/list.rvl): `list_sort_by_int` and
`list_sort_by_str`.

They take a function value, so they run on py / ts / rust / go and are refused
at emit on java / wasm, like `list_map` (docs/function-types.md section 4).
"""

import importlib.util
import math
import random
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

BLOCKS = """\
use "stdlib/list.rvl" { list_sort_by_int, list_sort_by_str }
type P = { k: Int, v: Str }

fn by_k(xs: List[P]) -> List[P] { return list_sort_by_int(xs, r => r.k) }
fn by_v(xs: List[P]) -> List[P] { return list_sort_by_str(xs, r => r.v) }
fn show(xs: List[P]) -> Str {
  var out = ""
  for (x of xs) { out = out + x.v + x.k.to_str() + " " }
  return out
}

test "int key orders and keeps ties in input order" {
  let xs = [{k: 2, v: "a"}, {k: 1, v: "b"}, {k: 2, v: "c"}, {k: 1, v: "d"}, {k: -5, v: "e"}]
  assert show(by_k(xs)) == "e-5 b1 d1 a2 c2 "
  assert show(xs) == "a2 b1 c2 d1 e-5 "
}
test "str key orders and keeps ties in input order" {
  assert show(by_v([{k: 1, v: "b"}, {k: 2, v: "a"}, {k: 3, v: "b"}, {k: 4, v: "B"}, {k: 5, v: "a"}])) == "B4 a2 a5 b1 b3 "
}
test "str key is code point order past the BMP" {
  assert show(by_v([{k: 1, v: "\U0001F600"}, {k: 2, v: "\uFF5E"}])) == "\uFF5E2 \U0001F6001 "
}
test "empty list" {
  assert show(by_k([])) == ""
  assert show(by_v([])) == ""
}
test "one element" {
  assert show(by_k([{k: 7, v: "x"}])) == "x7 "
  assert show(by_v([{k: 7, v: "x"}])) == "x7 "
}
"""

ONE_FORM = """\
use "stdlib/list.rvl" { list_sort_by_int }
test "one form imported alone" { assert list_sort_by_int([3, 1, 2], (x: Int) => 0 - x) == [3, 2, 1] }
"""


def _compile(tmp_path, source):
    main = tmp_path / "main.rvl"
    main.write_text(source, encoding="utf-8")
    return compile_files([str(main)])


@pytest.mark.parametrize("source,count", [(BLOCKS, 5), (ONE_FORM, 1)],
                         ids=["blocks", "one_form"])
@pytest.mark.parametrize("tier", ["py", "ts", "rust", "go"])
def test_sort_by_key_runs(tier, source, count, tmp_path):
    status, message = RUNNERS[tier](_compile(tmp_path, source))
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier} failed: {message}"
    assert f"{count} test(s) passed" in message


@pytest.mark.parametrize("tier", ["java", "wasm"])
def test_sort_by_key_is_refused_without_function_values(tier, tmp_path):
    status, message = RUNNERS[tier](_compile(tmp_path, BLOCKS))
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "fail"
    assert "not lowerable" in message


def test_the_key_type_is_checked(tmp_path):
    with pytest.raises(RevlError, match="argument 2 of `list_sort_by_int"):
        _compile(tmp_path, BLOCKS.replace("list_sort_by_int(xs, r => r.k)",
                                          "list_sort_by_int(xs, r => r.v)"))


# ------------------------------------------------- cost and order, on emitted py

@pytest.fixture(scope="module")
def emitted(tmp_path_factory):
    spec = importlib.util.spec_from_file_location(
        "pyemit_sort_by", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    code = module.emit(_compile(tmp_path_factory.mktemp("sort_by"), BLOCKS))
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "runtime", stub)
        namespace = {}
        exec(compile(code, "sort_by.py", "exec"), namespace)
    return namespace


def test_key_is_called_once_per_element_in_n_log_n_comparisons(emitted):
    compared = 0

    class Key(int):
        def __lt__(self, other):
            nonlocal compared
            compared += 1
            return int(self) < int(other)

    calls = []

    def key(x):
        calls.append(x)
        return Key(x % 101)

    n = 1000
    xs = random.Random(4146).sample(range(100_000), n)
    assert emitted["list_sort_by_int"](xs, key) == sorted(xs, key=lambda x: x % 101)
    assert calls == xs
    assert 0 < compared <= n * math.ceil(math.log2(n))


def test_fuzz_matches_python_stable_sorted(emitted):
    rnd = random.Random(4146)
    for _ in range(500):
        rows = [(rnd.randint(-3, 3), rnd.choice(["", "a", "A", "ab", "b", "\U0001F600"]), i)
                for i in range(rnd.randint(0, 17))]
        assert emitted["list_sort_by_int"](rows, lambda r: r[0]) == sorted(rows, key=lambda r: r[0])
        assert emitted["list_sort_by_str"](rows, lambda r: r[1]) == sorted(rows, key=lambda r: r[1])
