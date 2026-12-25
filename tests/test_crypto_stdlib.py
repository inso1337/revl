"""The stdlib CRYPTO module (roadmap item 272, docs/stdlib-2.0.md,
stdlib/crypto.rvl).

Three independent lighthouse-workload components hand-rolled the same crypto
inside `@py`/`@ts` extern bodies within one wave — a constant-time compare, an
HMAC-SHA256 encrypt-then-MAC, and HMAC webhook signatures. This module is that
kit, ONCE, as a classified PRIMITIVE set (item 244's pattern). A later section
of the same file adds the Bytes-typed web-push doors (P-256 key generation and
ECDH, deterministic ES256 signing, AES-128-GCM encryption, random bytes — RFC
8291 message encryption and RFC 8292 VAPID), with the private key typed
`Secret[Bytes]` and the public-by-construction outputs declassified at declared
`endorse[confidential]` slots.

Checked here:
  * the module imports through `use` and its externs reach the IR with the
    designed CLASSIFICATIONS — `sha256`/`hmac_sha256`/`ct_equal` are `pure`
    (a hash / MAC / compare has no effect and no entropy), `random_token` is
    `emission` (an entropy draw is a non-revertible boundary crossing that
    reads the host CSPRNG — NOT `pure`, and NOT an `acquire`-with-fake-undo;
    see the module header's classification rationale), and the web-push doors
    split the same way: `random_bytes`/`p256_generate_private_key` are
    `emission`, the deterministic doors (`p256_public_key_raw`, `p256_ecdh`,
    `es256_sign_raw`, `aes128gcm_encrypt_raw`) are `pure`;
  * the `Secret[Bytes]` typing reaches the IR as designed — `secret_return` on
    the key generator and on `p256_ecdh`, `secret` param markings on every door
    that consumes a private key or an AES key;
  * py + ts bodies exist on every primitive (the item-272 exit bar);
  * the py tier EXECUTES each primitive and produces the RIGHT value against a
    known vector — SHA-256 NIST vectors, RFC 4231 HMAC test case 2, `ct_equal`
    true/false/length, `random_token` width + distinctness, and the web-push
    vectors: RFC 8291 appendix A (ECDH shared secret both directions and in
    both peer-key spellings, public key derivation, AES-128-GCM ciphertext),
    RFC 6979 appendix A.2.5 (deterministic ES256 signature and public key, two
    messages), a NIST SP 800-38D GCM tag vector, keygen/ECDH agreement, and the
    stable refusal codes;
  * the py tier's PURE-FALLBACK paths (the `cryptography` import blocked, so
    every door runs its pure-Python body) produce the same vectors — the two
    py paths are byte-identical by construction and pinned here;
  * the ts tier runs the same assertions when vitest is present, and is
    skipped-with-reason otherwise (never reported as a pass) — the standard
    toolchain-absent contract (revl.test, FR-5).
"""

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.test import run_py, run_ts  # noqa: E402

STDLIB = ROOT / "stdlib" / "crypto.rvl"
BASE64 = ROOT / "stdlib" / "base64.rvl"
BYTES = ROOT / "stdlib" / "bytes.rvl"

