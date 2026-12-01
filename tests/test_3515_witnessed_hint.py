"""Issue #3515: a reversible host write that can fail.

The shape exists: a `witnessed` extern whose `Ok` value is the witness its
inverse receives, as `stdlib/fs.rvl` `write`/`restore` and `rm`/`unrm` declare.
The two refusals an author meets first (an `acquire` that returns a `Result`,
and an `undo` that names the extern's own parameters) now say so, carry the G4
code, and give a plain sentence. The hand-rolled shape compiles on py and ts.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_files, compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

ACQUIRE_RESULT = """
extern pure fn settled() -> Unit = @py { return } = @ts { return }

extern acquire fn remove_file(name: Str) -> Result[Bool, Str] undo settled()
  = @py { return Ok(True) }
  = @ts { return { kind: "Ok", value: true } }
"""

UNDO_PARAMS = """
extern acquire fn put_text(name: Str, text: Str) -> Unit undo settled()
  = @py { return None } = @ts { return }
extern pure fn settled() -> Unit = @py { return } = @ts { return }

extern acquire fn remove_file(name: Str, before: Str) -> Unit undo put_text(name, before)
  = @py { return None } = @ts { return }
"""

# The sibling: an extern with no return type has no `result` either.
UNDO_NO_SCOPE = """
extern pure fn settled(x: Str) -> Unit = @py { return } = @ts { return }

extern acquire fn remove_file(name: Str) undo settled(name)
  = @py { return None } = @ts { return }
"""

HAND_ROLLED = """
pub type RowWitness = { key: Str, before: Opt[Str] }
pub type KvError = { code: Str, message: Str }

extern witnessed[kv] fn put_row(key: Str, value: Str) -> Result[RowWitness, KvError]
  undo restore_row(result)
  = @py { return Ok({"key": key, "before": None}) }
  = @ts { return { kind: "Ok", value: { key: key, before: null } } }

extern acquire fn restore_row(w: RowWitness) -> Unit undo settled()
  = @py { return None }
  = @ts { return }
extern pure fn settled() -> Unit = @py { return } = @ts { return }

service Rows { emission fn put(key: Str, value: Str) }

component Store provides rows: Rows {
  provide rows {
    fn put(key, value) {
      effect put_row(key, value)
    }
  }
}
"""


# The stdlib answer for files: `write`/`rm` and their inverses, as shipped.
FS_STORE = """
use "stdlib/fs.rvl" { write, rm, WriteWitness, RmWitness, FsError }

service Files {
  emission fn put(name: Str, text: Str)
  emission fn drop(name: Str)
}

component Store provides files: Files {
  provide files {
    fn put(name, text) { effect write(name, text) }
    fn drop(name) { effect rm(name) }
  }
}
"""


# R0 for a return that is not a `Result`: no fallible-write advice.
ACQUIRE_INT = """
extern pure fn g(h: Int) -> Unit = @py { return } = @ts { return }
extern acquire fn f(x: Str) -> Int undo g(result) = @py { return 1 } = @ts { return 1 }
"""

# An emission's `compensate` slot shares the scope rule but has no inverse to
# witness: it keeps the plain hint.
COMPENSATE_NO_SCOPE = """
extern pure fn g(h: Str) = @py { return None }
extern emission fn notify(x: Str) compensate g(x) = @py { return None }
"""


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        compile_source(src, "issue_3515.rvl")
    return info.value


@pytest.mark.parametrize("src", [ACQUIRE_RESULT, UNDO_PARAMS, UNDO_NO_SCOPE],
                         ids=["acquire-returns-result", "undo-names-params",
                              "undo-no-scope"])
def test_refusal_names_witnessed_and_fs(src):
    err = _refusal(src)
    hint = err.hint or ""
    assert "witnessed" in hint, hint
    assert "stdlib/fs.rvl" in hint, hint
    assert err.code == "G4"
    assert err.category == "acquire"
    assert err.plain and "witnessed" in err.plain


def test_r0_on_a_non_result_return_gives_no_witnessed_advice():
    err = _refusal(ACQUIRE_INT)
    assert "(item 308, R0)" in err.message
    assert "witnessed" not in (err.hint or "")
    assert "Result" not in err.plain and "Int" in err.plain
    assert err.code == "G4" and err.category == "acquire"


def test_compensate_slot_keeps_the_plain_scope_hint():
    err = _refusal(COMPENSATE_NO_SCOPE)
    assert err.message.endswith("runs with no variables in scope")
    assert "witnessed" not in (err.hint or "")
    assert "undo" not in err.plain and "compensate" in err.plain
    assert err.code == "G4"


def test_refusal_messages_unchanged():
    # the hint grows; the message the selfhost gate mirrors does not
    assert "(item 308, R0)" in _refusal(ACQUIRE_RESULT).message
    assert _refusal(UNDO_PARAMS).message.endswith(
        "sees only the implicit `result` binding")
    assert _refusal(UNDO_NO_SCOPE).message.endswith(
        "runs with no variables in scope")


def _load(backend: str):
    spec = importlib.util.spec_from_file_location(
        f"revl_3515_{backend}_emit", ROOT / "backends" / backend / "emit.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "backends" / backend))
    spec.loader.exec_module(module)
    return module


def test_hand_rolled_shape_compiles_on_py_and_ts():
    ir = compile_source(HAND_ROLLED, "hand_rolled_3515.rvl")
    py = _load("python").emit(ir)
    ts = _load("typescript").emit(ir)
    assert "put_row" in py and "restore_row" in py
    assert "put_row" in ts and "restore_row" in ts


def test_fs_stdlib_shape_compiles():
    path = str(ROOT / "store_3515.rvl")
    ir = compile_files([path], sources={path: FS_STORE})
    externs = {e["name"]: e for e in ir["externs"]}
    for name, inverse in (("write", "restore"), ("rm", "unrm")):
        assert externs[name]["class"] == "witnessed"
        undo = externs[name]["undo"]
        assert undo["callee"]["name"] == inverse
        assert undo["args"] == [{"kind": "var", "name": "result"}]
