"""Functional record update `{r | f = e}` on the java tier (#3830,
docs/records.md §2).

The emitter gives every record class of an update-bearing document one
`with_<f>` copy method per field, and renders an update as one chained call
per updated field in source order. Java evaluates the receiver before the
arguments, so the base is evaluated once and before every replacement, and a
replacement that reads the base reads the untouched original.

The shape is pinned without a JDK; the behaviour (fresh value, base
untouched, several updates applied to the same base) runs on the JVM where
one is installed, and so does the evaluation order: one update whose base
and two replacements fault distinctly (list index 5, integer `% 0`, list
index 7) reports the first operand evaluated, so making each fault in turn
reads the order off as base, first replacement, second replacement.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "tests") not in sys.path:
    sys.path.append(str(ROOT / "tests"))

from _load_by_path import load_by_path  # noqa: E402

javac_gate = load_by_path("javac_gate", HERE / "javac_gate.py")
emit = load_by_path("revl_java_emit_3830", HERE / "emit.py").emit

from revl.compiler import compile_source  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

needs_jdk = pytest.mark.skipif(javac_gate.JAVAC is None, reason=javac_gate.NO_JDK)

DECLS = """\
type Point = { x: Int, y: Int }
type Person = { name: Str, age: Int, active: Bool }
type Odd = { x: Int, with_x: Int }

fn mkpoint(a: Int, b: Int) -> Point { return { x: a, y: b } }
fn moved(p: Point) -> Point { return { p | x = p.x + 1 } }
fn swap(p: Point) -> Point { return { p | x = p.y, y = p.x } }
fn retire(q: Person) -> Person { return { q | age = q.age + 1, active = false } }
fn fresh(n: Int) -> Point { return { mkpoint(n, n) | y = 0 } }
fn twice(p: Point) -> Point { return { { p | x = 1 } | y = 2 } }
fn odd(o: Odd) -> Odd { return { o | x = o.with_x, with_x = o.x } }
fn with_x(p: Point) -> Point { return { p | y = p.x } }
fn capture(p: Point, _r: Point) -> Point { return { p | x = _r.y } }
fn late(p: Point) -> Point { return { p | x = 9, y = p.x } }
fn order(p: Point, i: Int, d: Int, j: Int) -> Point { return { [p][i] | x = 10 % d, y = [1][j] } }
"""

# Each probe calls `order` with some of its three operands faulting (base
# `[p][i]`, then `x = 10 % d`, then `y = [1][j]`) and prints the exception
# that reaches the harness: a division fault, or an index fault with its
# message, which names the index, so the base's fault (index 5) and the
# second replacement's (index 7) differ.
ORDER_HARNESS = """\
public class RunRecordUpdateOrder {
    static void probe(String name, java.util.function.Supplier<revl.Components.Point> call) {
        try { revl.Components.Point r = call.get(); System.out.println(name + " none " + r.x + " " + r.y); }
        catch (IndexOutOfBoundsException e) { System.out.println(name + " index " + e.getMessage()); }
        catch (ArithmeticException e) { System.out.println(name + " division"); }
    }
    public static void main(String[] args) {
        revl.Components.Point p = new revl.Components.Point(1L, 2L);
        probe("all-fault", () -> revl.Components.order(p, 5L, 0L, 7L));
        probe("replacements-fault", () -> revl.Components.order(p, 0L, 0L, 7L));
        probe("last-faults", () -> revl.Components.order(p, 0L, 1L, 7L));
        probe("none-faults", () -> revl.Components.order(p, 0L, 3L, 0L));
    }
}
"""

PROGRAM = DECLS + """
test "the update yields a copy with the field replaced" {
  let q = moved(mkpoint(1, 2))
  assert q.x == 2
  assert q.y == 2
  assert q == { x: 2, y: 2 }
}

test "the base is untouched" {
  let p = mkpoint(1, 2)
  let q = moved(p)
  assert p.x == 1
  assert p.y == 2
  assert q.x == 2
}

test "several updates read the same base, in source order" {
  let s = swap(mkpoint(1, 2))
  assert s.x == 2
  assert s.y == 1
}

test "several fields of a wider record" {
  let r = retire({ name: "a", age: 64, active: true })
  assert r.name == "a"
  assert r.age == 65
  assert r.active == false
}

test "a field named like a copy method does not clash with it" {
  let o = odd({ x: 1, with_x: 2 })
  assert o.x == 2
  assert o.with_x == 1
}