#: a consumer that drives every primitive from `test` blocks (the RUNNERS
#: execute these), plus `pub fn` wrappers so the externs are also reached
#: outside effect position (proving `random_token`, an `emission`, is callable
#: from a plain `fn`).
CONSUMER = """\
use "stdlib/crypto.rvl" { sha256, hmac_sha256, ct_equal, random_token, random_bytes, p256_generate_private_key, p256_public_key, p256_ecdh, es256_sign, aes128gcm_encrypt, hex_to_bytes }
use "stdlib/bytes.rvl" { bytes_from_list, bytes_to_list }

pub fn digest(s: Str) -> Str { return sha256(s) }
pub fn sign(key: Str, body: Str) -> Str { return hmac_sha256(key, body) }
pub fn same(a: Str, b: Str) -> Bool { return ct_equal(a, b) }
pub fn token(n: Int) -> Str { return random_token(n) }
pub fn salt(n: Int) -> Bytes { return random_bytes(n) }
pub fn fresh_key() -> Secret[Bytes] { return p256_generate_private_key() }

// A realistic webhook-verify site (one of the three the workload hand-rolled):
// recompute the signature over the body and constant-time compare it.
pub fn webhook_ok(secret: Str, body: Str, sig: Str) -> Bool {
  return ct_equal(hmac_sha256(secret, body), sig)
}

// The test-side hex bridge: the RFC vectors are published as base64url, and
// this file pins them as hex; `hex_to_bytes` + `bytes_from_list` is the
// composition a caller would write, kept here so the stdlib surface stays the
// four doors plus the string half.
fn bytes_of(hex: Str) -> Bytes {
  let parts = hex_to_bytes(hex)
  return match parts {
    Ok(xs) => bytes_from_list(xs),
    Err(msg) => bytes_from_list([]),
  }
}

test "sha256 NIST vectors" {
  assert sha256("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
  assert sha256("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
}

test "hmac_sha256 RFC 4231 test case 2" {
  assert hmac_sha256("Jefe", "what do ya want for nothing?")
    == "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
}

test "ct_equal: equal, differing, and length-differing" {
  assert ct_equal("a-secret-token", "a-secret-token")
  assert !ct_equal("a-secret-token", "a-secret-tokeX")
  assert !ct_equal("short", "short-plus")
}

test "webhook verify accepts the right signature and rejects a forgery" {
  let body = "event=ping&id=42"
  let sig = hmac_sha256("whsec", body)
  assert webhook_ok("whsec", body, sig)
  assert !webhook_ok("whsec", body, "deadbeef")
  assert !webhook_ok("wrong", body, sig)
}

test "random_token: 2n hex chars, empty at zero, distinct across draws" {
  assert random_token(16).length() == 32
  assert random_token(0) == ""
  assert random_token(16) != random_token(16)
}

// One WHATWG `getRandomValues` call is capped at 65536 bytes; the py tier's
// `secrets.token_hex` has no ceiling. A width past that cap must still draw (in
// windows) at the same 2n width on both tiers instead of failing on ts.
test "random_token: draws past the 65536-byte getRandomValues window" {
  assert random_token(65536).length() == 131072
  assert random_token(65537).length() == 131074
  assert random_token(70000).length() == 140000
  assert random_token(70000) != random_token(70000)
}

// ---------------------------------------------------------------- web push
// The vectors below are the published ones named in the module header:
// RFC 8291 appendix A (message encryption), RFC 6979 appendix A.2.5
// (deterministic ECDSA, P-256/SHA-256) and a NIST SP 800-38D GCM tag vector.
// They run UNCHANGED on both tiers, so a pass here is also the cross-tier
// byte-agreement proof.

test "RFC 8291 appendix A: ECDH shared secret, both directions, both spellings" {
  let as_private = bytes_of("c9f58f89813e9f8e872e71f42aa64e1757c9254dcc62b72ddc010bb4043ea11c")
  let as_public = bytes_of("04fe33f4ab0dea71914db55823f73b54948f41306d920732dbb9a59a53286482200e597a7b7bc260ba1c227998580992e93973002f3012a28ae8f06bbb78e5ec0f")
  let ua_private = bytes_of("ab5757a70dd4a53e553a6bbf71ffefea2874ec07a6b379e3c48f895a02dc33de")
  let ua_public = bytes_of("042571b2becdfde360551aaf1ed0f4cd366c11cebe555f89bcb7b186a53339173168ece2ebe018597bd30479b86e3c8f8eced577ca59187e9246990db682008b0e")
  let expected = bytes_of("932acbd63208387133837b0cd995911c3441eb66000998614a592727aef6912b")
  let s1 = p256_ecdh(as_private, ua_public)
  let s2 = p256_ecdh(ua_private, as_public)
  assert s1 == Ok(expected)
  assert s2 == Ok(expected)
  assert s1 == s2
  // the 64-byte raw X||Y spelling of the same peer key
  let ua_public_raw = bytes_of("2571b2becdfde360551aaf1ed0f4cd366c11cebe555f89bcb7b186a53339173168ece2ebe018597bd30479b86e3c8f8eced577ca59187e9246990db682008b0e")
  let s3 = p256_ecdh(as_private, ua_public_raw)
  assert s3 == Ok(expected)
}

test "RFC 8291 appendix A: public key derivation from the private scalar" {
  let as_private = bytes_of("c9f58f89813e9f8e872e71f42aa64e1757c9254dcc62b72ddc010bb4043ea11c")
  let expected = bytes_of("04fe33f4ab0dea71914db55823f73b54948f41306d920732dbb9a59a53286482200e597a7b7bc260ba1c227998580992e93973002f3012a28ae8f06bbb78e5ec0f")
  let derived = p256_public_key(as_private)
  assert derived == Ok(expected)
}

test "RFC 8291 appendix A: AES-128-GCM ciphertext with the tag appended" {
  let cek = bytes_of("a088555b4e0c45dcb65cdf4288a2f14e")
  let nonce = bytes_of("e21ffde6495727913faa7a0d")
  let padded = bytes_of("5768656e20492067726f772075702c20492077616e7420746f20626520612077617465726d656c6f6e02")
  let expected = bytes_of("f297de5b429bba7153d3a4ae0caa091fd425f3b4b5414add8ab37a19c1bbb05cf5cb5b2a2e0562d558635641ec52812c6c8ff42e95ccb86be7cd")
  let encrypted = aes128gcm_encrypt(cek, nonce, padded)
  assert encrypted == Ok(expected)
}

test "NIST SP 800-38D: AES-128-GCM empty plaintext yields the tag alone" {
  let key = bytes_of("00000000000000000000000000000000")
  let nonce = bytes_of("000000000000000000000000")
  let expected = bytes_of("58e2fccefa7e3061367f1d57a4e7455a")
  let encrypted = aes128gcm_encrypt(key, nonce, bytes_from_list([]))
  assert encrypted == Ok(expected)
}

test "RFC 6979 A.2.5: deterministic ES256 signature, message sample" {
  let x = bytes_of("c9afa9d845ba75166b5c215767b1d6934e50c3db36e89b127b8a622b120f6721")
  let expected_sig = bytes_of("efd48b2aacb6a8fd1140dd9cd45e81d69d2c877b56aaf991c34d0ea84eaf3716f7cb1c942d657c41d436c7a1b6e29f65f3e900dbb9aff4064dc4ab2f843acda8")
  let expected_pub = bytes_of("0460fed4ba255a9d31c961eb74c6356d68c049b8923b61fa6ce669622e60f29fb67903fe1008b8bc99a41ae9e95628bc64f2f1b20c2d7e9f5177a3c294d4462299")
  let message = bytes_of("73616d706c65")
  let sig = es256_sign(x, message)
  assert sig == Ok(expected_sig)
  let pubkey = p256_public_key(x)
  assert pubkey == Ok(expected_pub)
}

test "RFC 6979 A.2.5: deterministic ES256 signature, message test" {
  let x = bytes_of("c9afa9d845ba75166b5c215767b1d6934e50c3db36e89b127b8a622b120f6721")
  let expected_sig = bytes_of("f1abb023518351cd71d881567b1ea663ed3efcf6c5132b354f28d3b0b7d38367019f4113742a2b14bd25926b49c649155f267e60d3814b4c0cc84250e46f0083")
  let message = bytes_of("74657374")
  let sig = es256_sign(x, message)
  assert sig == Ok(expected_sig)
}

test "keygen: distinct draws, ECDH agreement, random bytes width" {
  let k1 = p256_generate_private_key()
  let k2 = p256_generate_private_key()
  assert k1 != k2
  let pub1 = p256_public_key(k1)
  let pub2 = p256_public_key(k2)
  let pub1_bytes = match pub1 {
    Ok(b) => b,
    Err(e) => bytes_from_list([]),
  }
  let pub2_bytes = match pub2 {
    Ok(b) => b,
    Err(e) => bytes_from_list([]),
  }
  assert bytes_to_list(pub1_bytes).length() == 65
  assert bytes_to_list(pub2_bytes).length() == 65
  // the classic agreement check: both sides derive the same shared secret
  let s1 = p256_ecdh(k1, pub2_bytes)
  let s2 = p256_ecdh(k2, pub1_bytes)
  assert s1 == s2
  let salt_bytes = random_bytes(16)
  assert bytes_to_list(salt_bytes).length() == 16
  assert random_bytes(0) == bytes_from_list([])
  assert random_bytes(16) != random_bytes(16)
  // the pub fn wrappers reach the emission doors outside effect position
  assert bytes_to_list(salt(8)).length() == 8
  let k3 = fresh_key()
  assert k3 != k1
}

test "refusals carry stable codes and static messages" {
  let short = bytes_of("c9f58f89")
  let bad_key = p256_public_key(short)
  assert bad_key == Err({ code: "bad-length", message: "a P-256 private key is 32 bytes, got 4" })
  let zero = bytes_of("0000000000000000000000000000000000000000000000000000000000000000")
  let bad_scalar = p256_public_key(zero)
  assert bad_scalar == Err({ code: "bad-private-key", message: "a P-256 private scalar must lie in [1, n)" })
  let as_private = bytes_of("c9f58f89813e9f8e872e71f42aa64e1757c9254dcc62b72ddc010bb4043ea11c")
  let off_curve = bytes_of("04fe33f4ab0dea71914db55823f73b54948f41306d920732dbb9a59a53286482200e597a7b7bc260ba1c227998580992e93973002f3012a28ae8f06bbb78e5ec0e")
  let bad_peer = p256_ecdh(as_private, off_curve)
  assert bad_peer == Err({ code: "bad-public-key", message: "the peer public key is not a point on the P-256 curve" })
  let wrong_width_peer = bytes_of("04fe33f4ab0dea71914db55823f73b54948f41306d920732dbb9a59a53286482")
  let bad_width = p256_ecdh(as_private, wrong_width_peer)
  assert bad_width == Err({ code: "bad-public-key", message: "a P-256 public key is 65 bytes (04||X||Y) or 64 bytes (X||Y), got 32" })
  let cek = bytes_of("a088555b4e0c45dcb65cdf4288a2f14e")
  let short_nonce = bytes_of("e21ffde6")
  let bad_nonce = aes128gcm_encrypt(cek, short_nonce, bytes_from_list([]))
  assert bad_nonce == Err({ code: "bad-length", message: "an AES-GCM nonce is 12 bytes, got 4" })
  let short_cek = bytes_of("a088555b4e0c45dc")
  let bad_cek = aes128gcm_encrypt(short_cek, bytes_of("e21ffde6495727913faa7a0d"), bytes_from_list([]))
  assert bad_cek == Err({ code: "bad-length", message: "an AES-128 key is 16 bytes, got 8" })
  let bad_sign_key = es256_sign(short, bytes_of("73616d706c65"))
  assert bad_sign_key == Err({ code: "bad-length", message: "a P-256 private key is 32 bytes, got 4" })
}
"""


