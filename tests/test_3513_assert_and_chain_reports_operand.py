"""Issue #3513: a failed `assert a && b` reports which operand was false, with
its values.

Before, an `assert` over a top-level `&&` printed only "assertion failed": no
expression, no operand, no values — while a single comparison printed both
sides. The author had to split the line into two `assert`s and rerun to learn
which half failed.

At lowering, a top-level `&&` chain in an `assert` is split into one assert
step per operand (left to right). Every step keeps the whole chain as
`source` and adds its own `operand` text, so the failure shows the chain,
names the first false operand under it (`failed: b == 2`) and gives that
operand's values exactly as a single comparison does (`left = 1`,
`right = 2`). Short-circuit semantics are unchanged: the first false operand's
assert raises first. Single comparisons and bare Bool exprs are lowered
exactly as before (one step, no `operand` key).

Checked here (py tier via run_py, ts tier via run_ts):
  * the issue's exact repro: `assert a == 1 && b == 2` fails with the chain,
    `failed: b == 2` and both values in the message;
  * a three-operand chain reports the FIRST false operand;
  * a passing `&&` chain passes;
  * a single comparison still reports as before;
  * the IR for a non-`&&` assert is one assert step, unchanged;
  * an ordering or bare Bool operand is named on both tiers;
  * a `lifecycle test` body splits the same way.
"""

from __future__ import annotations

import sys

import pytest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_source  # noqa: E402
from revl.test import _ANSI, run_py, run_ts  # noqa: E402


def _run(src: str, capsys):
    """run_py prints the per-test FAIL lines (with the assert message) to
    stdout; the returned detail carries only the summary. Capture both."""
    ir = compile_source(src, "f.rvl")
    verdict, _detail = run_py(ir)
    out = capsys.readouterr().out
    return ir, verdict, out


def test_issue_repro_reports_the_false_operand_with_values(capsys):
    _, verdict, out = _run(
        "fn one() -> Int { return 1 }\n"
        "test \"and\" {\n"
        "  let a = one()\n"
        "  let b = one()\n"
        "  assert a == 1 && b == 2\n"
        "}\n", capsys)
    assert verdict == "fail"
    # the chain as written, then the operand that was false and its values
    assert ("FAIL and: f.rvl:5: assert a == 1 && b == 2\n"
            "  failed: b == 2\n"
            "  left  = 1\n"
            "  right = 2\n") in out, out


def test_three_operand_chain_reports_the_first_false_one(capsys):
    _, verdict, out = _run(
        "test \"chain\" { assert 1 == 1 && 2 == 2 && 3 == 4 }\n", capsys)
    assert verdict == "fail"
    assert "  failed: 3 == 4\n" in out, out
    assert "left  = 3" in out and "right = 4" in out, out


def test_second_operand_false_reports_the_second(capsys):
    _, verdict, out = _run(
        "test \"chain\" { assert 1 == 1 && 2 == 3 }\n", capsys)
    assert verdict == "fail"
    assert "  failed: 2 == 3\n" in out, out


def test_passing_and_chain_passes(capsys):
    _, verdict, out = _run(
        "fn one() -> Int { return 1 }\n"
        "test \"ok\" { assert one() == 1 && one() == 1 }\n", capsys)
    assert verdict == "pass", out


def test_single_comparison_unchanged(capsys):
    ir, verdict, out = _run("test \"s\" { assert 1 == 2 }\n", capsys)
    assert verdict == "fail"
    assert "1 == 2" in out and "left  = 1" in out, out
    # exactly one assert step, carrying the source position/text (#3499)
    steps = [s for t in ir["tests"] for s in t["body"] if s["step"] == "assert"]
    assert len(steps) == 1
    assert steps[0]["step"] == "assert" and "expr" in steps[0]
    assert steps[0]["line"] == 1 and steps[0]["source"] == "1 == 2"
    # a single comparison is not a chain: nothing to name, no `failed:` line
    assert "operand" not in steps[0]
    assert "failed:" not in out, out


