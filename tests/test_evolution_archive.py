"""Tests for `tools/evolution_archive.py`: the best-per-cell archive (slice 1).

Three properties, each shown from both sides:

  1. Two retained entries in the same cell: the one with the lower objective
     holds it; a third retained entry in another cell holds its own.
  2. A scorecard that is not retained is rejected by name, whatever its
     numbers.
  3. A scorecard whose authority diff is not empty (or not measured) is
     rejected by name, whatever its numbers. Authority is never an axis.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import evolution_archive as ea  # noqa: E402

AXES = ("census-allowance",)
OBJECTIVE = "native-residual"


def _empty_diff():
    return {axis: [] for axis in ea.AUTHORITY_AXES}


def entry(name, census, residual, retained=True, diff=None):
    """A scorecard in the shape `evolution_reward --json` writes, with its
    authority stage record beside it."""
    deltas = [
        {"counter": c, "direction": "improved", "detail": "",
         "crossed": [], "base": {"counter": c, "value": v + 1},
         "head": {"counter": c, "value": v}}
        for c, v in (("census-allowance", census), (OBJECTIVE, residual))]
    return {
        "scorecard": {"candidate": name, "retained": retained,
                      "blockers": [] if retained else ["tests"],
                      "progress": {"base": "abc", "deltas": deltas,
                                   "improved": []}},
        "authority": {"verified": True,
                      "diff": _empty_diff() if diff is None else diff},
    }


def test_two_in_one_cell_keep_the_better_and_the_third_keeps_its_own():
    entries = [entry("worse", 4, 9), entry("better", 4, 3),
               entry("elsewhere", 7, 20)]
    archive = ea.build(entries, AXES, OBJECTIVE)
    assert archive.rejected == []
    assert archive.holder("better") == (4,)
    assert archive.holder("worse") is None
    assert archive.holder("elsewhere") == (7,)
    assert len(archive.cells) == 2


def test_the_result_does_not_depend_on_input_order():
    entries = [entry("worse", 4, 9), entry("better", 4, 3),
               entry("elsewhere", 7, 20)]
    forward = ea.build(entries, AXES, OBJECTIVE).as_dict()
    backward = ea.build(list(reversed(entries)), AXES, OBJECTIVE).as_dict()
    assert forward == backward


def test_bins_merge_nearby_values_into_one_cell():
    archive = ea.build([entry("a", 4, 9), entry("b", 5, 2)], AXES,
                       OBJECTIVE, bin_width=2)
    assert archive.holder("b") == (2,)
    assert archive.holder("a") is None


def test_a_scorecard_not_retained_is_rejected_by_name():
    archive = ea.build([entry("kept", 4, 9),
                        entry("dropped", 1, 0, retained=False)],
                       AXES, OBJECTIVE)
    assert [(r.candidate, r.code) for r in archive.rejected] == [
        ("dropped", ea.NOT_RETAINED)]
    assert archive.holder("dropped") is None
    assert archive.holder("kept") == (4,)


def test_a_truthy_non_boolean_retained_is_not_retained():
    item = entry("stringly", 1, 0)
    item["scorecard"]["retained"] = "true"
    assert ea.admit(item, AXES, OBJECTIVE).code == ea.NOT_RETAINED


@pytest.mark.parametrize("axis", ea.AUTHORITY_AXES)
def test_a_non_empty_authority_diff_is_rejected_by_name(axis):
    diff = _empty_diff()
    diff[axis] = ["fs.Write reached from Report"]
    archive = ea.build([entry("kept", 4, 9),
                        entry("wider", 4, 0, diff=diff)], AXES, OBJECTIVE)
    assert [(r.candidate, r.code) for r in archive.rejected] == [
        ("wider", ea.AUTHORITY_MOVED)]
    assert axis in archive.rejected[0].reason
    assert archive.holder("kept") == (4,)


def test_an_unmeasured_authority_axis_or_record_counts_as_moved():
    diff = _empty_diff()
    del diff["retention"]
    no_axis = entry("no-axis", 1, 0, diff=diff)
    no_record = entry("no-record", 1, 0)
    del no_record["authority"]
    for item in (no_axis, no_record):
        assert ea.admit(item, AXES, OBJECTIVE).code == ea.AUTHORITY_MOVED


def test_an_unreadable_counter_is_rejected_not_guessed():
    item = entry("blind", 4, 9)
    item["scorecard"]["progress"]["deltas"][0]["head"]["value"] = None
    assert ea.admit(item, AXES, OBJECTIVE).code == ea.UNMEASURED


def test_an_authority_axis_is_refused_as_an_archive_axis():
    with pytest.raises(ValueError, match="never an axis"):
        ea.build([], ("capability",), OBJECTIVE)


def test_the_cli_prints_the_archive_and_writes_json(tmp_path, capsys):
    path = tmp_path / "entries.json"
    path.write_text(json.dumps([entry("worse", 4, 9), entry("better", 4, 3),
                                entry("elsewhere", 7, 20),
                                entry("dropped", 1, 0, retained=False)]))
    out = tmp_path / "archive.json"
    code = ea.main(["--entries", str(path), "--axis", "census-allowance",
                    "--objective", OBJECTIVE, "--json", str(out)])
    assert code == 0
    printed = capsys.readouterr().out
    assert "better" in printed and "REJECT NOT_RETAINED dropped" in printed
    blob = json.loads(out.read_text(encoding="utf-8"))
    assert [c["candidate"] for c in blob["cells"]] == ["better", "elsewhere"]