@pytest.fixture(scope="module")
def crypto_ir(tmp_path_factory):
    d = tmp_path_factory.mktemp("crypto_consumer")
    (d / "stdlib").mkdir()
    shutil.copy(STDLIB, d / "stdlib" / "crypto.rvl")
    # crypto.rvl `use`s the base64url module for its hex/digest bridge
    shutil.copy(BASE64, d / "stdlib" / "base64.rvl")
    # the consumer composes hex_to_bytes with bytes_from_list for its vectors
    shutil.copy(BYTES, d / "stdlib" / "bytes.rvl")
    main = d / "main.rvl"
    main.write_text(CONSUMER, encoding="utf-8")
    return compile_files([str(main)])


# ---------------------------------------------------------------- the module

def test_module_imports_and_externs_reach_the_ir(crypto_ir):
    externs = {e["name"]: e for e in crypto_ir["externs"]}
    assert set(externs) == {
        "sha256", "hmac_sha256", "ct_equal", "random_token",
        "random_bytes", "p256_generate_private_key", "p256_public_key_raw",
        "p256_ecdh", "es256_sign_raw", "aes128gcm_encrypt_raw",
        # the consumer's own bytes.rvl imports ride along in the same IR
        "bytes_from_list", "bytes_to_list",
    }
    # the DESIGNED classifications (the item's central decision)
    assert externs["sha256"]["class"] == "pure"
    assert externs["hmac_sha256"]["class"] == "pure"
    assert externs["ct_equal"]["class"] == "pure"
    # an entropy draw is a non-revertible boundary crossing, not `pure` and not
    # an `acquire`-with-trivial-undo (module header rationale)
    assert externs["random_token"]["class"] == "emission"
    assert externs["random_bytes"]["class"] == "emission"
    assert externs["p256_generate_private_key"]["class"] == "emission"
    # the deterministic web-push doors are pure total functions of their inputs
    assert externs["p256_public_key_raw"]["class"] == "pure"
    assert externs["p256_ecdh"]["class"] == "pure"
    assert externs["es256_sign_raw"]["class"] == "pure"
    assert externs["aes128gcm_encrypt_raw"]["class"] == "pure"
    # signatures
    assert externs["sha256"]["returns"] == "Str"
    assert externs["hmac_sha256"]["returns"] == "Str"
    assert externs["ct_equal"]["returns"] == "Bool"
    assert externs["random_token"]["returns"] == "Str"
    assert externs["random_bytes"]["returns"] == "Bytes"
    # the Secret[Bytes] typing reaches the IR as designed: the key generator
    # and the ECDH door mint the confidential origin on their returns, and
    # every door that consumes a private key or an AES key declares the param
    assert externs["p256_generate_private_key"]["secret_return"] is True
    assert externs["p256_ecdh"]["secret_return"] is True
    assert externs["p256_public_key_raw"]["params"][0]["secret"] is True
    assert externs["p256_ecdh"]["params"][0]["secret"] is True
    assert externs["es256_sign_raw"]["params"][0]["secret"] is True
    assert externs["aes128gcm_encrypt_raw"]["params"][0]["secret"] is True
    assert "secret" not in externs["aes128gcm_encrypt_raw"]["params"][1]
    # py + ts are the item-272 exit bar
    for e in crypto_ir["externs"]:
        assert set(e["bodies"]) == {"py", "ts"}, e["name"]


