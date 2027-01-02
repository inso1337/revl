"""PERF-9 (issue #4359): the latch reads on the crossing seams.

The E-Stop gate used to re-resolve `os.environ` and re-open + re-parse the
latch file on every check — the audit measured the path read alone at 1449 ns
on its Darwin arm (87% of the 1664 ns gate) and an armed read costs ~108 µs
here, stacked up to four deep across the `extern_emit`, `estop_gated` and
registration seams. The path now reads the live environment dict directly,
and the parsed record is cached per file version, validated on every call by
a stat signature (mtime/ctime ns, size, inode).

These tests pin the semantics that must NOT move while the cost goes away:

  * the environment is LIVE — an in-process `setenv`/`delenv` is visible on
    the very next call (the fast path reads the same dict `os.environ.get`
    reads, so this holds by construction and is pinned here);
  * a latch file that appears, is rewritten — even to different content of
    the SAME byte length — or disappears between two checks is seen on the
    very next one;
  * every failure still fails CLOSED with the same record as before, and a
    corrupt latch that is later fixed recovers on the next check;
  * an unchanged latch is parsed ONCE, not once per check (the perf pin:
    counts `open()` calls on the latch path).
"""

import builtins
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import runtime as rt  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_latches():
    """No latch or halt leaks between tests (the halt is process-global)."""
    def _reset():
        rt.arm_estop_latch(None)
        rt.arm_read_only_latch(None)
        rt.clear_estop()
    _reset()
    yield
    _reset()


def _write(path: Path, record: dict) -> None:
    path.write_text(json.dumps(record), encoding="utf-8")


def _count_opens(monkeypatch, target: Path):
    """Count `open()` calls on `target`, delegating everything to the real open."""
    real_open = builtins.open
    calls = {"n": 0}

    def counting_open(file, *args, **kwargs):
        if str(file) == str(target):
            calls["n"] += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    return calls


def test_environment_is_live_on_the_next_call(tmp_path, monkeypatch):
    latch = tmp_path / "amb.estop"
    monkeypatch.setenv("REVL_ESTOP_LATCH", str(latch))
    assert rt.estop_latch_path() == str(latch)
    monkeypatch.delenv("REVL_ESTOP_LATCH")
    assert rt.estop_latch_path() is None
    monkeypatch.setenv("REVL_READ_ONLY_LATCH", str(latch))
    assert rt.read_only_latch_path() == str(latch)
    monkeypatch.delenv("REVL_READ_ONLY_LATCH")
    assert rt.read_only_latch_path() is None
    # an explicit arm still wins over the environment, as before
    monkeypatch.setenv("REVL_ESTOP_LATCH", str(latch))
    other = tmp_path / "explicit.estop"
    rt.arm_estop_latch(str(other))
    assert rt.estop_latch_path() == str(other)


def test_file_appearing_between_checks_is_seen_immediately(tmp_path):
    latch = tmp_path / "late.estop"
    rt.arm_estop_latch(str(latch))
    assert rt._latch_record() is None
    _write(latch, {"reason": "ambient", "operator": "bob"})
    record = rt._latch_record()
    assert record is not None and record.get("reason") == "ambient"
    latch.unlink()
    assert rt._latch_record() is None


def test_same_size_rewrite_is_reparsed(tmp_path):
    """Different content of the SAME byte length must not serve a stale record."""
    latch = tmp_path / "rw.estop"
    rt.arm_estop_latch(str(latch))
    _write(latch, {"reason": "aaaa", "operator": "op1"})
    first = rt._latch_record()
    assert first.get("reason") == "aaaa"
    before = latch.read_bytes()
    _write(latch, {"reason": "bbbb", "operator": "op2"})
    assert len(latch.read_bytes()) == len(before)  # same size, different bytes
    second = rt._latch_record()
    assert second.get("reason") == "bbbb" and second.get("operator") == "op2"


def test_unchanged_estop_latch_is_parsed_once(tmp_path, monkeypatch):
    """The perf pin: 20 checks of an unchanged armed latch cost ONE open."""
    latch = tmp_path / "hot.estop"
    _write(latch, {"reason": "drill", "operator": "ops"})
    rt.arm_estop_latch(str(latch))
    calls = _count_opens(monkeypatch, latch)
    records = [rt._latch_record() for _ in range(20)]
    assert calls["n"] == 1, (
        f"PERF-9: {calls['n']} open() calls for 20 reads of an unchanged "
        "latch — the parse cache is not engaging")
    assert all(r == {"reason": "drill", "operator": "ops"} for r in records)


def test_unchanged_read_only_latch_is_parsed_once(tmp_path, monkeypatch):
    latch = tmp_path / "hot.read-only"
    _write(latch, {"readOnly": True, "reason": "drift", "operator": "ops"})
    rt.arm_read_only_latch(str(latch))
    calls = _count_opens(monkeypatch, latch)
    records = [rt._read_only_latch_record() for _ in range(20)]
    assert calls["n"] == 1, (
        f"PERF-9: {calls['n']} open() calls for 20 reads of an unchanged "
        "read-only latch — the parse cache is not engaging")
    assert all(r.get("reason") == "drift" for r in records)


def test_absent_latch_costs_no_open(tmp_path, monkeypatch):
    """An armed path with no file yet: a failed stat, never an open()."""
    latch = tmp_path / "absent.estop"
    rt.arm_estop_latch(str(latch))
    calls = _count_opens(monkeypatch, latch)
    for _ in range(20):
        assert rt._latch_record() is None
    assert calls["n"] == 0, (
        f"PERF-9: {calls['n']} open() calls on an absent latch — the stat "
        "check must come first")


def test_corrupt_latch_fails_closed_then_recovers_on_rewrite(tmp_path):
    latch = tmp_path / "corrupt.estop"
    rt.arm_estop_latch(str(latch))
    latch.write_text("{not json", encoding="utf-8")
    record = rt._latch_record()
    assert record == {"reason": "operator halt (unreadable latch file)",
                      "operator": "unknown"}
    # the fail-closed result may be cached, but a rewrite must re-parse
    _write(latch, {"reason": "fixed", "operator": "ops"})
    recovered = rt._latch_record()
    assert recovered == {"reason": "fixed", "operator": "ops"}


def test_corrupt_read_only_latch_fails_closed(tmp_path):
    latch = tmp_path / "corrupt.read-only"
    rt.arm_read_only_latch(str(latch))
    latch.write_text("{not json", encoding="utf-8")
    record = rt._read_only_latch_record()
    assert record == {"readOnly": True, "reason": "read-only latch (unreadable)",
                      "operator": "unknown"}


def test_read_only_seam_still_refuses_with_the_record(tmp_path):
    latch = tmp_path / "seam.read-only"
    _write(latch, {"readOnly": True, "reason": "drift control", "operator": "ops"})
    rt.arm_read_only_latch(str(latch))
    with pytest.raises(rt.ReadOnlyRefused) as excinfo:
        rt._read_only_check("Comp.method")
    assert excinfo.value.record == {"readOnly": True, "reason": "drift control",
                                    "operator": "ops"}
    assert "Comp.method" in str(excinfo.value)


def test_returned_records_are_independent_copies(tmp_path):
    """A caller mutating a returned record must not poison the next read."""
    latch = tmp_path / "copy.estop"
    _write(latch, {"reason": "drill", "operator": "ops"})
    rt.arm_estop_latch(str(latch))
    first = rt._latch_record()
    first["reason"] = "MUTATED"
    second = rt._latch_record()
    assert second == {"reason": "drill", "operator": "ops"}
