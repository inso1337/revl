"""issue #3852: `revl attest BUNDLE` signs a staged bundle on the command surface.

`revl bundle` wrote bundles but no command wrote their `attestation.json` —
only the Python API `deploy.make_deploy_attestation` did, so a CI job had to
embed Python to sign. Now `revl attest <dir.revlbundle> --key PATH --signer ID`
runs the same chain fold (`make_deploy_attestation`: gate over the staged
source, artifact per backend, policy, lock, gauntlet, conformance) and writes
the bundle's `attestation.json`; `revl deploy MAP --bundle DIR --key KEY
--dry-run` then admits it. The deploy refusal for an unsigned bundle names the
command.

End-to-end through real subprocesses: `revl bundle`, `revl attest`,
`revl deploy --dry-run --json`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SOURCE = """\
service Mail { emission[smtp] fn send(to: Str) }

extern emission fn smtp(line: Str) = @py { pass }

component Smtp provides mail: Mail {
  provide mail {
    fn send(to) = emit smtp(to)
  }
}

component Notifier requires mail: Mail {
  emit mail.send("a@b")
}
"""

SIGNER_KEY = b"issue-3852-signer-key"


def _revl(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "revl", *args],
                          cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=300)


def _stage(tmp_path: Path):
    src = tmp_path / "mailer.rvl"
    src.write_text(SOURCE, encoding="utf-8")
    bundle = tmp_path / "app.revlbundle"
    result = _revl(["bundle", str(src), "--out", str(bundle),
                    "--backend", "python"], tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    keyfile = tmp_path / "signer.key"
    keyfile.write_bytes(SIGNER_KEY)
    deploy_map = tmp_path / "deploy.json"
    deploy_map.write_text(json.dumps({
        "processes": {"svc": {"components": ["Smtp", "Notifier"]}},
    }), encoding="utf-8")
    return bundle, keyfile, deploy_map


def _attest(bundle: Path, keyfile: Path, cwd: Path) -> subprocess.CompletedProcess:
    return _revl(["attest", str(bundle), "--key", str(keyfile), "--signer", "ci"],
                 cwd)


def _deploy(map_path: Path, bundle: Path, keyfile: Path, cwd: Path):
    return _revl(["deploy", str(map_path), "--bundle", str(bundle),
                  "--key", str(keyfile), "--dry-run", "--json"], cwd)


def test_bundle_then_attest_then_deploy_dry_run_admits(tmp_path):
    bundle, keyfile, deploy_map = _stage(tmp_path)
    assert not (bundle / "attestation.json").exists()

    att = _attest(bundle, keyfile, tmp_path)
    assert att.returncode == 0, att.stdout + att.stderr
    written = bundle / "attestation.json"
    assert written.is_file(), att.stdout + att.stderr
    doc = json.loads(written.read_text(encoding="utf-8"))
    assert doc.get("signer") == "ci"
    assert doc.get("evidence_bindings"), "the chain fold must be signed in"

    result = _deploy(deploy_map, bundle, keyfile, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout)
    assert out["ok"] is True, out
    assert out["chain"]["verdict"] == "ACCEPT", out


def test_tampered_staged_artifact_is_refused_after_signing(tmp_path):
    bundle, keyfile, deploy_map = _stage(tmp_path)
    assert _attest(bundle, keyfile, tmp_path).returncode == 0

    artifact = bundle / "emitted" / "python" / "components.py"
    artifact.write_text(artifact.read_text(encoding="utf-8") + "\n# tampered\n",
                        encoding="utf-8")
    result = _deploy(deploy_map, bundle, keyfile, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    out = json.loads(result.stdout)
    assert out["ok"] is False, out
    assert out["chain"]["verdict"] == "REFUSE", out


def test_unsigned_bundle_refusal_names_the_attest_command(tmp_path):
    bundle, keyfile, deploy_map = _stage(tmp_path)
    result = _deploy(deploy_map, bundle, keyfile, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "revl attest" in result.stderr + result.stdout, \
        result.stdout + result.stderr


def test_attest_refuses_a_bundle_whose_source_no_longer_admits(tmp_path):
    """A bundle whose staged source is broken is refused signing, not signed
    with guarantees nothing measured (make_deploy_attestation's gate)."""
    bundle, keyfile, _deploy_map = _stage(tmp_path)
    staged = bundle / "source" / "mailer.rvl"
    staged.write_text(staged.read_text(encoding="utf-8") + "\nfn broken( {\n",
                      encoding="utf-8")
    att = _attest(bundle, keyfile, tmp_path)
    assert att.returncode != 0, att.stdout + att.stderr
    assert not (bundle / "attestation.json").exists()
