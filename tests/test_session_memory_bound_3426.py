"""A host can bound the memory one call into a running session may build
(issue #3426).

`Session(max_text=…, max_list=…)` gives the session a longest text and a
longest list per call. The py tier routes every operation that builds one —
`${…}` templates, `concat`, `+`, `repeat`, `push`, `join` — through
in-module checked helpers, so a call that would pass the bound faults with
`_RevlMemoryBoundError` (a `MemoryError`) instead of allocating: the
grow() repro builds a 470 MB text in ~0.04 s on base, and under a 1 M-char
bound it faults in milliseconds at ~1.4 MB peak. A session with no bound
configured is unchanged, and a session stays usable after a bound fault.
"""

import copy
import sys
import tracemalloc
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
_BACKEND = ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from revl.compiler import compile_source  # noqa: E402

needs_cordis = pytest.mark.skipif(
    __import__("importlib.util", fromlist=["util"]).find_spec("cordis") is None,
    reason="a call needs a live cordis-py session; install it with "
           "`sh backends/python/setup.sh` and run under its venv",
)

GROW = """
fn grow(seed: Str) -> Int {
  var s = seed
  var i = 0
  while (i < 26) { s = `${s}${s}`  i = i + 1 }
  return s.length()
}
service Work { fn run(seed: Str) -> Int  fn small(s: Str) -> Str }
component Worker provides work: Work {
  provide work {
    fn run(seed) = grow(seed)
    fn small(s) = `${s}!`
  }
}
"""

GROW_LIST = """
service Work { fn run(n: Int) -> Int }
component Worker provides work: Work {
  provide work {
    fn run(n) {
      var xs = []
      var i = 0
      while (i < n) { xs = xs.push(i)  i = i + 1 }
      return xs.length()
    }
  }
}
"""


def _session(source, name, **kwargs):
    from revl.mcp.session import Session

    session = Session(**kwargs)
    session.load(copy.deepcopy(compile_source(source, name)))
    return session


@needs_cordis
def test_grow_under_a_text_bound_faults_instead_of_allocating():
    session = _session(GROW, "grow.rvl", max_text=1_000_000)
    tracemalloc.start()
    with pytest.raises(MemoryError, match="past the session bound"):
        session.call("work", "run", ["abcdefg"])
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    # base builds 469,762,048 chars (~705 MB peak); the bound faults at the
    # iteration that would pass it, before the oversized text is allocated
    assert peak < 50 * 1024 * 1024, peak


@needs_cordis
def test_session_is_usable_after_a_bound_fault_and_small_calls_pass():
    session = _session(GROW, "grow.rvl", max_text=1_000_000)
    with pytest.raises(MemoryError):
        session.call("work", "run", ["abcdefg"])
    assert session.call("work", "small", ["hi"])["result"] == "hi!"


@needs_cordis
def test_no_bound_leaves_the_call_unbounded():
    # 20 turns: 7 * 2**20 chars (~7 MB) — under no bound it simply returns
    src = GROW.replace("i < 26", "i < 20")
    session = _session(src, "grow.rvl")
    assert session.call("work", "run", ["abcdefg"])["result"] == 7 * 2**20


@needs_cordis
def test_list_bound_faults_on_a_push_loop():
    session = _session(GROW_LIST, "growlist.rvl", max_list=100)
    with pytest.raises(MemoryError, match="list of .* items"):
        session.call("work", "run", [1000])
    assert session.call("work", "run", [10])["result"] == 10


@needs_cordis
def test_component_body_template_is_bounded_too():
    src = """
service Work { fn run(seed: Str) -> Int }
component Worker provides work: Work {
  provide work {
    fn run(seed) {
      var s = seed
      var i = 0
      while (i < 26) { s = `${s}${s}`  i = i + 1 }
      return s.length()
    }
  }
}
"""
    session = _session(src, "growcomp.rvl", max_text=1000)
    with pytest.raises(MemoryError, match="past the session bound"):
        session.call("work", "run", ["abcdefg"])


def test_bound_arguments_are_validated():
    from revl.mcp.session import Session

    for bad in (0, -1, "x", True):
        with pytest.raises(ValueError):
            Session(max_text=bad)
        with pytest.raises(ValueError):
            Session(max_list=bad)
    Session(max_text=10, max_list=10)  # positive ints are accepted


def test_the_bound_helpers_are_emitted_only_where_used():
    from revl._paths import python_backend_emitter  # noqa: PLC0415

    emit_mod = python_backend_emitter()

    def emitted(src):
        return emit_mod.emit(compile_source(src, "t.rvl"))

    grows = emitted('fn f(a: Str) -> Str { return `${a}${a}` }')
    assert "_REVL_MEMORY_BOUND = [None, None]" in grows
    assert "def _revl_interp(*pieces):" in grows
    plain = emitted("fn f(x: Int) -> Int { return x + 1 }")
    assert "_REVL_MEMORY_BOUND" not in plain
    assert "_revl_interp" not in plain