def test_and_chain_splits_into_one_step_per_operand(capsys):
    ir, verdict, _ = _run(
        "test \"c\" { assert 1 == 1 && 2 == 2 && 3 == 3 }\n", capsys)
    assert verdict == "pass"
    steps = [s for t in ir["tests"] for s in t["body"] if s["step"] == "assert"]
    assert len(steps) == 3
    assert all(s["step"] == "assert" and "expr" in s for s in steps)
    # every step keeps the statement's own source and line, plus its operand
    assert [(s["line"], s["source"], s["operand"]) for s in steps] == [
        (1, "1 == 1 && 2 == 2 && 3 == 3", "1 == 1"),
        (1, "1 == 1 && 2 == 2 && 3 == 3", "2 == 2"),
        (1, "1 == 1 && 2 == 2 && 3 == 3", "3 == 3")]


def test_bare_bool_operand_in_chain_stays_plain(capsys):
    ir, verdict, out = _run(
        "test \"b\" { let flag = false\n assert 1 == 1 && flag }\n", capsys)
    assert verdict == "fail"
    steps = [s for t in ir["tests"] for s in t["body"] if s["step"] == "assert"]
    assert len(steps) == 2
    # a non-comparison operand is named, with no values to show
    assert "FAIL b: f.rvl:2: assert 1 == 1 && flag\n  failed: flag\n" in out, out
    assert "left  =" not in out, out


def _chain_program(x: int, y: int) -> str:
    return (
        "fn ex() -> Int { return %d }\n"
        "fn ey() -> Int { return %d }\n"
        "test \"pick\" {\n"
        "  let x = ex()\n"
        "  let y = ey()\n"
        "  assert x == 1 && y == 1\n"
        "}\n" % (x, y))


def test_each_operand_names_itself_on_py(capsys):
    """Which operand was false is in the failure: two programs failing on
    different operands of the same chain print the same chain and a
    different `failed:` line."""
    _, verdict, first = _run(_chain_program(2, 1), capsys)
    assert verdict == "fail"
    _, verdict, second = _run(_chain_program(1, 2), capsys)
    assert verdict == "fail"
    head = "f.rvl:6: assert x == 1 && y == 1\n"
    assert head + "  failed: x == 1\n" in first, first
    assert "failed: y == 1" not in first, first
    assert head + "  failed: y == 1\n" in second, second
    assert "failed: x == 1" not in second, second


def _ts_failure(source: str, capsys) -> str:
    """The failure vitest reports for the one failing test (its report is on
    stdout): the `AssertionError:` line and the lines of the emitted message
    under it. vitest also prints a code frame holding every `expect`, which
    is not read here. run_ts sets `CI`, and under `CI` vitest colours that
    line (`\x1b[31m\x1b[1mAssertionError\x1b[22m:`), so the escapes go
    before the line is matched."""
    verdict, detail = run_ts(compile_source(source, "f.rvl"))
    out = capsys.readouterr().out
    if verdict == "skip":
        pytest.skip(detail)
    assert verdict == "fail", detail
    lines = _ANSI.sub("", out + detail).splitlines()
    starts = [k for k, ln in enumerate(lines)
              if ln.strip().startswith("AssertionError:")]
    assert starts, out + detail
    return "\n".join(ln.strip() for ln in lines[starts[0]:starts[0] + 4])


def test_each_operand_names_itself_on_ts(capsys):
    """The same two programs on the ts tier."""
    first = _ts_failure(_chain_program(2, 1), capsys)
    second = _ts_failure(_chain_program(1, 2), capsys)
    head = "AssertionError: f.rvl:6: assert x == 1 && y == 1\n"
    assert first.startswith(head + "failed: x == 1\nleft  = 2\nright = 1"), first
    assert second.startswith(head + "failed: y == 1\nleft  = 2\nright = 1"), second


