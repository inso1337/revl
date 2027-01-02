"""Gate (roadmap item 391): the self-host never answers with a silent placeholder.

For every construct the reference compiler accepts, the self-host path either
produces the reference output or refuses BY NAME (a `<<UNSUPPORTED-...>>`
marker). A bare placeholder (`<<DEFER-...>>`), or a marker a use site maps to
an empty string, is the third outcome this gate rejects: it lets an emitter
drop a type or a body without any document noticing.

A new placeholder spelling under `selfhost/` fails this suite unless it is in
the reviewed allow-list below, with the reason it is not a silent omission.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELFHOST = ROOT / "selfhost"

# A placeholder spelling: a `<<DEFER` marker, which names no refused construct.
_PLACEHOLDER = re.compile(r"<<DEFER")
# A marker a use site swallows into an empty string: `== "<<...>>") { return "" }`.
_SWALLOWED = re.compile(r'==\s*"<<[^"]*>>"\s*\)\s*\{\s*return\s+""\s*\}')

# Reviewed exceptions: (file name, stripped line) -> why it is not a silent
# omission. Empty: every placeholder found so far was turned into a named
# refusal.
ALLOWED: dict[tuple[str, str], str] = {}


def _findings() -> list[str]:
    found = []
    for path in sorted(SELFHOST.glob("*.rvl")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not (_PLACEHOLDER.search(line) or _SWALLOWED.search(line)):
                continue
            if (path.name, line.strip()) in ALLOWED:
                continue
            found.append(f"selfhost/{path.name}:{n}: {line.strip()}")
    return found


def test_selfhost_has_no_unreviewed_placeholder():
    found = _findings()
    assert not found, (
        "a self-host placeholder answers an unsupported case without naming it; "
        "make it a named `<<UNSUPPORTED-...>>` refusal (and do not map it to an "
        "empty string), or add it to ALLOWED with a reason:\n  "
        + "\n  ".join(found))


def test_the_scan_sees_both_shapes():
    # non-vacuity: the two patterns match the shapes they are meant to catch
    assert _PLACEHOLDER.search('return "<<DEFER-record>>"')
    assert _SWALLOWED.search('if (tn == "<<DEFER-record>>") { return "" }')
    assert not _PLACEHOLDER.search('return "<<UNSUPPORTED-RECORD-TYPE:q>>"')
