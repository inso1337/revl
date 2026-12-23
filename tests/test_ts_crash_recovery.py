"""The TypeScript tier writes the shared durable WAL (docs/crash-recovery.md).

With `REVL_WAL` set, `revl run --backend ts` emits the module in record mode:
the sink opens the log and stamps the header at module load, each `extern
emission fn` writes and fsyncs its `effect` start record before its body runs
and settles it after, and a clean unload stamps the terminal marker. The log
is read by `src/revl/wal.py` with no TypeScript-specific code on the read side,
and a WAL that cannot be fsynced stops the run unless REVL_WAL_ALLOW_UNSYNCED=1.
Modelled on tests/test_go_crash_recovery.py.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import wal as wal_core  # noqa: E402
from revl.run_ts import ts_runtime_reason  # noqa: E402

_TS_REASON = ts_runtime_reason()
needs_node = pytest.mark.skipif(
    _TS_REASON is not None, reason=f"needs node + cordis-ts: {_TS_REASON}")

#: a target node can open and write but not fsync (as the fsync fail-closed
#: tests use for the other tiers)
UNSYNCABLE = "/dev/null"
FSYNC_FAILED = "write-ahead log fsync failed"

SOURCE = """\
extern emission fn say(text: Str) -> Str
  = @py {
print(text)
return "ok"
  }
  = @ts {
console.log(text)
return "ok"
  }

component Hello {
  emit say("hello")
}
"""

CRASH_SOURCE = """\
extern emission fn say(text: Str) -> Str
  = @py {
print(text)
return "ok"
  }
  = @ts {
console.log(text)
return "ok"
  }

extern emission fn crash(text: Str) -> Str
  = @py {
import os
os._exit(9)
  }
  = @ts {
process.kill(process.pid, 'SIGKILL')
return text
  }

component Crasher {
  emit say("before")
  emit crash("now")
}
"""


def _emitter():
    spec = importlib.util.spec_from_file_location(
        "revl_ts_emit_crash_recovery", ROOT / "backends" / "typescript" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ir(source: str) -> dict:
    from revl.compiler import compile_source  # noqa: PLC0415
    return compile_source(source, "crash.rvl")


def _cli(verb: str, args: list[str], extra: dict) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("REVL_WAL", "REVL_WAL_ALLOW_UNSYNCED")}
    env["PYTHONPATH"] = str(ROOT / "src")
    env.update(extra)
    return subprocess.run([sys.executable, "-m", "revl", verb, *args],
                          capture_output=True, text=True, env=env, check=False)


def _records(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _source(tmp_path: Path, text: str) -> str:
    path = tmp_path / "crash.rvl"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_guarantee_is_byte_identical_to_the_reader():
    assert _emitter()._TS_WAL_GUARANTEE == wal_core.WAL_GUARANTEE


def test_record_mode_off_leaves_the_module_unchanged():
    emit = _emitter()
    src = emit.emit(_ir(SOURCE))
    assert "revlWALSink" not in src
    assert "revlRecordEmissionStart" not in src


def test_record_mode_wraps_every_emission_extern():
    src = _emitter().emit(_ir(CRASH_SOURCE), record=True)
    for name in ("say", "crash"):
        assert f'revlRecordEmissionStart("{name}", "{name}", \'\')' in src, src
        assert f"function _revl_emission_{name}(" in src
    assert "export function revlRecordActivationComplete" in src


@needs_node
def test_clean_ts_run_writes_a_complete_wal(tmp_path):
    wal = tmp_path / "run.wal"
    result = _cli("run", ["--once", "--backend", "ts", _source(tmp_path, SOURCE)],
                  {"REVL_WAL": str(wal)})
    assert result.returncode == 0, result.stdout + result.stderr
    records = _records(wal)
    assert records[0] == wal_core.header_record(1)
    starts = [r for r in records
              if r.get("record") == "effect" and r.get("kind") == "emission"]
    assert [s["label"] for s in starts] == ["say"], records
    assert {"record": "emission-complete", "seq": starts[0]["seq"]} in records
    assert records[-1]["record"] == "activation-complete"
    assert wal_core.unresolved_crossings(records) == []


@needs_node
def test_killed_ts_run_leaves_a_wal_recover_reports(tmp_path):
    wal = tmp_path / "crash.wal"
    result = _cli("run", ["--once", "--backend", "ts",
                          _source(tmp_path, CRASH_SOURCE)],
                  {"REVL_WAL": str(wal)})
    assert result.returncode != 0, result.stdout + result.stderr
    records = _records(wal)
    assert records[0] == wal_core.header_record(1)
    starts = {r["label"]: r for r in records
              if r.get("record") == "effect" and r.get("kind") == "emission"}
    assert set(starts) == {"say", "crash"}, records
    assert {"record": "emission-complete", "seq": starts["say"]["seq"]} in records
    assert not any(r.get("record") == "activation-complete" for r in records)
    assert wal_core.unresolved_crossings(records), records
    recovered = _cli("recover", ["--wal", str(wal)], {})
    out = recovered.stdout + recovered.stderr
    assert "crash" in out, out


@needs_node
def test_failed_fsync_stops_the_ts_run(tmp_path):
    result = _cli("run", ["--once", "--backend", "ts", _source(tmp_path, SOURCE)],
                  {"REVL_WAL": UNSYNCABLE})
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert FSYNC_FAILED in out
    assert "hello" not in result.stdout


@needs_node
def test_unsynced_opt_out_runs_and_warns(tmp_path):
    result = _cli("run", ["--once", "--backend", "ts", _source(tmp_path, SOURCE)],
                  {"REVL_WAL": UNSYNCABLE, "REVL_WAL_ALLOW_UNSYNCED": "1"})
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "REVL_WAL_ALLOW_UNSYNCED=1 disables the WAL fsync guarantee" in out
