"""issue #4451: the independent read-only checks run as one concurrent batch.

`step` in tools/pre_merge.sh ran every check in the foreground, so the local
gate's wall time was the sum of the step durations. `par_begin`..`par_end`
batch them: inside a batch `step` backgrounds its command (exit code and
output recorded per step) and `par_end` waits, then replays each step through
`step` itself via `replay_step`, in submission order — so the verdict lines,
the SKIP_RC mapping and the ran/skipped/fail counts are the serial path's own
code, and the batch costs the slowest step, not the sum.

Each case slices the real machinery out of tools/pre_merge.sh and runs it
under sh, the way tests/test_pre_merge_skip_is_not_ok_2209.py pins `step`.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "pre_merge.sh"

if sys.platform == "win32":  # the gate is a POSIX shell script
    pytest.skip("tools/pre_merge.sh runs under sh", allow_module_level=True)


def _slice(start: str, end: str) -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    assert start in text, f"marker {start!r} is gone from tools/pre_merge.sh"
    body = text[text.index(start):]
    assert end in body, f"marker {end!r} is gone from tools/pre_merge.sh"
    return body[:body.index(end) + len(end)]


def _machinery() -> str:
    """The counter init plus `step`, `par_begin`, `replay_step`, `par_end`,
    `skip_on` and `skip` — the same region #2209's pin slices."""
    return _slice("\nfail=0\n", '\n# note "<label>"')


def _run(body: str, cwd: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    script = "RUN_ALL=1\nPLAN=0\n" + _machinery() + "\n" + body
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                          timeout=timeout, check=False, cwd=cwd)


def _q(path: Path) -> str:
    """Shell-quote a path for embedding in a generated script."""
    return "'" + str(path).replace("'", "'\\''") + "'"


# --- the wiring: which steps the batch wraps ---------------------------------


def _batch_region() -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    start = re.search(r"^par_begin$", text, re.M)
    end = re.search(r"^par_end$", text, re.M)
    assert start and end, "tools/pre_merge.sh has no par_begin/par_end batch"
    assert start.start() < end.start(), "par_end comes before par_begin"
    return text[start.end():end.start()]


def test_the_batch_wraps_the_read_only_checks():
    region = _batch_region()
    for label in ('step "goldens', 'step "host-line ratchet"',
                  'step "conformance matrix', 'step "self-host emit ledger',
                  'step "docs drift', 'step "vision claims', 'step "claims',
                  'step "ruff check', 'step "vocabulary mirrors',
                  'step "census artifact'):
        assert label in region, f"{label} is outside the par_begin..par_end batch"


def test_the_steps_that_write_in_the_tree_stay_outside_the_batch():
    """The site-wheel check builds in a .wheelcheck dir inside the tree and
    the formal gate runs a lake build; a concurrent whole-tree scanner (ruff,
    the vocabulary mirrors) must never see their scratch files."""
    region = _batch_region()
    assert "site wheel deploy contract" not in region
    assert "formal     (lake build" not in region
    text = SCRIPT.read_text(encoding="utf-8")
    tail = text[text.index("\npar_end\n"):]
    assert 'step "site wheel deploy contract"' in tail
    assert 'step "formal     (lake build + axioms gate)"' in tail


# --- the behavior ------------------------------------------------------------


def test_the_batch_runs_steps_concurrently(tmp_path):
    """A rendezvous, not a stopwatch: the waiter exits non-zero (loudly) unless
    the signaler's file appears while it is still waiting, which cannot happen
    when the two steps run one after another. `step` shows a command's output
    only on failure, so the proof rides on the verdict, not on printed text."""
    go = tmp_path / "go"
    body = (
        "par_begin\n"
        "step \"waiter\" sh -c 'i=0; while [ ! -f \"$1\" ] && [ $i -lt 200 ]; "
        "do sleep 0.05; i=$((i + 1)); done; "
        "[ -f \"$1\" ] || { echo TIMED-OUT; exit 1; }' sh " + _q(go) + "\n"
        "step \"signaler\" sh -c 'sleep 0.3; touch \"$1\"' sh " + _q(go) + "\n"
        "par_end\n"
        'echo "ran=$ran skipped=$skipped fail=$fail"\n'
    )
    out = _run(body, timeout=30)
    assert re.search(r"  waiter\s+ok$", out.stdout, re.M), out.stdout + out.stderr
    assert "TIMED-OUT" not in out.stdout, out.stdout + out.stderr
    assert "ran=2 skipped=0 fail=0" in out.stdout, out.stdout + out.stderr


