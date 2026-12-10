"""Issue #3857: `revl deploy --dry-run` admitted a map whose component names
match no component in any source.

Without `--bundle` the dry run read no source, so it could not know which
components exist and reported the map "admitted" with exit 0 — a typo in a
component name passed the plan that was supposed to catch it.

Now `revl deploy MAP [SOURCES...] --dry-run` compiles the given sources and runs
the existing unknown-component refusal (`participant_classes.plan_refusals`)
against them: an unknown name is refused with a code and a sentence naming the
process and the component. With neither `--bundle` nor sources, the dry-run
output says so explicitly ("component names: not checked ...", and
`"componentNamesChecked": false` in `--json`) instead of a bare "admitted".

Checked here:
  * the issue's exact map (`components = ["NoSuchThing"]`) against
    `examples/app/notes.rvl` is REFUSED with exit 1, naming process `app` and
    `NoSuchThing`;
  * a map naming `MemoryStore` and `NotesHttp` against the same source is
    admitted (exit 0);
  * the same bad map with no sources and no bundle still exits 0 but prints the
    "not checked" note (and the JSON field is false);
  * a good map with sources reports `componentNamesChecked: true` in --json.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

NOTES = str(ROOT / "examples" / "app" / "notes.rvl")

BAD_MAP = '[processes.app]\ncomponents = ["NoSuchThing"]\n'
GOOD_MAP = '[processes.app]\ncomponents = ["MemoryStore", "NotesHttp"]\n'


def _cli(*argv) -> int:
    from revl.__main__ import main  # noqa: PLC0415
    return main(list(argv))


def _write(tmp_path: Path, name: str, text: str) -> str:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_unknown_component_is_refused_when_sources_are_given(tmp_path, capsys):
    map_path = _write(tmp_path, "deploy.toml", BAD_MAP)
    rc = _cli("deploy", map_path, NOTES, "--dry-run")
    out = capsys.readouterr().out
    assert rc == 1
    assert "REFUSED" in out
    assert "unknown-participant-component" in out
    assert "'NoSuchThing'" in out and "'app'" in out
    assert "does not declare that component" in out


def test_known_components_are_admitted_when_sources_are_given(tmp_path, capsys):
    map_path = _write(tmp_path, "deploy.toml", GOOD_MAP)
    rc = _cli("deploy", map_path, NOTES, "--dry-run")
    out = capsys.readouterr().out
    assert rc == 0
    assert "admitted" in out
    assert "not checked" not in out


def test_no_bundle_no_sources_says_names_were_not_checked(tmp_path, capsys):
    map_path = _write(tmp_path, "deploy.toml", BAD_MAP)
    rc = _cli("deploy", map_path, "--dry-run")
    out = capsys.readouterr().out
    assert rc == 0  # still admitted: nothing to check against
    assert "admitted" in out
    assert "component names: not checked" in out


def test_json_reports_whether_component_names_were_checked(tmp_path, capsys):
    bad = _write(tmp_path, "bad.toml", BAD_MAP)
    good = _write(tmp_path, "good.toml", GOOD_MAP)
    rc = _cli("deploy", bad, "--dry-run", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["componentNamesChecked"] is False
    rc = _cli("deploy", good, NOTES, "--dry-run", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["componentNamesChecked"] is True
    rc = _cli("deploy", bad, NOTES, "--dry-run", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["componentNamesChecked"] is True
    assert any(r.get("rule") == "unknown-participant-component"
               for r in payload["refusals"])
