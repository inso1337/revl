"""The `SW` exporter reaches a witnessed site under a provide method's `if`
arm, and only there (issue #3339).

Since #3339 a provide method may register a bracket under an `if` or `else`
arm, and the checker's witnessed-site guard decides a site there as at the
method's top level, so `diff_corpus.export` emits an `SW` row for it, keyed by
its arm path. An `if` in the activation body is a component guard: an effect
in a guard is refused with G6 before the witnessed-site rule is reached, so it
must yield no `SW` row (a G4 `fail` there would contradict the reference).
"""

from __future__ import annotations

import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from _load_by_path import load_by_path  # noqa: E402

EXTERNS = """\
type E = { code: Str }
extern pure fn unput(k: Str) -> Unit = @py {
    return
}
extern witnessed[store] fn put_w(k: Str) -> Result[Str, E]
  undo unput(result) = @py {
    return Ok(k)
}
"""

ACTIVATION_GUARD = EXTERNS + """\
component C {
  if (1 == 1) {
    effect put_w("a") undo unput("a")
  }
}
"""

METHOD_ARM = EXTERNS + """\
service W { emission fn put(k: Str) }
component C provides w: W {
  provide w { fn put(k) {
      if (k != "") {
        effect put_w(k) undo unput(k)
      }
  } }
}
"""

METHOD_ELSE_IF = EXTERNS + """\
service W { emission fn put(k: Str) }
component C provides w: W {
  provide w { fn put(k) {
      if (k == "") {
        return
      } else if (k == "a") {
        effect put_w(k) undo unput(k)
      } else {
        effect put_w(k)
      }
  } }
}
"""


@pytest.fixture(scope="module")
def harness():
    return load_by_path("formal_diff_corpus_sw_arm_3339",
                        ROOT / "formal" / "harness" / "diff_corpus.py")


def _sw_rows(harness, tmp_path, text: str) -> list[list[str]]:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "probe.rvl").write_text(text, encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(harness, "REPO", tmp_path)
        mp.setattr(harness, "CORPUS_DIRS", ("corpus",))
        with redirect_stdout(io.StringIO()):
            rows, _facts, _census = harness.export()
    return [r.split("\t") for r in rows if r.startswith("SW\t")]


def test_an_activation_guard_yields_no_sw_row(harness, tmp_path):
    assert _sw_rows(harness, tmp_path, ACTIVATION_GUARD) == []


def test_a_method_arm_site_yields_a_failing_sw_row(harness, tmp_path):
    rows = _sw_rows(harness, tmp_path, METHOD_ARM)
    assert rows == [["SW", "corpus/probe.rvl", "C", "0.then.0", "put_w",
                     "witnessed", "unput"]]
    assert not harness._sw_holds(rows[0][5], rows[0][6].split(","))


def test_an_else_if_chain_is_walked_to_each_site(harness, tmp_path):
    rows = _sw_rows(harness, tmp_path, METHOD_ELSE_IF)
    assert [(r[3], r[6]) for r in rows] == [
        ("0.else.0.then.0", "unput"), ("0.else.0.else.0", "")]
