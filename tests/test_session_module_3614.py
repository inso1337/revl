"""`Session.module`, a public read-only handle on the emitted module of the
composition currently loaded (issue #3614).

A host that asks a pure function of the composition a question used to reach
for the private `_module`. The property is None before `load`, after a load that
failed and after `unload`; it follows a live swap, and a swap that is rejected
and rolled back keeps the predecessor's module.
"""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
_BACKEND = ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from revl.compiler import compile_source  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="a session needs cordis-py; install it with "
           "`sh backends/python/setup.sh` and run under its venv",
)


def _source(limit: int, tag: str = "v") -> str:
    return f"""
fn max_runs() -> Int {{ return {limit} }}
service Greeter {{ fn describe() -> Str }}
component Greeter{tag} provides greeter: Greeter {{
  provide greeter {{ fn describe() = "{tag}" }}
}}
"""


# a component that requires a key nothing provides: the load cannot complete
BROKEN = """
service Need { fn want() -> Int }
service Out { fn out() -> Int }
component Lonely requires need: Need provides out: Out {
  provide out { fn out() = 1 }
}
"""


def _ir(limit: int, tag: str = "v") -> dict:
    return copy.deepcopy(compile_source(_source(limit, tag), "m.rvl"))


def _limit(session) -> int:
    return session.module.max_runs()


@needs_cordis
def test_module_is_none_before_load():
    from revl.mcp.session import Session

    assert Session().module is None


@needs_cordis
def test_module_after_load_is_the_pure_function_holder():
    from revl.mcp.session import Session

    session = Session()
    session.load(_ir(3))
    try:
        assert session.module is not None
        assert session.module is session._module
        assert _limit(session) == 3
    finally:
        session.unload()


@needs_cordis
def test_module_is_none_after_a_failed_load(monkeypatch):
    from revl.mcp.session import Session
    from revl.run import _Driver

    real_load = _Driver._load

    async def failing(self, ir, module):
        raise RuntimeError("activation fault")

    session = Session()
    monkeypatch.setattr(_Driver, "_load", failing)
    with pytest.raises(RuntimeError, match="activation fault"):
        session.load(_ir(3))
    assert not session.loaded
    assert session.module is None
    # the session is reusable and publishes the module of the next good load
    monkeypatch.setattr(_Driver, "_load", real_load)
    session.load(_ir(4))
    try:
        assert _limit(session) == 4
    finally:
        session.unload()


@needs_cordis
def test_module_follows_a_live_swap():
    from revl.mcp.session import Session

    session = Session()
    session.load(_ir(3, "a"))
    try:
        first = session.module
        session.swap(_ir(7, "b"), agent_authored=False)
        assert session.module is not first
        assert _limit(session) == 7
    finally:
        session.unload()


@needs_cordis
def test_module_keeps_the_predecessor_when_a_swap_is_rolled_back():
    from revl.mcp.session import Session, SessionError

    session = Session()
    session.load(_ir(3, "a"))
    try:
        # the successor drops the key the predecessor served: the health gate
        # rejects it and the session reloads the predecessor
        gone = copy.deepcopy(compile_source(BROKEN, "broken.rvl"))
        generation = session._generation
        with pytest.raises(SessionError, match="swap rejected"):
            session.swap(gone, agent_authored=False)
        # the predecessor was torn down and reloaded (`_abort_swap`)
        assert session._generation > generation
        assert session.loaded
        assert _limit(session) == 3
    finally:
        session.unload()


@needs_cordis
def test_module_follows_rollback():
    from revl.mcp.session import Session

    session = Session()
    session.load(_ir(3, "a"))
    try:
        session.swap(_ir(7, "b"), agent_authored=False)
        assert _limit(session) == 7
        session.rollback()
        assert _limit(session) == 3
    finally:
        session.unload()


@needs_cordis
def test_module_is_none_after_unload():
    from revl.mcp.session import Session

    session = Session()
    session.load(_ir(3))
    session.unload()
    assert session.module is None
