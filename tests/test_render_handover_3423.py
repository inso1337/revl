"""Issue #3423: a session that is about to swap takes the render another
process already made of the same document, instead of rendering it again.

A helper session (another process in the product story) loads or swaps in a
candidate and hands its render over — `Session.export_render` gives a
JSON-safe bundle (the text, the marshalled code, and a digest of what the
render read), `Session.offer_render` takes it on the running session, and the
next `swap(ir)` to that document is a hit in the table of #3383. These tests
count calls to the py emitter's `emit` and to the `compile` the driver runs
across BOTH sessions, never wall-clock time, and pin what must not change:
every gate still runs on the swap that picks the offer up, the offered render
is refused when it was made by another emitter, and each generation still gets
its own module.
"""

from __future__ import annotations

import base64
import builtins
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import revl.run as run_mod
from revl._paths import python_backend_emitter
from revl.compiler import compile_source
from revl.mcp.session import Session, SessionError, _RenderCache

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="a swap boots a live cordis-py composition")

DOC = """
service Counter {
  fn next() -> Int
}

component CounterSvc provides counter: Counter {
  provide counter {
    fn next() = 7
  }
}
"""


def _doc(answer: int) -> str:
    return DOC.replace("= 7", f"= {answer}")


#: the gates `Session._plan_swap` runs on every swap, before the render
GATES = ("_enforce_sandbox", "_enforce_evidence", "_enforce_activation_gate",
         "_check_cache_applicability")


class _Counts:
    def __init__(self) -> None:
        self.render = 0
        self.compile = 0
        self.gates: dict[str, int] = {}


@pytest.fixture
def counts(monkeypatch):
    """Count the renders (the py emitter's `emit`), the compiles the driver
    runs (`compile` as `revl.run` resolves it) and each gate, process-wide so
    both sessions' work is counted."""
    seen = _Counts()
    emitter = python_backend_emitter()
    real_emit = emitter.emit

    def emit(ir):
        seen.render += 1
        return real_emit(ir)

    def counted_compile(*args, **kwargs):
        seen.compile += 1
        return builtins.compile(*args, **kwargs)

    monkeypatch.setattr(emitter, "emit", emit)
    monkeypatch.setattr(run_mod, "compile", counted_compile, raising=False)
    for name in GATES + ("_enforce_declared_disclosure",):
        real = getattr(Session, name)

        def gate(self, *args, _real=real, _name=name, **kwargs):
            seen.gates[_name] = seen.gates.get(_name, 0) + 1
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(Session, name, gate)
    return seen


@pytest.fixture
def sessions():
    helper, running = Session(), Session()
    yield helper, running
    for s in (helper, running):
        if s.loaded:
            s.unload()


def _swap(s: Session, text: str, *, agent_authored: bool = False) -> None:
    s.swap(compile_source(text), origin={"source": text},
           agent_authored=agent_authored)


def _carry(bundle: dict) -> dict:
    """What crosses the process boundary: the bundle as JSON and back."""
    return json.loads(json.dumps(bundle))