def test_the_batch_costs_the_slowest_step_not_the_sum(tmp_path):
    body = (
        "par_begin\n"
        "step \"slow-a\" sleep 1.2\n"
        "step \"slow-b\" sleep 1.2\n"
        "par_end\n"
        'echo "ran=$ran skipped=$skipped fail=$fail"\n'
    )
    started = time.monotonic()
    out = _run(body, timeout=30)
    elapsed = time.monotonic() - started
    assert out.returncode == 0, out.stdout + out.stderr
    assert "ran=2 skipped=0 fail=0" in out.stdout, out.stdout + out.stderr
    assert elapsed < 2.2, (
        f"two 1.2s steps took {elapsed:.1f}s: the batch ran them serially")


def test_the_batch_preserves_verdicts_order_and_counts(tmp_path):
    body = (
        "par_begin\n"
        "step \"good\" sh -c 'echo hello; exit 0'\n"
        "step \"bad\" sh -c 'echo boom-one; echo boom-two; exit 1'\n"
        "step \"absent\" sh -c 'echo \"SKIP nothing checked\"; exit 77'\n"
        "par_end\n"
        'echo "ran=$ran skipped=$skipped fail=$fail"\n'
    )
    out = _run(body)
    lines = out.stdout.splitlines()
    verdicts = [ln for ln in lines if re.match(r"  (good|bad|absent)", ln)]
    assert [ln.split()[0] for ln in verdicts] == ["good", "bad", "absent"], out.stdout
    assert verdicts[0].endswith("ok"), out.stdout
    assert verdicts[1].endswith("FAILED"), out.stdout
    assert "SKIPPED (a tool is missing; see the SKIP lines)" in verdicts[2], out.stdout
    assert "      boom-one" in out.stdout and "      boom-two" in out.stdout, out.stdout
    assert "      SKIP nothing checked" in out.stdout, out.stdout
    assert "ran=2 skipped=1 fail=1" in out.stdout, out.stdout + out.stderr
    assert out.returncode == 0  # the counters are the gate's, not the shell's


def test_a_batched_step_that_leaves_no_result_is_loud(tmp_path):
    """A record that is gone by replay time must not read as ok: the reaper
    deletes the victim's record after the victim wrote it, before par_end."""
    body = (
        "par_begin\n"
        "step \"victim\" sleep 0.2\n"
        "step \"reaper\" sh -c 'sleep 0.5; rm -f \"$1\"' sh \"$PAR_DIR/1.rc\"\n"
        "par_end\n"
        'echo "ran=$ran skipped=$skipped fail=$fail"\n'
    )
    out = _run(body)
    assert "FAILED (left no result file)" in out.stdout, out.stdout + out.stderr
    assert re.search(r"  reaper\s+ok$", out.stdout, re.M), out.stdout + out.stderr
    assert "ran=2 skipped=0 fail=1" in out.stdout, out.stdout + out.stderr


def test_outside_a_batch_step_is_the_serial_path(tmp_path):
    marker = tmp_path / "ran"
    body = (
        f"step \"solo\" sh -c 'touch {_q(marker)}'\n"
        'echo "ran=$ran skipped=$skipped fail=$fail"\n'
    )
    out = _run(body)
    assert marker.exists(), "the serial step did not run"
    assert re.search(r"  solo\s+ok", out.stdout), out.stdout
    assert "ran=1 skipped=0 fail=0" in out.stdout, out.stdout + out.stderr


def test_plan_mode_inside_a_batch_runs_nothing(tmp_path):
    marker = tmp_path / "ran"
    body = (
        "PLAN=1\n"
        "par_begin\n"
        f"step \"planned\" sh -c 'touch {_q(marker)}'\n"
        "par_end\n"
        'echo "planned=$planned ran=$ran"\n'
    )
    out = _run(body)
    assert not marker.exists(), "a --plan batch executed a step"
    assert "would run:" in out.stdout, out.stdout
    assert "planned=1 ran=0" in out.stdout, out.stdout + out.stderr
