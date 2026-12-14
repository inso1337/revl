"""Issue #3961: `revl run --backend <tier>` is one command on any tier.

The contract, pinned per tier on every interpreter (runtime present or not):

* `revl run <prog> --backend <tier>` either EXECUTES the program — boots the
  composition, tears down LIFO, proves no residue, exit 0 — or REFUSES with a
  clear per-tier message naming the tier's runtime and what is missing
  (missing toolchain/runtime: exit 3; a program the tier cannot express: an
  emit-time refusal naming the tier);
* the flat `not wired yet` / exit-2 refusal is gone for every tier.

The tier-by-tier boot tests live in test_run_ts.py / test_run_rust.py /
test_run_java.py / test_run_wasm.py / test_run_go.py and test_run.py; this
file is the issue-level guard over the whole table. The program uses no host
builtins, so every tier can express it and a nonzero exit always means the
runtime was missing — never a program the tier silently dropped.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.run import RUNNABLE_BACKENDS  # noqa: E402

# A provider-only composition with no host builtins: expressible on every
# tier, so a refusal can only ever name a missing runtime.
HELLO = """\
service Greeter {
  fn hello(name: Str) -> Str
}

component GreetSvc provides greeter: Greeter {
  provide greeter {
    fn hello(name) = "hello, " + name
  }
}
"""

# tier -> the token a per-tier refusal must carry to name that tier's runtime
# (the cordis-py/-ts/-rs/-wasm runtime, cordis4j, or stc-go).
_TIER_RUNTIME_TOKEN = {
    "py": "cordis-py",
    "ts": "cordis-ts",
    "rust": "cordis-rs",
    "java": "cordis4j",
    "wasm": "cordis-wasm",
    "go": "stc-go",
}


def _run_cli(args, input_text: str = "") -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", *args],
        capture_output=True, text=True, input=input_text, env=env,
        check=False)


@pytest.mark.parametrize("backend", RUNNABLE_BACKENDS)
def test_run_executes_or_refuses_with_a_per_tier_message(tmp_path, backend):
    """One command on any tier: boot (exit 0) or a refusal that names the
    tier's runtime and what is missing — never the flat not-wired exit 2."""
    assert backend in _TIER_RUNTIME_TOKEN, backend
    prog = tmp_path / "hello.rvl"
    prog.write_text(HELLO, encoding="utf-8")
    result = _run_cli([str(prog), "--backend", backend, "--once"])
    err = result.stderr
    assert result.returncode != 2, (backend, result.stdout, err)
    assert "not wired" not in err, (backend, err)
    if result.returncode == 0:
        # executed: the composition booted on this tier
        assert "UP" in result.stdout or "== load composition" in result.stdout, (
            backend, result.stdout)
        return
    # refused: the message names the tier's runtime and what is missing
    token = _TIER_RUNTIME_TOKEN[backend]
    assert token in err, (backend, token, err)
    assert ("not available" in err or "not installed" in err
            or "could not emit" in err), (backend, err)
