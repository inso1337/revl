r"""The stdlib REGEX module (stdlib/regex.rvl): regular expressions over a portable subset.

The stdlib had no pattern matching on text beyond `contains`, `split` and fixed
prefixes, so every port hand-wrote a 10-15 line scanner per pattern. The module
is a small Pike VM in PURE revl (no `@py`, no `@<backend>` body), so the answer
for a pattern cannot depend on a host regex engine: the same table below gives
the same answers on every tier it runs on.

The subset: literals, `.`, classes with ranges and negation, `\d \w \s` and
their negations, `^ $`, `* + ?`, counted repeats, capturing and non-capturing
groups, alternation. No backreferences, lookaround, lazy quantifiers or flags.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

MODULE = ROOT / "stdlib" / "regex.rvl"
STR = ROOT / "stdlib" / "str.rvl"

PROGRAM = r'''use "stdlib/regex.rvl" { regex_match, regex_find, regex_find_all, regex_check, RegexMatch }
use "stdlib/str.rvl" { str_newline, str_tab }

fn found(p: Str, s: Str) -> Str {
  return match regex_find(p, s) { Some(m) => m.text, None => "<none>" }
}

fn span(p: Str, s: Str) -> Str {
  return match regex_find(p, s) {
    Some(m) => m.start.to_str().concat(":").concat(m.end.to_str()),
    None => "<none>",
  }
}

fn group(p: Str, s: Str, k: Int) -> Str {
  return match regex_find(p, s) { Some(m) => m.groups[k], None => "<none>" }
}

fn all(p: Str, s: Str) -> Str {
  var texts: List[Str] = []
  for (m of regex_find_all(p, s)) { texts = texts.push(m.text) }
  return texts.join("|")
}

fn count(p: Str, s: Str) -> Int {
  return regex_find_all(p, s).length()
}

fn groups_of(p: Str) -> Int {
  return match regex_check(p) { Ok(n) => n, Err(e) => -1 }
}

fn bad(p: Str) -> Bool {
  return match regex_check(p) { Ok(n) => false, Err(e) => e.length() > 0 }
}

test "literals and a whole-string match" {
  assert regex_match("abc", "abc")
  assert !regex_match("abc", "abcd")
  assert !regex_match("abc", "xabc")
  assert found("bc", "abcd") == "bc"
  assert span("bc", "abcd") == "1:3"
}

test "a class with a range" {
  assert regex_match("[a-c]+", "abcab")
  assert !regex_match("[a-c]+", "abd")
  assert found("[0-9a-f]+", "xx3fz") == "3f"
  assert regex_match("[^0-9]*", "abc")
  assert !regex_match("[^0-9]*", "a1")
  assert regex_match("[-a]+", "-a-")
  assert regex_match("[a-]+", "a-")
  assert regex_match("[\d_]+", "1_2")
  assert regex_match("[à-ÿ]+", "éè")
}

test "an empty match" {
  assert found("a*", "bbb") == ""
  assert span("a*", "bbb") == "0:0"
  assert regex_match("", "")
  assert regex_match("x*", "")
  assert found("", "abc") == ""
  assert span("$", "abc") == "3:3"
}

test "no match" {
  assert found("z", "abc") == "<none>"
  assert count("z", "abc") == 0
  assert !regex_match("a+", "")
  assert found("a", "") == "<none>"
}

test "anchors" {
  assert found("^a", "ba") == "<none>"
  assert found("^b", "ba") == "b"
  assert found("a$", "aab") == "<none>"
  assert span("a$", "baa") == "2:3"
  assert count("^a", "aaa") == 1
}

test "star plus and optional are greedy" {
  assert found("a+", "baaa") == "aaa"
  assert found("<.*>", "<a><b>") == "<a><b>"
  assert found("colou?r", "a color") == "color"
  assert found("colou?r", "a colour") == "colour"
  assert regex_match("ab*c", "ac")
  assert !regex_match("ab+c", "ac")
}

test "counted repeats" {
  assert regex_match("a{3}", "aaa")
  assert !regex_match("a{3}", "aa")
  assert !regex_match("a{3}", "aaaa")
  assert regex_match("a{2,}", "aaaaa")
  assert !regex_match("a{2,}", "a")
  assert regex_match("a{1,2}b", "aab")
  assert !regex_match("a{1,2}b", "aaab")
  assert found("a{0}b", "ab") == "b"
  assert found("(ab){2}", "abababx") == "abab"
}

test "groups" {
  assert group("(a+)(b+)", "xaabbb", 0) == "aa"
  assert group("(a+)(b+)", "xaabbb", 1) == "bbb"
  assert group("(?:a)(b)", "ab", 0) == "b"
  assert group("(a)?b", "b", 0) == ""
  assert group("(a|b)+", "abab", 0) == "b"
  assert groups_of("(a)(b(c))") == 3
  assert groups_of("(?:a)b") == 0
}

test "the csrf token example" {
  let h = "0123456789abcdef"
  let tok = h + h + h + h
  let page = "<input name=\"csrf\" value=\"" + tok + "\">"
  let pat = "name=\"csrf\" value=\"([0-9a-f]{64})\""
  assert group(pat, page, 0) == tok
  assert found(pat, "name=\"csrf\" value=\"abc\"") == "<none>"
}

test "alternation is ordered" {
  assert found("a|ab", "ab") == "a"
  assert found("ab|a", "ab") == "ab"
  assert regex_match("cat|dog", "dog")
  assert regex_match("a|ab", "ab")
  assert found("x(a|b)y|z", "--z--xby") == "z"
}

test "find_all" {
  assert all("[0-9]+", "a1b22c333") == "1|22|333"
  assert all("a*", "baaa") == "|aaa|"
  assert count("a*", "baaa") == 3
  assert count("", "ab") == 3
  assert all("\w+", "hi, there you") == "hi|there|you"
}

test "escapes and shorthand classes" {
  let nl = str_newline()
  let tab = str_tab()
  assert regex_match("\d+", "123")
  assert !regex_match("\d+", "12a")
  assert regex_match("\D+", "ab")
  assert regex_match("\.", ".")
  assert !regex_match("\.", "x")
  assert regex_match("a\tb", "a" + tab + "b")
  assert regex_match("a\nb", "a" + nl + "b")
  assert regex_match("\w+\s\w+", "hi there")
  assert !regex_match("\W", "_")
  assert regex_match("\S+", "ab")
  assert regex_match("\(\)", "()")
  assert regex_match("\\\\", "\\")
  assert regex_match("a\{2\}", "a{2}")
}

test "a line ending stops the dot but not a class" {
  let nl = str_newline()
  assert !regex_match("a.b", "a" + nl + "b")
  assert regex_match("a[^x]b", "a" + nl + "b")
  assert regex_match("a\sb", "a" + nl + "b")
  assert all("[^\r\n]+", "one" + nl + "two") == "one|two"
}

test "a pattern outside the subset is refused" {
  assert bad("(a")
  assert bad("a)")
  assert bad("[a")
  assert bad("[]")
  assert bad("[z-a]")
  assert bad("[\d-z]")
  assert bad("*a")
  assert bad("a**")
  assert bad("a*?")
  assert bad("^*")
  assert bad("a{2,1}")
  assert bad("a{")
  assert bad("a{1001}")
  assert bad("(a)\1")
  assert bad("\b")
  assert bad("(?=a)")
  assert bad("a\\")
  assert groups_of("a)") == -1
  assert !regex_match("(a", "(a")
  assert found("(a", "(a") == "<none>"
  assert count("(a", "(a") == 0
}

test "nested quantifiers and overlap terminate (ReDoS shapes)" {
  var s = ""
  var i = 0
  while (i < 300) {
    s = s.concat("a")
    i += 1
  }
  assert regex_match("(a*)*", s)
  assert regex_match("(a|aa)*", s)
  assert regex_match("(a+)+", s)
  assert !regex_match("(a*)*b", s)
  assert !regex_match("(a|aa)*b", s)
  assert !regex_match("(a+)+b", s)
  assert found("(a|aa)*b", s) == "<none>"
  assert regex_match("(a*)*", "")
  assert regex_match("a{100}", s.slice(0, 100))
  assert !regex_match("a{100}", s.slice(0, 99))
}
'''

TIERS = ("py", "ts", "go", "wasm")
# java is absent on purpose: the java tier cannot compile any program that
# `use`s stdlib/str.rvl yet (javac refuses `dedent`'s untyped list loop), and
# this program imports str_newline/str_tab from it — the same defect
# tests/test_2285_str_char_control_cross_tier.py enumerates for its own
# stdlib-using program. rust runs the full table under REVL_CROSS_TIER_SLOW=1.
SLOW_TIERS = ("rust",)


@pytest.fixture(scope="module")
def ir(tmp_path_factory):
    # `use` resolves relative to the importing file, so the stdlib files sit
    # beside the program.
    d = tmp_path_factory.mktemp("regex_stdlib")
    (d / "stdlib").mkdir()
    for f in (MODULE, STR):
        (d / "stdlib" / f.name).write_text(f.read_text(encoding="utf-8"),
                                           encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(PROGRAM, encoding="utf-8")
    return compile_files([str(main)])


@pytest.mark.parametrize("tier", TIERS)
def test_the_pattern_table_answers_the_same_on_every_tier(tier: str, ir: dict):
    status, message = RUNNERS[tier](ir)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier}: {message}"


_SLOW = pytest.mark.skipif(not os.environ.get("REVL_CROSS_TIER_SLOW"),
                           reason="set REVL_CROSS_TIER_SLOW=1 (cargo/javac are slow)")


@_SLOW
@pytest.mark.parametrize("tier", SLOW_TIERS)
def test_the_pattern_table_on_the_slow_tiers(tier: str, ir: dict):
    status, message = RUNNERS[tier](ir)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier}: {message}"


def test_module_is_pure_revl_no_backend_body():
    text = MODULE.read_text(encoding="utf-8")
    for marker in ("= @py", "= @ts", "= @rs", "= @go", "= @java", "= @wasm",
                   "extern fn", "extern pure fn"):
        assert marker not in text, f"the module must stay pure revl, found {marker!r}"


def test_module_introduces_no_externs(ir: dict):
    assert ir.get("externs", []) == []
