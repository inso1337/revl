"""issue #3508 (item 1): the ts vitest config must not re-emit its fixtures on
every run.

`backends/typescript/scripts/emit-fixtures.ts` `emitFixtures()` used to spawn
one `emit.py` per fixture (18+ spawns, ~7 s) at every vitest config load. It
now stamps the generated dir with a hash over the fixture IRs, the emitter,
the runtime, and the revl sources; a warm run whose stamp matches and whose
recorded outputs all exist spawns nothing.

Drives the real module with `node --experimental-strip-types` (node 22 runs
the erasable-syntax TS directly, no vitest install needed): cold run emits,
then a second `emitFixtures()` must leave every output's mtime untouched and
finish in well under the spawn time. On the base script the second call
respawns every fixture and rewrites every output.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backends" / "typescript"

DRIVER = """
import { emitFixtures, fixturesStamp } from %s
import { readdirSync, statSync, rmSync } from 'node:fs'
const gen = 'tests/generated'
rmSync(gen, { recursive: true, force: true })
const snap = () => Object.fromEntries(
  readdirSync(gen, { withFileTypes: true })
    .filter(e => e.isFile() && e.name.endsWith('.ts'))
    .map(e => [e.name, statSync(gen + '/' + e.name).mtimeMs]))
emitFixtures()
const after1 = snap()
const t0 = Date.now()
emitFixtures()
const dt = Date.now() - t0
const after2 = snap()
const unchanged = JSON.stringify(after1) === JSON.stringify(after2)
console.log(JSON.stringify({
  outputs: Object.keys(after1).length,
  stamp: fixturesStamp().slice(0, 10),
  secondCallMs: dt,
  outputsUnchanged: unchanged,
}))
if (!unchanged) process.exit(2)
if (dt > 2000) process.exit(3)
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_warm_ts_fixture_run_spawns_nothing(tmp_path):
    module = (BACKEND / "scripts" / "emit-fixtures.ts").resolve()
    driver = tmp_path / "driver.mjs"
    driver.write_text(DRIVER % json.dumps(str(module)), encoding="utf-8")
    result = subprocess.run(
        ["node", "--experimental-strip-types", str(driver)],
        cwd=BACKEND, capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["outputs"] >= 18, report
    assert report["outputsUnchanged"] is True, report
    assert report["secondCallMs"] < 2000, report


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_stamp_moves_when_an_input_moves(tmp_path):
    """The stamp hashes the fixture IRs and the revl sources, so a changed
    input re-emits instead of serving a stale module."""
    module = (BACKEND / "scripts" / "emit-fixtures.ts").resolve()
    driver = tmp_path / "stamp.mjs"
    driver.write_text(
        "import { fixturesStamp } from %s\n"
        "console.log(fixturesStamp())\n" % json.dumps(str(module)),
        encoding="utf-8")
    before = subprocess.run(["node", "--experimental-strip-types", str(driver)],
                            cwd=BACKEND, capture_output=True, text=True,
                            timeout=120).stdout.strip()
    fixture = BACKEND / "tests" / "fixtures" / "user_cache.ir.json"
    original = fixture.read_text(encoding="utf-8")
    try:
        fixture.write_text(original + "\n", encoding="utf-8")
        after = subprocess.run(["node", "--experimental-strip-types", str(driver)],
                               cwd=BACKEND, capture_output=True, text=True,
                               timeout=120).stdout.strip()
    finally:
        fixture.write_text(original, encoding="utf-8")
    assert before != after, "a changed fixture IR must move the stamp"
