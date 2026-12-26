"""PERF-37: _generation reads only the WAL header line (issue #4386).

`_generation(path)` called `wal.read_wal(path)` — which reads and parses the
entire WAL file — just to extract `header["generation"]` from the first line.
For a long-running monitor that appends a record per pass, this made each
pass O(file size), quadratic total work. The generation is now read from the
first line only.

These tests verify that `_generation` reads only the first line (by checking
it works correctly even when later lines are unparseable) and produces the
same result as the old `wal.read_wal`-based implementation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import drift_monitor  # noqa: E402
from revl import wal  # noqa: E402


def _header_line(generation: int) -> str:
    return json.dumps(
        {"record": "header", "walVersion": 1, "generation": generation,
         "guarantee": wal.WAL_GUARANTEE}, sort_keys=True) + "\n"


def test_generation_reads_first_line_only(tmp_path):
    """_generation reads only the first line — later unparseable lines don't
    affect the result (the old read_wal-based code would refuse or misread)."""
    path = tmp_path / "test.wal"
    # Header with generation=5, followed by garbage that read_wal would choke on
    path.write_text(
        _header_line(5) + "this is not valid json\nmore garbage\n",
        encoding="utf-8")

    result = drift_monitor._generation(str(path))
    assert result == 5


def test_generation_missing_file_returns_1(tmp_path):
    """A missing WAL file returns generation 1."""
    result = drift_monitor._generation(str(tmp_path / "nonexistent.wal"))
    assert result == 1


def test_generation_empty_file_returns_1(tmp_path):
    """An empty WAL file returns generation 1."""
    path = tmp_path / "empty.wal"
    path.write_text("", encoding="utf-8")
    result = drift_monitor._generation(str(path))
    assert result == 1


def test_generation_unparseable_header_returns_1(tmp_path):
    """An unparseable first line returns generation 1."""
    path = tmp_path / "bad.wal"
    path.write_text("not json at all\n", encoding="utf-8")
    result = drift_monitor._generation(str(path))
    assert result == 1


def test_generation_matches_read_wal_for_valid_wal(tmp_path):
    """For a valid WAL, _generation agrees with wal.read_wal's header."""
    path = tmp_path / "valid.wal"
    path.write_text(
        _header_line(3)
        + json.dumps({"record": "drift-detected", "seq": 0}) + "\n"
        + json.dumps({"record": "drift-detected", "seq": 1}) + "\n",
        encoding="utf-8")

    expected = wal.read_wal(str(path))["header"].get("generation", 1)
    result = drift_monitor._generation(str(path))
    assert result == expected == 3


def test_generation_various_values(tmp_path):
    """_generation correctly extracts various generation values."""
    for gen in (1, 2, 7, 42, 100):
        path = tmp_path / f"gen{gen}.wal"
        path.write_text(_header_line(gen), encoding="utf-8")
        assert drift_monitor._generation(str(path)) == gen

    # Invalid generation values fall back to 1
    path = tmp_path / "gen_zero.wal"
    path.write_text(
        json.dumps({"record": "header", "walVersion": 1, "generation": 0}) + "\n",
        encoding="utf-8")
    assert drift_monitor._generation(str(path)) == 1

    path = tmp_path / "gen_negative.wal"
    path.write_text(
        json.dumps({"record": "header", "walVersion": 1, "generation": -5}) + "\n",
        encoding="utf-8")
    assert drift_monitor._generation(str(path)) == 1

    path = tmp_path / "gen_string.wal"
    path.write_text(
        json.dumps({"record": "header", "walVersion": 1, "generation": "abc"}) + "\n",
        encoding="utf-8")
    assert drift_monitor._generation(str(path)) == 1