def _sha256_text(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_a_swap_takes_the_render_another_session_made(counts, sessions):
    helper, running = sessions
    # the helper process renders+compiles the candidate once, in its own
    # session, to try it before the running session sees it
    helper_ir = compile_source(DOC)
    helper.load(helper_ir, origin={"source": DOC})
    assert (counts.render, counts.compile) == (1, 1)
    bundle = _carry(helper.export_render(compile_source(DOC)))
    assert bundle["code"] is not None
    # the running session has another document live
    running.load(compile_source(_doc(1)), origin={"source": _doc(1)})
    assert (counts.render, counts.compile) == (2, 2)
    counts.gates.clear()
    counts.render = counts.compile = 0
    # the host hands the helper's render over; the next swap to that
    # document is a hit in the table of #3383
    reply = running.offer_render(
        compile_source(DOC), bundle["source"],
        base64.b64decode(bundle["code"]), emitter=bundle["emitter"])
    assert reply["kept"] is True
    assert reply["renderOffered"] == _sha256_text(bundle["source"])
    _swap(running, DOC)
    assert (counts.render, counts.compile) == (0, 0), (
        "the swap must not re-render or re-compile what the helper made")
    # every gate still ran on that swap
    assert {name: counts.gates.get(name) for name in GATES} == {
        name: 1 for name in GATES}
    assert counts.gates.get("_enforce_declared_disclosure") is None
    # and the generation that ran it records the offered text's digest
    assert running._history[-1]["renderOffered"] == reply["renderOffered"]
    assert running.call("counter", "next")["result"] == 7


def test_export_render_gives_nothing_when_the_session_never_rendered_it(
        counts, sessions):
    helper, _running = sessions
    helper.load(compile_source(DOC), origin={"source": DOC})
    assert helper.export_render(compile_source(_doc(9))) is None
    # a document that cannot be keyed has nothing to give either
    assert helper.export_render(dict(compile_source(DOC), extra=object())) is None


def test_the_bundle_names_the_document_and_the_emitter(counts, sessions):
    helper, _running = sessions
    helper.load(compile_source(DOC), origin={"source": DOC})
    bundle = _carry(helper.export_render(compile_source(DOC)))
    key = _RenderCache.key(python_backend_emitter(), compile_source(DOC))
    assert bundle["document"] == key[0].hex()
    assert bundle["emitter"] == key[1].hex()
    assert set(bundle) == {"source", "code", "emitter", "document",
                           "renderOffered"}


def test_a_render_from_another_emitter_is_refused_and_kept_nowhere(
        counts, sessions):
    helper, running = sessions
    helper.load(compile_source(DOC), origin={"source": DOC})
    bundle = helper.export_render(compile_source(DOC))
    running.load(compile_source(_doc(1)), origin={"source": _doc(1)})
    # a helper running another revl digests its emitter differently
    with pytest.raises(SessionError, match="another emitter"):
        running.offer_render(compile_source(DOC), bundle["source"],
                             base64.b64decode(bundle["code"]),
                             emitter="ab" * 32)
    assert len(running._renders) == 1  # the load's own entry, nothing added
    counts.render = 0
    _swap(running, DOC)
    assert counts.render == 1
    assert running.call("counter", "next")["result"] == 7


def test_marshalled_code_that_does_not_decode_is_refused(sessions):
    _helper, running = sessions
    running.load(compile_source(DOC), origin={"source": DOC})
    ir = compile_source(DOC)
    with pytest.raises(SessionError, match="marshalled"):
        running.offer_render(ir, "x = 1", b"not marshal at all")
    assert len(running._renders) == 1  # the load's own entry, nothing added


def test_an_offer_without_an_emitter_digest_is_trusted_as_the_hosts_own(
        counts, sessions):
    """#3597's in-process hand-over keeps working: no digest is asked for."""
    helper, running = sessions
    helper.load(compile_source(DOC), origin={"source": DOC})
    bundle = helper.export_render(compile_source(DOC))
    running.load(compile_source(_doc(1)), origin={"source": _doc(1)})
    counts.render = counts.compile = 0
    running.offer_render(compile_source(DOC), bundle["source"],
                         base64.b64decode(bundle["code"]))
    _swap(running, DOC)
    assert (counts.render, counts.compile) == (0, 0)
    assert running.call("counter", "next")["result"] == 7


def _digest_in(root: Path, *flags: str) -> str:
    """The emitter digest a fresh process running the revl at `root` names."""
    return subprocess.check_output(
        [sys.executable, *flags, "-c", "import sys; sys.path.insert(0, "
         "sys.argv[1]); from revl.mcp.session import _RenderCache, _backend; "
         "print(_RenderCache.key(_backend()[0], {})[1].hex())",
         str(root / "src")], text=True).strip()


def test_the_emitter_digest_moves_with_an_indirect_import(tmp_path):
    """`cap_order` reaches the emitter only through `parallel`."""
    repo = Path(__file__).resolve().parents[1]
    own = _digest_in(repo)
    shutil.copytree(repo / "src" / "revl", tmp_path / "src" / "revl",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("backends", "stdlib", "pyproject.toml"):
        (tmp_path / name).symlink_to(repo / name)
    assert _digest_in(tmp_path) == own  # another checkout of the same revl
    with open(tmp_path / "src/revl/cap_order.py", "a",
              encoding="utf-8") as handle:
        handle.write("# changed\n")
    assert _digest_in(tmp_path) != own


def test_the_emitter_digest_moves_with_the_optimize_flag():
    """Code compiled under `-O` has no asserts, an extern body's included."""
    repo = Path(__file__).resolve().parents[1]
    assert _digest_in(repo, "-O") != _digest_in(repo)


def test_a_bundle_of_another_document_is_refused(sessions):
    helper, running = sessions
    helper.load(compile_source(DOC), origin={"source": DOC})
    bundle = helper.export_render(compile_source(DOC))
    with pytest.raises(SessionError, match="another document"):
        running.offer_render(
            compile_source(_doc(1)), bundle["source"],
            base64.b64decode(bundle["code"]), emitter=bundle["emitter"],
            document=bundle["document"])
    assert len(running._renders) == 0
