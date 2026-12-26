"""The knowledge index serializes the compile report once and splits the file
text once per rebuild, however many comment blocks the file has (issue #4410,
PERF-61).

`index_text` used to re-serialize the whole compile report per expected-error
block (`reproduces` built its haystack on every call) and to re-split the file
text per comment block and per fingerprinted span (`_first_code_line`,
`anchor_of`, `fingerprint`), so every index rebuild — a generation change, a
`revl_check` candidate — paid comments x (report size + file size). The counts
must not depend on the number of comment blocks, and the entries must be
exactly what the per-block check gives.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import knowledge  # noqa: E402
from revl.diagnostics import GUARANTEES  # noqa: E402

CODES = set(GUARANTEES)


def _source(n_blocks: int, n_expected: int) -> str:
    """n_blocks comment blocks over n_blocks fns; the first n_expected blocks
    are `expected error:` blocks, half of them naming a diagnostic the report
    carries and half one it does not."""
    parts = []
    for i in range(n_blocks):
        if i < n_expected:
            line = (f"boom {i} happened" if i % 2 == 0
                    else f"no such diagnostic {i}")
            parts.append(f"// expected error:\n//   {line}\n"
                         f"fn f{i}(x: Int) -> Int {{\n    return x + {i}\n}}\n\n")
        else:
            parts.append(f"// what f{i} does\n"
                         f"fn f{i}(x: Int) -> Int {{\n    return x + {i}\n}}\n\n")
    return "".join(parts)


def _report(n: int) -> dict:
    return {"diagnostics": [{"message": f"boom {i} happened", "line": 2 * i + 2}
                            for i in range(n)]}


class _CountingStr(str):
    """A text that counts every `split` call made on it."""

    splits = 0

    def split(self, *args, **kwargs):
        _CountingStr.splits += 1
        return super().split(*args, **kwargs)


@pytest.fixture
def counted(monkeypatch):
    """Count `json.dumps` calls (the report serialization) and `split` calls
    on the indexed text."""
    calls = {"dumps": 0}
    real_dumps = json.dumps

    def counting_dumps(*args, **kwargs):
        calls["dumps"] += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", counting_dumps)
    return calls


def _index(counted, n_blocks: int, n_expected: int) -> dict:
    counted["dumps"] = 0
    _CountingStr.splits = 0
    text = _CountingStr(_source(n_blocks, n_expected))
    entries = knowledge.index_text("m.rvl", text, _report(n_expected), CODES)
    assert len(entries) == n_blocks
    return {"dumps": counted["dumps"], "splits": _CountingStr.splits,
            "entries": entries}


def test_the_report_is_serialized_once_whatever_the_block_count(counted):
    small = _index(counted, 2, 1)
    large = _index(counted, 30, 15)
    assert small["dumps"] == large["dumps"] == 1, (small["dumps"], large["dumps"])


def test_the_text_is_split_once_whatever_the_block_count(counted):
    small = _index(counted, 2, 1)
    large = _index(counted, 30, 15)
    assert small["splits"] == large["splits"], (small["splits"], large["splits"])
    assert large["splits"] <= 10, large["splits"]


def test_the_entries_are_what_the_per_block_check_gives(counted):
    """The one-haystack path answers exactly what `reproduces` answers per
    block, for live and refuted lines alike, and a clean compile (no report)
    still refutes every expected-error block."""
    counted["dumps"] = 0
    text = _source(10, 6)
    report = _report(6)
    entries = knowledge.index_text("m.rvl", text, report, CODES)
    derived = [e for e in entries if e["kind"] == "expected-error"]
    assert len(derived) == 6
    for entry in derived:
        wanted = ("live" if knowledge.reproduces(entry["_expected"], report)
                  else "refuted")
        assert entry["status"] == wanted, entry
    statuses = {e["status"] for e in derived}
    assert statuses == {"live", "refuted"}, statuses

    clean = knowledge.index_text("m.rvl", text, None, CODES)
    assert all(e["status"] == "refuted" for e in clean
               if e["kind"] == "expected-error")
