"""P4-UPD-005 (#4470), provenance type-check half: a corrupted staging
provenance crashed with a raw AttributeError instead of a clean outcome.

Two sites in `src/revl/update/fetch.py` read `provenance["artifact"]`
assuming it is an object:

- `_staged` did `provenance.get("artifact") or {}`, which tolerates a
  missing or null artifact but crashes on any other non-object (a string, a
  list) — and `find_staged` catches only `UpdateError`, so one corrupted
  `provenance.json` took down the whole staged-release listing.
- `stage_release`'s reuse check did `existing.get("artifact", {}).get(
  "sha256")`, which crashes on a null artifact (the default `{}` applies
  only when the key is absent).

Both now type-check the value the way `_staged` already type-checks
`signature`: a non-object artifact reads as empty. That is fail-closed
everywhere it matters — an empty digest never equals a manifest's sha256,
so the MCP apply path skips the staging, and `staged_artifact_intact`
compares hashes, so an empty digest is never intact.

The extraction-OSError half of P4-UPD-005 (raw `OSError` from
`extract_archive` instead of an `UpdateError`) is not addressed here.
"""

import json

import pytest

from _update_feed_fixture import pin_test_key, serve_feed
from revl.update.fetch import find_staged, stage_release
from revl.update.feed import resolve_release


@pytest.fixture(autouse=True)
def _pin_fixture_release_key(monkeypatch):
    pin_test_key(monkeypatch)


def _write_provenance(directory, mutate) -> None:
    path = directory / "provenance.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    mutate(document)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def test_find_staged_survives_a_non_object_artifact(tmp_path):
    """The finding's crash: one corrupted provenance used to take down the
    whole listing with a raw AttributeError."""
    feed = serve_feed()
    try:
        release = resolve_release("owner/app", api_base_override=feed.base_url)
        staged = stage_release(release, home_dir=tmp_path)
    finally:
        feed.close()
    _write_provenance(staged.directory,
                      lambda doc: doc.__setitem__("artifact", "not-an-object"))
    found = find_staged(tmp_path, project="app")
    assert [entry.version for entry in found] == ["1.2.0"]
    assert found[0].digest == ""
    assert found[0].artifact_name == ""


def test_restaging_over_a_null_artifact_provenance_recovers(tmp_path):
    """The reuse-check crash: a null artifact crashed `stage_release`'s
    reuse comparison (`None.get`) even though `_staged` tolerated it."""
    feed = serve_feed()
    try:
        release = resolve_release("owner/app", api_base_override=feed.base_url)
        first = stage_release(release, home_dir=tmp_path)
        _write_provenance(first.directory,
                          lambda doc: doc.__setitem__("artifact", None))
        second = stage_release(release, home_dir=tmp_path)
    finally:
        feed.close()
    assert second.directory == first.directory
    assert second.digest == first.digest
    assert second.artifact_name == first.artifact_name


def test_restaging_over_a_non_object_artifact_provenance_recovers(tmp_path):
    feed = serve_feed()
    try:
        release = resolve_release("owner/app", api_base_override=feed.base_url)
        first = stage_release(release, home_dir=tmp_path)
        _write_provenance(first.directory,
                          lambda doc: doc.__setitem__("artifact", ["x"]))
        second = stage_release(release, home_dir=tmp_path)
    finally:
        feed.close()
    assert second.directory == first.directory
    assert second.digest and second.artifact_name


def test_find_staged_still_skips_an_unreadable_provenance(tmp_path):
    """Control: a provenance that is not valid JSON was already skipped via
    UpdateError; that behavior is unchanged."""
    feed = serve_feed()
    try:
        release = resolve_release("owner/app", api_base_override=feed.base_url)
        staged = stage_release(release, home_dir=tmp_path)
    finally:
        feed.close()
    (staged.directory / "provenance.json").write_text("{not json",
                                                       encoding="utf-8")
    assert find_staged(tmp_path, project="app") == []


def test_a_well_formed_provenance_still_lists_its_digest(tmp_path):
    """Control: the healthy path is byte-identical to base."""
    feed = serve_feed()
    try:
        release = resolve_release("owner/app", api_base_override=feed.base_url)
        staged = stage_release(release, home_dir=tmp_path)
    finally:
        feed.close()
    found = find_staged(tmp_path, project="app")
    assert [entry.digest for entry in found] == [staged.digest]
    assert found[0].artifact_name == staged.artifact_name


def test_restaging_a_healthy_staging_still_reuses_the_directory(tmp_path):
    """Control: the reuse path itself is unchanged for intact stagings."""
    feed = serve_feed()
    try:
        release = resolve_release("owner/app", api_base_override=feed.base_url)
        first = stage_release(release, home_dir=tmp_path)
        second = stage_release(release, home_dir=tmp_path)
    finally:
        feed.close()
    assert first.directory == second.directory
    assert len(list((tmp_path / "staged").iterdir())) == 1
