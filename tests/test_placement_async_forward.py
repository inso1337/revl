"""Programs split over two processes, one of them on py: each value arrives as
its declared type (issues #4237, #4238), and a chained `async fn` provide awaits
the proxy's answer (roadmap item 331).

The programs and their expected answers are tests/fixtures/py_seam/*.rvl. A
`//=<tiers> <probe> => <answer>` line is a probe of component C, asked for each
pair of the tiers it names, and a `//!` line a text no output of the run holds.
The decoder's own cases are in codec.rvl there (run
by tests/test_seam_authority_hardening.py).
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = ROOT / "tests" / "fixtures" / "py_seam"
#: program, provider of P, consumer with the other components (None: one process)
RUNS = [("typed", "py", "py"), ("keys", "py", "py"), ("held", "py", "py"), ("held", "py", None),
        ("floats", "py", "py"), ("floats", "py", None),
        ("floats", "go", "py"), ("floats", "py", "go"), ("floats", "rust", "py"), ("floats", "py", "rust")]
_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str) -> None:
    found = (importlib.util.find_spec("cordis") if tier == "py"
             else shutil.which({"rust": "cargo", "go": "go"}[tier]))
    if not found:
        (pytest.fail if tier in _REQUIRED else pytest.skip)(f"the {tier} toolchain is not installed")


@pytest.mark.parametrize("program, provider, consumer", RUNS, ids=lambda part: part or "one-process")
def test_a_value_crosses_as_its_declared_type(tmp_path, program, provider, consumer):
    tiers = {"py", provider, consumer or provider}
    for tier in tiers:
        _need(tier)
    app = PROGRAMS / f"{program}.rvl"
    rows = re.findall(r"^//=(\S+) (.+?) => (.*)$", app.read_text(encoding="utf-8"), re.M)
    want = {probe: answer for on, probe, answer in rows if tiers <= set(on.split(","))}
    probes = ", ".join(f"'{probe}'" for probe in want)
    rest = [c for c in re.findall(r"^component (\w+)", app.read_text(encoding="utf-8"), re.M) if c != "P"]
    parts = (f'components = ["P"]\n[processes.cons]\nbackend = "{consumer}"\ncomponents = {rest}'
             if consumer else f'components = {["P", *rest]}')
    (tmp_path / "app.toml").write_text(
        f'[processes.prov]\nbackend = "{provider}"\n{parts}\nprobe = [{probes}]\n', encoding="utf-8")
    ran = subprocess.run(
        [sys.executable, "-m", "revl", "run", str(app), "--placement", "app.toml", "--once",
         *(["--wal", "run.wal"] if program in ("keys", "held") else [])],
        capture_output=True, text=True, timeout=600, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    text = ran.stdout + ran.stderr
    # in probe order: a rust process prints `(...)` for a probe's arguments
    got = re.findall(r"^\[\w+\] probe\s*\|\s*.+?\s*(?:\||->)\s*(?:=> )?(.*)$", text, re.M)
    assert dict(zip(want, (answer.strip("'\"") for answer in got))) == want, text[-3000:]
    logs = [log.read_text(encoding="utf-8") for log in tmp_path.glob("run.wal*")]
    for hidden in re.findall(r"^//! (.*)$", app.read_text(encoding="utf-8"), re.M):
        assert len(logs) == (3 if consumer else 2) and not [t for t in (text, *logs) if re.search(hidden, t)]
