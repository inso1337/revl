"""The check reports every error in a file, not only the first (issue #3969).

`revl test`, `revl compile` and the MCP check used to stop at the first
refusal inside a `fn`, `test` or `prop test` body, so an author fixing one
mistaken pattern on nine lines paid nine checks. Item 386 had already made a
component body recover at the next statement; this file pins the same
recovery for the pure bodies, and the report's shape:

  * the first error is first, with exactly the text a single-error compile
    reports, so a consumer that reads only the first error sees no change;
  * the other errors follow in source order, each with its file and line;
  * a binding whose initializer refused is poisoned, so its later uses add
    nothing (one mistake, one error);
  * the list is cut at twenty with "and N more errors", in the text and in
    the structured report alike;
  * a parse error still stops the file, as before;
  * the exit code is unchanged.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl.diagnostics import report  # noqa: E402
from revl.errors import RevlError, RevlErrors  # noqa: E402
from revl.lower import _BUILTIN_METHODS  # noqa: E402

_SURFACE = ", ".join(sorted(_BUILTIN_METHODS))
_NO_ISSOME = (f"no builtin method `isSome` on values — the stdlib surface is "
              f"{_SURFACE} (docs/stdlib-2.0.md)")

# The issue's reproduction: a wrong method on two lines and a wrong arity on
# the third, in one fn body.
_THREE = """\
fn f(x: Opt[Int], s: Str) -> Int {
  let a = x.isSome()
  let b = x.isSome()
  let c = s.slice(1)
  return 1
}
"""

_ONE = """\
fn f(x: Opt[Int], s: Str) -> Int {
  let a = x.isSome()
  return 1
}
"""

_UNKNOWN = """\
fn f(x: Int) -> Int {
  let a = nope + 1
  let b = nope + 2
  let c = nope + 3
  return a + b + c
}
"""

_CASCADE = """\
fn f(x: Opt[Int]) -> Int {
  let a = x.isSome()
  let b = a + 1
  let c = b.length()
  return c
}
"""

_PARSE = """\
fn f(x: Int) -> Int {
  let a = (x +
  return a
}
"""

_BODIES = """\
fn id(x: Int) -> Int { return x }
test "one" {
  let a = id("s")
  assert id(1) == 1
  let b = id(true)
}
prop test "two" (n: Int) {
  let a = id("s")
  assert id(n) == n
  let b = id(true)
}
"""

_FN_AND_COMPONENT = """\
fn broken() -> Nope { return 1 }

service Ledger { fn record(k: Str, v: Str) }
component A requires ledger: Ledger {
  effect ghost.record("a", "1") undo ghost.record("a", "")
}
"""


def _refusal(tmp_path, monkeypatch, text, name="m.rvl") -> RevlError:
    monkeypatch.chdir(tmp_path)
    (tmp_path / name).write_text(text)
    with pytest.raises(RevlError) as excinfo:
        compile_files([name])
    return excinfo.value


def _lines(error: RevlError) -> list[int]:
    return [one.line for one in getattr(error, "errors", None) or [error]]


def test_three_errors_in_one_fn_body(tmp_path, monkeypatch):
    error = _refusal(tmp_path, monkeypatch, _THREE)
    assert isinstance(error, RevlErrors)
    assert _lines(error) == [2, 3, 4]
    assert [one.message for one in error.errors[:2]] == [_NO_ISSOME, _NO_ISSOME]
    assert error.errors[2].message == "builtin `slice` takes 2 argument(s), 1 given"
    text = str(error)
    assert text.startswith("m.rvl:2: " + _NO_ISSOME)
    assert "\nm.rvl:3: " in text and "\nm.rvl:4: " in text
    assert text.splitlines()[-1] == "3 refusals across 1 file"


_FIRST_TEXT = ("m.rvl:2: " + _NO_ISSOME + "\n"
               "  records carry data, not methods; call functions as `f(x)`, "
               "and call arrows through a `let` binding")


def test_first_error_is_the_single_error_compile_text(tmp_path, monkeypatch):
    """A consumer that reads only the first error sees exactly what the
    abort-on-first compile reported: the text pinned here is what the compile
    of the one-error file renders, and the carrier's own fields mirror it."""
    three = _refusal(tmp_path, monkeypatch, _THREE)
    one = _refusal(tmp_path, monkeypatch, _ONE, name="one.rvl")
    assert str(one) == _FIRST_TEXT.replace("m.rvl", "one.rvl")
    assert str(three.errors[0]) == _FIRST_TEXT
    assert str(three).startswith(_FIRST_TEXT + "\n")
    assert (three.message, three.hint, three.code, three.line) == \
        (one.message, one.hint, one.code, one.line)


_BODY_AND_BAD_DEFAULT = """\
fn f(x: Opt[Int]) -> Int {
  let a = x.isSome()
  return 1
}
fn g(a: Int, b: Int = "x") -> Int { return a }
"""

_DUPLICATE_AND_BODY = """\
fn f(x: Opt[Int]) -> Int {
  let a = x.isSome()
  return 1
}
fn f() -> Str { return "s" }
"""

_NO_RETURN_AFTER_FAILURE = """\
fn f(x: Opt[Int]) -> Int {
  let a = x.isSome()
}
"""


def test_a_later_pass_refusal_does_not_displace_the_body_errors(tmp_path, monkeypatch):
    """The passes below the fn bodies (defaults, externs, secrets) read bodies
    that may carry gaps, so their refusal is left to the next check when body
    errors are already collected: the first error is the body's, as an abort
    reported it."""
    error = _refusal(tmp_path, monkeypatch, _BODY_AND_BAD_DEFAULT)
    assert _lines(error) == [2]
    assert error.message == _NO_ISSOME


def test_a_duplicate_fn_still_aborts_ahead_of_every_body(tmp_path, monkeypatch):
    """The name scan runs before any body is lowered, so a duplicate is the
    first error as it was, and no body is checked against the ambiguous
    signature (issue #1908)."""
    error = _refusal(tmp_path, monkeypatch, _DUPLICATE_AND_BODY)
    assert _lines(error) == [5]
    assert error.message == "duplicate function `f`"


def test_a_body_that_recovered_is_not_judged_for_its_returns(tmp_path, monkeypatch):
    """An abort never reached the returns-on-every-path check after a refused
    statement, and the refused statement may have been the return."""
    error = _refusal(tmp_path, monkeypatch, _NO_RETURN_AFTER_FAILURE)
    assert _lines(error) == [2]
    assert error.message == _NO_ISSOME


def test_unknown_name_on_three_lines_is_three_errors_and_no_cascade(tmp_path, monkeypatch):
    error = _refusal(tmp_path, monkeypatch, _UNKNOWN)
    assert _lines(error) == [2, 3, 4]
    assert {one.message for one in error.errors} == \
        {"`nope` is not declared in this function"}
    # `return a + b + c` reads three poisoned bindings and says nothing
    assert "m.rvl:5" not in str(error)


def test_poisoned_binding_adds_no_error_at_its_uses(tmp_path, monkeypatch):
    """`a` refused on line 2; `a + 1` and `b.length()` read the poison and
    stay silent: one mistake, one error."""
    error = _refusal(tmp_path, monkeypatch, _CASCADE)
    assert _lines(error) == [2]
    assert "poison" not in str(error)


def test_twenty_five_errors_are_capped_at_twenty(tmp_path, monkeypatch):
    lines = ["fn f(x: Opt[Int]) -> Int {"]
    lines += [f"  let a{i} = x.isSome()" for i in range(25)]
    lines += ["  return 1", "}", ""]
    error = _refusal(tmp_path, monkeypatch, "\n".join(lines))
    assert len(error.errors) == 25
    text = str(error).splitlines()
    assert sum(one.startswith("m.rvl:") for one in text) == 20
    assert text[-2] == "and 5 more errors"
    assert text[-1] == "25 refusals across 1 file"
    payload = report(error)
    assert len(payload["diagnostics"]) == 20
    assert payload["more"] == 5
    assert [d["line"] for d in payload["diagnostics"]] == list(range(2, 22))


def test_a_short_report_has_no_more_field(tmp_path, monkeypatch):
    """The structured result (the MCP check's) lists the same errors as the
    text, and keeps its shape when the list is complete."""
    payload = report(_refusal(tmp_path, monkeypatch, _THREE))
    assert [d["line"] for d in payload["diagnostics"]] == [2, 3, 4]
    assert payload["diagnostics"][0]["message"] == _NO_ISSOME
    assert "more" not in payload


def test_parse_error_still_stops_the_file(tmp_path, monkeypatch):
    error = _refusal(tmp_path, monkeypatch, _PARSE)
    assert getattr(error, "errors", None) in (None, [error])
    assert len(_lines(error)) == 1
    assert report(error)["diagnostics"][0]["code"] == "SYNTAX"


def test_test_and_prop_test_bodies_report_every_error(tmp_path, monkeypatch):
    error = _refusal(tmp_path, monkeypatch, _BODIES)
    assert _lines(error) == [3, 5, 8, 10]
    assert all("argument 1 of `id(...)` expects `Int`" in one.message
               for one in error.errors)


def test_fn_body_error_and_component_error_are_both_reported(tmp_path, monkeypatch):
    error = _refusal(tmp_path, monkeypatch, _FN_AND_COMPONENT)
    assert _lines(error) == [1, 5]
    assert error.errors[0].message == "this function's return expects `Nope`, got `Int`"
    assert error.errors[1].code == "G1"


def test_cli_test_prints_every_error_and_keeps_its_exit_code(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "m.rvl").write_text(_THREE)
    assert main(["test", "m.rvl"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: m.rvl:2: " + _NO_ISSOME)
    assert "\nm.rvl:3: " in err and "\nm.rvl:4: builtin `slice` takes 2 argument(s), 1 given" in err
    assert err.rstrip().endswith("3 refusals across 1 file")


_MISSING_RETURN_THEN_BODY = """\
fn a(x: Int) -> Int {
  let y = x
}
fn b(x: Opt[Int]) -> Int {
  let a = x.isSome()
  return 1
}
"""


def test_a_missing_return_recovers_at_the_next_declaration(tmp_path, monkeypatch):
    """A clean body's missing return is a declaration-level error; the next
    fn is still lowered, and in either order the first error is the one an
    abort reported, since each names a line of its own fn."""
    error = _refusal(tmp_path, monkeypatch, _MISSING_RETURN_THEN_BODY)
    assert _lines(error) == [1, 5]
    assert "never returns a value" in error.errors[0].message
    assert error.errors[1].message == _NO_ISSOME
    swapped = _refusal(tmp_path, monkeypatch, _BODY_THEN_MISSING_RETURN, name="s.rvl")
    assert _lines(swapped) == [2, 5]
    assert swapped.errors[0].message == _NO_ISSOME
    assert "never returns a value" in swapped.errors[1].message


_BODY_THEN_MISSING_RETURN = """\
fn b(x: Opt[Int]) -> Int {
  let a = x.isSome()
  return 1
}
fn a(x: Int) -> Int {
  let y = x
}
"""


def test_the_carrier_keeps_the_first_errors_fix():
    """A fn body refusal now travels in the `RevlErrors` carrier even when it
    is alone, and the carrier mirrors the first error's fields; `fix` was the
    one field it dropped, which lost the agent payload's one-line rewrite."""
    one = RevlError("m.rvl", 2, "refused", hint="h", code="REVL",
                    fix="write `STRUCTURAL().indexOf(p)`")
    carrier = RevlErrors([one])
    assert carrier.fix == one.fix
    assert report(carrier)["diagnostics"][0]["fix"] == one.fix
