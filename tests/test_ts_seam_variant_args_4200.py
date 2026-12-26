"""A value crosses a seam to or from a ts component as its declared type (issues
#4200, #4207, #4208).

WHAT WAS WRONG. `bridge.ts` took the wire form of a value from its JS shape. A
variant argument was sent as this tier's own `{kind, value}` object (#4200), a
reply record with those two fields as a variant (#4208), a `Map` as `{}`, a
`Float` that is not finite as `null` and `-0.0` as `0` (#4207).

WHAT HAPPENS NOW. One coder, `encodeAs` and `decodeAs`, goes by the declared type
for arguments and replies on both sides, and refuses what does not fit by a text
that names the parameter. The codec is pinned in
backends/typescript/tests/seam_variant.test.ts; the programs here
(tests/fixtures/ts_seam) are real placements, two processes and a UDS seam. A
`//=<tiers> <probe> => <answer>` line of a program is a probe of its component C;
it runs for each pair of tiers it lists, for py to py only if it lists no ts. With
`REVL_REQUIRE_TIERS` naming a tier, a missing runtime FAILS instead of skipping.

NOT HERE, because the provider fails for a py consumer too, which has always
sent the documented form: a java provider (its real runner does not decode a
variant argument, its stub runner cannot compile a variant `match`), and on go a
variant inside a record, an `Opt` of a variant and a `Result`.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = sorted((ROOT / "tests" / "fixtures" / "ts_seam").glob("*.rvl"))
#: provider, consumer
PAIRS = [("py", "ts"), ("ts", "ts"), ("rust", "ts"), ("go", "ts"), ("ts", "py"), ("ts", "rust"),
         ("ts", "go"), ("py", "py")]


def _rows(program: Path, *tiers: str) -> dict[str, str]:
    rows = re.findall(r"^//=(\S+) (.+?) => (.*)$", program.read_text(encoding="utf-8"), re.M)
    return {p: v for on, p, v in rows if set(tiers) <= set(on.split(","))
            and ("ts" in tiers or "ts" not in on)}


_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str, reason: str | None) -> None:
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _need_tier(tier: str) -> None:
    reason = None
    if shutil.which("node") is None:
        reason = "node is not on PATH"
    elif not (ROOT / "backends" / "typescript" / "node_modules" / "cordis").is_dir():
        reason = "cordis-ts is not installed (cd backends/typescript && npm ci)"
    _need("ts", reason)
    if tier == "py":
        _need("py", None if importlib.util.find_spec("cordis") is not None
              else "the cordis-py runtime is not installed (sh backends/python/setup.sh)")
    if tier in ("rust", "go"):
        tool = {"rust": "cargo", "go": "go"}[tier]
        _need(tier, None if shutil.which(tool) else f"{tool} is not on PATH")


def _run(tmp_path: Path, app: Path, provider: str, consumer: str,
         probes) -> tuple[dict[str, str], str]:
    shutil.copy(app, tmp_path / "app.rvl")
    listed = ", ".join(f'"{p}"' for p in probes)
    (tmp_path / "app.toml").write_text(
        f'[processes.prov]\nbackend = "{provider}"\ncomponents = ["P"]\n\n'
        f'[processes.cons]\nbackend = "{consumer}"\ncomponents = ["C"]\n'
        f"probe = [{listed}]\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "run", "app.rvl", "--placement", "app.toml",
         "--once"], capture_output=True, text=True, timeout=600, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    text = proc.stdout + proc.stderr
    # in probe order: a rust process prints `(...)` for a probe's arguments
    answers = re.findall(r"^\[\w+\] probe\s*\|\s*.+?\s*(?:\||->)\s*(?:=> )?(.*)$", text, re.M)
    out = dict(zip(probes, (a.strip("'\"") for a in answers)))
    return out, text


@pytest.mark.parametrize("program, provider, consumer", [
    pytest.param(app, *pair, id=f"{app.stem}-{pair[0]}-to-{pair[1]}")
    for app in PROGRAMS for pair in PAIRS if _rows(app, *pair)])
def test_a_value_crosses_as_its_declared_type(tmp_path, program, provider, consumer):
    for tier in (provider, consumer):
        _need_tier(tier)
    want = _rows(program, provider, consumer)
    out, text = _run(tmp_path, program, provider, consumer, want)
    for probe, answer in want.items():  # a refusal is `ERROR <its class>: <text>`
        if answer.startswith("ERROR "):
            assert out[probe].startswith("ERROR ") and out[probe].endswith(": " + answer[6:]), out[probe]
            want[probe] = out[probe]
    assert out == want, text[-3000:]
    assert "odd" not in "".join(out.values()), out
