"""Issue #4128: a component left PENDING because one it depends on FAILED is
named by `revl run`, and the run exits nonzero, on the py, ts and java tiers.

The chain is A (its acquire raises), B requires A, C requires B: both B and C
wait on A. A component that is PENDING with no failed component above it is
still waiting for something that may arrive, so that run keeps exit 0.
"""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.fault import _classify_once  # noqa: E402
from revl.run_java import java_runtime_reason  # noqa: E402
from revl.run_ts import ts_runtime_reason  # noqa: E402

_PY_REASON = (None if importlib.util.find_spec("cordis") is not None
              else "the py tier needs cordis-py (backends/python/setup.sh)")
_TS_REASON = ts_runtime_reason()
_JAVA_REASON = java_runtime_reason()

TIERS = [
    pytest.param("py", marks=pytest.mark.skipif(
        _PY_REASON is not None, reason=str(_PY_REASON))),
    pytest.param("ts", marks=pytest.mark.skipif(
        _TS_REASON is not None, reason=f"needs node + cordis-ts: {_TS_REASON}")),
    pytest.param("java", marks=pytest.mark.skipif(
        _JAVA_REASON is not None, reason=f"needs a working JDK: {_JAVA_REASON}")),
]

#: tier -> (a host body that raises, a host body that returns 1)
HOST = {
    "py": ('raise RuntimeError("no store")', "return 1"),
    "ts": ('throw new Error("no store")', "return 1"),
    "java": ('throw new RuntimeException("no store");', "return 1L;"),
}

ALONE = """extern pure fn open() -> Int = @{tier} {{ {open} }}
extern pure fn close() -> Int = @{tier} {{ {ok} }}
service SA {{ fn a() -> Int }}
service SB {{ fn b() -> Int }}
component A provides ka: SA {{
  let h = effect open() undo close()
  provide ka {{ fn a() = 1 }}
}}
"""

CHAIN = ALONE + """component B requires ka: SA provides kb: SB {{
  provide kb {{ fn b() = ka.a() }}
}}
component C requires kb: SB {{
  let x = effect close() undo close()
}}
"""

#: the FAILED component is a spawned one, not a member of the load order.
SPAWNED = """extern pure fn open() -> Int = @{tier} {{ {open} }}
extern pure fn close() -> Int = @{tier} {{ {ok} }}
component Child {{
  config {{ tag: Str }}
  let h = effect open() undo close()
}}
component Parent {{
  let c = effect spawn Child with {{ tag: "a" }} undo c.dispose()
}}
"""

#: a spawned component waits for a key nothing here provides; nothing FAILED.
SPAWNED_UNMET = """service SA { fn a() -> Int }
component Child requires ka: SA {
  config { tag: Str }
}
component Parent {
  let c = effect spawn Child with { tag: "a" } undo c.dispose()
}
"""

#: B waits for a key nothing here provides; nothing FAILED.
UNMET = """service SA { fn a() -> Int }
component B requires ka: SA { }
"""

SENTENCE = ("error: component(s) FAILED: A; component(s) left PENDING: "
            "B (waits on A), C (waits on A)")


def _source(template: str, tier: str, *, fails: bool) -> str:
    boom, ok = HOST[tier]
    return template.format(tier=tier, open=boom if fails else ok, ok=ok)


def _run(tmp_path, tier: str, source: str, *args,
         stdin: str = "") -> subprocess.CompletedProcess:
    rvl = tmp_path / "app.rvl"
    rvl.write_text(source, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", "--backend", tier, *args, str(rvl)],
        input=stdin, capture_output=True, text=True, timeout=300,
        cwd=str(tmp_path), env=env)


@pytest.mark.parametrize("tier", TIERS)
def test_dependents_of_a_failed_component_are_named(tmp_path, tier):
    proc = _run(tmp_path, tier, _source(CHAIN, tier, fails=True), "--once")
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    assert proc.stderr.splitlines()[-1] == SENTENCE, proc.stderr
    assert "COMPONENTS" not in proc.stdout, proc.stdout