test "a replacement reads the original base, not an earlier copy" {
  let p = mkpoint(1, 2)
  let q = late(p)
  assert q.x == 9
  assert q.y == 1
  assert p == { x: 1, y: 2 }
}

test "a user fn and a parameter named like the copy machinery" {
  let w = with_x(mkpoint(1, 2))
  assert w == { x: 1, y: 1 }
  let c = capture(mkpoint(1, 2), mkpoint(3, 4))
  assert c == { x: 4, y: 2 }
}

test "a call base and a nested update" {
  let f = fresh(3)
  assert f.x == 3
  assert f.y == 0
  let t = twice(mkpoint(7, 7))
  assert t.x == 1
  assert t.y == 2
}
"""


def _java_source(src: str) -> str:
    out = emit(compile_source(src, "record_update_3830.rvl"))
    return out if isinstance(out, str) else "\n".join(map(str, out.values()))


def test_record_classes_carry_one_wither_per_field():
    java = _java_source(DECLS)
    assert "public Point with_x(long x) {" in java
    assert "return new Point(x, this.y);" in java
    assert "public Point with_y(long y) {" in java
    assert "return new Point(this.x, y);" in java
    assert "public Person with_name(String name) {" in java
    assert "return new Person(name, this.age, this.active);" in java
    # a field and a method may share a name in Java, so a user field spelled
    # like a copy method clashes with nothing
    assert "public Odd with_x(long x) {" in java
    assert "public Odd with_with_x(long with_x) {" in java
    assert "return o.with_x(o.with_x).with_with_x(o.x);" in java


def test_update_renders_as_a_wither_chain_in_source_order():
    java = _java_source(DECLS)
    assert "return p.with_x(revlAdd(p.x, 1L));" in java
    assert "return p.with_x(p.y).with_y(p.x);" in java
    assert "return q.with_age(revlAdd(q.age, 1L)).with_active(false);" in java
    assert "return mkpoint(n, n).with_y(0L);" in java
    assert "return p.with_x(1L).with_y(2L);" in java
    # the base is the receiver and every replacement an argument, so Java's own
    # receiver-then-arguments order is the one docs/records.md section 2 asks for
    assert ("return (java.util.List.of(p)).get((int)(i)).with_x((10L % d))"
            ".with_y((java.util.List.of(1L)).get((int)(j)));") in java
    # each later replacement is an argument of a call on the previous copy,
    # yet reads the base itself, never that copy
    assert "return p.with_x(9L).with_y(p.x);" in java
    # the user fn `with_x` is a static of the document class, the copy method
    # an instance method of the record class: distinct, and no temporary
    assert "public static Point with_x(Point p) {" in java
    assert "return p.with_x(_r.y);" in java


def test_a_document_without_an_update_emits_no_wither():
    java = _java_source("type Point = { x: Int, y: Int }\n"
                        "fn getx(p: Point) -> Int { return p.x }\n")
    assert "with_" not in java


@needs_jdk
def test_record_update_runs_on_java():
    status, message = RUNNERS["java"](compile_source(PROGRAM, "record_update_3830.rvl"))
    assert status == "pass", message


@needs_jdk
def test_evaluation_order_is_base_then_replacements_left_to_right(tmp_path):
    out = javac_gate.compile_unit(tmp_path, _java_source(DECLS))
    harness = tmp_path / "RunRecordUpdateOrder.java"
    harness.write_text(ORDER_HARNESS, encoding="utf-8")
    compiled = subprocess.run(
        [javac_gate.JAVAC, "--release", javac_gate.RELEASE, "-cp", str(out),
         "-d", str(out), str(harness)],
        capture_output=True, text=True, timeout=600)
    assert compiled.returncode == 0, compiled.stderr
    run = subprocess.run(
        [javac_gate.JAVA, "-cp", str(out), "RunRecordUpdateOrder"],
        capture_output=True, text=True, timeout=600)
    assert run.returncode == 0, run.stderr + run.stdout
    # an index fault prints the JDK's message; its first number is the index
    reported = {
        name: re.sub(r"index \D*(\d+).*", r"index \1", outcome)
        for name, outcome in (line.split(" ", 1) for line in run.stdout.splitlines())
    }
    # the first operand evaluated is the first to fault: the base, then the
    # replacement written first, then the one written second
    assert reported == {
        "all-fault": "index 5",
        "replacements-fault": "division",
        "last-faults": "index 7",
        "none-faults": "none 1 1",
    }
