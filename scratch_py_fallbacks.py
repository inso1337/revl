"""Scratch: pure-Python fallbacks for the crypto.rvl extern bodies.

Validates the pure paths (cryptography import blocked) against:
  * RFC 8291 appendix A (ECDH both directions, public derivation, AES-128-GCM)
  * RFC 6979 A.2.5 (P-256/SHA-256 deterministic sign + public key)
  * a NIST GCM vector (AES-128, empty plaintext)
and the host paths (cryptography present) against the same vectors.
"""
import hashlib
import hmac as hmac_mod
import secrets
import sys

# ---------------------------------------------------------------- P-256 pure
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5


def _add(left, right):
    if left is None:
        return right
    if right is None:
        return left
    x1, y1 = left
    x2, y2 = right
    if (x1 - x2) % P == 0:
        if (y1 + y2) % P == 0:
            return None
        slope = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        slope = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (slope * slope - x1 - x2) % P
    return x3, (slope * (x1 - x3) - y1) % P


def _mul(scalar, point):
    result = None
    addend = point
    while scalar:
        if scalar & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        scalar >>= 1
    return result


def _on_curve(point):
    x, y = point
    if not (0 <= x < P and 0 <= y < P):
        return False
    return (y * y - x * x * x - A * x - B) % P == 0


def _decode_point(raw):
    """65-byte SEC1 uncompressed (04||X||Y) or 64-byte raw X||Y -> point."""
    body = bytes(raw)
    if len(body) == 65 and body[0] == 4:
        body = body[1:]
    if len(body) != 64:
        raise ValueError("a P-256 public key is 65 bytes (04||X||Y) or 64 bytes (X||Y)")
    point = (int.from_bytes(body[:32], "big"), int.from_bytes(body[32:], "big"))
    if point == (0, 0):
        raise ValueError("the point at infinity is not a public key")
    if not _on_curve(point):
        raise ValueError("the public key is not a point on P-256")
    return point


def public_key_pure(priv):
    d = int.from_bytes(priv, "big")
    if not 1 <= d < N:
        raise ValueError("private scalar outside [1, n)")
    point = _mul(d, (GX, GY))
    return b"\x04" + point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def ecdh_pure(priv, peer_raw):
    d = int.from_bytes(priv, "big")
    if not 1 <= d < N:
        raise ValueError("private scalar outside [1, n)")
    point = _mul(d, _decode_point(peer_raw))
    if point is None:
        raise ValueError("the shared point is the point at infinity")
    return point[0].to_bytes(32, "big")


def _bits2int(data, qlen):
    value = int.from_bytes(data, "big")
    shift = len(data) * 8 - qlen
    return value >> shift if shift > 0 else value


def _rfc6979_k(priv, digest):
    qlen = N.bit_length()
    h1 = _bits2int(digest, qlen) % N
    bx = priv + h1.to_bytes(32, "big")
    v = b"\x01" * 32
    k = b"\x00" * 32

    def mac(key, *parts):
        m = hmac_mod.new(key, digestmod=hashlib.sha256)
        for part in parts:
            m.update(part)
        return m.digest()

    k = mac(k, v, b"\x00", bx)
    v = mac(k, v)
    k = mac(k, v, b"\x01", bx)
    v = mac(k, v)
    while True:
        t = b""
        while len(t) * 8 < qlen:
            v = mac(k, v)
            t += v
        candidate = _bits2int(t, qlen)
        if 1 <= candidate < N:
            return candidate
        k = mac(k, v, b"\x00")
        v = mac(k, v)


def es256_sign_pure(priv, message):
    d = int.from_bytes(priv, "big")
    if not 1 <= d < N:
        raise ValueError("private scalar outside [1, n)")
    digest = hashlib.sha256(bytes(message)).digest()
    e = _bits2int(digest, N.bit_length()) % N
    k = _rfc6979_k(bytes(priv), digest)
    while True:
        point = _mul(k, (GX, GY))
        if point is not None:
            r = point[0] % N
            if r != 0:
                s = (pow(k, -1, N) * (e + r * d)) % N
                if s != 0:
                    return r.to_bytes(32, "big") + s.to_bytes(32, "big")
        k = (k + 1) % N or 1


# ---------------------------------------------------------------- AES pure
_SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16"
)
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a):
    a <<= 1
    if a & 0x100:
        a ^= 0x11B
    return a & 0xFF


