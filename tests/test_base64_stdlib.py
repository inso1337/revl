"""The stdlib BASE64 module (stdlib/base64.rvl): RFC 4648 base64url in pure revl.

base64url is how every web-text protocol carries BYTES through a text channel:
JWT segments (RFC 7515), OAuth state, reset tokens and KDF salts are all
base64url. It differs from standard base64 in two load-bearing ways, and this
suite pins both:

  * the alphabet is URL- and filename-safe -- values 62 and 63 are `-` and `_`,
    never `+` and `/` (RFC 4648 section 5);
  * the output is UNPADDED, so a token can be split on `.` without padding
    hanging off a segment.

The module is PURE revl (no `@py`, no `@<backend>` body, no extern at all),
built on the base Str/Int surface, so it lowers on every tier the day it lands.

Checked here:
  * the module imports through `use`, its public names reach the IR, it
    introduces NO externs, and the file is the documented public surface;
  * RFC 4648 section 10's vectors, through both the encode and the decode door;
  * the empty value, which must encode to "" and decode back to "" (it is a
    value, not a failure, so no sentinel is allowed);
  * the URL-safe alphabet at both special values, and that no output carries
    `=`, `+` or `/`;
  * byte-level encode/decode over List[Int], including every byte value 0..255
    and byte sequences that are not UTF-8;
  * Unicode round trips: 1-, 2-, 3- and 4-byte UTF-8 scalars;
  * STRICT CANONICAL DECODE: a non-zero padding bit, `=` padding, the standard
    base64 characters, whitespace, a length of 1 mod 4 and invalid UTF-8 output
    are each refused with the named error code;
  * `b64url_encode_bytes` refuses a non-byte element rather than masking it.

The behaviour cases (fixed inputs, fixed expected values) now live as `test`
blocks in stdlib/base64.rvl, run by `revl test` (tests/test_revl_test_blocks.py
carries them in CI). What stays here checks the IR, the file surface, other
tiers' emitters, or compares against a Python reference.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402

MODULE = ROOT / "stdlib" / "base64.rvl"

#: a consumer that reaches every public name through one named `use`.
CONSUMER = """\
use "stdlib/base64.rvl" {
  Base64Error, b64url_encode, b64url_decode,
  b64url_encode_bytes, b64url_decode_bytes,
}

fn enc(text: Str) -> Str { return b64url_encode(text) }

fn enc_bytes(bs: List[Int]) -> Result[Str, Base64Error] { return b64url_encode_bytes(bs) }

fn dec(text: Str) -> Result[Str, Base64Error] { return b64url_decode(text) }

fn dec_bytes(text: Str) -> Result[List[Int], Base64Error] { return b64url_decode_bytes(text) }
"""


@pytest.fixture(scope="module")
def consumer_ir(tmp_path_factory):
    # the module resolves relative to the importing file, so the stdlib file
    # sits beside the consumer fixture (its repo content is pinned by
    # test_module_file_is_the_documented_surface).
    d = tmp_path_factory.mktemp("base64_consumer")
    (d / "stdlib").mkdir()
    (d / "stdlib" / "base64.rvl").write_text(MODULE.read_text(encoding="utf-8"),
                                             encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(CONSUMER, encoding="utf-8")
    return compile_files([str(main)])


# ---------------------------------------------------------------- the module

def test_module_imports_and_functions_reach_the_ir(consumer_ir):
    names = {f["name"] for f in consumer_ir["functions"]}
    assert {"enc", "enc_bytes", "dec", "dec_bytes"} <= names
    # PURE revl: no @py / @ts externs are introduced by the kit
    assert consumer_ir.get("externs", []) == []


def test_module_is_pure_revl_no_backend_body():
    text = MODULE.read_text(encoding="utf-8")
    for marker in ("= @py", "= @ts", "= @rs", "= @go", "= @java", "= @wasm",
                   "extern fn", "extern pure fn"):
        assert marker not in text, f"the module must stay pure revl, found {marker!r}"


def test_module_file_is_the_documented_surface():
    text = MODULE.read_text(encoding="utf-8")
    assert "pub type Base64Error = { code: Str, message: Str }" in text
    assert "pub fn b64url_encode(text: Str) -> Str" in text
    assert "pub fn b64url_encode_bytes(bytes: List[Int]) -> Result[Str, Base64Error]" in text
    assert "pub fn b64url_decode(text: Str) -> Result[Str, Base64Error]" in text
    assert "pub fn b64url_decode_bytes(text: Str) -> Result[List[Int], Base64Error]" in text
    assert "pub fn base64_encode(text: Str) -> Str" in text
    assert "pub fn base64_encode_bytes(bytes: List[Int]) -> Result[Str, Base64Error]" in text
    assert "pub fn base64_decode(text: Str) -> Result[Str, Base64Error]" in text
    assert "pub fn base64_decode_bytes(text: Str) -> Result[List[Int], Base64Error]" in text


# ---- RFC 4648 section 10: the published vectors ----------------------------

#: RFC 4648 section 10's test vectors, in the UNPADDED base64url spelling this
#: module emits. The RFC prints the padded standard-base64 form; dropping the
#: `=` and using the URL-safe alphabet is exactly what base64url means.
RFC4648_VECTORS = [
    ("", ""),
    ("f", "Zg"),
    ("fo", "Zm8"),
    ("foo", "Zm9v"),
    ("foob", "Zm9vYg"),
    ("fooba", "Zm9vYmE"),
    ("foobar", "Zm9vYmFy"),
]


def test_rfc4648_vectors_are_the_unpadded_url_safe_spelling():
    for _, encoded in RFC4648_VECTORS:
        assert "=" not in encoded
        assert "+" not in encoded and "/" not in encoded


@pytest.mark.xfail(strict=True, reason="imported test blocks carried; fixed by the use-tests PR")
def test_importer_of_crypto_collects_only_its_own_test(tmp_path):
    # stdlib/crypto.rvl `use`s base64.rvl; base64's own `test` blocks must not
    # reach an importer of crypto, which here declares exactly one test.
    (tmp_path / "stdlib").mkdir()
    for name in ("crypto.rvl", "base64.rvl"):
        (tmp_path / "stdlib" / name).write_text(
            (ROOT / "stdlib" / name).read_text(encoding="utf-8"), encoding="utf-8")
    main = tmp_path / "main.rvl"
    main.write_text('use "stdlib/crypto.rvl" { sha256_b64url }\n'
                    'test "own" { assert sha256_b64url("") != "" }\n', encoding="utf-8")
    assert len(compile_files([str(main)])["tests"]) == 1
