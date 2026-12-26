"""P4-UPD-005 (#4470), extraction-OSError half: `extract_archive` surfaced
raw `OSError`s instead of the coded `UpdateError` every other refusal here
raises.

Reproduced on base: an archive path that is a directory raised
`IsADirectoryError`, a read-only staging destination and an unreadable
archive raised `PermissionError` — each escaping as a traceback where the
CLI should show a diagnostic. The extraction is now wrapped and any
`OSError` is re-raised as a `STAGE_IO` `UpdateError` naming the artifact,
the destination and the underlying error, with a repair hint.

The provenance type-check half of P4-UPD-005 landed separately (PR #4731).
"""

import io
import os
import tarfile

import pytest

from revl.update.errors import UpdateError
from revl.update.fetch import extract_archive

ROOT_IGNORES_PERMISSION_BITS = hasattr(os, "geteuid") and os.geteuid() == 0


def _make_tar(path) -> None:
    with tarfile.open(path, "w:gz") as tar:
        data = b"payload"
        info = tarfile.TarInfo("app.rvl")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))


def test_an_archive_path_that_is_a_directory_is_a_coded_refusal(tmp_path):
    with pytest.raises(UpdateError) as raised:
        extract_archive(tmp_path, tmp_path / "out")
    assert raised.value.code == "STAGE_IO"
    assert "could not be staged" in str(raised.value)


@pytest.mark.skipif(ROOT_IGNORES_PERMISSION_BITS,
                    reason="root ignores permission bits")
def test_an_unwritable_destination_is_a_coded_refusal(tmp_path):
    archive = tmp_path / "rel.tar.gz"
    _make_tar(archive)
    read_only = tmp_path / "ro"
    read_only.mkdir()
    os.chmod(read_only, 0o555)
    try:
        with pytest.raises(UpdateError) as raised:
            extract_archive(archive, read_only / "out")
        assert raised.value.code == "STAGE_IO"
    finally:
        os.chmod(read_only, 0o755)


@pytest.mark.skipif(ROOT_IGNORES_PERMISSION_BITS,
                    reason="root ignores permission bits")
def test_an_unreadable_archive_is_a_coded_refusal(tmp_path):
    archive = tmp_path / "noread.tar.gz"
    _make_tar(archive)
    os.chmod(archive, 0o000)
    try:
        with pytest.raises(UpdateError) as raised:
            extract_archive(archive, tmp_path / "out")
        assert raised.value.code == "STAGE_IO"
    finally:
        os.chmod(archive, 0o644)


def test_a_valid_tar_still_extracts(tmp_path):
    """Control: the healthy path is unchanged."""
    archive = tmp_path / "rel.tar.gz"
    _make_tar(archive)
    count = extract_archive(archive, tmp_path / "out")
    assert count == 1
    assert (tmp_path / "out" / "app.rvl").read_bytes() == b"payload"


def test_an_unknown_format_still_refuses_with_its_own_code(tmp_path):
    """Control: the format refusal is not swallowed by the OSError wrap."""
    archive = tmp_path / "rel.bin"
    archive.write_bytes(b"not an archive")
    with pytest.raises(UpdateError) as raised:
        extract_archive(archive, tmp_path / "out")
    assert raised.value.code == "STAGE_ARCHIVE_FORMAT"


def test_an_entry_that_could_escape_still_refuses_with_its_own_code(tmp_path):
    """Control: the coded refusals raised inside the extractors pass through
    the wrap untouched (UpdateError is not an OSError)."""
    archive = tmp_path / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("../escape.rvl")
        data = b"payload"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(UpdateError) as raised:
        extract_archive(archive, tmp_path / "out")
    assert raised.value.code == "STAGE_ARCHIVE_PATH"
