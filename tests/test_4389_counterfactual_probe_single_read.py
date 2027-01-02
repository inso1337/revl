"""PERF-40 / issue #4389: the counterfactual probe reads the WAL and the
alternate policy ONCE per report, not once per candidate.

`probe(wal, policy, candidates)` grades N candidate compositions against ONE
recording. Before this fix every row went through `replay_under`, which loaded
the WAL and the policy from disk itself, so N candidates cost N full WAL reads
plus N policy reads. The fix loads both once in `probe` and passes them into
`probe_row`/`replay_under` as the optional keyword-only `wal`/`policy` inputs.

The tests that matter here:

* the load count: with three candidates the WAL loader and the policy loader
  each run exactly ONCE (they ran three times before);
* the rows are unchanged: a probe row built on the shared loads is byte-equal
  to the same row built on a fresh independent load, so the sharing cannot
  change a verdict;
* the preloaded inputs are honored: `probe_row`/`replay_under` accept them and
  then perform no load of their own, and standalone calls without them behave
  exactly as before;
* the error order is unchanged: no candidates, then no policy path, then the
  WAL, then the policy.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

# ---------------------------------------------------------------------------
# Fixtures: one recording, three candidates, one alternate policy. Same shapes
# as tests/test_2806_counterfactual_probe.py, kept local so this file stands
# alone on the base export the evidence receipt runs.
# ---------------------------------------------------------------------------

NARROW = """\
service Sink { emission[sink_cap] fn shout(msg: Str) -> Int }
service Metrics { emission[metrics_cap] fn bump(n: Int) -> Int }
service Svc { emission fn run(msg: Str) -> Int }
component Agent requires sink: Sink, metrics: Metrics provides run: Svc {
  provide run {
    fn run(msg: Str) {
      let n = emit metrics.bump(1)
      emit sink.shout(msg)
      return n
    }
  }
}
"""

WIDE = NARROW.replace(
    "service Sink { emission[sink_cap] fn shout(msg: Str) -> Int }",
    "service Sink { emission[sink_cap, db] fn shout(msg: Str) -> Int }")

UNRELATED = """\
service Svc { emission fn run(msg: Str) -> Int }
component Other provides run: Svc {
  provide run {
    fn run(msg: Str) {
      return 1
    }
  }
}
"""

ALLOW_NARROW = "component Agent may reach sink_cap, metrics_cap\n"


def _effect(seq, label, key, method, service):
    return {"record": "effect", "kind": "emission", "seq": seq,
            "component": "Agent", "stepIndex": seq, "label": label,
            "site": ["app.rvl", 10 + seq], "source": None, "origin": {},
            "inverse": {},
            "boundary": {"class": "emission",
                         "referent": "process-crossing",
                         "compensated": False,
                         "detail": {"key": key, "method": method,
                                    "service": service, "args": []}}}


def _fixtures(tmp_path) -> dict:
    wal = tmp_path / "incident.wal"
    lines = [
        {"record": "header", "walVersion": 1, "generation": 1,
         "guarantee": "at-least-once"},
        _effect(1, "metrics.bump", "metrics", "bump", "Metrics"),
        _effect(2, "sink.shout", "sink", "shout", "Sink"),
        {"record": "activation-complete", "components": ["Agent"],
         "generation": 1},
    ]
    wal.write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                   encoding="utf-8")
    paths = {"wal": str(wal)}
    for name, text in (("narrow", NARROW), ("wide", WIDE),
                       ("unrelated", UNRELATED)):
        p = tmp_path / f"{name}.rvl"
        p.write_text(text, encoding="utf-8")
        paths[name] = str(p)
    policy = tmp_path / "allow-narrow.toml"
    policy.write_text(ALLOW_NARROW, encoding="utf-8")
    paths["policy"] = str(policy)
    return paths


def _candidates(fx) -> list:
    return [[fx["narrow"]], [fx["wide"]], [fx["unrelated"]]]


class _CountingLoads:
    """Wraps the module's `_load_wal`/`_load_policy` and counts the calls."""

    def __init__(self, module, monkeypatch):
        self.wal_calls = 0
        self.policy_calls = 0
        real_wal, real_policy = module._load_wal, module._load_policy

        def counting_wal(path):
            self.wal_calls += 1
            return real_wal(path)

        def counting_policy(path):
            self.policy_calls += 1
            return real_policy(path)

        monkeypatch.setattr(module, "_load_wal", counting_wal)
        monkeypatch.setattr(module, "_load_policy", counting_policy)


