"""Issue #4470, finding P4-UPD-004: drive-relative archive entries escape staging.

`_member_name` refused a drive-absolute entry (`C:/x`, tail begins with a
separator) but accepted a drive-RELATIVE one (`C:x`), which a Windows host
resolves against the process's current directory on that drive — escaping the
staging directory. The fix refuses any single-letter drive head whatever
follows the colon.

These tests drive the public `extract_archive` with a real archive. On the base
commit a drive-relative entry is accepted (no `UpdateError`), so the refusal
tests fail (RED); with the fix they pass (GREEN). Legitimate names are controls
that pass on both.
"""

from __future__ import annotations

import io
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.update.errors import UpdateError  # noqa: E402
from revl.update.fetch import extract_archive  # noqa: E402


def _tar_with(name: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(b"payload")
        tar.addfile(info, io.BytesIO(b"payload"))
    return buffer.getvalue()


# Drive-RELATIVE paths: `<letter>:<tail>` where the tail does not begin with a
# separator. A Windows host resolves these against the drive's current
# directory, so they climb out of staging just like the absolute form.
DRIVE_RELATIVE = ["C:escape.rvl", "C:", "z:foo", "D:lib.rvl", "q:x/y.rvl"]


@pytest.mark.parametrize("name", DRIVE_RELATIVE)
def test_a_drive_relative_archive_entry_is_refused(tmp_path, name):
    archive = tmp_path / "evil.tar.gz"
    archive.write_bytes(_tar_with(name))
    with pytest.raises(UpdateError) as raised:
        extract_archive(archive, tmp_path / "out")
    assert raised.value.code == "STAGE_ARCHIVE_PATH"


@pytest.mark.parametrize("name", ["C:/escape.rvl", "C:\\escape.rvl"])
def test_a_drive_absolute_archive_entry_is_still_refused(tmp_path, name):
    archive = tmp_path / "evil.tar.gz"
    archive.write_bytes(_tar_with(name))
    with pytest.raises(UpdateError) as raised:
        extract_archive(archive, tmp_path / "out")
    assert raised.value.code == "STAGE_ARCHIVE_PATH"


@pytest.mark.parametrize("name", ["safe.rvl", "dir/file.rvl", "my:file.rvl",
                                  "ab:cd.rvl", "1:x.rvl"])
def test_a_legitimate_archive_entry_still_extracts(tmp_path, name):
    archive = tmp_path / "ok.tar.gz"
    archive.write_bytes(_tar_with(name))
    count = extract_archive(archive, tmp_path / "out")
    assert count == 1
    assert (tmp_path / "out" / name).read_bytes() == b"payload"
