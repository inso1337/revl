"""`revl attest` — cryptographic attestation of verified compositions
(roadmap item 127).

After the gate admits a composition, `revl attest` signs a portable record that
*this exact* composition passed: a canonical hash of its admitted IR, the
verdict, the guarantees that verdict proves, a timestamp, and a signer
identity, protected by an HMAC-SHA256 signature keyed by a signer secret.
`revl attest --verify` checks such a record.

These tests pin the definition of done:

  * attest -> verify round-trips **valid** with the right key;
  * a **tampered composition** fails verify with a *hash mismatch* (the
    composition changed) — distinct from
  * a **wrong key** (or an edited attestation) failing with a *signature
    mismatch*;
  * the IR content hash is **deterministic** for identical IR and changes when
    the composition changes;
  * the `--json` attestation has the documented shape;
  * the CLI works both directions, including a **nonzero exit** on an invalid
    `--verify` (it is a check, not a report);
  * a **draft** (open holes) is refused — it compiled but was never admitted.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl import attest as A  # noqa: E402


# a stable, admissible two-component composition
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
OTHER_KEY = b"a-different-secret-value-9876"
# a fixed timestamp so `make_attestation` is a pure function under test
NOW = "2026-08-25T00:00:00+00:00"


def _gate(src: str = BASE):
    """The gate run an attestation records. `filename` matches `compile_source`'s
    default so the verdict's hash is the hash of `compile_source(src)` — the
    document these tests compare against."""
    return A.run_gate(source=src, filename="<string>")


def _att(src: str = BASE, key: bytes = KEY, **kw) -> dict:
    verdict = _gate(src)
    return A.make_attestation(verdict.ir, key, verdict=verdict, now=NOW, **kw)


# ------------------------------------------------------------- canonical hash

def test_hash_is_deterministic_for_identical_ir():
    a = A.canonical_hash(compile_source(BASE))
    b = A.canonical_hash(compile_source(BASE))
    assert a == b
    assert len(a) == 64  # sha256 hex


def test_hash_changes_when_composition_changes():
    assert A.canonical_hash(compile_source(BASE)) \
        != A.canonical_hash(compile_source(CHANGED))


# --------------------------------------------------------------- round-trip

def test_attest_then_verify_is_valid():
    att = _att()
    ir = compile_source(BASE)
    ok, reason = A.verify_attestation(att, KEY, ir)
    assert ok is True
    assert "valid" in reason.lower()


def test_verify_without_ir_checks_signature_only():
    att = _att()
    ok, reason = A.verify_attestation(att, KEY)  # no composition supplied
    assert ok is True


def test_attestation_is_deterministic_given_now():
    assert _att() == _att()  # pure function of (ir, key, now, signer)


# ------------------------------------------------------ failure mode: hash

def test_tampered_composition_fails_with_hash_mismatch():
    att = _att(BASE)                       # attested the BASE composition
    ir = compile_source(CHANGED)           # verifying a different one
    ok, reason = A.verify_attestation(att, KEY, ir)
    assert ok is False
    assert "hash mismatch" in reason
    assert "changed" in reason


# ------------------------------------------------------ failure mode: sig

def test_wrong_key_fails_with_signature_mismatch():
    att = _att(BASE, key=KEY)
    ok, reason = A.verify_attestation(att, OTHER_KEY, compile_source(BASE))
    assert ok is False
    assert "signature mismatch" in reason


def test_edited_attestation_fails_with_signature_mismatch():
    att = _att(BASE)
    att["verdict"] = "rejected"            # tamper with a signed member
    ok, reason = A.verify_attestation(att, KEY, compile_source(BASE))
    assert ok is False
    assert "signature mismatch" in reason


def test_forged_hash_in_attestation_fails_signature():
    # a tamperer swaps in the hash of a different composition to make --against
    # pass; the signature no longer matches the edited payload.
    att = _att(BASE)
    att["composition_hash"] = A.canonical_hash(compile_source(CHANGED))
    ok, reason = A.verify_attestation(att, KEY, compile_source(CHANGED))
    assert ok is False
    assert "signature mismatch" in reason


def test_a_signature_that_is_not_ascii_is_a_reason_and_not_a_raise():
    """`hmac.compare_digest` raises `TypeError` on a non-ASCII `str`, so feeding
    it an unchecked peer-supplied signature hands the failure mode to whoever
    wrote the record: a traceback where the contract promises a refusal. The hex
    MAC can never be non-ASCII, so it is a refusal with a reason."""
    att = _att(BASE)
    att["signature"] = "\u00e9\u00e9"
    ok, reason = A.verify_attestation(att, KEY)
    assert ok is False
    assert "not ASCII" in reason


# ------------------------------------------------------------- attested body

def test_attestation_shape_and_guarantees():
    att = _att(BASE, signer="ci@revl")
    assert att["kind"] == "revl.attestation"
    assert att["verdict"] == "admitted"
    assert att["version"] == "2.0"
    assert att["hash_alg"] == "sha256"
    assert att["sign_alg"] == "hmac-sha256"
    assert att["composition_hash"] == A.canonical_hash(compile_source(BASE))
    assert att["timestamp"] == NOW
    assert att["signer"] == "ci@revl"
    assert len(att["signature"]) == 64
    # the guarantees the admitted verdict discharged: the composition G-rules
    # the shipped frontend ruleset cites. G9 (item 249, information-flow /
    # taint) is in the family — a compile-time admission refusal like the rest,
    # vacuously proven when a composition declares no taint qualifier.
    assert att["guarantees"] == ["G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8", "G9"]
    assert att["guarantees"] == A.discharged_guarantees()
    # and WHICH checker asserted it is in the signed body
    assert att["checker"] == {"compiler": A.compiler_version(),
                              "ruleset": A.ruleset_digest()}
    # key_id is a non-secret fingerprint — never the key itself
    assert att["key_id"] == A.key_id(KEY)
    assert KEY.decode() not in json.dumps(att)


def test_draft_with_open_holes_is_not_attestable():
    draft = (
        "service Cache { fn get(key: Str) -> Str }\n"
        "component C provides c: Cache {\n"
        '  provide c { fn get(key) = hole "look up in the store" }\n'
        "}\n"
    )
    ir = compile_source(draft)
    assert ir.get("holes")  # it compiled, but it is a draft
    verdict = _gate(draft)
    assert verdict.admitted is False        # the gate is what says so
    with pytest.raises(Exception) as exc:
        A.make_attestation(ir, KEY, verdict=verdict, now=NOW)
    assert "hole" in str(exc.value)


def test_empty_key_is_rejected():
    with pytest.raises(Exception):
        A.make_attestation(compile_source(BASE), b"", verdict=_gate(), now=NOW)
    ok, reason = A.verify_attestation(_att(), b"")
    assert ok is False


# ---------------------------------------------------------------- key IO

def test_load_key_strips_trailing_newline(tmp_path):
    p = tmp_path / "signer.key"
    p.write_bytes(KEY + b"\n")
    assert A.load_key(str(p)) == KEY


def test_resolve_key_prefers_path_then_file_env_then_inline(tmp_path):
    p = tmp_path / "k.key"
    p.write_bytes(KEY)
    assert A.resolve_key(str(p), env={}) == KEY
    assert A.resolve_key(None, env={A.KEY_FILE_ENV: str(p)}) == KEY
    assert A.resolve_key(None, env={A.KEY_ENV: "inline-secret"}) == b"inline-secret"
    with pytest.raises(Exception):
        A.resolve_key(None, env={})


# ------------------------------------------------------------------- CLI

def _key_file(tmp_path) -> str:
    p = tmp_path / "signer.key"
    p.write_bytes(KEY)
    return str(p)


def _write(tmp_path, name: str, src: str) -> str:
    p = tmp_path / name
    p.write_text(src)
    return str(p)


def test_cli_sign_and_verify_roundtrip(tmp_path, capsys):
    comp = _write(tmp_path, "base.rvl", BASE)
    keyf = _key_file(tmp_path)

    rc = main(["attest", comp, "--key", keyf, "--json"])
    assert rc == 0
    att = json.loads(capsys.readouterr().out)
    assert att["verdict"] == "admitted"

    att_path = tmp_path / "att.json"
    att_path.write_text(json.dumps(att))

    # verify signature + composition still matches -> valid, exit 0
    rc = main(["attest", str(att_path), "--verify", "--against", comp,
               "--key", keyf])
    out = capsys.readouterr().out
    assert rc == 0
    assert "VALID" in out


def test_cli_verify_detects_changed_composition_nonzero(tmp_path, capsys):
    comp = _write(tmp_path, "base.rvl", BASE)
    changed = _write(tmp_path, "changed.rvl", CHANGED)
    keyf = _key_file(tmp_path)

    main(["attest", comp, "--key", keyf, "--json"])
    att = json.loads(capsys.readouterr().out)
    att_path = tmp_path / "att.json"
    att_path.write_text(json.dumps(att))

    rc = main(["attest", str(att_path), "--verify", "--against", changed,
               "--key", keyf])
    out = capsys.readouterr().out
    assert rc == 1                      # a check fails nonzero
    assert "INVALID" in out
    assert "hash mismatch" in out


def test_cli_verify_wrong_key_nonzero(tmp_path, capsys):
    comp = _write(tmp_path, "base.rvl", BASE)
    keyf = _key_file(tmp_path)
    main(["attest", comp, "--key", keyf, "--json"])
    att = json.loads(capsys.readouterr().out)
    att_path = tmp_path / "att.json"
    att_path.write_text(json.dumps(att))

    wrongf = tmp_path / "wrong.key"
    wrongf.write_bytes(OTHER_KEY)
    rc = main(["attest", str(att_path), "--verify", "--key", str(wrongf)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "signature mismatch" in out


def test_cli_key_from_env(tmp_path, capsys, monkeypatch):
    comp = _write(tmp_path, "base.rvl", BASE)
    monkeypatch.setenv(A.KEY_ENV, "env-secret-value")
    rc = main(["attest", comp, "--json"])
    assert rc == 0
    att = json.loads(capsys.readouterr().out)

    att_path = tmp_path / "att.json"
    att_path.write_text(json.dumps(att))
    rc = main(["attest", str(att_path), "--verify", "--against", comp])
    assert rc == 0


def test_cli_missing_key_errors(tmp_path, capsys, monkeypatch):
    comp = _write(tmp_path, "base.rvl", BASE)
    monkeypatch.delenv(A.KEY_ENV, raising=False)
    monkeypatch.delenv(A.KEY_FILE_ENV, raising=False)
    rc = main(["attest", comp])
    assert rc == 1
    assert "no signing key" in capsys.readouterr().err


# ------------------------------------------------- composition identity vs path
#
# Issue #1276, triaged as INCIDENTAL rather than deliberate. The compiler
# stamps each component with the path it was compiled from
# (`components[*].source`, mirrored into `manifest.components[*].file`) and
# spells it relative to the WORKING DIRECTORY, so `attest.canonical_hash` was
# hashing where the file sat as well as what it said.
#
# Nothing in the project ever decided that. The opposite is decided four times
# over: `docs/bundle.md` resolves a named design fork with "The result is
# location-independent: a bundle built in one directory verifies from any
# other"; roadmap item 305 records the bundle's own version of this as a bug it
# FIXED ("an IR path-normalization bug so verify is location-independent");
# `docs/design/474-component-certificates.md` keeps `subject.filename` out of
# identity on purpose ("the same bytes under another path verify"); and
# `bundle`, `registry` and `truc reproduce` each already stripped these exact
# fields before hashing, two of them from copies that had drifted apart. The
# plain `revl attest` path — the one with no bundle around it — was the single
# producer that never got the normalization, because the normalization lived in
# the callers instead of at the boundary where the hash is taken.
#
# These tests pin the verdict so the next reader does not re-derive it.

def test_identical_bytes_at_two_paths_attest_to_one_composition_hash(tmp_path):
    """The exit criterion of #1276. Two copies of one composition, byte for
    byte, in two directories: one identity."""
    left = tmp_path / "left"
    right = tmp_path / "right"
    left.mkdir()
    right.mkdir()
    (left / "a.rvl").write_text(BASE)
    (right / "a.rvl").write_text(BASE)

    from revl.compiler import compile_files  # noqa: PLC0415

    assert (A.canonical_hash(compile_files([str(left / "a.rvl")]))
            == A.canonical_hash(compile_files([str(right / "a.rvl")])))


def test_one_file_verifies_against_itself_under_another_path_spelling(
        tmp_path, capsys, monkeypatch):
    """The failure that made this worth fixing rather than documenting.

    ONE unchanged file, named by two spellings of its own path (absolute, then
    bare from inside its own directory). Before the fix the second spelling
    reported `hash mismatch: the composition changed since it was attested` —
    a false statement about a file nobody touched, and the worst one to print,
    because a consumer who meets it learns to ignore hash mismatches."""
    home = tmp_path / "checkout"
    home.mkdir()
    comp = home / "a.rvl"
    comp.write_text(BASE)
    keyf = _key_file(tmp_path)

    assert main(["attest", str(comp), "--key", keyf, "--json"]) == 0
    att_path = tmp_path / "att.json"
    att_path.write_text(capsys.readouterr().out)

    monkeypatch.chdir(home)
    rc = main(["attest", str(att_path), "--verify", "--against", "a.rvl",
               "--key", keyf])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "VALID" in out


def test_a_changed_composition_under_the_same_basename_still_mismatches(
        tmp_path, capsys):
    """Normalizing the path must not cost the check its teeth: identity is
    location-independent, not content-independent. Same basename, different
    directory, DIFFERENT composition — still a hash mismatch."""
    left = tmp_path / "left"
    right = tmp_path / "right"
    left.mkdir()
    right.mkdir()
    (left / "a.rvl").write_text(BASE)
    (right / "a.rvl").write_text(CHANGED)
    keyf = _key_file(tmp_path)

    assert main(["attest", str(left / "a.rvl"), "--key", keyf, "--json"]) == 0
    att_path = tmp_path / "att.json"
    att_path.write_text(capsys.readouterr().out)

    rc = main(["attest", str(att_path), "--verify", "--against",
               str(right / "a.rvl"), "--key", keyf])
    out = capsys.readouterr().out
    assert rc == 1
    assert "hash mismatch" in out


def test_the_repair_is_at_the_hashing_boundary_and_not_in_the_ir(tmp_path):
    """Where the fix is NOT. The canonical IR spelling is a project invariant —
    `selfhost/*.rvl` must reproduce the reference's IR bytes exactly, so moving
    it moves every emit oracle, both gate crates and the census at once. The
    compiled IR still carries the path it was compiled from, for diagnostics
    and why-traces; only `canonical_hash` normalizes, and only for the hash."""
    from revl.compiler import compile_files  # noqa: PLC0415
    from revl import formatter  # noqa: PLC0415

    import os  # noqa: PLC0415

    left = tmp_path / "deep" / "nested"
    right = tmp_path / "elsewhere"
    left.mkdir(parents=True)
    right.mkdir()
    (left / "a.rvl").write_text(BASE)
    (right / "a.rvl").write_text(BASE)
    ir = compile_files([str(left / "a.rvl")])
    other = compile_files([str(right / "a.rvl")])

    # The IR itself is unchanged: it still names where it came from, so a
    # diagnostic and a why-trace can still point at the file on disk. The two
    # canonical IR documents therefore still DIFFER...
    assert all(os.path.dirname(c["source"]) for c in ir["components"])
    assert formatter._canonical_ir(ir) != formatter._canonical_ir(other)
    # ...while the two identities agree. That is the whole shape of the repair.
    assert A.canonical_hash(ir) == A.canonical_hash(other)

    # and `path_normalized_ir` never mutates its argument
    normalized = A.path_normalized_ir(ir)
    assert normalized is not ir
    assert all(os.path.dirname(c["source"]) for c in ir["components"])
    assert all(c["source"] == "a.rvl" for c in normalized["components"])


def test_one_definition_of_the_normalization(tmp_path):
    """`truc.reproduce._normalized_ir` records what two copies of this rule
    cost last time: a near-copy missed `components[].source`, so the reproduce
    tier could never match an attestation the publisher had signed, and a dead
    check cannot fail. Every producer now routes through one function."""
    from revl.compiler import compile_files  # noqa: PLC0415
    from revl import bundle, registry  # noqa: PLC0415
    from revl.truc import reproduce  # noqa: PLC0415

    comp = tmp_path / "a.rvl"
    comp.write_text(BASE)
    ir = compile_files([str(comp)])
    expected = A.canonical_hash(ir)

    for produced in (bundle._canonical_ir(ir),
                     registry._normalize_ir_for_attest(ir),
                     reproduce._normalized_ir(ir),
                     A.path_normalized_ir(ir)):
        assert A.canonical_hash(produced) == expected
    # idempotent: normalizing an already-normalized document is a no-op
    assert (A.path_normalized_ir(A.path_normalized_ir(ir))
            == A.path_normalized_ir(ir))


def test_documents_that_carry_no_source_path_hash_over_unchanged_bytes():
    """`canonical_hash` is also the identity of documents that are not
    compositions at all — a TEE bundle or result (`tee_attestation`), a
    retention report (`erasure_receipt`), a conformance corpus
    (`tools/conformance_cert.py`). Those hashes must not have moved, so the
    normalization is a no-op, returning the caller's own object, whenever
    there is no cwd-dependent path to rewrite."""
    import hashlib  # noqa: PLC0415

    for doc in ({"kind": "revl.tee.bundle", "measurement": "ab" * 32},
                {"report": {"replicas": 3}, "components": ["not", "rows"]},
                {"components": [{"name": "A", "source": "a.rvl"}]},
                {"manifest": {"components": [{"name": "A", "file": "a.rvl"}]}}):
        assert A.path_normalized_ir(doc) is doc
        assert (A.canonical_hash(doc)
                == hashlib.sha256(A._canonical_bytes(doc)).hexdigest())


# ------------------------------------------------- issue #3352: remote rows

# A composition document that also declares a component keeps the module
# compile path (`revl attest` runs the gate over it), and its `remote` row's
# peer address and TLS pin must be inside the attested hash.
REMOTE_SHOP = """
service Probe {
  emission fn ping(note: Str) -> Str
}
service Front {
  emission fn go(note: Str) -> Str
}
component FrontSvc requires probe: Probe provides front: Front {
  provide front {
    fn go(note) = emit probe.ping(note)
  }
}
composition Shop {
  remote @probe provides probe: Probe
    at host("@HOST@")@PIN@
  row @front from "base.rvl" provides front
}
"""

PIN_A = "A1B2C3D4E5F60718293A4B5C6D7E8F90A1B2C3D4E5F60718293A4B5C6D7E8F90"
PIN_B = "0F1E2D3C4B5A69788796A5B4C3D2E1F00F1E2D3C4B5A69788796A5B4C3D2E1F0"


def _remote_gate(tmp_path, host: str, pin: str | None = None) -> A.GateVerdict:
    pin_clause = f'\n    pinned "{pin}"' if pin is not None else ""
    src = REMOTE_SHOP.replace("@HOST@", host).replace("@PIN@", pin_clause)
    return A.run_gate(paths=[_write(tmp_path, "base.rvl", src)])


def test_a_remote_rows_host_is_inside_the_attested_hash(tmp_path):
    one = _remote_gate(tmp_path, "peer-one.example:8443")
    two = _remote_gate(tmp_path, "peer-two.example:9443")
    assert one.admitted and two.admitted
    assert one.composition_hash != two.composition_hash
    assert "remote_rows" in one.ir and "remote_rows" in two.ir
    assert one.ir["remote_rows"][0]["peer"] == "peer-one.example:8443"
    assert two.ir["remote_rows"][0]["peer"] == "peer-two.example:9443"
    # the signed record differs too, not just the verdict hash
    att_one = A.make_attestation(one.ir, KEY, verdict=one, now=NOW)
    att_two = A.make_attestation(two.ir, KEY, verdict=two, now=NOW)
    assert att_one["composition_hash"] != att_two["composition_hash"]


def test_a_remote_rows_pin_is_inside_the_attested_hash(tmp_path):
    one = _remote_gate(tmp_path, "peer-one.example:8443", pin=PIN_A)
    two = _remote_gate(tmp_path, "peer-one.example:8443", pin=PIN_B)
    assert one.admitted and two.admitted
    assert one.composition_hash != two.composition_hash
    assert one.ir["remote_rows"][0]["pin"] == PIN_A
    assert two.ir["remote_rows"][0]["pin"] == PIN_B


def test_a_composition_with_no_remote_rows_is_unchanged(tmp_path):
    verdict = A.run_gate(paths=[_write(tmp_path, "base.rvl", BASE)])
    assert verdict.admitted
    # no remote row -> no new IR member, so the attested bytes are the ones
    # the pre-#3352 frontend produced
    assert "remote_rows" not in verdict.ir
    att = A.make_attestation(verdict.ir, KEY, verdict=verdict, now=NOW)
    assert att["composition_hash"] == verdict.composition_hash


def test_cli_verify_refuses_a_repointed_remote_host(tmp_path, capsys):
    # same basename in two directories, so the ONLY difference between the
    # attested and the presented composition is the remote row's host
    dir_one = tmp_path / "one"
    dir_two = tmp_path / "two"
    dir_one.mkdir()
    dir_two.mkdir()
    comp = _write(dir_one, "base.rvl",
                  REMOTE_SHOP.replace("@HOST@", "peer-one.example:8443").replace("@PIN@", ""))
    repointed = _write(dir_two, "base.rvl",
                       REMOTE_SHOP.replace("@HOST@", "peer-two.example:9443").replace("@PIN@", ""))
    keyf = _key_file(tmp_path)

    rc = main(["attest", comp, "--key", keyf, "--json"])
    assert rc == 0
    att = json.loads(capsys.readouterr().out)
    att_path = tmp_path / "att.json"
    att_path.write_text(json.dumps(att))

    rc = main(["attest", str(att_path), "--verify", "--against", repointed,
               "--key", keyf])
    out = capsys.readouterr().out
    assert rc == 1
    assert "INVALID" in out
    assert "hash mismatch" in out
