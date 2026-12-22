"""Issue #3220: a single-process `revl run --backend rust` honours the E-Stop latch.

After #3200 the rust tier refused `--estop-latch` on a single-process run because
`run_rust._spec` wrote no `estopLatch` into the runner spec, so the runner never
published the latch to its seams. The placement runner already reads that key; the
single-process run now forwards it, and the runner refuses the first plug when the
latch holds a halt (the rust twin of the py tier's `plug`).

The spec half needs no toolchain. The end-to-end half boots the real runner and
skips when cargo / cordis-rs are unavailable (`rust_runtime_reason`).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import estop  # noqa: E402
from revl import run_rust  # noqa: E402

EXAMPLE = str(ROOT / "examples" / "counter_pair.rvl")


def _cli(*argv) -> int:
    from revl.__main__ import main  # noqa: PLC0415
    return main(list(argv))


def _ir() -> dict:
    return {"components": [{"name": "Alpha"}], "manifest": {}}


def test_the_spec_carries_the_latch():
    spec = run_rust._spec(_ir(), {}, [], "/tmp/run.estop")
    assert spec["estopLatch"] == "/tmp/run.estop"


def test_the_spec_carries_no_latch_when_unarmed():
    assert "estopLatch" not in run_rust._spec(_ir(), {}, [])
    assert "estopLatch" not in run_rust._spec(_ir(), {}, [], None)


def test_rust_is_in_the_single_process_set():
    from revl.run import SINGLE_PROCESS_ESTOP_TIERS, _estop_seam_problem  # noqa: PLC0415
    assert "rust" in SINGLE_PROCESS_ESTOP_TIERS
    assert _estop_seam_problem("rust", "some.estop") is None
    assert estop.TIERS_WITH_ESTOP >= SINGLE_PROCESS_ESTOP_TIERS


def test_the_run_forwards_the_flag_and_the_ambient_latch(monkeypatch, tmp_path):
    """`revl run --backend rust` hands `run_rust` the latch the flag names, else
    the ambient `REVL_ESTOP_LATCH`, else none."""
    seen = []

    def fake(ir, config, files, once=False, interactive=False, **kw):
        seen.append(kw.get("estop_latch"))
        return 0

    monkeypatch.setattr(run_rust, "run_rust", fake)
    monkeypatch.delenv(estop.LATCH_ENV, raising=False)
    assert _cli("run", EXAMPLE, "--backend", "rust", "--once",
                "--estop-latch", str(tmp_path / "a.estop")) == 0
    monkeypatch.setenv(estop.LATCH_ENV, str(tmp_path / "b.estop"))
    assert _cli("run", EXAMPLE, "--backend", "rust", "--once") == 0
    monkeypatch.delenv(estop.LATCH_ENV)
    assert _cli("run", EXAMPLE, "--backend", "rust", "--once") == 0
    assert seen == [str(tmp_path / "a.estop"), str(tmp_path / "b.estop"), None]


needs_rust = pytest.mark.skipif(
    run_rust.rust_runtime_reason() is not None,
    reason="needs cargo and a resolvable cordis-rs")


@pytest.fixture
def latch(tmp_path, monkeypatch):
    monkeypatch.delenv(estop.LATCH_ENV, raising=False)
    return tmp_path / "run.estop"


def _halt(latch) -> None:
    assert _cli("estop", "--latch", str(latch), "--reason", "test halt") == 1
    assert estop.read_latch(str(latch)) is not None


@needs_rust
def test_a_halted_latch_refuses_the_first_plug(latch, capsys):
    _halt(latch)
    capsys.readouterr()
    rc = _cli("run", EXAMPLE, "--backend", "rust", "--once",
              "--estop-latch", str(latch))
    out = capsys.readouterr()
    text = out.out + out.err
    assert rc != 0
    assert "E-Stop engaged" in text
    assert "] UP" not in text
    assert "] DOWN" not in text


@needs_rust
def test_the_ambient_halted_latch_refuses_the_first_plug(latch, monkeypatch,
                                                         capsys):
    _halt(latch)
    monkeypatch.setenv(estop.LATCH_ENV, str(latch))
    capsys.readouterr()
    rc = _cli("run", EXAMPLE, "--backend", "rust", "--once")
    out = capsys.readouterr()
    assert rc != 0
    assert "E-Stop engaged" in out.out + out.err


@needs_rust
def test_an_armed_latch_with_no_halt_runs_to_down(latch, capsys):
    capsys.readouterr()
    rc = _cli("run", EXAMPLE, "--backend", "rust", "--once",
              "--estop-latch", str(latch))
    out = capsys.readouterr().out
    assert rc == 0
    assert "NO-RESIDUE" in out
    assert "] DOWN" in out
