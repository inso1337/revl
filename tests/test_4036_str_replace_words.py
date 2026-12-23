"""`replace` in stdlib/str.rvl (issue #4036, docs/stdlib-str.md).

The same revl `test` blocks run on every tier this machine has, so a pass on
two tiers is the same answer on both.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

STR_MODULE = (ROOT / "stdlib" / "str.rvl").read_text(encoding="utf-8")
TIERS = ("py", "ts", "go", "rust", "java", "wasm")

REPLACE_PROGRAM = """\
use "stdlib/str.rvl" { replace }

fn xml_text(s: Str) -> Str {
  return replace(replace(s, "&", "&amp;"), "<", "&lt;")
}

test "the issue's example: text for XML" {
  assert xml_text("a < b && c") == "a &lt; b &amp;&amp; c"
}

test "every occurrence, at the start, in the middle and at the end" {
  assert replace("a.b.a", "a", "xy") == "xy.b.xy"
  assert replace("a.b.c", ".", "") == "abc"
  assert replace("abc", "abc", "z") == "z"
}

test "matches do not overlap and are taken from the left" {
  assert replace("aaa", "aa", "b") == "ba"
  assert replace("aaaa", "aa", "b") == "bb"
}

test "inserted text is not searched again" {
  assert replace("aba", "a", "aa") == "aabaa"
  assert replace("aab", "ab", "b") == "ab"
}

test "no match, an empty string and an empty old leave s unchanged" {
  assert replace("abc", "x", "y") == "abc"
  assert replace("ab", "abc", "y") == "ab"
  assert replace("", "a", "b") == ""
  assert replace("abc", "", "-") == "abc"
  assert replace("", "", "-") == ""
}

test "old and new are plain text, not patterns" {
  assert replace("a.b+c", ".", "$&") == "a$&b+c"
  assert replace("a+b", "+", "$1") == "a$1b"
  assert replace("%d", "%", "%%") == "%%d"
}

test "non-ASCII text" {
  assert replace("héé", "é", "e") == "hee"
  assert replace("日本.語", "本", "x") == "日x.語"
  assert replace("a\U0001f600b\U0001f600", "\U0001f600", "é") == "aébé"
}
"""


def _check(tier: str, program: str) -> None:
    ir = compile_source(program, "str_4036.rvl",
                        modules={"stdlib/str.rvl": STR_MODULE})
    status, message = RUNNERS[tier](ir)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier}: {message}"


@pytest.mark.parametrize("tier", TIERS)
def test_replace_on_every_tier(tier: str):
    _check(tier, REPLACE_PROGRAM)
