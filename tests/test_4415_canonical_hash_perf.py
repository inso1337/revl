"""PERF-66 (issue #4415): the attestation path deep-copied whole IR documents
to normalize two path fields, and hashed the same IR again at signing time.

These tests pin the definition of done:

  * `path_normalized_ir` rewrites cwd-dependent paths WITHOUT a whole-document
    `copy.deepcopy` — it copies exactly the containers the rewrite assigns
    into — while never mutating its argument;
  * `make_attestation` does not re-hash an IR that is the very object the gate
    already hashed (`verdict.hashed_ir`), and still hashes and compares in
    full for any other document — a tampered one, an equal-content copy — so
    a verdict for a different composition cannot be laundered onto this one;
  * `build_bundle` signs the document the gate hashed instead of hashing the
    same bytes three times per bundle, and the attestation it writes still
    verifies against the ir.json it writes.
"""

import copy
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import attest as A  # noqa: E402
from revl import bundle as B  # noqa: E402
from revl.compiler import compile_files, compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

# a stable, admissible two-component composition (mirrors test_attest.BASE)
BASE = """
service Database { emission fn execute(sql: Str) -> Int }
service Cache { emission[db] fn put(key: Str, value: Str) }

component PgCache requires db: Database provides cache: Cache {
  provide cache { fn put(key, value) { emit db.execute(`INSERT ${key}`) } }
}
component Front requires cache: Cache { }
"""

# a *different* admissible composition — Front gains an emission it did not have
CHANGED = """
service Database { emission fn execute(sql: Str) -> Int }
service Cache { emission[db] fn put(key: Str, value: Str) }

component PgCache requires db: Database provides cache: Cache {
  provide cache { fn put(key, value) { emit db.execute(`INSERT ${key}`) } }
}
component Front requires cache: Cache { emit cache.put("k", "v") }
"""

KEY = b"test-signer-secret-0123456789"
NOW = "2026-08-25T00:00:00+00:00"
BUNDLE_KEY_ENV = {"REVL_ATTEST_KEY": "test-bundle-secret"}
BUNDLE_KEY = b"test-bundle-secret"


def _compiled(tmp_path: Path, source: str = BASE) -> dict:
    """A real compiled IR whose component rows carry cwd-dependent paths."""
    path = tmp_path / "deep" / "nested" / "app.rvl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return compile_files([str(path)])


def _counting(monkeypatch, module, name: str) -> list:
    """Replace `module.name` with a wrapper that records every call."""
    calls: list = []
    real = getattr(module, name)

    def wrapper(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)
    return calls


# ------------------------------------------------- path_normalized_ir copies

def test_path_normalized_ir_rewrites_without_a_deepcopy(tmp_path, monkeypatch):
    """The rewrite never pays for a whole-document deepcopy (PERF-66)."""
    ir = _compiled(tmp_path)
    assert all(os.path.dirname(c["source"]) for c in ir["components"])
    calls = _counting(monkeypatch, copy, "deepcopy")
    normalized = A.path_normalized_ir(ir)
    assert calls == []
    assert normalized is not ir
    assert all(c["source"] == "app.rvl" for c in normalized["components"])
    # the argument is never mutated
    assert all(os.path.dirname(c["source"]) for c in ir["components"])


def test_path_normalized_ir_output_matches_the_deepcopy_reference(tmp_path):
    """Behavior is unchanged: the shallow-copy result is byte-equal to the
    whole-document deepcopy the function used to make."""
    ir = _compiled(tmp_path)
    reference = copy.deepcopy(ir)
    for comp in reference.get("components") or []:
        if not isinstance(comp, dict):
            continue
        for name in ("source", "file"):
            value = comp.get(name)
            if isinstance(value, str) and value:
                comp[name] = os.path.basename(value)
    for comp in (reference.get("manifest") or {}).get("components") or []:
        if not isinstance(comp, dict):
            continue
        value = comp.get("file")
        if isinstance(value, str) and value:
            comp["file"] = os.path.basename(value)
    assert A.path_normalized_ir(ir) == reference
    assert A.canonical_hash(ir) == A.canonical_hash(reference)


def test_path_normalized_ir_copies_the_rows_it_rewrites(tmp_path):
    """Row-level writes through the returned document never reach the
    caller's document (the contract `test_attest.py` pins for the argument)."""
    ir = _compiled(tmp_path)
    normalized = A.path_normalized_ir(ir)
    normalized["components"][0]["source"] = "changed.rvl"
    assert ir["components"][0]["source"] != "changed.rvl"


# ----------------------------------------------------- the signing re-hash

def test_make_attestation_skips_rehash_for_the_gate_hashed_object(monkeypatch):
    """The gate already hashed `verdict.ir`; signing it again would only
    re-derive the same digest (PERF-66)."""
    verdict = A.run_gate(source=BASE, filename="<string>")
    assert verdict.admitted
    calls = _counting(monkeypatch, A, "canonical_hash")
    att = A.make_attestation(verdict.ir, KEY, verdict=verdict, now=NOW)
    assert calls == []
    ok, reason = A.verify_attestation(att, KEY, verdict.ir)
    assert ok is True, reason


def test_make_attestation_still_hashes_any_other_document(monkeypatch):
    """Fail-closed for everything that is not the gate's own object: a
    tampered document is re-hashed and REFUSED, and an equal-content copy is
    re-hashed and accepted — the copy is not trusted by identity."""
    verdict = A.run_gate(source=BASE, filename="<string>")
    calls = _counting(monkeypatch, A, "canonical_hash")
    with pytest.raises(RevlError):
        A.make_attestation(compile_source(CHANGED), KEY, verdict=verdict,
                           now=NOW)
    assert len(calls) == 1
    calls.clear()
    att = A.make_attestation(copy.deepcopy(verdict.ir), KEY, verdict=verdict,
                             now=NOW)
    assert len(calls) == 1
    ok, reason = A.verify_attestation(att, KEY, verdict.ir)
    assert ok is True, reason


# ------------------------------------------------------------- bundle flow

def test_build_bundle_hashes_the_gate_document_once(tmp_path, monkeypatch):
    """One hash per bundle, not three: the gate's, a pre-sign re-hash, and
    `make_attestation`'s re-hash all covered the same bytes (PERF-66)."""
    src = tmp_path / "app.rvl"
    src.write_text(BASE, encoding="utf-8")
    out = tmp_path / "app.revlbundle"
    monkeypatch.setattr(B, "_gauntlet_dossier", lambda paths: None)
    calls = _counting(monkeypatch, A, "canonical_hash")
    B.build_bundle([str(src)], str(out), backends=(), env=dict(BUNDLE_KEY_ENV))
    assert len(calls) == 1
    # the written attestation still binds the written IR, byte for byte
    att = json.loads((out / B.ATTESTATION_NAME).read_text(encoding="utf-8"))
    ir = json.loads((out / "ir" / "ir.json").read_text(encoding="utf-8"))
    assert att["composition_hash"] == A.canonical_hash(ir)
    ok, reason = A.verify_attestation(att, BUNDLE_KEY, ir)
    assert ok is True, reason