def test_module_file_is_the_documented_surface():
    text = STDLIB.read_text(encoding="utf-8")
    assert "pub extern pure fn sha256(data: Str) -> Str" in text
    assert "pub extern pure fn hmac_sha256(key: Str, data: Str) -> Str" in text
    assert "pub extern pure fn ct_equal(a: Str, b: Str) -> Bool" in text
    # the classification decision is the design — pin its spelling
    assert "pub extern emission fn random_token(n: Int) -> Str" in text
    # the hex/base64url bridge (issue #3501)
    assert 'use "stdlib/base64.rvl" { Base64Error, b64url_encode_bytes }' in text
    assert "pub fn hex_to_bytes(hex: Str) -> Result[List[Int], Str]" in text
    assert "pub fn hex_to_b64url(hex: Str) -> Result[Str, Base64Error]" in text
    assert "pub fn sha256_b64url(data: Str) -> Str" in text
    # the web-push doors: spellings, classifications and the Secret typing
    assert "pub extern emission fn random_bytes(n: Int) -> Bytes" in text
    assert "pub extern emission fn p256_generate_private_key() -> Secret[Bytes]" in text
    assert "pub endorse[confidential] fn p256_public_key(private_key: Secret[Bytes]) -> Result[Bytes, CryptoError]" in text
    assert "pub extern pure fn p256_ecdh(private_key: Secret[Bytes], peer_public: Bytes) -> Result[Secret[Bytes], CryptoError]" in text
    assert "pub endorse[confidential] fn es256_sign(private_key: Secret[Bytes], message: Bytes) -> Result[Bytes, CryptoError]" in text
    assert "pub endorse[confidential] fn aes128gcm_encrypt(key: Secret[Bytes], nonce: Bytes, plaintext: Bytes) -> Result[Bytes, CryptoError]" in text
    assert "pub type CryptoError = { code: Str, message: Str }" in text


