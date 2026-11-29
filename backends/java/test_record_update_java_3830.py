"""Functional record update `{r | f = e}` on the java tier (#3830,
docs/records.md §2).

The emitter gives every record class of an update-bearing document one
`with_<f>` copy method per field, and renders an update as one chained call
per updated field in source order. Java evaluates the receiver before the
arguments, so the base is evaluated once and before every replacement, and a
replacement that reads the base reads the untouched original.

The shape is pinned without a JDK; the behaviour (fresh value, base
untouched, several updates applied to the same base) runs on the JVM where
one is installed.
"""

from __future__ import annotations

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

fn mkpoint(a: Int, b: Int) -> Point { return { x: a, y: b } }
fn moved(p: Point) -> Point { return { p | x = p.x + 1 } }
fn swap(p: Point) -> Point { return { p | x = p.y, y = p.x } }
fn retire(q: Person) -> Person { return { q | age = q.age + 1, active = false } }
fn fresh(n: Int) -> Point { return { mkpoint(n, n) | y = 0 } }
fn twice(p: Point) -> Point { return { { p | x = 1 } | y = 2 } }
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


def test_update_renders_as_a_wither_chain_in_source_order():
    java = _java_source(DECLS)
    assert "return p.with_x(revlAdd(p.x, 1L));" in java
    assert "return p.with_x(p.y).with_y(p.x);" in java
    assert "return q.with_age(revlAdd(q.age, 1L)).with_active(false);" in java
    assert "return mkpoint(n, n).with_y(0L);" in java
    assert "return p.with_x(1L).with_y(2L);" in java


def test_a_document_without_an_update_emits_no_wither():
    java = _java_source("type Point = { x: Int, y: Int }\n"
                        "fn getx(p: Point) -> Int { return p.x }\n")
    assert "with_" not in java


@needs_jdk
def test_record_update_runs_on_java():
    status, message = RUNNERS["java"](compile_source(PROGRAM, "record_update_3830.rvl"))
    assert status == "pass", message
