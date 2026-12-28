"""The rust build step loads its emitter in-process like the go and java
steps, instead of paying a fresh interpreter boot and a JSON round-trip of
the whole IR per build (issue #4429, PERF-76).

`_build_rust` used to write the IR to a JSON file and run
`backends/rust/emit.py` as a subprocess, relaying its stdout and stderr. It
now loads the emitter through `_tier_emitter` — a fresh module per build,
because the rust emitter keeps per-emit render state in module globals — and
calls `emit(ir)` directly. These tests pin the mechanism (no emitter
subprocess is spawned anymore), the byte-identity of the emission with the
CLI's stdout, and the operator-facing refusal message, which keeps the
relayed `error: <diagnostic>` shape.
"""

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import placement  # noqa: E402
from revl.compiler import compile_source  # noqa: E402

EMIT_PY = ROOT / "backends" / "rust" / "emit.py"

PLAIN = """\
service Counter { fn next() -> Int }
component CounterSvc provides counter: Counter {
  provide counter { fn next() = 42 }
}
"""

#: A document the rust tier refuses by name (the `validated` response seam),
#: so the refusal path runs without a toolchain.
REFUSING = """\
type Call = { tool: Str }
extern emission[model] validated fn complete(h: Str) -> Str = @py { return "x" }
"""


def _cli(ir: dict, tmp_path: Path) -> subprocess.CompletedProcess:
    """The emitter CLI, the path `_build_rust` used to take."""
    ir_json = tmp_path / "ir.json"
    ir_json.write_text(json.dumps(ir), encoding="utf-8")
    return subprocess.run([sys.executable, str(EMIT_PY), str(ir_json)],
                          capture_output=True, text=True)


def test_build_rust_loads_the_emitter_in_process(monkeypatch, tmp_path):
    """No emitter subprocess is spawned, and the build step loads the rust
    emitter through `_tier_emitter` like the go and java steps."""
    spawns: list[list] = []
    loads: list[tuple] = []
    real_run = placement._childproc.run
    real_loader = placement._tier_emitter

    def recording_run(argv, **kwargs):
        spawns.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def recording_loader(name, path):
        loads.append((name, Path(path)))
        return real_loader(name, path)

    monkeypatch.setattr(placement._childproc, "run", recording_run)
    monkeypatch.setattr(placement, "_tier_emitter", recording_loader)
    monkeypatch.setattr(placement, "_rust_runner_target_dir", lambda: tmp_path)
    monkeypatch.setattr(placement, "_stage_rust_runner",
                        lambda components, target: (tmp_path / "crate", "bin"))
    monkeypatch.setattr(placement, "_prune_staged", lambda *a, **k: None)

    placement._build_rust(compile_source(PLAIN, "plain.rvl"), tmp_path)

    assert not any("emit.py" in str(part) for argv in spawns for part in argv), spawns
    assert (("revl_rust_emit", EMIT_PY) in loads), loads


def test_the_in_process_emission_is_byte_identical_to_the_cli(tmp_path):
    """`emit(ir)` in-process answers exactly the bytes the CLI wrote to
    stdout, so the staged components.rs — and every content key derived from
    it — is unchanged."""
    documents = {
        "plain": PLAIN,
        "user_cache": (ROOT / "examples" / "user_cache.rvl").read_text(encoding="utf-8"),
    }
    for name, text in documents.items():
        ir = compile_source(text, f"{name}.rvl")
        cli = _cli(ir, tmp_path)
        assert cli.returncode == 0, cli.stderr
        module = placement._tier_emitter("revl_rust_emit_test", EMIT_PY)
        assert module.emit(ir) == cli.stdout, name


def test_a_refusal_keeps_the_relayed_message(tmp_path):
    """The operator-facing refusal is byte-identical to what the subprocess
    relayed: `rust emit failed:` then the CLI's `error: <diagnostic>` line."""
    ir = compile_source(REFUSING, "refusing.rvl")
    cli = _cli(ir, tmp_path)
    assert cli.returncode == 1 and cli.stderr.startswith("error: "), cli.stderr
    with pytest.raises(RuntimeError) as caught:
        placement._build_rust(ir, tmp_path)
    assert str(caught.value) == f"rust emit failed:\n{cli.stderr.strip()}"