def test_probe_reads_the_wal_and_policy_once_for_many_candidates(
        tmp_path, monkeypatch):
    import revl.counterfactual as cf  # noqa: PLC0415

    fx = _fixtures(tmp_path)
    loads = _CountingLoads(cf, monkeypatch)
    doc = cf.probe(fx["wal"], fx["policy"], _candidates(fx))
    assert len(doc["rows"]) == 3
    assert loads.wal_calls == 1, (
        f"PERF-40: {loads.wal_calls} WAL loads for 3 candidates, want 1")
    assert loads.policy_calls == 1, (
        f"PERF-40: {loads.policy_calls} policy loads for 3 candidates, want 1")


def test_probe_rows_match_independent_probe_row_calls(tmp_path):
    import revl.counterfactual as cf  # noqa: PLC0415

    fx = _fixtures(tmp_path)
    candidates = _candidates(fx)
    doc = cf.probe(fx["wal"], fx["policy"], candidates)
    independent = [cf.probe_row(fx["wal"], fx["policy"], files)
                   for files in candidates]
    assert doc["rows"] == independent
    assert doc["recordedCrossings"] == independent[0]["recordedCrossings"]
    # The contrast between candidates survives the sharing: the widened
    # candidate still refuses the recorded crossing, the narrow one does not.
    by_hash = {row["candidate"]: row for row in doc["rows"]}
    narrow = by_hash[cf.candidate_hash([fx["narrow"]])]
    wide = by_hash[cf.candidate_hash([fx["wide"]])]
    assert narrow["newlyRefused"] == 0
    assert wide["newlyRefused"] == 1


def test_preloaded_inputs_are_honored_and_load_nothing(
        tmp_path, monkeypatch):
    import revl.counterfactual as cf  # noqa: PLC0415

    fx = _fixtures(tmp_path)
    wal = cf._load_wal(fx["wal"])
    policy = cf._load_policy(fx["policy"])
    loads = _CountingLoads(cf, monkeypatch)

    row = cf.probe_row(fx["wal"], fx["policy"], [fx["narrow"]],
                       wal=wal, policy=policy)
    doc = cf.replay_under(fx["wal"], fx["policy"], candidate=[fx["narrow"]],
                          wal=wal, policy=policy)
    assert loads.wal_calls == 0
    assert loads.policy_calls == 0

    # And the preloaded row is the same row a fresh load produces.
    assert row == cf.probe_row(fx["wal"], fx["policy"], [fx["narrow"]])
    assert doc["crossings"] == cf.replay_under(
        fx["wal"], fx["policy"], candidate=[fx["narrow"]])["crossings"]


def test_standalone_calls_still_load_their_own_inputs(
        tmp_path, monkeypatch):
    import revl.counterfactual as cf  # noqa: PLC0415

    fx = _fixtures(tmp_path)
    loads = _CountingLoads(cf, monkeypatch)
    cf.probe_row(fx["wal"], fx["policy"], [fx["narrow"]])
    cf.replay_under(fx["wal"], fx["policy"], candidate=[fx["narrow"]])
    assert loads.wal_calls == 2
    assert loads.policy_calls == 2


def test_the_probe_error_order_is_unchanged(tmp_path):
    import revl.counterfactual as cf  # noqa: PLC0415

    fx = _fixtures(tmp_path)
    candidates = _candidates(fx)

    try:
        cf.probe(fx["wal"], fx["policy"], [])
        raise AssertionError("no candidates must raise")
    except cf.CounterfactualError as error:
        assert "at least one candidate" in str(error)

    try:
        cf.probe(fx["wal"], "", candidates)
        raise AssertionError("no policy path must raise")
    except cf.CounterfactualError as error:
        assert "alternate policy" in str(error)

    try:
        cf.probe(str(tmp_path / "missing.wal"), fx["policy"], candidates)
        raise AssertionError("a missing WAL must raise")
    except cf.CounterfactualError as error:
        assert "cannot read WAL" in str(error)

    bad_policy = tmp_path / "bad.toml"
    bad_policy.write_text("this is not a policy\n", encoding="utf-8")
    try:
        cf.probe(fx["wal"], str(bad_policy), candidates)
        raise AssertionError("a bad policy must raise")
    except cf.CounterfactualError:
        pass
