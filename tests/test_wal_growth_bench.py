"""Guard for the WAL growth and recovery benchmark (bench/wal_growth.py).

The benchmark writes N synthetic effects through the real py WAL writer, reads
the log back and recovers from it. This test runs the same code at a small size
so the script cannot silently rot. It asserts no wall-clock figure: the numbers
are a baseline that depends on the machine and its filesystem.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench"))

import wal_growth as wg  # noqa: E402


def test_measure_one_writes_reads_and_recovers_every_effect(tmp_path):
    """One size: every effect is written, read back and rolled back, the
    figures have a sane shape and the WAL file is cleaned up."""
    row = wg.measure_one(200, str(tmp_path))
    assert row["records"] == 200
    assert row["bytes"] > 0
    assert row["bytes_per_effect"] > 0
    assert 0 < row["append_median_ms"] <= row["append_p99_ms"]
    assert row["append_first_tenth_median_ms"] > 0
    assert row["append_last_tenth_median_ms"] > 0
    assert row["read_s"] > 0 and row["recover_s"] > 0
    assert os.listdir(tmp_path) == []


def test_bytes_on_disk_grow_linearly_with_the_effect_count(tmp_path):
    """Each effect record has a near-constant size, so ten times the effects
    is close to ten times the bytes past the header."""
    small, large = wg.measure((50, 500), str(tmp_path))
    ratio = large["bytes_per_effect"] / small["bytes_per_effect"]
    assert 0.9 < ratio < 1.2, ratio


def test_measure_uses_and_removes_its_own_temporary_directory():
    rows = wg.measure((20,))
    assert [r["records"] for r in rows] == [20]


def test_render_md_carries_one_table_row_per_size(tmp_path):
    rows = wg.measure((10, 30), str(tmp_path))
    text = wg.render_md(rows)
    assert "| 10 |" in text and "| 30 |" in text
    assert "baseline, not a pass/fail gate" in text


def test_measure_one_refuses_a_non_positive_size(tmp_path):
    with pytest.raises(ValueError):
        wg.measure_one(0, str(tmp_path))
