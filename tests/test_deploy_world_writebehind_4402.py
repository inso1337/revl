"""Issue #4402 (PERF-53): the deploy participant publishes its world once.

`_deploy_participant` re-read and re-parsed the whole world JSON on every
effect, mutated one key, and republished it via temp-file fsync + rename +
parent-dir fsync; the unwind repeated the round trip per applied effect. The
fix holds the boundary state in memory (loaded once per run) and publishes it
with ONE atomic durable write at the end of commit/abort. The WAL record
stream is unchanged, and the world publish still precedes the
`activation-complete` record, so every crash window stays recoverable.

What is pinned here:

* a commit of N effects performs exactly ONE world write, and the published
  file carries every referent;
* an abort after a commit performs exactly ONE more world write and publishes
  the clean world;
* a failAt mid-commit still unwinds locally and publishes once;
* the WAL record stream keeps its shape (effect records in order,
  activation-complete last), so recovery reads the same records as before;
* the world file's pre-existing content survives a commit and an abort.

The durability contract of `_write_world` itself (atomic replace, both
fsyncs, explicit failures) is pinned by tests/test_deploy_118.py's R-C9 and
issue #627 tests and is untouched by this change.
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from revl import _deploy_participant as dp  # noqa: E402


def _participant(tmp_path, effects, **extra):
    spec = {"identity": "db",
            "world": str(tmp_path / "db.world.json"),
            "wal": str(tmp_path / "db.wal"),
            "effects": [{"name": name, "reversible": True} for name in effects],
            **extra}
    return dp._Participant(spec)


def _world_file(tmp_path):
    path = tmp_path / "db.world.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _wal_records(tmp_path):
    path = tmp_path / "db.wal"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture
def count_writes(monkeypatch):
    """Count `_write_world` calls while still performing the real write."""
    calls = {"n": 0}
    real = dp._Participant._write_world

    def counting(self, world):
        calls["n"] += 1
        return real(self, world)

    monkeypatch.setattr(dp._Participant, "_write_world", counting)
    return calls


def test_a_commit_of_many_effects_publishes_the_world_once(
        tmp_path, count_writes):
    part = _participant(tmp_path, ["row1", "row2", "row3"])
    assert part.commit()["ok"] is True
    assert count_writes["n"] == 1, (
        f"a 3-effect commit performed {count_writes['n']} world writes; the "
        "slice must publish once")
    assert _world_file(tmp_path) == {"db:row1": True, "db:row2": True,
                                     "db:row3": True}


def test_an_abort_publishes_the_clean_world_once(tmp_path, count_writes):
    part = _participant(tmp_path, ["row1", "row2", "row3"])
    assert part.commit()["ok"] is True
    count_writes["n"] = 0
    reply = part.abort()
    assert reply["ok"] is True
    assert reply["residue"]["clean"] is True
    assert count_writes["n"] == 1, (
        f"the unwind performed {count_writes['n']} world writes; it must "
        "publish once")
    assert _world_file(tmp_path) == {}


def test_a_failed_commit_unwinds_and_publishes_once(tmp_path, count_writes):
    part = _participant(tmp_path, ["row1", "row2", "row3"], failAt=1)
    reply = part.commit()
    assert reply["ok"] is False
    assert reply["rolledBackLocally"] is True
    assert reply["residue"]["clean"] is True
    assert count_writes["n"] == 1, (
        f"the local unwind performed {count_writes['n']} world writes; it "
        "must publish once")
    assert _world_file(tmp_path) == {}


def test_the_wal_record_stream_keeps_its_shape(tmp_path):
    part = _participant(tmp_path, ["row1", "row2"])
    assert part.commit()["ok"] is True
    kinds = [r["record"] for r in _wal_records(tmp_path)]
    assert kinds == ["header", "effect", "effect", "activation-complete"]
    effects = [r for r in _wal_records(tmp_path) if r["record"] == "effect"]
    assert [r["referent"] for r in effects] == ["db:row1", "db:row2"]
    assert effects[0]["inverse"] == {
        "reconstructible": True, "undo_idempotent": True,
        "op": {"receiver": "db", "method": "remove", "args": ["row1"]}}

    part.abort()
    kinds = [r["record"] for r in _wal_records(tmp_path)]
    assert kinds == ["header", "effect", "effect", "activation-complete",
                    "undo", "undo", "aborted"]


def test_pre_existing_world_content_survives_a_commit_and_an_abort(tmp_path):
    world_path = tmp_path / "db.world.json"
    world_path.write_text(json.dumps({"other:keep": True}), encoding="utf-8")
    part = _participant(tmp_path, ["row1"])
    assert part.commit()["ok"] is True
    assert _world_file(tmp_path) == {"other:keep": True, "db:row1": True}
    part.abort()
    assert _world_file(tmp_path) == {"other:keep": True}


def test_status_reads_the_published_file(tmp_path):
    part = _participant(tmp_path, ["row1"])
    assert part.commit()["ok"] is True
    status = part.status()
    assert status["world"] == ["db:row1"]
    assert status["applied"] == ["db:row1"]