@pytest.mark.parametrize("tier", TIERS)
def test_a_failed_component_alone_fails_the_run(tmp_path, tier):
    proc = _run(tmp_path, tier, _source(ALONE, tier, fails=True), "--once")
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    assert proc.stderr.splitlines()[-1] == "error: component(s) FAILED: A", proc.stderr


@pytest.mark.parametrize("tier", TIERS)
def test_a_failed_spawned_component_fails_the_run(tmp_path, tier):
    """java raises the child's failure through its spawner and names that one;
    cordis keeps the spawner ACTIVE and names the child."""
    proc = _run(tmp_path, tier, _source(SPAWNED, tier, fails=True), "--once")
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    named = "Parent" if tier == "java" else "Child"
    assert proc.stderr.splitlines()[-1] == f"error: component(s) FAILED: {named}", (
        proc.stdout, proc.stderr)


@pytest.mark.parametrize("tier", TIERS)
def test_a_healthy_chain_still_exits_zero(tmp_path, tier):
    proc = _run(tmp_path, tier, _source(CHAIN, tier, fails=False), "--once")
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    assert "error:" not in proc.stderr, proc.stderr


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("source", [UNMET, SPAWNED_UNMET], ids=["loaded", "spawned"])
def test_pending_with_no_failed_provider_still_exits_zero(tmp_path, tier, source):
    proc = _run(tmp_path, tier, source, "--once")
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    assert "error:" not in proc.stderr, proc.stderr


@pytest.mark.skipif(_PY_REASON is not None, reason=str(_PY_REASON))
@pytest.mark.parametrize("args", [(), ("--withdraw", "B")], ids=["repl", "withdraw"])
def test_the_other_py_modes_name_them_too(tmp_path, args):
    proc = _run(tmp_path, "py", _source(CHAIN, "py", fails=True), *args)
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    assert SENTENCE in proc.stderr, proc.stderr


@pytest.mark.skipif(_PY_REASON is not None, reason=str(_PY_REASON))
def test_a_reload_that_fixes_the_failure_stops_naming_the_dependents(tmp_path):
    """`--watch`: A fails, an edit fixes it, B and C come up. The run did have
    a failure, so it still exits 1, but nothing is left PENDING."""
    rvl = tmp_path / "app.rvl"
    rvl.write_text(_source(CHAIN, "py", fails=True), encoding="utf-8")
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONPATH": os.pathsep.join(
        p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    with open(tmp_path / "err", "w+", encoding="utf-8") as err:
        proc = subprocess.Popen(
            [sys.executable, "-m", "revl", "run", "--watch", str(rvl)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err,
            text=True, cwd=str(tmp_path), env=env)
        deadline = threading.Timer(120, proc.kill)
        deadline.start()
        try:
            for line in proc.stdout:
                if line.startswith("== watching"):
                    break
            # saved whole, so the watcher never reads a half-written file
            fixed = tmp_path / "fixed"
            fixed.write_text(_source(CHAIN, "py", fails=False), encoding="utf-8")
            os.replace(fixed, rvl)
            for line in proc.stdout:
                if line.split() == ["fiber", "|", "C", "|", "LOADING", "->", "ACTIVE"]:
                    break
            proc.send_signal(signal.SIGINT)
            rest = proc.stdout.read()
            code = proc.wait()
        finally:
            deadline.cancel()
            proc.kill()
            proc.stdout.close()
            proc.wait()
        err.seek(0)
        stderr = err.read()
    assert code == 1, (code, rest, stderr)
    assert stderr.splitlines()[-1] == "error: component(s) FAILED: A", stderr


def test_the_fault_sweep_reads_a_failed_component_with_a_proof_as_clean():
    """The sweep arms the failure itself: a run that is nonzero only for that
    still proved no residue. Any other nonzero run stays a gap."""
    proof = {"noResidue": True, "residueLeft": False}
    assert _classify_once(1, "", None, {**proof, "componentsFailed": True})[0] == "clean"
    assert _classify_once(1, "", None, proof)[0] == "gap"
