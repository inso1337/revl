"""Registry path traversal — index.json keys and parameters must be one safe
path segment before any path is derived from them (issue #4472).

`_unsafe_name_reason` already guarded the `publish_release` write path, but it
was not applied to the other paths that build a filesystem path from an
`index.json` key, a caller-supplied name/version, or a knowledge record `id`.
Each test here fails on the tree before the fix: the traversal read, write, or
existence-probe succeeds (or is not refused), and passes once the name is
validated before the path is derived.

Findings covered (all from #4472):
  P5-001  Registry.from_dir   — arbitrary file read via an index.json key
  P5-002  migrate_meta        — arbitrary file WRITE via an index.json key
  P5-003  release_changelog   — read via a traversal `name` or `version`
  P5-004  check_knowledge     — arbitrary file WRITE via a record `id`
  P5-005  release_facts       — existence oracle (is_dir) before validation
  P5-006  _unhoused_meta      — existence probe via an index.json key
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import registry  # noqa: E402
from revl.errors import RevlError  # noqa: E402

V1 = """\
service Greet {
  fn hello(name: Str) -> Str
}
component Greeter provides greet: Greet {
  provide greet {
    fn hello(name) = "hello, ".concat(name)
  }
}
"""


@pytest.fixture()
def reg(tmp_path):
    """An empty registry, the shape `truc ship` creates."""
    root = tmp_path / "registry"
    (root / "components").mkdir(parents=True)
    (root / "index.json").write_text(
        json.dumps({"indexVersion": "0", "components": {}}), encoding="utf-8")
    return root


def _set_index(reg, components):
    (reg / "index.json").write_text(
        json.dumps({"indexVersion": "0", "components": components}),
        encoding="utf-8")


# ---------------------------------------------------------------- P5-001 read

def test_from_dir_refuses_a_traversal_index_key(reg, tmp_path):
    """An index key becomes `components/<key>`; a `..` key must be refused
    before `component.rvl` is read from outside the registry."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "component.rvl").write_text(V1, encoding="utf-8")
    _set_index(reg, {"../../outside": {"sourceHash": "x"}})

    with pytest.raises(RevlError) as caught:
        registry.Registry.from_dir(reg)
    assert "path" in str(caught.value) or "segment" in str(caught.value)


def test_from_dir_never_loads_bytes_from_outside_the_registry(reg, tmp_path):
    """The read itself is the bug: on the vulnerable tree the outside file's
    bytes land in `entry.source`. Guard directly, independent of the raise."""
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = "SECRET_API_KEY=sk-12345"
    (outside / "component.rvl").write_text(secret, encoding="utf-8")
    _set_index(reg, {"../../outside": {}})

    try:
        loaded = registry.Registry.from_dir(reg, verify_entries=False)
    except RevlError:
        loaded = None  # refused — the safe outcome
    if loaded is not None:
        for entry in loaded.entries:
            assert secret not in entry.source, "arbitrary file read via index key"


# --------------------------------------------------------------- P5-002 write

def test_migrate_meta_refuses_a_traversal_index_key(reg, tmp_path):
    """migrate_meta WRITES meta.json to `components/<key>`; a `..` key must be
    refused before anything is written outside the registry."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "component.rvl").write_text(V1, encoding="utf-8")
    _set_index(reg, {"../../outside": {"description": "smuggled"}})

    with pytest.raises(RevlError):
        registry.migrate_meta(reg)
    assert not (outside / "meta.json").exists(), "wrote outside the registry"


# ---------------------------------------------------- P5-003 changelog read

def test_release_changelog_refuses_a_traversal_name(reg, tmp_path):
    outside = tmp_path / "outside"
    target = outside / "releases" / "1.0.0"
    target.mkdir(parents=True)
    (target / "changelog.json").write_text('{"secret": true}', encoding="utf-8")

    with pytest.raises(RevlError):
        registry.release_changelog(reg, "../../outside", "1.0.0")


def test_release_changelog_refuses_a_traversal_version(reg):
    with pytest.raises(RevlError):
        registry.release_changelog(reg, "greeter", "../../outside")


# ------------------------------------------------- P5-004 knowledge record id

def test_check_knowledge_refuses_a_traversal_record_id(reg):
    """A record `id` becomes `<id>.json` under knowledge/; it must be one safe
    segment. Validated for every record, before the anchor check and before any
    write — a non-`note` record must not smuggle a traversal id past it."""
    with pytest.raises(RevlError):
        registry.check_knowledge(V1, [{"id": "../../../pwned", "op": "metric"}])


def test_check_knowledge_refuses_a_traversal_id_on_a_note_record(reg):
    with pytest.raises(RevlError):
        registry.check_knowledge(
            V1, [{"id": "../evil", "op": "note", "anchor": {"symbol": "Greeter"}}])


# ---------------------------------------------------- P5-005 existence oracle

def test_release_facts_does_not_probe_outside_before_refusing(reg):
    """`..` resolves to the registry directory, which exists. On the vulnerable
    tree `isUpdate` leaked that existence (is_dir ran before the name was
    refused); the refusal must be computed without probing the path."""
    facts = registry.release_facts(reg, "..", V1, "1.0.0")
    assert facts["refusals"], "the traversal name is still refused"
    assert facts["isUpdate"] is False, "existence outside the registry leaked"


# ---------------------------------------------------- P5-006 existence probe

def test_unhoused_meta_skips_a_traversal_index_key(reg, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()  # exists, and carries no meta.json
    index = {"components": {"../../outside": {"description": "smuggled"}}}

    result = registry._unhoused_meta(reg, index)
    assert not any("../../outside" in line for line in result), \
        "probed a directory outside the registry via an index key"
