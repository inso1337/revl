"""The cordis-py pin must be an immutable ref, never a moving branch (#3960).

`backends/python/setup.sh` obtains the runtime with `git clone` plus a
checkout of `CORDIS_PY_PIN`. Issue #3960: the runtime under test must not
shift between CI runs, so neither step may name a moving branch. The fork
inso1337/cordis-py has no tagged release yet (checked with
`git ls-remote --tags`), so the pin of record is a full commit sha; the
follow-up is to cut a tag from `harden-fiber-lifecycle` and pin to that tag.
Until then, the two invariants below are what keep a fresh clone honest:

  * the default `CORDIS_PY_PIN` is a 40-hex commit sha — a branch name or
    short sha is a moving target and must not be reintroduced;
  * the `git clone` line takes no `--branch`: a branch is a moving ref, and
    the `git checkout "$CORDIS_PY_PIN"` after the fetch is what pins the
    vintage.

Static and stdlib-only, so it rides the `frontend` job's plain
`pytest tests/ -q`: no runtime, no network, no toolchain.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "backends" / "python" / "setup.sh"


def _setup_text() -> str:
    return SETUP.read_text(encoding="utf-8")


def _setup_default(name: str) -> str:
    """The literal default `setup.sh` assigns to an environment knob."""
    m = re.search(rf'(?m)^{name}="\$\{{{name}:-([^}}]*)\}}"', _setup_text())
    assert m is not None, f"setup.sh no longer assigns {name} with a default"
    return m.group(1)


def test_the_pin_default_is_a_full_commit_sha_not_a_branch():
    # A branch name is a moving ref; the runtime under test would shift under
    # CI between runs. No tag exists on the fork yet, so the full sha is the
    # immutable ref of record until the #3960 tag follow-up lands.
    pin = _setup_default("CORDIS_PY_PIN")
    assert re.fullmatch(r"[0-9a-f]{40}", pin), (
        f"CORDIS_PY_PIN default is {pin!r}, not a full commit sha; "
        "pin to a sha (or, once the fork has one, a tagged release)"
    )


def test_the_clone_names_no_moving_branch():
    # `git clone --branch <name>` lands a fresh clone on a moving HEAD. The
    # pin comes from the checkout below, so the clone must take no branch.
    text = _setup_text()
    m = re.search(r"(?m)^\s*git clone (.+)$", text)
    assert m is not None, "setup.sh no longer clones cordis-py"
    assert "--branch" not in m.group(1) and "-b " not in m.group(1), (
        f"setup.sh clones with a branch ref: {m.group(1).strip()!r} — "
        "a branch is a moving ref (#3960)"
    )
    assert 'git -C "$CORDIS_PY" checkout --quiet "$CORDIS_PY_PIN"' in text, (
        "setup.sh no longer checks out CORDIS_PY_PIN after the clone"
    )
