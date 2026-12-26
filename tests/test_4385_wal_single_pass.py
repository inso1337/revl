"""Issue #4385 (PERF-36): `read_wal` made TWO passes over the WAL file — a
first pass to find the index of the last non-empty line, then a second open
and full parse — because the torn-vs-corrupt verdict on an unparseable line
depends on whether content follows it.

The fix (`src/revl/wal.py`): one streaming pass. The verdict is deferred to
EOF — the first unparseable content line is remembered, content lines after
it are counted, and at EOF the line is classified `torn` when it is the last
content line, else the mid-file-corruption refusal is raised with the same
message and line count as before. Output, error messages and verdicts are
byte-identical (pinned by the existing WAL suites and by a base-vs-head
differential over eighteen WAL shapes); only the number of passes changes.

These tests pin the single open and the deferred verdict.
"""

from __future__ import annotations

import builtins
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.wal import WALIntegrityError, read_wal  # noqa: E402

HEADER = json.dumps({"record": "header", "walVersion": 1}).encode() + b"\n"
EFFECT = json.dumps({"record": "effect", "kind": "emission", "seq": 1}).encode() + b"\n"


@pytest.fixture
def open_counter(monkeypatch):
    """Count every `open` during a call, returning the list of paths."""
    opens: list = []
    real_open = builtins.open

    def counting_open(*args, **kwargs):
        opens.append(args[0] if args else kwargs.get("file"))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    return opens


def test_read_wal_opens_the_file_once(open_counter, tmp_path):
    """A torn trailing record: one open, one pass, torn reported."""
    wal = tmp_path / "run.wal"
    wal.write_bytes(HEADER + EFFECT + b'{"record": "eff')
    out = read_wal(str(wal))
    assert out["torn"] is True
    assert len(out["records"]) == 1
    assert open_counter == [str(wal)]


def test_corruption_verdict_deferred_to_eof_with_the_same_message(open_counter, tmp_path):
    """An unparseable line with content after it is mid-file corruption: the
    refusal keeps its exact message and line count, and the file is still
    opened once (the count is known only at EOF, which is where it is
    raised)."""
    wal = tmp_path / "run.wal"
    wal.write_bytes(HEADER + b"garbage\n\n" + EFFECT + b"\n")
    with pytest.raises(WALIntegrityError) as exc:
        read_wal(str(wal))
    assert open_counter == [str(wal)]
    message = str(exc.value)
    assert "corrupt at line 2" in message
    # the count is the raw line distance to the last content line, empty
    # lines included — exactly as the two-pass reader computed it
    assert "with 2 line(s) after it" in message


def test_torn_line_followed_only_by_empty_lines_is_still_torn(open_counter, tmp_path):
    """Empty lines after the torn record do not make it mid-file corruption."""
    wal = tmp_path / "run.wal"
    wal.write_bytes(HEADER + b'{"record": "eff' + b"\n\n\n")
    out = read_wal(str(wal))
    assert out["torn"] is True
    assert open_counter == [str(wal)]


def test_second_bad_line_after_a_bad_line_is_corruption(open_counter, tmp_path):
    """Two unparseable lines: the first is not the last content line, so the
    file is corrupt — refused at EOF with the first bad line named."""
    wal = tmp_path / "run.wal"
    wal.write_bytes(HEADER + b"bad1\n" + b"bad2\n" + EFFECT)
    with pytest.raises(WALIntegrityError) as exc:
        read_wal(str(wal))
    assert open_counter == [str(wal)]
    assert "corrupt at line 2" in str(exc.value)
    assert "with 2 line(s) after it" in str(exc.value)
