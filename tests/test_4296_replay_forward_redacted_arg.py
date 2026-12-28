"""Issue #4296: `Session.replay_forward` (`src/revl/mcp/session.py`) made a
recorded service call again even when one of its arguments was redacted in
the record — the service received the text `<redacted:secret>` in place of
the value, and the step was reported as replayed with no error. `revl recover`
already leaves such a call for the operator (`redacted-residue`, error type
`redacted-argument`, not attempted); `replay_forward` now makes the SAME check
(`recovery._has_redacted_arg`) before re-invoking: the step is listed as not
replayable, with the reason, and nothing is called.

Two layers pin it:

- the issue's reproduction end-to-end — a live session whose host body
  appends its arguments to a file, `step_back` + `replay_forward`, and the
  file proving the placeholder never reached the host;
- the shape matrix of the check itself, driven through `replay_forward` with
  a stubbed timeline: a redacted argument whole, inside a list, inside a map,
  and as part of a longer text is not made; one without is replayed as
  before.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_BACKEND = ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from revl.compiler import compile_source  # noqa: E402
from revl.mcp.session import Session  # noqa: E402
from revl.taint import REDACTED_SECRET  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the replay surface is proven against a live cordis-py composition — "
           "install it with `sh backends/python/setup.sh` and run under "
           "`backends/python/.venv/bin/pytest`",
)


# ===========================================================================
# the shape matrix, driven through replay_forward with a stubbed timeline
# ===========================================================================

class _FakeTimeline:
    def __init__(self, plan: dict) -> None:
        self._plan = plan

    def forward_plan(self, frm: int) -> dict:
        return {**self._plan, "from": frm}


def _replay_one_call(monkeypatch, args: list) -> tuple:
    """Drive `replay_forward` over one recorded call carrying `args`; return
    `(report, calls)` where `calls` lists every invocation `Session.call`
    received — the calls that were actually MADE."""
    session = Session()
    plan = {"component": "Agent",
            "replay": [{"kind": "call", "key": "gw", "method": "send",
                        "args": args}],
            "notReplayable": [], "note": ""}
    monkeypatch.setattr(session, "_timeline",
                        lambda component: _FakeTimeline(plan))
    calls = []

    def fake_call(key, method, call_args):
        calls.append((key, method, call_args))
        return {"result": "ran"}

    monkeypatch.setattr(session, "call", fake_call)
    return session.replay_forward("Agent", 0), calls


@pytest.mark.parametrize("args", [
    [REDACTED_SECRET, "t"],
    [["b", REDACTED_SECRET], "t"],
    [{"id": REDACTED_SECRET}, "t"],
    [f"acct-{REDACTED_SECRET}", "t"],
], ids=["whole", "inside-a-list", "inside-a-map", "part-of-a-longer-text"])
def test_a_call_with_a_redacted_argument_is_not_made(monkeypatch, args):
    report, calls = _replay_one_call(monkeypatch, args)
    assert calls == []                      # nothing is called
    (outcome,) = report["replayed"]
    assert "result" not in outcome
    assert "not replayable" in outcome["error"]
    assert "redacted" in outcome["error"]
    # the record keeps its shape — the placeholder stands in the args, and
    # the refusal names the redaction as the reason
    assert outcome["args"] == args


def test_a_call_with_nothing_redacted_is_replayed_as_before(monkeypatch):
    # "<redacted>" without the ":secret" tag is an ordinary string, not the
    # placeholder — the false-positive control, same as recovery's.
    args = ["row-7", ["b", 1234], {"id": "c"}, "<redacted>"]
    report, calls = _replay_one_call(monkeypatch, args)
    assert calls == [("gw", "send", args)]
    (outcome,) = report["replayed"]
    assert outcome["result"] == "ran"
    assert "error" not in outcome


# ===========================================================================
# the issue's reproduction, end-to-end against a live session
# ===========================================================================

_SOURCE = (
    'extern emission fn gwsend(host: Secret[Str], tag: Str)'
    ' = @py { open("log", "a").write(host + " " + tag + "\\n") }\n'
    'extern emission fn gwping(tag: Str)'
    ' = @py { open("log", "a").write("ping " + tag + "\\n") }\n'
    "service Gw {\n"
    "  emission fn send(host: Secret[Str], tag: Str)\n"
    "  emission fn ping(tag: Str)\n"
    "}\n"
    "component Agent provides gw: Gw {\n"
    "  let seen = effect Map.new() undo seen.drop()\n"
    "  provide gw {\n"
    # a witnessed Map step alongside the emission, so the call lands on
    # `forward_plan`'s replay list (an emission with no witnessed effect at
    # all is reported not-replayable rather than re-fired)
    '    fn send(host, tag) { effect seen.insert("k", tag) undo seen.remove("k")\n'
    "                          emit gwsend(host, tag) }\n"
    '    fn ping(tag) { effect seen.insert("p", tag) undo seen.remove("p")\n'
    "                     emit gwping(tag) }\n"
    "  }\n"
    "}\n"
)

_IR = compile_source(_SOURCE, "replay4296.rvl")


@pytest.fixture(autouse=True)
def _forget_secret_values():
    # the value marking is process-global; nothing here may leak into a
    # neighbouring test's records
    import confidential  # noqa: PLC0415

    confidential.forget_secret_values()
    yield
    confidential.forget_secret_values()


def _live_session(tmp_path, monkeypatch) -> Session:
    monkeypatch.chdir(tmp_path)   # the extern bodies write a relative "log"
    session = Session()
    session.load(copy.deepcopy(_IR), record=True)
    session.recorder.open_wal(str(tmp_path / "run.wal"), session._generation)
    return session


@needs_cordis
def test_replay_forward_does_not_reissue_a_call_whose_argument_was_redacted(
        tmp_path, monkeypatch):
    """The issue's reproduction: `send("h1", "t")` records with the host
    argument redacted; after `step_back`, `replay_forward` must NOT call
    `send` again — the file keeps only the first run's line, and the step is
    listed as not replayable, with the reason."""
    session = _live_session(tmp_path, monkeypatch)
    try:
        session.call("gw", "send", ["h1", "t"])
        assert (tmp_path / "log").read_text(encoding="utf-8") == "h1 t\n"

        session.step_back("Agent", 2, force=True)
        report = session.replay_forward("Agent", 2)

        # the placeholder never reached the host body: no second line, and
        # the raw value appears nowhere in the report either
        assert (tmp_path / "log").read_text(encoding="utf-8") == "h1 t\n"
        outcome = next(r for r in report["replayed"] if r["method"] == "send")
        assert "result" not in outcome
        assert "not replayable" in outcome["error"]
        assert "redacted" in outcome["error"]
        assert outcome["args"] == [REDACTED_SECRET, "t"]
        assert "h1" not in json.dumps(report)
    finally:
        session.unload()


@needs_cordis
def test_replay_forward_still_replays_a_call_with_nothing_redacted(
        tmp_path, monkeypatch):
    """CONTROL: the same flow over an operation with no `Secret[T]` argument
    replays exactly as before — the host body fires a second time."""
    session = _live_session(tmp_path, monkeypatch)
    try:
        session.call("gw", "ping", ["t2"])
        assert (tmp_path / "log").read_text(encoding="utf-8") == "ping t2\n"

        session.step_back("Agent", 2, force=True)
        report = session.replay_forward("Agent", 2)

        assert (tmp_path / "log").read_text(encoding="utf-8") == \
            "ping t2\nping t2\n"
        outcome = next(r for r in report["replayed"] if r["method"] == "ping")
        assert "result" in outcome
        assert "error" not in outcome
    finally:
        session.unload()