def test_parenthesised_chain_operands_keep_their_own_text(capsys):
    """A parenthesised `&&` inside the chain flattens like the rest, and each
    of its operands still names its own text. The chain that crosses a line
    reads on one line, at the line of its `assert`."""
    ir, verdict, out = _run(
        "test \"p\" { assert (1 == 1 && 2 == 2) &&\n  3 == 4 }\n", capsys)
    assert verdict == "fail"
    steps = [s for t in ir["tests"] for s in t["body"] if s["step"] == "assert"]
    chain = "(1 == 1 && 2 == 2) && 3 == 4"
    assert [(s["line"], s["source"], s["operand"]) for s in steps] == [
        (1, chain, "1 == 1"), (1, chain, "2 == 2"), (1, chain, "3 == 4")]
    assert f"f.rvl:1: assert {chain}\n  failed: 3 == 4\n" in out, out


_MIXED = (
    "fn one() -> Int { return 1 }\n"
    "test \"mixed\" {\n"
    "  let a = one()\n"
    "  let ok = a == %d\n"
    "  assert ok && a > %d\n"
    "}\n")


def test_ordering_operand_is_named_with_its_values_on_py(capsys):
    _, verdict, out = _run(_MIXED % (1, 1), capsys)
    assert verdict == "fail"
    assert ("FAIL mixed: f.rvl:5: assert ok && a > 1\n"
            "  failed: a > 1\n"
            "  left  = 1\n"
            "  right = 1\n") in out, out


def test_ordering_operand_is_named_with_its_values_on_ts(capsys):
    """An ordering is not an equality, so in a test body it keeps vitest's
    truthy matcher; the message still names the operand and both values."""
    message = _ts_failure(_MIXED % (1, 1), capsys)
    assert message.startswith(
        "AssertionError: f.rvl:5: assert ok && a > 1\n"
        "failed: a > 1\n"
        "left  = 1\n"
        "right = 1"), message


def test_bare_bool_operand_is_named_on_ts(capsys):
    message = _ts_failure(_MIXED % (2, 0), capsys)
    assert message.startswith(
        "AssertionError: f.rvl:5: assert ok && a > 0\n"
        "failed: ok"), message
    assert "left  =" not in message, message


_LIFECYCLE = (
    "service Box { fn n() -> Int }\n"
    "component BoxC provides box: Box {\n"
    "  provide box { fn n() = 1 }\n"
    "}\n"
    "lifecycle test \"life\" {\n"
    "  load BoxC\n"
    "  let k = call box.n()\n"
    "  assert k == 1 &&\n"
    "    k == 2\n"
    "  unload BoxC\n"
    "}\n")


def test_lifecycle_body_splits_the_chain_like_a_plain_test():
    """A `lifecycle test` body lowers the chain to the same steps: one per
    operand, in place, each with the chain on one line and its own operand."""
    ir = compile_source(_LIFECYCLE, "f.rvl")
    body = ir["tests"][0]["body"]
    assert [s["step"] for s in body] == [
        "load", "call", "assert", "assert", "unload"]
    steps = [s for s in body if s["step"] == "assert"]
    assert [(s["file"], s["line"], s["source"], s["operand"]) for s in steps] == [
        ("f.rvl", 8, "k == 1 && k == 2", "k == 1"),
        ("f.rvl", 8, "k == 1 && k == 2", "k == 2")]
    assert [s["expr"]["right"]["value"] for s in steps] == [1, 2]


def test_lifecycle_chain_names_the_operand_on_ts(capsys):
    """The ts lifecycle driver renders the assert as a plain test does."""
    message = _ts_failure(_LIFECYCLE, capsys)
    assert message.startswith(
        "AssertionError: f.rvl:8: assert k == 1 && k == 2\n"
        "failed: k == 2\n"
        "left  = 1\n"
        "right = 2"), message
