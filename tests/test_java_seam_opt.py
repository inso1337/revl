"""A value crosses a seam into and out of the java tier (issues #1627, #4249).

The java tier's `Opt` is `java.util.Optional`, its records and variants are
classes. Both java runners read an argument or a reply by its declared type and
write one with the same codec (`SeamCodec`, backends/java/placement/Estop.java).
These run real placements, two processes and a UDS seam, between a java process
and cordis-py. With `REVL_REQUIRE_TIERS` naming py and java, a missing runtime
FAILS instead of skipping.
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

SCENARIOS = ROOT / "backends" / "java" / "scenarios"

#: probe -> the answer, whichever tier answers it
EXPECTED = {
    'ops.look("a")': "some:A",
    'ops.look("z")': "none",
    'ops.lookbox("a")': "A",
    'ops.lookbox("z")': "none",
    'ops.looklist("a")': "A",
    'ops.looklist("z")': "none",
    'ops.sendnone("z")': "none",
    'ops.sendsome("b")': "b",
    'ops.sendbox("z")': "none",
    'ops.sendboxsome("b")': "b",
    'ops.sendlist("z")': "none",
    'ops.sendlistsome("b")': "b",
}

_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str, reason: str | None) -> None:
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _need_tiers(classes: str | None) -> None:
    if classes is None:
        pytest.skip("needs real cordis4j classes (REVL_CORDIS4J_CLASSES) and a JDK 21 or newer")
    java = shutil.which("javac")
    if java is not None and subprocess.run(
            ["javac", "-version"], capture_output=True).returncode != 0:
        java = None
    _need("java", None if java else "no working JDK (javac) on PATH")
    _need("py", None if importlib.util.find_spec("cordis") is not None
          else "the cordis-py runtime is not installed (sh backends/python/setup.sh)")


def _probes(tmp_path: Path, provider: str, consumer: str, app: str = "seam_opt.rvl",
            exprs=tuple(EXPECTED), classes: str = "") -> dict[str, str]:
    probes = ", ".join("'" + p + "'" for p in exprs)
    (tmp_path / "app.toml").write_text(
        f'[processes.prov]\nbackend = "{provider}"\ncomponents = ["P"]\n\n'
        f'[processes.cons]\nbackend = "{consumer}"\ncomponents = ["C"]\n'
        f"probe = [{probes}]\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "run", str(SCENARIOS / app), "--placement", "app.toml",
         "--once"], capture_output=True, text=True, timeout=900, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "REVL_CORDIS4J_CLASSES": classes})
    assert ("real cordis4j" in proc.stdout) == bool(classes), proc.stdout
    out = {}
    for line in (proc.stdout + proc.stderr).splitlines():
        m = re.match(r"^\[\w+\] probe\s*\|\s*(.+?)\s*\|\s*(.*)$", line)
        if m:
            value = m.group(2)
            out[m.group(1)] = (value[3:] if value.startswith("=> ") else value).strip("'\"")
    assert out, (proc.stdout + proc.stderr)[-3000:]
    return out


#: The runtimes a java process runs on: the stub, and real cordis4j where its
#: classes are (None skips; no CI job has both them and cordis-py).
RUNTIMES = pytest.mark.parametrize(
    "classes", ["", os.environ.get("REVL_CORDIS4J_CLASSES") or None], ids=["stub", "real"])
PAIRS = pytest.mark.parametrize("provider, consumer", [("py", "java"), ("java", "py")],
                                ids=["py-serves-java", "java-serves-py"])


@RUNTIMES
@PAIRS
def test_an_opt_crosses_the_java_seam_in_every_position(tmp_path, provider, consumer, classes):
    _need_tiers(classes)
    assert _probes(tmp_path, provider, consumer, classes=classes) == EXPECTED


@RUNTIMES
@PAIRS
def test_every_value_shape_crosses_the_java_seam(tmp_path, provider, consumer, classes):
    """`seam_values.rvl`: each probe is true when argument and reply both arrive."""
    _need_tiers(classes)
    ops = ("rec nested variants opt recs varis opts table results pair tree limits floats secret"
           " send_bytes take_bytes").split()
    got = _probes(tmp_path, provider, consumer, "seam_values.rvl", [f"ops.{o}(3)" for o in ops], classes)
    refused = [got.pop("ops.send_bytes(3)"), got.pop("ops.take_bytes(3)")]
    assert all(v.lower() == "true" for v in got.values()) and len(got) == len(ops) - 2, got
    assert all("a `Bytes` value has no wire form" in v for v in refused), refused
