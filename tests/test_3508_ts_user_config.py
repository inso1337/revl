"""Issue #3508 item 1: `revl test --backend ts` runs vitest with the user
config, so a call no longer pays for the compiler suite's fixture emission.

backends/typescript/vitest.config.ts emits every fixture module (one emit.py
spawn each) while vitest loads it. That is the compiler's own `npm test`
setup; the one generated module `run_ts` hands vitest needs none of it. The
runner now passes `--config vitest.user.config.ts`, which shares the timeout
settings (vitest.shared.ts) and emits nothing.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import revl.test as T  # noqa: E402
from revl.compiler import compile_files  # noqa: E402

TS = ROOT / "backends" / "typescript"
USER_CONFIG = TS / "vitest.user.config.ts"
GENERATED = TS / "tests" / "generated"

SOURCE = """\
fn add(a: Int, b: Int) -> Int {
  return a + b
}

test "add sums" {
  assert add(1, 2) == 3
}
"""


def _ir(tmp_path):
    main = tmp_path / "one_test.rvl"
    main.write_text(SOURCE, encoding="utf-8")
    return compile_files([str(main)])


def test_run_ts_hands_vitest_the_user_config(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def fake(argv, cwd, timeout, env=None):
        seen.append(list(argv))
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(T, "vitest_command", lambda: ["vitest"])
    monkeypatch.setattr(T, "_ts_foreground", fake)
    T._RAW_RUNNERS["ts"](_ir(tmp_path))
    vitest_calls = [a for a in seen if a[:2] == ["vitest", "run"]]
    assert vitest_calls, seen
    argv = vitest_calls[0]
    assert "--config" in argv, argv
    assert argv[argv.index("--config") + 1] == str(USER_CONFIG), argv
    assert argv[-1].endswith(f"revl_test_{os.getpid()}.test.ts"), argv


def test_user_config_emits_no_fixtures_and_collects_the_generated_module():
    text = USER_CONFIG.read_text(encoding="utf-8")
    assert "emitFixtures" not in text
    imports = [ln for ln in text.splitlines() if ln.startswith("import ")]
    assert not [ln for ln in imports if "vitest.config" in ln], (
        "importing the compiler suite's config would run its emission")
    assert "tests/generated/revl_test_*.test.ts" in text


needs_vitest = pytest.mark.skipif(
    T.vitest_command() is None or shutil.which("node") is None,
    reason="vitest not installed in backends/typescript, or no node")


@needs_vitest
def test_a_ts_run_rewrites_no_fixture_module(tmp_path):
    """End to end: the run passes, and no file under tests/generated/ other
    than the runner's own module was written."""
    before = {p: p.stat().st_mtime_ns for p in GENERATED.glob("*") if p.is_file()}
    verdict, detail = T._RAW_RUNNERS["ts"](_ir(tmp_path))
    assert verdict == "pass", detail
    touched = sorted(p.name for p, m in before.items()
                     if p.exists() and p.stat().st_mtime_ns != m)
    assert touched == [], f"fixture modules rewritten by a user run: {touched}"
    after = {p for p in GENERATED.glob("*") if p.is_file()}
    assert after == set(before), (
        f"files added or removed by a user run: {sorted(p.name for p in after ^ set(before))}")
