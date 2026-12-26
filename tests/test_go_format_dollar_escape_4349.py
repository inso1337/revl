"""Issue #4349: the go component emitter mis-scans the A4 `$$` escape.

The frontend escapes a literal `$` as `$$` in a `format` node's template
(guarantee A4; `src/revl/lower.py` builds the node with
`value.replace("$", "$$")` on every text part). `backends/go/emit.py`'s
`_format` scanned for `$` followed by a digit to find `$N` placeholders but
never checked for `$$` first, so the SECOND dollar of an escaped pair started
a phantom placeholder that ate the following digits and an argument:

  source  `cost: $9.99 for ${item}`  ->  IR template `cost: $$9.99 for $0`
  base    fmt.Sprintf("cost: $%v.99 for %v", item)   (one arg, two verbs)
  fixed   ("cost: $9.99 for " + item)

A trailing escaped dollar was wrong even without a digit after it: IR
`price: $$` (source `price: $`) rendered both dollars instead of one. The
fn-body path is NOT affected: v3 `interp` nodes carry raw text parts, not an
escaped template, and `_go_v3_interp` never scans for `$N`. Only the
component/method-path `format` node reaches `_format`.

The unit cases drive `_format` with the exact IR templates the lowerer
builds; the end-to-end case runs a provide method whose body returns
backtick templates on go, py and ts and asserts the runtime strings.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _backend_import import backend_emitter  # noqa: E402
from revl import compile_source  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

emit = backend_emitter("go")


def test_issue_template_with_typed_arg_renders_one_literal_dollar():
    # The IR template the lowerer builds for source `cost: $9.99 for ${item}`.
    got = emit._format("cost: $$9.99 for $0", ["item"], ["Str"])
    assert got == '("cost: $9.99 for " + item)'


def test_issue_template_with_untyped_arg_falls_back_with_one_verb():
    got = emit._format("cost: $$9.99 for $0", ["item"], [None])
    assert got == 'fmt.Sprintf("cost: $9.99 for %v", item)'


def test_trailing_escaped_dollar_renders_one_dollar():
    assert emit._format("price: $$", [], []) == 'fmt.Sprintf("price: $")'


def test_escaped_dollar_zero_is_literal_not_a_placeholder():
    got = emit._format("$$0 is literal $0", ["item"], ["Str"])
    assert got == '("$0 is literal " + item)'


def test_percent_escaping_is_preserved_around_the_escape():
    assert emit._format("100$$ %", [], []) == 'fmt.Sprintf("100$ %%")'


def test_placeholder_mapping_is_unchanged_without_literal_dollars():
    # Control: no `$$` anywhere — the k-th placeholder still takes the k-th
    # argument, so this passes on the base emitter too.
    got = emit._format("$0 + $1", ["a", "b"], ["Str", "Str"])
    assert got == '(a + " + " + b)'


COMPONENT = """
service Pricer {
  fn price(item: Str) -> Str
  fn literal0(item: Str) -> Str
  fn trailing() -> Str
  fn fallback(xs: List[Int]) -> Str
}
component P provides pricer: Pricer {
  provide pricer {
    fn price(item) { return `cost: $9.99 for ${item}` }
    fn literal0(item) { return `$0 is literal ${item}` }
    fn trailing() { return `price: $` }
    fn fallback(xs) { return `sum: $5 from ${xs}` }
  }
}
"""


def test_component_emission_has_no_phantom_placeholder():
    code = emit.emit(compile_source(COMPONENT, "t.rvl"))
    assert '("cost: $9.99 for " + item)' in code
    assert '("$0 is literal " + item)' in code
    assert 'fmt.Sprintf("price: $")' in code
    # The List-typed arg cannot join the `+` chain, so it takes the Sprintf
    # fallback — with exactly one verb for its one argument.
    assert 'fmt.Sprintf("sum: $5 from %v", xs)' in code
    assert "cost: $%v" not in code
    assert "price: $$" not in code


RUN_DOC = COMPONENT + """
lifecycle test "A4 literal dollars in a provide method" {
  load P
  let a = call pricer.price("book")
  assert a == "cost: $9.99 for book"
  let b = call pricer.literal0("book")
  assert b == "$0 is literal book"
  let c = call pricer.trailing()
  assert c == "price: $"
}
"""


@pytest.mark.parametrize("tier", ("go", "py", "ts"))
def test_provide_method_template_runs_on_every_tier(tier):
    status, message = RUNNERS[tier](compile_source(RUN_DOC, "t.rvl"))
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier}: {message}"