# ---------------------------------------------------------------- py tier

def test_py_tier_computes_the_right_values(crypto_ir):
    # run_py executes the consumer's `test` blocks in-process (no cordis needed
    # for plain test blocks); every known-vector assertion must hold.
    verdict, detail = run_py(crypto_ir)
    assert verdict == "pass", detail


def test_py_tier_pure_fallback_paths_compute_the_same_values(crypto_ir, monkeypatch):
    """Every py door falls back to its pure-Python body when `cryptography`
    is not importable, and both paths are byte-identical by construction
    (RFC 6979 on both signing paths, standard ECDH and GCM elsewhere). This
    runs the same consumer with the import blocked, so the fallback bodies —
    not only the OpenSSL ones — are pinned against the published vectors on
    every machine, including ones that have the optional extra installed."""
    for name in list(sys.modules):
        if name == "cryptography" or name.startswith("cryptography."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "cryptography", None)
    verdict, detail = run_py(crypto_ir)
    assert verdict == "pass", detail


def test_pure_fallbacks_agree_with_openssl_on_random_inputs(crypto_ir):
    """Differential pin for the pure-Python fallback bodies: on random inputs
    they must produce exactly the bytes OpenSSL produces. This is the standard
    the repo holds a P-256 implementation to — tests/test_ecdsa_differential.py
    does the same for tee_quote, and docs/design/555-asymmetric-peer-identity.md
    asks for a differential before an asymmetric primitive publishes to revl
    programs. The fixed vectors pin both paths; this pins pure == host on
    inputs nobody published, in both spellings of the peer key, plus the
    keygen width invariant (every draw a full 32-byte valid scalar whose
    public key OpenSSL agrees with)."""
    import random
    import types

    from revl.test import BACKENDS, _emitter

    if str(BACKENDS / "python") not in sys.path:
        sys.path.insert(0, str(BACKENDS / "python"))
    source = _emitter("python").emit(crypto_ir)
    module = types.ModuleType("revl_crypto_differential")
    exec(compile(source, "<revl-differential>", "exec"), module.__dict__)

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    n = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
    rng = random.Random(0xC0FFEE)

    def openssl_pub(d):
        key = ec.derive_private_key(d, ec.SECP256R1())
        return key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint)

    def openssl_ecdh(d, peer):
        key = ec.derive_private_key(d, ec.SECP256R1())
        other = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer)
        return key.exchange(ec.ECDH(), other)

    def openssl_sign(d, message):
        key = ec.derive_private_key(d, ec.SECP256R1())
        der = key.sign(message, ec.ECDSA(hashes.SHA256(), deterministic_signing=True))
        r, s = decode_dss_signature(der)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    def pure_call(fn, *args):
        """Call an emitted door with the `cryptography` import blocked, so the
        body runs its pure-Python fallback, then restore what was importable."""
        saved = {}
        for name in list(sys.modules):
            if name == "cryptography" or name.startswith("cryptography."):
                saved[name] = sys.modules.pop(name)
        sys.modules["cryptography"] = None
        try:
            return fn(*args)
        finally:
            del sys.modules["cryptography"]
            sys.modules.update(saved)

    for _ in range(16):
        d = rng.randrange(1, n)
        priv = d.to_bytes(32, "big")
        message = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 48)))
        got = pure_call(module.es256_sign_raw, priv, message)
        assert isinstance(got, module.Ok) and got.value == openssl_sign(d, message)
        got = pure_call(module.p256_public_key_raw, priv)
        assert isinstance(got, module.Ok) and got.value == openssl_pub(d)
        peer = openssl_pub(rng.randrange(1, n))
        want = openssl_ecdh(d, peer)
        got = pure_call(module.p256_ecdh, priv, peer)
        assert isinstance(got, module.Ok) and got.value == want
        # the 64-byte raw X||Y spelling of the same peer key
        got = pure_call(module.p256_ecdh, priv, peer[1:])
        assert isinstance(got, module.Ok) and got.value == want
        key = bytes(rng.randrange(256) for _ in range(16))
        nonce = bytes(rng.randrange(256) for _ in range(12))
        plain = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 64)))
        got = pure_call(module.aes128gcm_encrypt_raw, key, nonce, plain)
        assert isinstance(got, module.Ok) and got.value == AESGCM(key).encrypt(nonce, plain, None)

    for _ in range(64):
        k = module.p256_generate_private_key()
        assert len(k) == 32
        d = int.from_bytes(k, "big")
        assert 1 <= d < n
        got = pure_call(module.p256_public_key_raw, k)
        assert isinstance(got, module.Ok) and got.value == openssl_pub(d)