def _gmul8(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r


def _expand_key(key):
    """16-byte AES-128 key -> 176 bytes of round keys."""
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(words[i - 1])
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
    return [b for w in words for b in w]


def _encrypt_block(rk, block):
    """One AES-128 block encryption; rk is the 176-byte expanded key."""
    state = list(block)

    def add_round_key(rnd):
        for i in range(16):
            state[i] ^= rk[rnd * 16 + i]

    def sub_bytes():
        for i in range(16):
            state[i] = _SBOX[state[i]]

    def shift_rows():
        old = list(state)
        for r in range(4):
            for c in range(4):
                state[r + 4 * c] = old[r + 4 * ((c + r) % 4)]

    def mix_columns():
        for c in range(4):
            i = 4 * c
            s0, s1, s2, s3 = state[i], state[i + 1], state[i + 2], state[i + 3]
            state[i] = _gmul8(s0, 2) ^ _gmul8(s1, 3) ^ s2 ^ s3
            state[i + 1] = s0 ^ _gmul8(s1, 2) ^ _gmul8(s2, 3) ^ s3
            state[i + 2] = s0 ^ s1 ^ _gmul8(s2, 2) ^ _gmul8(s3, 3)
            state[i + 3] = _gmul8(s0, 3) ^ s1 ^ s2 ^ _gmul8(s3, 2)

    add_round_key(0)
    for rnd in range(1, 10):
        sub_bytes()
        shift_rows()
        mix_columns()
        add_round_key(rnd)
    sub_bytes()
    shift_rows()
    add_round_key(10)
    return bytes(state)


def _gmul128(x, y):
    """Multiply in GF(2^128) with the GCM polynomial."""
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ 0xE1000000000000000000000000000000
        else:
            v >>= 1
    return z


def _ghash(h, data):
    """GHASH over whole 16-byte blocks of data (already padded)."""
    y = 0
    h_int = int.from_bytes(h, "big")
    for off in range(0, len(data), 16):
        block = int.from_bytes(data[off:off + 16], "big")
        y = _gmul128(y ^ block, h_int)
    return y.to_bytes(16, "big")


def aes128gcm_encrypt_pure(key, nonce, plaintext):
    if len(key) != 16:
        raise ValueError("an AES-128 key is 16 bytes")
    if len(nonce) != 12:
        raise ValueError("a GCM nonce is 12 bytes")
    rk = _expand_key(bytes(key))
    h = _encrypt_block(rk, b"\x00" * 16)
    j0 = bytes(nonce) + b"\x00\x00\x00\x01"
    out = b""
    counter = int.from_bytes(j0, "big")
    for off in range(0, len(plaintext), 16):
        counter = (counter & ~0xFFFFFFFF) | ((counter + 1) & 0xFFFFFFFF)
        stream = _encrypt_block(rk, counter.to_bytes(16, "big"))
        chunk = bytes(plaintext[off:off + 16])
        out += bytes(a ^ b for a, b in zip(chunk, stream))
    # GHASH over the ciphertext (no AAD) plus the length block
    padded = out + b"\x00" * ((-len(out)) % 16)
    lengths = (0).to_bytes(8, "big") + (len(out) * 8).to_bytes(8, "big")
    s = _ghash(h, padded + lengths)
    tag_mask = _encrypt_block(rk, j0)
    tag = bytes(a ^ b for a, b in zip(s, tag_mask))
    return out + tag


# ---------------------------------------------------------------- vectors
AS_PRIV = bytes.fromhex("c9f58f89813e9f8e872e71f42aa64e1757c9254dcc62b72ddc010bb4043ea11c")
AS_PUB = bytes.fromhex("04fe33f4ab0dea71914db55823f73b54948f41306d920732dbb9a59a53286482200e597a7b7bc260ba1c227998580992e93973002f3012a28ae8f06bbb78e5ec0f")
UA_PRIV = bytes.fromhex("ab5757a70dd4a53e553a6bbf71ffefea2874ec07a6b379e3c48f895a02dc33de")
UA_PUB = bytes.fromhex("042571b2becdfde360551aaf1ed0f4cd366c11cebe555f89bcb7b186a53339173168ece2ebe018597bd30479b86e3c8f8eced577ca59187e9246990db682008b0e")
ECDH_SECRET = bytes.fromhex("932acbd63208387133837b0cd995911c3441eb66000998614a592727aef6912b")
CEK = bytes.fromhex("a088555b4e0c45dcb65cdf4288a2f14e")
NONCE = bytes.fromhex("e21ffde6495727913faa7a0d")
PADDED = bytes.fromhex("5768656e20492067726f772075702c20492077616e7420746f20626520612077617465726d656c6f6e02")
CIPHERTEXT = bytes.fromhex("f297de5b429bba7153d3a4ae0caa091fd425f3b4b5414add8ab37a19c1bbb05cf5cb5b2a2e0562d558635641ec52812c6c8ff42e95ccb86be7cd")
RFC_X = bytes.fromhex("C9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721")
RFC_PUB = bytes.fromhex("0460FED4BA255A9D31C961EB74C6356D68C049B8923B61FA6CE669622E60F29FB67903FE1008B8BC99A41AE9E95628BC64F2F1B20C2D7E9F5177A3C294D4462299")
RFC_SIG = bytes.fromhex("EFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716F7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8")
# NIST GCM: AES-128, zero key, zero 12-byte nonce, empty plaintext
NIST_TAG = bytes.fromhex("58e2fccefa7e3061367f1d57a4e7455a")


def check(label, fn):
    try:
        fn()
        print("PASS", label)
    except Exception as error:
        print("FAIL", label, type(error).__name__, error)


def pure_suite():
    check("pure pub derive RFC8291", lambda: (_ for _ in ()).throw(AssertionError()) if public_key_pure(AS_PRIV) != AS_PUB else None)
    check("pure pub derive RFC6979", lambda: (_ for _ in ()).throw(AssertionError()) if public_key_pure(RFC_X) != RFC_PUB else None)
    check("pure ecdh as->ua", lambda: (_ for _ in ()).throw(AssertionError()) if ecdh_pure(AS_PRIV, UA_PUB) != ECDH_SECRET else None)
    check("pure ecdh ua->as", lambda: (_ for _ in ()).throw(AssertionError()) if ecdh_pure(UA_PRIV, AS_PUB) != ECDH_SECRET else None)
    check("pure ecdh accepts 64-byte raw point", lambda: (_ for _ in ()).throw(AssertionError()) if ecdh_pure(AS_PRIV, UA_PUB[1:]) != ECDH_SECRET else None)
    check("pure aes-gcm RFC8291", lambda: (_ for _ in ()).throw(AssertionError()) if aes128gcm_encrypt_pure(CEK, NONCE, PADDED) != CIPHERTEXT else None)
    check("pure aes-gcm NIST empty", lambda: (_ for _ in ()).throw(AssertionError()) if aes128gcm_encrypt_pure(b"\x00" * 16, b"\x00" * 12, b"") != NIST_TAG else None)
    check("pure es256 sign RFC6979", lambda: (_ for _ in ()).throw(AssertionError()) if es256_sign_pure(RFC_X, b"sample") != RFC_SIG else None)


def host_suite():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    def pub(priv):
        key = ec.derive_private_key(int.from_bytes(priv, "big"), ec.SECP256R1())
        return key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)

    def ecdh(priv, peer):
        key = ec.derive_private_key(int.from_bytes(priv, "big"), ec.SECP256R1())
        other = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer)
        return key.exchange(ec.ECDH(), other)

    def sign(priv, message):
        key = ec.derive_private_key(int.from_bytes(priv, "big"), ec.SECP256R1())
        der = key.sign(message, ec.ECDSA(hashes.SHA256(), deterministic_signing=True))
        r, s = decode_dss_signature(der)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    check("host pub derive RFC8291", lambda: (_ for _ in ()).throw(AssertionError()) if pub(AS_PRIV) != AS_PUB else None)
    check("host ecdh as->ua", lambda: (_ for _ in ()).throw(AssertionError()) if ecdh(AS_PRIV, UA_PUB) != ECDH_SECRET else None)
    check("host aes-gcm RFC8291", lambda: (_ for _ in ()).throw(AssertionError()) if AESGCM(CEK).encrypt(NONCE, PADDED, None) != CIPHERTEXT else None)
    check("host aes-gcm NIST empty", lambda: (_ for _ in ()).throw(AssertionError()) if AESGCM(b"\x00" * 16).encrypt(b"\x00" * 12, b"", None) != NIST_TAG else None)
    check("host es256 sign RFC6979", lambda: (_ for _ in ()).throw(AssertionError()) if sign(RFC_X, b"sample") != RFC_SIG else None)
    # cross: pure vs host agreement on random inputs
    import os
    for i in range(3):
        priv = secrets.token_bytes(32)
        d = int.from_bytes(priv, "big") % (N - 1) + 1
        priv = d.to_bytes(32, "big")
        msg = os.urandom(64)
        check(f"cross sign agree {i}", lambda: (_ for _ in ()).throw(AssertionError()) if es256_sign_pure(priv, msg) != sign(priv, msg) else None)
        check(f"cross pub agree {i}", lambda: (_ for _ in ()).throw(AssertionError()) if public_key_pure(priv) != pub(priv) else None)
        key = os.urandom(16)
        nonce = os.urandom(12)
        data = os.urandom(100)
        check(f"cross aes agree {i}", lambda: (_ for _ in ()).throw(AssertionError()) if aes128gcm_encrypt_pure(key, nonce, data) != AESGCM(key).encrypt(nonce, data, None) else None)
        peer = pub(os.urandom(32))
        check(f"cross ecdh agree {i}", lambda: (_ for _ in ()).throw(AssertionError()) if ecdh_pure(priv, peer) != ecdh(priv, peer) else None)


if __name__ == "__main__":
    print("== pure paths (no cryptography) ==")
    pure_suite()
    print("== host paths + cross agreement ==")
    host_suite()
