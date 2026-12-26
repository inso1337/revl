"""The stdlib DERIVED module (stdlib/derived.rvl, docs/stdlib-derived.md).

A derived value records the input versions it used and reads `Current`,
`Stale` or `Retracted` against the store as it is now. The module adds no
syntax and no checker rule; taint is the existing flow walk.

Checked here:

  * a derived value computed from an `Untrusted[Str]` input is still untrusted:
    a `Trusted[T]` sink refuses the value read back with G9, and the negative
    control (a clean input) is admitted;
  * an explicit `endorse` declassification admits the same flow;
  * the shipped example compiles.

The module's own behaviour (current / stale / undo / retracted) is pinned by
the `test` blocks in stdlib/derived.rvl, run by `revl test`.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files  # noqa: E402

DERIVED = ROOT / "stdlib" / "derived.rvl"

PRELUDE = """\
use "stdlib/derived.rvl" { inputs_empty, supersede_in, derive, derived_get, Reading, Derived, InputStore }

extern emission[web] fn fetch(url: Str) -> Untrusted[Str] = @py { return "" }
extern emission[shell] fn run(cmd: Trusted[Str]) = @py { return }

service Ops { emission fn go(url: Str) -> Str }
"""


def _consumer(tmp_path, body: str) -> Path:
    (tmp_path / "stdlib").mkdir()
    (tmp_path / "stdlib" / "derived.rvl").write_text(
        DERIVED.read_text(encoding="utf-8"), encoding="utf-8")
    main = tmp_path / "main.rvl"
    main.write_text(PRELUDE + body, encoding="utf-8")
    return main


def _body(source: str) -> str:
    return """\
component A provides ops: Ops {
  provide ops {
    fn go(url) {
      let u = %s
      let s = supersede_in(inputs_empty(), "a", u)
      let d = derive(s, ["a"], "quote: " + u)
      let v = match derived_get(s, d) { Current(x) => x, Stale(_) => "", Retracted(_) => "" }
      emit run(v)
      return ""
    }
  }
}
""" % source


def test_a_value_derived_from_an_untrusted_input_stays_untrusted(tmp_path):
    with pytest.raises(RevlError) as excinfo:
        compile_files([str(_consumer(tmp_path, _body("emit fetch(url)")))])
    assert excinfo.value.code == "G9"
    assert "untrusted" in excinfo.value.message.lower()


def test_a_value_derived_from_a_clean_input_reaches_the_trusted_sink(tmp_path):
    compile_files([str(_consumer(tmp_path, _body('"public"')))])


def test_a_declared_declassification_admits_the_derived_value(tmp_path):
    main = _consumer(tmp_path, _body(
        'endorse[web](emit fetch(url), reason = "checked by the operator")'))
    text = main.read_text(encoding="utf-8").replace(
        "service Ops { emission fn go(url: Str) -> Str }",
        "service Ops { emission endorse[web] fn go(url: Str) -> Str }")
    main.write_text(text, encoding="utf-8")
    compile_files([str(main)])


def test_the_example_compiles():
    ir = compile_files([str(ROOT / "examples" / "derived_quote.rvl")])
    names = {c.get("name") for c in ir["components"]}
    assert "Quotes" in names
