"""Issue #3504: a test can show a value with `note(label, value)`, and the
refusal of `print` inside a test points at it.

`note(value)` / `note(label, value)` is admitted only in a `test` or
`lifecycle test` body. The py tier records each note and shows it under the
test's FAIL line, and under PASS only with `verbose`; a green run stays quiet.
A user `fn note` in scope wins: the call is ordinary and nothing is recorded.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.test import run_py  # noqa: E402

PRINT_REPRO = '''\
test "probe" {
  let status = 200
  print(`status=${status}`)
  assert status == 200
}
'''

FAILING = '''\
test "probe" {
  let status = 303
  note("status", status)
  assert status == 200
}
'''

PASSING = '''\
test "probe" {
  let status = 200
  note("status", status)
  note(status)
  assert status == 200
}
'''

TEST_HINT = ("in a test, `note(\"label\", value)` records a value shown with the "
             "failure and under `revl test -v` (syntax-2.0 §7)")


def _run(src: str, capsys, **kwargs):
    ir = compile_source(src, "l.rvl")
    verdict, _ = run_py(ir, **kwargs)
    return verdict, capsys.readouterr().out


def test_print_in_a_test_points_at_note():
    with pytest.raises(RevlError) as excinfo:
        compile_source(PRINT_REPRO, "l.rvl")
    assert excinfo.value.message == "revl has no `print`"
    assert excinfo.value.hint == TEST_HINT


def test_print_in_a_fn_keeps_the_service_effect_hint():
    src = "fn f(n: Int) -> Int {\n  print(n)\n  return n\n}\n"
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "l.rvl")
    assert excinfo.value.message == "revl has no `print`"
    assert "service effect" in excinfo.value.hint


def test_failing_test_shows_its_notes(capsys):
    verdict, out = _run(FAILING, capsys)
    assert verdict == "fail"
    assert "FAIL probe: l.rvl:4: assert status == 200" in out, out
    assert "  note status = 303" in out, out


def test_passing_test_is_quiet_without_verbose(capsys):
    verdict, out = _run(PASSING, capsys)
    assert verdict == "pass"
    assert "note" not in out, out


def test_passing_test_shows_notes_under_verbose(capsys):
    verdict, out = _run(PASSING, capsys, verbose=True)
    assert verdict == "pass"
    assert "  note status = 200" in out, out
    # one-argument form: the label is the value's source text
    assert out.count("note status = 200") == 2, out


def test_report_json_carries_notes(capsys):
    verdict, out = _run(FAILING, capsys, report="json")
    assert verdict == "fail"
    payload = json.loads(out)
    text = json.dumps(payload)
    assert '"notes"' in text, text
    assert '"status"' in text and "303" in text, text


def test_note_in_a_fn_body_is_refused():
    src = "fn f(n: Int) -> Int {\n  note(\"n\", n)\n  return n\n}\n"
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "l.rvl")
    assert "`note`" in excinfo.value.message
    assert "test" in excinfo.value.message


def test_note_with_wrong_arity_is_refused():
    src = 'test "t" {\n  note("a", 1, 2)\n  assert true\n}\n'
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "l.rvl")
    assert "`note`" in excinfo.value.message


def test_note_label_must_be_a_str():
    src = 'test "t" {\n  note(1, 2)\n  assert true\n}\n'
    with pytest.raises(RevlError):
        compile_source(src, "l.rvl")


def test_a_user_fn_note_wins_and_records_nothing(capsys):
    src = ('fn note(x: Int) -> Int { return x }\n'
           'test "t" {\n  let y = note(3)\n  note(4)\n  assert y == 4\n}\n')
    verdict, out = _run(src, capsys)
    assert verdict == "fail"
    assert "note " not in out.split("FAIL", 1)[1].replace("note(", ""), out


def test_note_in_a_nested_block_of_a_test_is_recorded(capsys):
    src = ('test "t" {\n  let n = 5\n  if (n > 1) {\n    note("n", n)\n  }\n'
           '  assert n == 1\n}\n')
    verdict, out = _run(src, capsys)
    assert verdict == "fail"
    assert "  note n = 5" in out, out
