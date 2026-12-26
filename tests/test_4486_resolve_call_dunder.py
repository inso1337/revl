"""P7-02 (#4486), runtime half: `_resolve_call` resolved WAL descriptor
methods with an unvalidated `getattr`, so a dunder-shaped method bypassed
the owner's own binding.

On the emitted module, `getattr(module, "__class__")` answers `ModuleType`
even when the module binds its own `__class__` — the type's data descriptor
wins over the module `__dict__` — and on a service provider it answers the
provider's class. Both are callable with the descriptor's args: reproduced
on base, a discharge descriptor naming `__class__` with args `["pwned"]`
replayed as `ran` — `ModuleType("pwned")` was constructed.

`_resolve_call` now refuses dunder-shaped method names (`__x__` with
content between the underscores), so they resolve as `unresolved` and
nothing fires. `__`, `___`, `____` are legal revl identifiers (the emit
corpus declares `fn __`) and no Python dunder is that short, so they are
spared; single-underscore names like `_helper` resolve as before.

The compiler-side half of P7-02 (dunder-shaped extern names still compile)
and P7-01 (descriptor args applied verbatim) are not addressed here.
"""

import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
BACKEND = ROOT / "backends" / "python"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import runtime as runtime_mod  # noqa: E402


def _module() -> types.ModuleType:
    module = types.ModuleType("probe_composition")
    exec(
        "def normal():\n    return 3\n"
        "def _helper():\n    return 2\n"
        "def __():\n    return 1\n"
        "def ____():\n    return 4\n",
        module.__dict__)
    return module


def _call(method, args=None, receiver=None) -> dict:
    return {"receiver": receiver, "method": method,
            "args": list(args or [])}


def test_resolve_call_refuses_a_dunder_shaped_method():
    """The finding's reproducer at unit level: on base this answered
    ModuleType, callable with the descriptor's args."""
    module = _module()
    assert runtime_mod._resolve_call(module, {}, _call("__class__")) is None
    assert runtime_mod._resolve_call(module, {}, _call("__dict__")) is None
    assert runtime_mod._resolve_call(module, {}, _call("__loader__")) is None


def test_resolve_call_keeps_resolving_legitimate_names():
    """Control: plain, single-underscore and short double-underscore names
    resolve exactly as before."""
    module = _module()
    assert runtime_mod._resolve_call(module, {}, _call("normal")) is not None
    assert runtime_mod._resolve_call(module, {}, _call("_helper")) is not None
    assert runtime_mod._resolve_call(module, {}, _call("__")) is not None
    assert runtime_mod._resolve_call(module, {}, _call("____")) is not None
    assert runtime_mod._resolve_call(module, {}, _call("nope")) is None
    assert runtime_mod._resolve_call(module, {}, _call(5)) is None


def _replay(module, descriptors, wal_path) -> dict:
    return runtime_mod.replay_descriptors(module, str(wal_path), descriptors)


def _descriptor(seq, method, args=None) -> dict:
    return {"seq": seq, "record": "discharge-descriptor",
            "entry": "transactional", "undo_idempotent": True,
            "call": _call(method, args)}


def test_replay_never_fires_a_dunder_shaped_call(tmp_path):
    """End to end: on base the dunder descriptor replayed as `ran` —
    ModuleType("pwned") was constructed with the descriptor's args."""
    wal = tmp_path / "probe.wal"
    wal.write_text("", encoding="utf-8")
    outcome = _replay(_module(), [
        _descriptor(1, "__class__", ["pwned"]),
        _descriptor(2, "normal"),
    ], wal)
    assert outcome[1] == "unresolved"
    assert outcome[2] == "ran"


def test_replay_still_runs_a_legitimate_call(tmp_path):
    """Control: an ordinary descriptor replays exactly as before."""
    wal = tmp_path / "probe.wal"
    wal.write_text("", encoding="utf-8")
    outcome = _replay(_module(), [_descriptor(1, "normal")], wal)
    assert outcome == {1: "ran"}


def test_replay_of_a_short_double_underscore_name_is_untouched(tmp_path):
    """Control: `__` and `____` — legal revl identifiers the emit corpus
    declares — still resolve and run; only `__x__` shapes are refused."""
    wal = tmp_path / "probe.wal"
    wal.write_text("", encoding="utf-8")
    outcome = _replay(_module(), [
        _descriptor(1, "__"),
        _descriptor(2, "____"),
    ], wal)
    assert outcome == {1: "ran", 2: "ran"}
