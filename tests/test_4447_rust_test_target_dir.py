"""PERF-90 (issue #4447, rust half): rust test documents share one cargo
target dir instead of recompiling the cordis-rs dependency graph per document.

`revl.test.run_rust` used to emit each document's crate into a fresh
`TemporaryDirectory` and run `cargo test` there, so the target dir was deleted
after every document and the dependency graph was rebuilt from scratch each
time.  The crate is now staged under a SHARED, gitignored target dir
(`_rust_test_target_dir`: `CARGO_TARGET_DIR` when set, else
`backends/rust/target/`) in a directory named by the hash of its emitted
source, with the crate name carrying the same key; the pattern
`placement._stage_rust_runner` already proves for the rust runner.

These tests pin the definition of done:

  * the `cargo test` invocation names the shared target dir and a manifest
    inside it (`--target-dir` / `--manifest-path`), honouring the
    `CARGO_TARGET_DIR` override;
  * the same document reuses its crate (same manifest path, same crate name),
    and a different document gets a different one, so identical inputs are a
    cargo no-op and different inputs never clobber a binary;
  * the skip and refusal paths are unchanged;
  * a REAL cargo run (dependency-free stand-in manifest, offline) passes
    against the shared target dir, twice, on the same crate.
"""

import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import test as test_mod  # noqa: E402

SOURCE = "#[test]\nfn it_works() { assert_eq!(2 + 2, 4); }\n"
IR = {"tests": [{"name": "it_works"}]}


def _manifest(name: str) -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n'


def _fake_emitter():
    """An emitter stand-in whose `cargo_toml` takes the crate name, like the
    real one, and declares no dependencies (so real cargo runs offline)."""
    return types.SimpleNamespace(cargo_toml=lambda name="revl_components": _manifest(name))


def _spy_result(argv, **kwargs):
    return subprocess.CompletedProcess(
        argv, 0, "test result: ok. 1 passed; 0 failed;\n", "")


@pytest.fixture
def cargo_spy(monkeypatch, tmp_path):
    """Mock the probes and capture every cargo invocation; point the shared
    target dir at this test's tmp_path via the CARGO_TARGET_DIR override."""
    calls = []
    monkeypatch.setattr(test_mod, "_crates_io_reachable", lambda: True)
    monkeypatch.setattr(test_mod, "_fault_note", lambda ir, tier: "")
    monkeypatch.setattr(test_mod, "_emit_cached", lambda backend, ir, **kw: SOURCE)
    monkeypatch.setattr(test_mod, "_emitter", lambda backend: _fake_emitter())

    def spy(argv, **kwargs):
        calls.append((list(argv), dict(kwargs)))
        return _spy_result(argv, **kwargs)

    monkeypatch.setattr(test_mod, "_capture", spy)
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "target"))
    return calls


def _manifest_paths(calls):
    return [Path(argv[argv.index("--manifest-path") + 1]) for argv, _ in calls]


def test_cargo_test_uses_the_shared_target_dir(cargo_spy, tmp_path):
    verdict, detail = test_mod.run_rust(IR)
    assert verdict == "pass", detail
    argv, kwargs = cargo_spy[0]
    assert "--target-dir" in argv
    target = Path(argv[argv.index("--target-dir") + 1])
    assert target == tmp_path / "target"          # the CARGO_TARGET_DIR override
    manifest = Path(argv[argv.index("--manifest-path") + 1])
    assert manifest.parent.parent == target / "revl-test-crates"
    assert kwargs.get("cwd") == manifest.parent


def test_same_document_reuses_its_crate(cargo_spy):
    test_mod.run_rust(IR)
    test_mod.run_rust(IR)
    manifests = _manifest_paths(cargo_spy)
    assert manifests[0] == manifests[1]
    assert manifests[0].read_text(encoding="utf-8") == \
        manifests[1].read_text(encoding="utf-8")


def test_different_documents_get_different_crates(cargo_spy, monkeypatch):
    test_mod.run_rust(IR)
    monkeypatch.setattr(test_mod, "_emit_cached",
                        lambda backend, ir, **kw: SOURCE + "// v2\n")
    test_mod.run_rust(IR)
    first, second = _manifest_paths(cargo_spy)
    assert first != second
    assert first.read_text(encoding="utf-8") != second.read_text(encoding="utf-8")


def test_crates_io_unreachable_still_skips(monkeypatch):
    monkeypatch.setattr(test_mod, "_crates_io_reachable", lambda: False)
    monkeypatch.setenv("REVL_REQUIRE_TIERS", "")
    verdict, reason = test_mod.run_rust(IR)
    assert verdict == "skip"
    assert "crates.io" in reason


def test_crates_io_unreachable_fails_when_rust_is_required(monkeypatch):
    """Issue #2210: with rust in REVL_REQUIRE_TIERS the _require gate turns the
    absent-cordis-rs skip into a failure, so CI cannot go green on a tier that
    measured nothing. The skip above is only the unrequired-tier contract."""
    monkeypatch.setattr(test_mod, "_crates_io_reachable", lambda: False)
    monkeypatch.setenv("REVL_REQUIRE_TIERS", "rust")
    verdict, reason = test_mod.run_rust(IR)
    assert verdict == "fail"
    assert "REQUIRED" in reason


def test_emitter_refusal_still_fails(monkeypatch):
    monkeypatch.setattr(test_mod, "_crates_io_reachable", lambda: True)
    monkeypatch.setattr(test_mod, "_fault_note", lambda ir, tier: "")

    def refusing(backend):
        raise RuntimeError("no rust emitter here")

    monkeypatch.setattr(test_mod, "_emitter", refusing)
    verdict, detail = test_mod.run_rust(IR)
    assert verdict == "fail"
    assert "emitter refused" in detail


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
def test_real_cargo_runs_twice_against_the_shared_target_dir(monkeypatch, tmp_path):
    """A real (offline, dependency-free) cargo run passes twice on the same
    staged crate; the second run is the no-op the shared dir exists for."""
    monkeypatch.setattr(test_mod, "_crates_io_reachable", lambda: True)
    monkeypatch.setattr(test_mod, "_fault_note", lambda ir, tier: "")
    monkeypatch.setattr(test_mod, "_emit_cached", lambda backend, ir, **kw: SOURCE)
    monkeypatch.setattr(test_mod, "_emitter", lambda backend: _fake_emitter())
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "target"))
    verdict, detail = test_mod.run_rust(IR)
    assert verdict == "pass", detail
    verdict, detail = test_mod.run_rust(IR)
    assert verdict == "pass", detail
    crates = list((tmp_path / "target" / "revl-test-crates").iterdir())
    assert len(crates) == 1                     # one crate, reused
    assert list((tmp_path / "target" / "debug").rglob("revl_test_*"))
