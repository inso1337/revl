"""Concurrent `recover` runs serialize on the WAL file, so an inverse fires at
most once (issue #4441).

The recover cycle is a read-modify-write of the WAL: read, decide, append the
`replay-fence`, and fire the inverse. Two concurrent recovers that both read
before either appends both compute "not fenced", both append (duplicate fence
lines) and both fire the same inverse. `recover` now holds an exclusive
advisory lock on the WAL file for the whole cycle, so the later run reads the
fence the earlier one wrote and stands down. These tests reproduce the race
with two threads synchronized to widen the read->decide window, and pin the
error paths the lock must not change.
"""

import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

import replay  # noqa: E402
from revl import recovery  # noqa: E402
from revl import wal as wal_mod  # noqa: E402
from revl.recovery import DictWorld, RecoveryError, recover  # noqa: E402


class _RealCountingWorld(DictWorld):
    """A world that declares itself REAL (so recover spends durable fences)
    and counts every inverse it is asked to fire."""

    kind = "real"

    def __init__(self):
        super().__init__()
        self.calls = []
        self._lock = threading.Lock()

    def apply_inverse(self, op):
        with self._lock:
            self.calls.append(op)
        return super().apply_inverse(op)


def _aborted_wal(tmp_path: Path) -> str:
    """A WAL holding one transactional descriptor that never discharged: the
    crash recover must roll back, firing its inverse."""
    path = str(tmp_path / "session.wal")
    recorder = replay.Recorder({})
    wal = recorder.open_wal(path, generation=1)
    wal.record_discharge_descriptor(
        "transactional", receiver="ledgerA", method="rollback", args=["A"])
    wal.close()
    return path


def _fence_lines(path: str) -> list[str]:
    return [line for line in Path(path).read_text(encoding="utf-8").splitlines()
            if "replay-fence" in line]


def test_concurrent_recovers_fire_the_inverse_once(tmp_path, monkeypatch):
    """Two recovers that both read before either appends used to double-fire;
    the WAL lock serializes them, so the second reads the first's fence."""
    path = _aborted_wal(tmp_path)
    real_read_wal = wal_mod.read_wal

    def slow_read_wal(p):
        result = real_read_wal(p)
        time.sleep(0.3)  # widen the read->decide window both threads share
        return result

    monkeypatch.setattr(wal_mod, "read_wal", slow_read_wal)
    world = _RealCountingWorld()
    errors = []

    def run():
        try:
            recover(path, world=world)
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == [], errors
    assert len(world.calls) == 1, world.calls
    assert len(_fence_lines(path)) == 1, _fence_lines(path)


def test_a_second_recover_after_the_fence_stands_down(tmp_path):
    """Sequentially this always held; the lock must not change it: the second
    run reads the first run's fence and does not fire again."""
    path = _aborted_wal(tmp_path)
    world = _RealCountingWorld()
    first = recover(path, world=world)
    second = recover(path, world=world)
    assert first["verdict"] == "rolled-back"
    assert len(world.calls) == 1, world.calls
    assert len(_fence_lines(path)) == 1
    assert second["verdict"] == "rolled-back"


def test_a_missing_wal_still_raises_the_same_error(tmp_path):
    """The lock opens the WAL before the cycle; a missing file must fail with
    the same RecoveryError the unlocked read gave."""
    missing = str(tmp_path / "missing.wal")
    with pytest.raises(RecoveryError, match="cannot read WAL"):
        recover(missing)


def test_reentrant_recover_on_the_same_wal_refuses(tmp_path):
    path = _aborted_wal(tmp_path)

    @recovery._serialized_wal_cycle
    def outer(wal_path):
        return recover(wal_path)

    with pytest.raises(RecoveryError, match="not re-entrant"):
        outer(path)
