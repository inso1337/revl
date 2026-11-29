"""Issue #2730 slice 3: admission rejections are on the record.

The gate refuses a candidate before anything boots, so until now the refusal
left no trace and `revl metrics` could not count rejections by cause. A
refusal by a state-changing gate now writes one `admission` event: `revl run
--trace` writes it when the run is refused admission, and a traced MCP session
appends it when `revl_swap`, `revl_load` or `revl_update_apply` is refused by
a gate. The event carries the code, its category and the door, never the
refusal's text (which can quote source), and never the attested `run` header
(no admission refusal in `revl run` follows a bound attestation).

Questions (`revl_check`, `revl_admit`) and the server's own usage refusals
record nothing: counting them would let any caller add rejections to the
running composition's trace.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import why_runtime  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl.metrics import compute_metrics, render  # noqa: E402
from revl.otel import STATUS_ERROR, build_spans  # noqa: E402

HOLED = """
service S { fn f() -> Int }
component C provides s: S { provide s { fn f() = hole "todo" } }
"""

CLEAN = ("service S { fn f() -> Int }\n"
         "component C provides s: S { provide s { fn f() = 1 } }\n")
CONFLICT = CLEAN + "component D provides s: S { provide s { fn f() = 2 } }\n"

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="a swap drives a live composition; install the runtime with "
           "`sh backends/python/setup.sh`")


def _admission_events(events):
    return [e for e in events if e.get("event") == why_runtime.ADMISSION]


def test_run_refused_admission_writes_one_admission_event(tmp_path, capsys):
    src = tmp_path / "holed.rvl"
    src.write_text(HOLED)
    trace = tmp_path / "t.jsonl"
    code = main(["run", str(src), "--trace", str(trace)])
    capsys.readouterr()
    assert code != 0
    assert trace.exists(), "an admission refusal writes the named trace"
    events = why_runtime.read_trace(str(trace))
    assert len(events) == 1
    (event,) = events
    assert event["event"] == "admission"
    assert event["verdict"] == "refused"
    assert event["code"] == "T3"
    assert event["category"] == "admission"
    assert event["door"] == "run"
    assert "run" not in event  # never the attested header
    assert "component" not in event and "transition" not in event
    assert "message" not in event  # the refusal text can quote source
    assert "todo" not in trace.read_text()


def test_run_without_trace_writes_nothing(tmp_path, capsys):
    src = tmp_path / "holed.rvl"
    src.write_text(HOLED)
    assert main(["run", str(src)]) != 0
    capsys.readouterr()
    assert list(tmp_path.iterdir()) == [src]


def test_run_refused_by_policy_records_policy(tmp_path, capsys, monkeypatch):
    """The `--policy` gate's refusal has no diagnostic code of its own, so it
    is recorded as `POLICY`. The refusal is forced here: what the policy
    refuses is tests/test_run_policy_every_tier_3185.py's subject."""
    from revl import run as run_mod
    src = tmp_path / "app.rvl"
    src.write_text(CLEAN)
    pol = tmp_path / "p.policy"
    pol.write_text("component * may not reach other\n")
    trace = tmp_path / "t.jsonl"
    monkeypatch.setattr(run_mod, "_policy_refusal",
                        lambda policy, ir: "boundary policy: 1 violation(s)")
    code = main(["run", str(src), "--policy", str(pol), "--once",
                 "--trace", str(trace)])
    capsys.readouterr()
    assert code != 0
    (event,) = why_runtime.read_trace(str(trace))
    assert (event["code"], event["category"], event["door"]) == (
        "POLICY", "policy", "run")


def test_metrics_count_admission_rejections():
    refused = [why_runtime.make_admission_event(0, 0, "T3", "admission", "run")]
    metrics = compute_metrics(refused)
    assert metrics["admission_rejections"] == {
        "total": 1, "by_code": {"T3": 1}, "by_door": {"run": 1}}
    assert "admission rejections (total 1):" in render(metrics)
    # a slice-2 trace (no admission kind) reports zero
    older = [why_runtime.make_residue_event(0, 0, ["registry"],
                                            why_runtime.cause_trigger("x"))]
    assert compute_metrics(older)["admission_rejections"]["total"] == 0


