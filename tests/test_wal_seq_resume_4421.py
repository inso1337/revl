"""Issue #4421: a compiled-tier WAL sink resumes its seq counter on reopen.

Every compiled-tier WAL sink (go, rust, java) used to restart its seq counter
at 0 on each open while appending to an existing `REVL_WAL`. Recovery matches
settling records by seq across its whole scoped record list, so when a
crash-looping service reuses one WAL file, seq values from different openings
collide and recovery falsely treats uncommitted work as committed: a CLEAN
residue proof while residue remains in the world. The py tier fixed this exact
bug class in `_next_seq` (backends/python/replay.py, item 325); this issue
ports that fix to the compiled sinks: on open, each sink scans the existing
log for the highest seq and resumes one past it.

Pinned here:

* the wiring, toolchain-free: each tier's record-mode emission carries the
  resume scan and its open path uses it (so the tier is pinned even on a box
  without that toolchain);
* the go tier, executed: two clean runs and a crashing third share one
  `REVL_WAL` and keep one monotonic seq space (0, 1, 2), each opening still
  stamps its own header (the #3147 opening boundary is preserved), and recover
  attributes the crashing opening's work to its own resumed seq;
* the go tier's scan, executed: a torn final record (a real kill -9 can leave
  one) is skipped, and the counter resumes past the highest COMPLETE seq;
* the rust tier, executed when the cordis-rs runtime is available, and the
  java tier, executed when a JDK is available (both skip with a reason
  otherwise, the runtime-availability convention those tiers use);
* the recovery side of the contract: the issue's reproducer shape (run 1
  crashes between its discharge and its activation-complete, run 2 crashes
  mid-activation, both openings uncommitted and walked in one merged trailing
  scope) recovers correctly when the file is written the way the FIXED sinks
  write it, with run 2's seqs continuing past run 1's.

Out of scope, stated rather than implied: WAL files already written by
UNFIXED sinks (or hand-crafted with colliding seqs) can still confuse
seq matching inside a merged multi-opening scope; hardening recovery against
such files is separate work. This change stops the sinks from writing them.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.recovery import DictWorld, recover  # noqa: E402

BACKENDS = ROOT / "backends"
GO = shutil.which("go")


def _load_emitter(tier: str):
    spec = importlib.util.spec_from_file_location(
        f"revl_{tier}_emit_4421", BACKENDS / tier / "emit.py")
    emit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emit)
    return emit


def _emit_record_mode(tier: str) -> str:
    """Emit the crashproof IR in record mode through the tier's emitter."""
    ir = json.loads((BACKENDS / tier / "scenarios" / "crashproof"
                     / "crashproof.ir.json").read_text(encoding="utf-8"))
    emit = _load_emitter(tier)
    if tier == "go":
        return emit.emit(ir, "crashrecovery", record=True)
    if tier == "rust":
        return emit.emit(ir, record=True)
    return emit.emit(ir, "revl", record=True)


def _records(path: Path) -> list:
    """The parseable records of a WAL file, in order; a torn final line (a
    real kill -9 can leave one) is skipped, as the tier-agnostic reader
    tolerates it."""
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _descriptor_seqs(path: Path) -> list:
    return [r["seq"] for r in _records(path)
            if r.get("record") == "discharge-descriptor"]


# ---------------------------------------------------------------------------
# the wiring, toolchain-free
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", ["go", "rust", "java"])
def test_the_emitted_sink_resumes_its_seq_counter(tier):
    """The record-mode emission carries the resume scan and the open path
    uses it; the old restart-at-0 construction is gone."""
    source = _emit_record_mode(tier)
    if tier == "go":
        assert "func revlWALResumeSeq(path string) int {" in source
        assert "seq: revlWALResumeSeq(path)" in source
    elif tier == "rust":
        assert "fn revl_wal_resume_seq(path: &str) -> u64 {" in source
        assert "let seq = revl_wal_resume_seq(&path);" in source
        assert "RevlWal { file, seq, seqs: Vec::new(), unsynced }" in source
        assert "seq: 0, seqs: Vec::new()" not in source
    else:
        assert "private static int revlWalResumeSeq(String path) {" in source
        assert "revlWalSeq = revlWalResumeSeq(path);" in source