# ---------------------------------------------------------------- ts tier

#: A ts-only hammer for the keygen width invariant. Node's ECDH.getPrivateKey
#: strips leading zero bytes (OpenSSL BN_bn2bin), so about one draw in 256
#: comes back 31 bytes wide; the ts keygen body left-pads to the documented
#: 32-byte spelling. One draw cannot pin that deterministically, so this
#: derives 1000 public keys and asserts every one is the 65-byte point — a
#: missing pad fails ~98% of runs. py pads structurally (to_bytes(32) /
#: token_bytes(32)), so the hammer runs on the ts tier only.
KEYGEN_HAMMER = """\
use "stdlib/crypto.rvl" { p256_generate_private_key, p256_public_key }
use "stdlib/bytes.rvl" { bytes_from_list, bytes_to_list }

test "keygen: every draw yields a full-width scalar and public point" {
  var i = 0
  while (i < 1000) {
    let k = p256_generate_private_key()
    let pubkey = p256_public_key(k)
    let b = match pubkey {
      Ok(v) => v,
      Err(e) => bytes_from_list([]),
    }
    assert bytes_to_list(b).length() == 65
    i += 1
  }
}
"""


def test_ts_keygen_always_pads_the_scalar_to_32_bytes(tmp_path_factory):
    d = tmp_path_factory.mktemp("crypto_keygen_hammer")
    (d / "stdlib").mkdir()
    shutil.copy(STDLIB, d / "stdlib" / "crypto.rvl")
    shutil.copy(BASE64, d / "stdlib" / "base64.rvl")
    main = d / "main.rvl"
    main.write_text(KEYGEN_HAMMER, encoding="utf-8")
    ir = compile_files([str(main)])
    verdict, detail = run_ts(ir)
    if verdict == "skip":
        pytest.skip(detail)
    assert verdict == "pass", detail


def test_ts_tier_computes_the_right_values_or_skips(crypto_ir):
    # the same assertions under vitest when the toolchain is present; a missing
    # toolchain is a skip-with-reason, never a pass and never a fail (FR-5).
    verdict, detail = run_ts(crypto_ir)
    if verdict == "skip":
        pytest.skip(detail)
    assert verdict == "pass", detail
