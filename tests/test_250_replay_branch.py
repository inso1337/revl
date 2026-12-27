"""Item 250 Slice 3b, the live half: `revl replay branch WAL --mode exact`.

A run with two model crossings is recorded onto a real WAL with each answer
retained in its sealed evidence, then re-run with every model crossing served
from the record and the host never called.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
BACKEND = ROOT / "backends" / "python"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import replay as rp  # noqa: E402
import runtime as rt  # noqa: E402
from revl import model_evidence as me  # noqa: E402
from revl import replay_branch as rb  # noqa: E402
from revl import wal as wal_core  # noqa: E402

KEY = b"a run's model-evidence key"
D = me.digest


@pytest.fixture(autouse=True)
def _fresh_run_state():
    rt.revl_reset_run_trace_state()
    yield
    rt.revl_engage_replay_answers(None)
    rt.revl_reset_run_trace_state()


def _declaration(answer, retain=True):
    return dict(
        role="cloud", residence="off_device",
        model_digest=D("weights"), placement_digest=D("h100"),
        prompt_binding={"mode": "content-addressed", "value": D("ask"),
                        "reason": None},
        template_digest=D("ask {x}"), origins=["input"],
        reasoning=me.reasoning_span(),
        candidates=[D("a"), D("b")], chosen=0,
        sampling={"temperature": 0.7, "top_p": 0.95, "top_k": 40,
                  "seed": 7, "max_tokens": 64, "stop_digest": None},
        policy_digest=D("policy"), fallback_depth=0,
        **({"retained": {"prompt": "ask", "completion": json.dumps(answer),
                         "origins": ["input"]},
            "retain_content": True} if retain else {"retained": None}))


class _LiveModel:
    """The recorded host: answers, declares, and counts its calls."""

    def __init__(self, answers, retain=True):
        self.answers = list(answers)
        self.retain = retain
        self.calls = 0

    def complete(self, prompt):
        answer = self.answers[self.calls]
        self.calls += 1
        rt.revl_declare_model_decision(**_declaration(answer, self.retain))
        return answer


class _Fs:
    def __init__(self):
        self.written = []

    def write(self, text):
        self.written.append(text)
        return len(self.written)


def _branch(model, fs):
    """The branch: model, write what it said, model again."""
    def body(timeline):
        llm = rp._ServiceProxy(model, timeline, "Model", "model", {"complete"})
        disk = rp._ServiceProxy(fs, timeline, "Fs", "fs", {"write"})
        schema = {"type": "object"}
        first = rt.validate_retry(lambda: llm.complete("ask"), 0, schema,
                                  "AgentLoop")
        disk.write(first["say"])
        second = rt.validate_retry(lambda: llm.complete("ask"), 0, schema,
                                   "AgentLoop")
        return {"first": first["say"], "second": second["say"],
                "written": list(fs.written)}
    return body


ANSWERS = [{"tag": "ok", "say": "hello", "model": "m", "tokensIn": 3,
            "tokensOut": 1},
           {"tag": "ok", "say": "bye", "model": "m", "tokensIn": 4,
            "tokensOut": 1}]


def _record(tmp_path, retain=True):
    path = str(tmp_path / "parent.wal")
    wal = rp.WriteAheadLog(path, ir={}, generation=1).open()
    timeline = rp.Timeline("AgentLoop")
    timeline.attach_wal(wal, {})
    rt.revl_engage_model_evidence(me.CrossingSealer(KEY))
    try:
        result = _branch(_LiveModel(ANSWERS, retain), _Fs())(timeline)
    finally:
        rt.revl_engage_model_evidence(None)
        wal.close()
    return path, result


def _effects(path):
    return [(r.get("kind"), r.get("label"), r.get("stepIndex"))
            for r in wal_core.read_wal(path)["records"]
            if r.get("record") == "effect"]


class _NoModel:
    calls = 0

    def complete(self, prompt):
        _NoModel.calls += 1
        raise AssertionError("exact replay called the live model")


def _replay(tmp_path, path, key=KEY):
    _NoModel.calls = 0
    fs = _Fs()
    return rb.replay_exact(path, _branch(_NoModel(), fs), runtime=rt,
                           replay=rp, branch_wal=str(tmp_path / "branch.wal"),
                           evidence_key=key, component="AgentLoop")


def test_exact_replay_reproduces_effects_and_final_state(tmp_path):
    path, recorded = _record(tmp_path)
    before = Path(path).read_bytes()
    out = _replay(tmp_path, path)
    assert _NoModel.calls == 0
    assert out["result"] == recorded
    assert _effects(out["branchWal"]) == _effects(path)
    assert out["served"] == [["AgentLoop", 0], ["AgentLoop", 2]]
    # the parent WAL is never written
    assert Path(path).read_bytes() == before
    first = wal_core.read_wal(out["branchWal"])["records"][0]
    assert first["record"] == "fork-branch"
    assert first["parentWal"] == str(Path(path).resolve())


def test_a_deleted_answer_is_a_named_refusal_not_a_live_call(tmp_path):
    path, _ = _record(tmp_path)
    loaded = wal_core.read_wal(path)
    kept = [r for r in loaded["records"]
            if not (r.get("record") == "model-decision"
                    and r.get("stepIndex") == 2)]
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(loaded["header"]) + "\n")
        for record in kept:
            handle.write(json.dumps(record) + "\n")
    with pytest.raises(rb.ReplayAnswerMissing) as caught:
        _replay(tmp_path, path)
    assert caught.value.link == rb.MISSING_RECORD
    assert caught.value.crossing == ("AgentLoop", 2)
    assert _NoModel.calls == 0


def test_a_decision_that_retained_no_answer_is_refused(tmp_path):
    path, _ = _record(tmp_path, retain=False)
    with pytest.raises(rb.ReplayAnswerMissing) as caught:
        _replay(tmp_path, path)
    assert caught.value.link == rb.MISSING_COMPLETION
    assert caught.value.crossing == ("AgentLoop", 0)
    assert _NoModel.calls == 0


def test_without_a_key_nothing_is_served(tmp_path):
    path, _ = _record(tmp_path)
    with pytest.raises(rb.ReplayAnswerMissing) as caught:
        _replay(tmp_path, path, key=None)
    assert caught.value.link == rb.MISSING_KEY
    assert _NoModel.calls == 0


def test_the_branch_wal_may_not_be_the_parent(tmp_path):
    path, _ = _record(tmp_path)
    with pytest.raises(rb.ReplayBranchError):
        rb.replay_exact(path, _branch(_NoModel(), _Fs()), runtime=rt,
                        replay=rp, branch_wal=path, evidence_key=KEY,
                        component="AgentLoop")


def test_the_plan_reports_exact_plannable_only_with_every_answer_served(
        tmp_path):
    """The readiness half agrees with the executor: `responseText` is met
    only when every decision carries a verified, retained completion."""
    from revl import replay_modes as rm
    path, _ = _record(tmp_path)
    exact = rm.plan(path, mode="exact", evidence_key=KEY)
    assert exact["present"]["responseText"] is True
    assert exact["modes"][0]["plannable"] is True
    unkeyed = rm.plan(path, mode="exact")
    assert unkeyed["present"]["responseText"] is False
    assert unkeyed["modes"][0]["plannable"] is False
    (tmp_path / "bare").mkdir()
    bare, _ = _record(tmp_path / "bare", retain=False)
    unretained = rm.plan(bare, mode="exact", evidence_key=KEY)
    assert unretained["present"]["responseText"] is False
    assert unretained["modes"][0]["plannable"] is False


def test_without_engagement_a_crossing_runs_live(tmp_path):
    """Byte-identical default: no source engaged, the host answers."""
    model = _LiveModel(ANSWERS, retain=False)
    timeline = rp.Timeline("AgentLoop")
    result = _branch(model, _Fs())(timeline)
    assert model.calls == 2
    assert result["second"] == "bye"
