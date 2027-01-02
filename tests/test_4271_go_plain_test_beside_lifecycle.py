"""Issue #4271: go drops a plain test beside a lifecycle test when the file
declares no top-level `fn`.

The go emitter routes a v3 document between two renderers: the pure
typed-core path (module `fn`s and plain `test` blocks, components routed
past) and the live stc-go path (types, externs, services, components and
lifecycle tests — but never a module `fn` or a plain `test`). A document
carrying an observable component, a lifecycle test AND a plain test, with no
top-level `fn`, fell between the routing arms: the arm that sends
lifecycle-carrying documents to the combined renderer required a module `fn`
(issue #1669), so the document took the live path, which renders the
lifecycle test and silently drops the plain one. The run then failed on the
count — "ran 1 test(s) but the document has 2" — whatever the plain test
asserted, and a failing plain test was never reported by name.

The routing arm now also takes the combined renderer when the document
carries a plain test beside the lifecycle test (the combined renderer
already renders functions, plain tests, components and lifecycle tests in
one package — it is where the issue's "plus a top-level fn" row ran both
tests before this change). The edit is line-neutral in `backends/go/emit.py`
(+6/−7): `_emit` stays under its function-size ceiling and the reference
class does not grow, so no revl twin edit is owed — the self-hosted go port
does not implement this routing at all; it answers the document with its
standing marker convention (both test functions emitted, the unported
lifecycle steps and component named `<<UNSUPPORTED-...>>`), which never
silently drops a plain test either.

Checked here (all four programs of the issue's table, on go):
  * emit text: the emitted module carries both `func TestPure(` and
    `func TestLife(` — on the base emitter only `TestLife` is emitted;
  * end to end: `revl test` on go passes 2 of 2 for the repro program — on
    the base emitter it failed on the count;
  * a failing plain test is reported by name (`--- FAIL: TestPure` with its
    assertion), where the base emitter answered with the count message and
    never named the assert;
  * the table's other two rows (plus a top-level `fn`; no lifecycle test)
    keep passing, and the self-hosted port's marker answer is pinned.
"""
from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_source  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

COMPONENT = '''service S { fn o(x: Int) -> Int }
component P provides s: S {
  provide s { fn o(x) -> Int { return x } }
}
'''

LIFECYCLE = '''lifecycle test "life" {
  load P
  let v = call s.o(4)
  assert v == 4
  unload P
}
'''

#: the issue's repro: component + plain test + lifecycle test, no top-level fn
REPRO = COMPONENT + 'test "pure" { assert 2 + 2 == 4 }\n' + LIFECYCLE

#: the same document whose plain test asserts a wrong value
REPRO_WRONG = COMPONENT + 'test "pure" { assert 2 + 2 == 5 }\n' + LIFECYCLE

#: the table's "plus a top-level fn" row
WITH_FN = (COMPONENT + 'test "pure" { assert 2 + 2 == 4 }\n'
           'fn double(n: Int) -> Int = n + n\n' + LIFECYCLE)

#: the table's "without the lifecycle test" row
NO_LIFECYCLE = COMPONENT + 'test "pure" { assert 2 + 2 == 4 }\n'


def _ir(src: str) -> dict:
    return compile_source(src, "go_plain_beside_lifecycle.rvl")


def _load_reference_emit():
    spec = importlib.util.spec_from_file_location(
        "goemit_reference_4271", ROOT / "backends" / "go" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _go_or_skip():
    if shutil.which("go") is None:
        pytest.skip("go not on PATH")


def test_emitted_module_carries_both_tests():
    src = _load_reference_emit().emit(_ir(REPRO))
    assert "func TestPure(" in src
    assert "func TestLife(" in src


def test_go_runs_both_tests():
    _go_or_skip()
    status, msg = RUNNERS["go"](_ir(REPRO))
    assert status == "pass", msg
    assert "2 test(s) passed" in msg


def test_go_reports_the_failing_plain_test_by_name(capsys):
    _go_or_skip()
    status, msg = RUNNERS["go"](_ir(REPRO_WRONG))
    assert status == "fail"
    out = capsys.readouterr().out
    # the plain test runs and is named, with its assertion
    assert "--- FAIL: TestPure" in out
    assert "assertion failed" in out
    # and the count disagreement that masked it on the base emitter is gone
    assert "ran 1 test(s) but the document has 2" not in out
    assert "ran 1 test(s) but the document has 2" not in msg


def test_table_row_with_top_level_fn_still_passes():
    _go_or_skip()
    status, msg = RUNNERS["go"](_ir(WITH_FN))
    assert status == "pass", msg
    assert "2 test(s) passed" in msg


def test_table_row_without_lifecycle_test_still_passes():
    _go_or_skip()
    status, msg = RUNNERS["go"](_ir(NO_LIFECYCLE))
    assert status == "pass", msg
    assert "1 test(s) passed" in msg


def test_selfhost_port_names_the_gap_instead_of_dropping():
    """The self-hosted go port does not implement the reference's routing; it
    answers this document with its marker convention — both test functions
    emitted, the unported lifecycle steps and the component named. Pin that
    answer so neither side can regress to a silent drop."""
    sys.path.insert(0, str(ROOT / "tests"))
    import test_selfhost_emit_go as G

    emitted = G._exec_emitted()
    src = emitted["emit_go_src"](_ir(REPRO))
    assert "func TestPure(" in src
    assert "func TestLife(" in src
    assert "<<UNSUPPORTED-COMPONENT:P>>" in src
    assert "<<UNSUPPORTED-STEP:load>>" in src