# ---------------------------------------------------------------------------
# the go tier, executed
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def go_producer(tmp_path_factory):
    """Compile the crash-producer test binary once for the module."""
    if GO is None:
        pytest.skip("go toolchain not available; the seq-resume proof needs it")
    out = tmp_path_factory.mktemp("crashproof4421") / "crashproof.test"
    build = subprocess.run(
        [GO, "test", "-c", "-o", str(out), "./crashproof/"],
        cwd=str(BACKENDS / "go" / "scenarios"), capture_output=True, text=True,
    )
    if build.returncode != 0:
        pytest.fail(f"building the go crash producer failed:\n{build.stderr}")
    return out


def _run_go(binary: Path, wal: Path, *, crash: bool = False
            ) -> subprocess.CompletedProcess:
    env = {"REVL_WAL": str(wal), "PATH": "/usr/bin:/bin"}
    if crash:
        env["REVL_CRASH_BEFORE_COMMIT"] = "1"
    return subprocess.run(
        [str(binary), "-test.run", "TestGoCrashRecoveryProducer"],
        env=env, capture_output=True, text=True,
    )


def test_a_reused_go_wal_keeps_one_monotonic_seq_space(go_producer, tmp_path):
    """Two clean runs and a crashing third share one REVL_WAL. Before #4421
    each open restarted seq at 0, so all three descriptors collided at seq 0
    and recover — matching settling records by seq — could skip uncommitted
    work as committed. Now the counter resumes: 0, 1, 2."""
    wal = tmp_path / "reused.wal"
    assert _run_go(go_producer, wal).returncode == 0
    assert _run_go(go_producer, wal).returncode == 0
    assert _run_go(go_producer, wal, crash=True).returncode == 137
    assert _descriptor_seqs(wal) == [0, 1, 2]
    # each opening still stamps its own header: the #3147 opening boundary is
    # preserved, only the seq restart is gone
    headers = [r for r in _records(wal) if r.get("record") == "header"]
    assert len(headers) == 3
    # recover attributes the crashing opening's work to its own resumed seq:
    # the two committed openings are retained, the third is rolled back
    report = recover(str(wal))
    assert report["verdict"] == "rolled-back"
    assert [s["seq"] for s in report["transactionalRolledBack"]] == [2]
    assert report["dischargedSkipped"] == []
    assert report["residue"]["clean"] is True


def test_the_go_resume_scan_skips_a_torn_final_record(go_producer, tmp_path):
    """A kill -9 can leave a partial final line. The scan must skip it (as
    the py reader tolerates it) and resume past the highest COMPLETE seq —
    not past the partial line's seq."""
    wal = tmp_path / "torn.wal"
    assert _run_go(go_producer, wal).returncode == 0  # commits seq 0
    with open(wal, "a", encoding="utf-8") as handle:
        handle.write('{"record":"discharge-descriptor","seq":9')  # no newline
    assert _run_go(go_producer, wal).returncode == 0
    # the partial line claimed seq 9; the resume ignored it and continued at 1
    assert _descriptor_seqs(wal) == [0, 1]


# ---------------------------------------------------------------------------
# the rust tier, executed when the runtime is available
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def rust_producer():
    from revl.run_rust import rust_runtime_reason  # noqa: PLC0415

    reason = rust_runtime_reason()
    if reason is not None:
        pytest.skip(f"cordis-rs runtime not available; the seq-resume proof "
                    f"needs it: {reason}")
    scenario = BACKENDS / "rust" / "scenarios" / "crashproof"
    build = subprocess.run(
        ["cargo", "build", "--bin", "crash_producer",
         "--manifest-path", str(scenario / "Cargo.toml")],
        capture_output=True, text=True,
    )
    if build.returncode != 0:
        pytest.fail(f"building the rust crash producer failed:\n{build.stderr}")
    # cargo honours CARGO_TARGET_DIR, so the binary is wherever it points
    target = Path(os.environ.get("CARGO_TARGET_DIR") or (scenario / "target"))
    binary = target / "debug" / "crash_producer"
    assert binary.exists(), f"expected {binary} after cargo build"
    return binary


