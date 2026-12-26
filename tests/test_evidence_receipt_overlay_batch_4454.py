"""Issue #4454 (PERF-95): the receipt's head overlay reads git in a constant
number of subprocesses, not two per overlaid path.

Before, `_overlay_paths` probed each candidate with `git cat-file -e` and
`_overlay` read each with `git show` — 2N+1 git subprocesses for N overlaid
paths, on a path the root suite exercises in every CI run. Now existence is
one `git ls-tree` over all the candidates and the reads are one
`git archive <head> -- <paths...>` streamed into the same extraction
`_export` uses: three git calls whatever N is.

The test builds a throwaway repository with five changed test files, one
deleted test file and one changed implementation file, counts the git
subprocesses the overlay makes, and pins that the overlaid bytes are exactly
head's and that the refusal/skip semantics are unchanged.
"""

import subprocess
from pathlib import Path

import pytest

from _load_by_path import load_by_path

ROOT = Path(__file__).resolve().parents[1]
receipt = load_by_path(
    "revl_evidence_receipt", ROOT / "tools" / "evidence_receipt.py")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True).stdout


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Evidence Test",
         "-c", "user.email=evidence@example.invalid",
         "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Base and head commits: five changed test files, one deleted test file,
    one changed implementation file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    base_files = {"calc.py": "VALUE = 1\n"}
    for i in range(5):
        base_files[f"tests/test_file_{i}.py"] = f"VALUE_{i} = 1\n"
    base_files["tests/test_deleted.py"] = "VALUE = 1\n"
    base = _commit(repo, base_files, "base")
    (repo / "tests" / "test_deleted.py").unlink()  # actually delete it
    head_files = {"calc.py": "VALUE = 2\n"}
    for i in range(5):
        head_files[f"tests/test_file_{i}.py"] = f"VALUE_{i} = 2\n"
    head = _commit(repo, head_files, "head")  # tests/test_deleted.py removed
    return repo, base, head


def _count_git_calls(monkeypatch) -> list:
    """Count git subprocesses the tool makes from now on."""
    calls = []
    real_run = subprocess.run

    def counting(args, **kwargs):
        if isinstance(args, (list, tuple)) and args and args[0] == "git":
            calls.append(" ".join(str(a) for a in args[1:3]))
        return real_run(args, **kwargs)

    monkeypatch.setattr(receipt.subprocess, "run", counting)
    return calls


def test_overlay_uses_a_constant_number_of_git_calls(monkeypatch, tmp_path):
    repo, base, head = _repo(tmp_path)
    calls = _count_git_calls(monkeypatch)
    paths = receipt._overlay_paths(
        repo, base, head, ["tests/test_file_0.py"], [])
    dest = tmp_path / "export"
    dest.mkdir()
    receipt._overlay(repo, head, dest, paths)
    # head: diff + ls-tree + archive = 3 git calls for any N;
    # base: 1 diff + 6 probes + 5 shows = 12 for this repository
    assert len(calls) <= 3, f"overlay made {len(calls)} git calls: {calls}"
    # the deleted test is skipped, the implementation file is not overlaid
    assert "tests/test_deleted.py" not in paths
    assert "calc.py" not in paths
    assert len(paths) == 5
    # and the overlaid bytes are exactly head's
    for i in range(5):
        assert (dest / f"tests/test_file_{i}.py").read_text(
            encoding="utf-8") == f"VALUE_{i} = 2\n"


def test_explicit_missing_path_is_still_refused(tmp_path):
    """Anchor: a node or --overlay path absent from head is still a refusal
    naming the commit-before-asking rule, not a silent skip."""
    repo, base, head = _repo(tmp_path)
    with pytest.raises(receipt.Refused):
        receipt._overlay_paths(repo, base, head, ["tests/test_absent.py"], [])


def test_deleted_test_is_skipped_not_refused(tmp_path):
    """Anchor: a test the change deleted has no head content to overlay and
    is skipped, while the changed tests are all present."""
    repo, base, head = _repo(tmp_path)
    paths = receipt._overlay_paths(repo, base, head, [], [])
    assert "tests/test_deleted.py" not in paths
    assert len(paths) == 5