def test_metrics_cli_reads_a_refused_run(tmp_path, capsys):
    src = tmp_path / "holed.rvl"
    src.write_text(HOLED)
    trace = tmp_path / "t.jsonl"
    main(["run", str(src), "--trace", str(trace)])
    capsys.readouterr()
    assert main(["metrics", "--json", str(trace)]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["admission_rejections"]["total"] == 1
    assert doc["admission_rejections"]["by_code"] == {"T3": 1}


def test_build_spans_maps_admission_to_an_error_span():
    events = [why_runtime.make_admission_event(0, 0, "G2", "guarantee", "swap",
                                               ts=1.0)]
    spans = [s for s in build_spans(events) if s.kind == "admission"]
    assert len(spans) == 1
    (span,) = spans
    assert span.name == "admission"
    assert span.status == STATUS_ERROR
    assert span.attributes["revl.admission.code"] == "G2"
    assert span.attributes["revl.admission.door"] == "swap"
    assert "revl.component" not in span.attributes


def test_explain_knows_the_new_codes():
    from revl.diagnostics import OTHER_CODES
    for code in ("POLICY", "ATTESTATION"):
        row = OTHER_CODES[code]
        assert row["category"] == "admission"
        assert row["meaning"] and row["fix"] and row["guarantee"]


# -- the MCP session ---------------------------------------------------------


@pytest.fixture
def server():
    from revl.mcp import server as server_mod
    saved = server_mod.AUTHORING
    server_mod.UNDO_STACK.clear()
    try:
        yield server_mod
    finally:
        if server_mod.SESSION.loaded:
            server_mod.SESSION.unload()
        server_mod.AUTHORING = saved
        server_mod.UNDO_STACK.clear()


def _call(server, tool, arguments):
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


@needs_runtime
def test_session_swap_gate_refusal_is_recorded_and_questions_are_not(server):
    loaded = _call(server, "revl_load", {"source": CLEAN})
    assert loaded["ok"] is True, loaded
    driver = server.SESSION._driver
    driver.tracing = True
    before = len(_admission_events(driver._events))

    swapped = _call(server, "revl_swap", {"source": CONFLICT})
    assert swapped["ok"] is False
    recorded = _admission_events(driver._events)[before:]
    assert len(recorded) == 1, recorded
    (event,) = recorded
    assert event["code"] == "G2"
    assert event["door"] == "swap"
    assert event["verdict"] == "refused"
    assert "message" not in event

    # questions and the server's own refusals add none
    assert _call(server, "revl_check", {"source": CONFLICT})["ok"] is False
    assert _call(server, "revl_admit",
                 {"source": CLEAN, "manifest": "junk"})["ok"] is False
    usage = _call(server, "revl_swap", {"source": CLEAN, "bogus": 1})
    assert usage["ok"] is False, usage
    assert usage["diagnostics"][0]["category"] == "usage"
    assert len(_admission_events(driver._events)) == before + 1


@needs_runtime
def test_untraced_session_records_nothing(server):
    assert _call(server, "revl_load", {"source": CLEAN})["ok"] is True
    driver = server.SESSION._driver
    assert driver.tracing is False
    assert _call(server, "revl_swap", {"source": CONFLICT})["ok"] is False
    assert _admission_events(driver._events) == []


def test_gate_record_filter():
    from revl.mcp import gate_record

    def payload(code, category):
        return {"ok": False, "diagnostics": [
            {"severity": "error", "code": code, "category": category}]}

    pick = gate_record.admission_of
    assert pick("revl_swap", payload("G2", "guarantee")) == ("G2", "guarantee", "swap")
    assert pick("revl_load", payload("T3", "admission")) == ("T3", "admission", "load")
    assert pick("revl_update_apply", payload("A1", "x"))[2] == "update"
    assert pick("revl_check", payload("G2", "guarantee")) is None
    assert pick("revl_admit", payload("G2", "guarantee")) is None
    for excluded in ("usage", "session", "internal"):
        assert pick("revl_swap", payload("REVL", excluded)) is None
    assert pick("revl_swap", {"ok": True}) is None
    # an operator denial: a refusal code and no diagnostic code
    assert pick("revl_swap", {"ok": False, "refusal_code": "DENIED",
                              "diagnostics": [{"severity": "error"}]}) is None