def test_a_reused_rust_wal_keeps_one_monotonic_seq_space(rust_producer,
                                                         tmp_path):
    wal = tmp_path / "reused-rs.wal"
    env = {"REVL_WAL": str(wal), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for _ in range(2):
        proc = subprocess.run([str(rust_producer)], env=env,
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
    assert _descriptor_seqs(wal) == [0, 1]


# ---------------------------------------------------------------------------
# the java tier, executed when a JDK is available
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def java_producer(tmp_path_factory):
    from revl.run_java import (  # noqa: PLC0415
        JAVAC_RELEASE, _working_jdk_bin, java_runtime_reason)

    reason = java_runtime_reason()
    if reason is not None:
        pytest.skip(f"java runtime unavailable; the seq-resume proof needs "
                    f"it: {reason}")
    jdk_bin = _working_jdk_bin()
    assert jdk_bin is not None
    scenario = BACKENDS / "java" / "scenarios" / "crashproof"
    work = tmp_path_factory.mktemp("crashproof4421java")
    gen = work / "revl"
    gen.mkdir()
    (gen / "Components.java").write_text(_emit_record_mode("java"),
                                         encoding="utf-8")
    out = work / "classes"
    out.mkdir()
    javac = str(Path(jdk_bin) / "javac")
    stubs = [str(p) for p in (BACKENDS / "java" / "stubs").rglob("*.java")]
    compile = subprocess.run(
        [javac, "--release", JAVAC_RELEASE, "-d", str(out), *stubs,
         str(gen / "Components.java"), str(scenario / "CrashProducer.java")],
        capture_output=True, text=True,
    )
    if compile.returncode != 0:
        pytest.fail(f"compiling the java crash producer failed:\n{compile.stderr}")
    return str(out), str(Path(jdk_bin) / "java")


def test_a_reused_java_wal_keeps_one_monotonic_seq_space(java_producer,
                                                         tmp_path):
    classpath, java = java_producer
    wal = tmp_path / "reused-java.wal"
    env = {"REVL_WAL": str(wal), "PATH": "/usr/bin:/bin"}
    for _ in range(2):
        proc = subprocess.run(
            [java, "-cp", classpath, "CrashProducer"], env=env,
            capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
    assert _descriptor_seqs(wal) == [0, 1]


# ---------------------------------------------------------------------------
# the recovery side of the contract
# ---------------------------------------------------------------------------


def _header() -> dict:
    return {"record": "header", "walVersion": 1, "generation": 1,
            "guarantee": "g"}


def _descriptor(seq: int, referent: str) -> dict:
    call = {"receiver": "db", "method": "delete", "args": [referent]}
    return {"record": "discharge-descriptor", "seq": seq,
            "entry": "transactional", "call": call, "origin": call,
            "witness": None, "idempotency": None}


def test_the_merged_trailing_scope_recovers_a_resumed_seq_file(tmp_path):
    """The issue's reproducer shape, written the way the FIXED sinks write
    it. Run 1 crashed between its discharge and its activation-complete; run 2
    crashed mid-activation with its seqs CONTINUING past run 1's. Both
    openings are uncommitted, so recover walks them in one merged trailing
    scope — and with one monotonic seq space the matching is exact: run 1's
    discharged work is retained, run 2's never-committed work is rolled back,
    and the residue proof is clean for the right reason."""
    wal = tmp_path / "merged.wal"
    lines = [
        json.dumps(_header()),
        json.dumps(_descriptor(0, "r1")),
        json.dumps(_descriptor(1, "r2")),
        json.dumps({"record": "discharge", "discharged": [0, 1]}),
        json.dumps(_header()),  # run 2's opening boundary
        json.dumps(_descriptor(2, "r3")),
        json.dumps(_descriptor(3, "r4")),
    ]
    wal.write_text("\n".join(lines) + "\n", encoding="utf-8")
    world = DictWorld()
    report = recover(str(wal), world=world)
    assert report["verdict"] == "rolled-back"
    assert [s["seq"] for s in report["transactionalRolledBack"]] == [3, 2]
    assert [s["seq"] for s in report["dischargedSkipped"]] == [1, 0]
    assert world.remaining() == ["db:r1", "db:r2"]
    assert report["residue"]["clean"] is True
