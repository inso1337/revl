"""Issue #4446 (PERF-89): `revl-lsp --version` must not construct the server.

The flag used to build a full `LspServer` to answer `revl/gateVersion` ; which
resolves the analysis interpreter (extracting a bundled runtime archive on
first use) and round-trips the reference worker, spawning it when none is
running ; just to print a version. It now answers from the static surface
(`server::gate_version_static`): the server and gate-api constants plus the
native gate's own pin, with no engine constructed. The engine-dependent
fields (`language`, `embedding`, `runtime`) stay available over the
`revl/gateVersion` RPC once real analysis is running; the third test holds
that surface, differentially against the reference worker asked directly.

The tests drive the real binary, built with cargo behind the same toolchain
gate as tests/test_gate_crate_admit.py: a skip is not a pass, and a green
always means a real binary was built and really ran.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.run_rust import rust_runtime_reason  # noqa: E402

_RUST_REASON = rust_runtime_reason()
pytestmark = pytest.mark.skipif(
    _RUST_REASON is not None,
    reason=f"needs a rust toolchain to build revl-lsp: {_RUST_REASON}")

CRATE = ROOT / "crates" / "revl-lsp"
WORKER = CRATE / "reference" / "worker.py"


def _clean_env(**extra: str) -> dict:
    """The launch environment with every REVL_LSP_* knob scrubbed, so each
    test proves what the flag does rather than what the session configured."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("REVL_LSP_")}
    env.update(extra)
    return env


@pytest.fixture(scope="module")
def binary(cargo_target_dir) -> Path:
    """The built revl-lsp binary, in the session's shared target directory.

    Offline first (a warm ~/.cargo answers in milliseconds); a resolution
    failure falls back to the networked resolve, and only a build that fails
    both ways fails the test ; a green here always means a real binary ran.
    """
    command = ["cargo", "build", "--manifest-path", str(CRATE / "Cargo.toml"),
               "--target-dir", str(cargo_target_dir)]
    built = subprocess.run(command[:2] + ["--offline"] + command[2:], text=True,
                           capture_output=True, timeout=1800, check=False)
    if built.returncode != 0:
        built = subprocess.run(command, text=True, capture_output=True,
                               timeout=1800, check=False)
    if built.returncode != 0:
        pytest.fail(f"cargo build of revl-lsp failed:\n{built.stderr[-800:]}")
    return cargo_target_dir / "debug" / "revl-lsp"


def test_version_flag_spawns_no_reference_worker(binary, tmp_path):
    """The issue's core cost: the flag must not round-trip the reference worker.

    REVL_LSP_PYTHON points at a wrapper that logs every launch. The old code
    constructed the engine and spawned it (twice ; a failed request retries
    once after a dead worker); the log must stay absent.
    """
    log = tmp_path / "spawned.log"
    wrapper = tmp_path / "python-wrapper.sh"
    wrapper.write_text(f"#!/bin/sh\necho spawned >> '{log}'\nexit 1\n")
    wrapper.chmod(0o755)
    run = subprocess.run([str(binary), "--version"],
                         env=_clean_env(REVL_LSP_PYTHON=str(wrapper)),
                         text=True, capture_output=True, timeout=60, check=False)
    assert run.returncode == 0, run.stderr
    assert not log.exists(), (
        f"--version spawned the reference worker: {log.read_text(encoding='utf-8')}")


def test_version_flag_prints_only_the_static_surface(binary):
    """The output is the engine-independent half of the gateVersion result:
    no `language`, `embedding` or `runtime` ; those need a constructed engine.
    """
    run = subprocess.run([str(binary), "--version"], env=_clean_env(),
                         text=True, capture_output=True, timeout=60, check=False)
    assert run.returncode == 0, run.stderr
    prefix, separator, payload = run.stdout.strip().partition(") ")
    assert separator, run.stdout
    assert prefix.startswith("revl-lsp "), run.stdout
    assert "(gate api " in prefix, run.stdout
    result = json.loads(payload)
    assert set(result) == {"api", "frontier", "engine", "native", "server"}, result
    assert result["server"]["name"] == "revl-lsp"
    assert result["native"]["answers"] == [
        "textDocument/definition", "textDocument/hover (symbol)"]


def _frame(message: dict) -> bytes:
    body = json.dumps(message).encode()
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


def _read_frames(data: bytes) -> list:
    replies = []
    while data:
        header, _, rest = data.partition(b"\r\n\r\n")
        length = int(header.split(b":", 1)[1].strip())
        body, data = rest[:length], rest[length:]
        replies.append(json.loads(body))
    return replies


def test_gate_version_rpc_keeps_the_full_skew_surface(binary):
    """The RPC path is untouched: the engine-dependent fields are still served
    once analysis runs, and `language` is the reference worker's own answer ;
    compared here against the same worker asked directly (differential)."""
    env = _clean_env(REVL_LSP_PYTHON=sys.executable)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "revl/gateVersion", "params": {}},
        {"jsonrpc": "2.0", "method": "exit"},
    ]
    run = subprocess.run([str(binary)], input=b"".join(_frame(m) for m in messages),
                         env=env, capture_output=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr.decode()
    result = _read_frames(run.stdout)[0]["result"]
    for key in ("api", "language", "frontier", "engine", "embedding",
                "runtime", "native", "server"):
        assert key in result, f"the RPC result lost {key}: {result}"
    assert isinstance(result["language"], str) and result["language"]

    direct = subprocess.run(
        [sys.executable, "-P", "-c", WORKER.read_text(encoding="utf-8")],
        input='{"op": "version"}\n', env=env, text=True,
        capture_output=True, timeout=120, check=False)
    reply = json.loads(direct.stdout.strip().splitlines()[-1])
    assert reply["ok"] is True, reply
    assert result["language"] == reply["result"]["language"]
