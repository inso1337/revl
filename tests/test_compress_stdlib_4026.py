"""Issue #4026: DEFLATE, CRC-32 and SHA-256 of bytes in the stdlib, so a zip
(and so a docx or xlsx) can be written in revl.

WHAT WAS WRONG. The stdlib had no raw DEFLATE, no CRC-32 and only a SHA-256 of
the UTF-8 of a `Str`, so a zip member could not be compressed or checksummed
in revl and the digest of a binary output could not be taken.

WHAT HOLDS NOW. `stdlib/compress.rvl` has `deflate_raw(data, level) -> Bytes`
(level 0 pure revl stored blocks, 1..9 host zlib), the bounded
`inflate_raw(data, max_out) -> Result[Bytes, Str]` and `crc32(data) -> Int`;
`stdlib/crypto.rvl` has `sha256_bytes(data) -> Str`.

Checked here on py (compile, emit, exec the consumer) and ts (emit, run under
node): known answers (CRC-32 of "123456789", FIPS SHA-256 of "" and "abc",
SHA-256 of non-UTF-8 bytes), round trips through the host inflater and through
`inflate_raw` for empty, small and 100 KB inputs at every level, py and ts
level-0 output byte-identical (levels 1..9 cross-inflate: the bytes depend on
the host zlib build), the `inflate_raw` bound, and the issue's
acceptance: a two-member zip built in revl reads back with the host zip reader
and `sha256_bytes` of it equals the host digest.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import types
import zipfile
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from revl import compile_files  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402

TS_EMIT = backend_emitter("typescript")
MODULES = ("compress.rvl", "crypto.rvl", "base64.rvl", "bytes.rvl")

CONSUMER = """\
use "stdlib/compress.rvl" { deflate_raw, inflate_raw, crc32 }
use "stdlib/crypto.rvl" { sha256_bytes }
use "stdlib/bytes.rvl" { bytes_from_list, bytes_to_list }

pub fn t_deflate(b: Bytes, level: Int) -> Bytes { return deflate_raw(b, level) }
pub fn t_inflate(b: Bytes, max_out: Int) -> Result[Bytes, Str] { return inflate_raw(b, max_out) }
pub fn t_crc(b: Bytes) -> Int { return crc32(b) }
pub fn t_sha(b: Bytes) -> Str { return sha256_bytes(b) }

fn le16(x: Int) -> List[Int] { return [x % 256, x.div_trunc(256) % 256] }
fn le32(x: Int) -> List[Int] {
  return [x % 256, x.div_trunc(256) % 256, x.div_trunc(65536) % 256, x.div_trunc(16777216) % 256]
}

// One member's local header and data, and its central directory record,
// as List[Int] (the layout is numbers; `Bytes.concat` does not lower on ts).
fn local_part(name: List[Int], data: Bytes, comp: Bytes, crc: Int) -> List[Int] {
  var h: List[Int] = le32(67324752)
  h = h.concat(le16(20)).concat(le16(0)).concat(le16(8)).concat(le16(0)).concat(le16(33))
  h = h.concat(le32(crc)).concat(le32(comp.length())).concat(le32(data.length()))
  h = h.concat(le16(name.length())).concat(le16(0))
  return h.concat(name).concat(bytes_to_list(comp))
}

fn central_part(name: List[Int], data: Bytes, comp: Bytes, crc: Int, offset: Int) -> List[Int] {
  var h: List[Int] = le32(33639248)
  h = h.concat(le16(20)).concat(le16(20)).concat(le16(0)).concat(le16(8))
  h = h.concat(le16(0)).concat(le16(33))
  h = h.concat(le32(crc)).concat(le32(comp.length())).concat(le32(data.length()))
  h = h.concat(le16(name.length())).concat(le16(0)).concat(le16(0))
  h = h.concat(le16(0)).concat(le16(0)).concat(le32(0)).concat(le32(offset))
  return h.concat(name)
}

pub fn t_zip2(n1: Bytes, d1: Bytes, n2: Bytes, d2: Bytes) -> Bytes {
  let c1 = deflate_raw(d1, 6)
  let c2 = deflate_raw(d2, 9)
  let k1 = crc32(d1)
  let k2 = crc32(d2)
  let m1 = bytes_to_list(n1)
  let m2 = bytes_to_list(n2)
  let l1 = local_part(m1, d1, c1, k1)
  let l2 = local_part(m2, d2, c2, k2)
  let cd = central_part(m1, d1, c1, k1, 0).concat(central_part(m2, d2, c2, k2, l1.length()))
  var e: List[Int] = le32(101010256)
  e = e.concat(le16(0)).concat(le16(0)).concat(le16(2)).concat(le16(2))
  e = e.concat(le32(cd.length())).concat(le32(l1.length() + l2.length())).concat(le16(0))
  return bytes_from_list(l1.concat(l2).concat(cd).concat(e))
}
"""

SMALL = b"hello, hello, hello world\n"
BIG = bytes((i * 7 + i // 13) % 256 for i in range(70000)) + b"word " * 6000  # 100 KB
INPUTS = {"empty": b"", "small": SMALL, "big": BIG}
LEVELS = (0, 1, 6, 9)


def _tree(d: Path) -> Path:
    (d / "stdlib").mkdir(exist_ok=True)
    for name in MODULES:
        (d / "stdlib" / name).write_text(
            (ROOT / "stdlib" / name).read_text(encoding="utf-8"), encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(CONSUMER, encoding="utf-8")
    return main


def _raw_inflate(b: bytes) -> bytes:
    d = zlib.decompressobj(-15)
    out = d.decompress(b) + d.flush()
    assert d.eof
    return out


class _Ok:
    def __init__(self, value=None):
        self.value = value


class _Err:
    def __init__(self, value=None):
        self.value = value


@pytest.fixture(scope="module")
def ns(tmp_path_factory):
    main = _tree(tmp_path_factory.mktemp("compress_consumer"))
    ir = compile_files([str(main)])
    spec = importlib.util.spec_from_file_location(
        "pyemit_compress", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    stub.Ok, stub.Err = _Ok, _Err
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "compress.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


def _ok(r):
    assert type(r).__name__ == "_Ok", r
    return r.value


def _err(r) -> str:
    assert type(r).__name__ == "_Err", r
    return r.value


# ------------------------------------------------------------------ py tier

def test_crc32_known_answer(ns):
    assert ns["t_crc"](b"123456789") == 0xCBF43926
    assert ns["t_crc"](b"") == 0
    assert ns["t_crc"](BIG) == zlib.crc32(BIG) & 0xFFFFFFFF


def test_sha256_bytes_fips_and_binary(ns):
    assert ns["t_sha"](b"") == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
    assert ns["t_sha"](b"abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
    assert ns["t_sha"](b"\xff\x00") == hashlib.sha256(b"\xff\x00").hexdigest()


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("name", sorted(INPUTS))
def test_deflate_round_trips(ns, name, level):
    data = INPUTS[name]
    comp = ns["t_deflate"](data, level)
    assert _raw_inflate(comp) == data
    assert _ok(ns["t_inflate"](comp, len(data))) == data


def test_level0_is_stored_blocks_of_65535(ns):
    comp = ns["t_deflate"](BIG, 0)
    # two stored blocks: 65535 bytes then the rest, final bit on the second
    assert comp[0] == 0 and comp[1:3] == b"\xff\xff"
    rest = len(BIG) - 65535
    assert comp[5 + 65535] == 1
    assert int.from_bytes(comp[5 + 65536:5 + 65538], "little") == rest
    assert ns["t_deflate"](b"", 0) == b"\x01\x00\x00\xff\xff"


def test_level_out_of_range_is_refused(ns):
    for bad in (-1, 10):
        with pytest.raises(ValueError) as excinfo:
            ns["t_deflate"](b"x", bad)
        assert "deflate_raw" in str(excinfo.value)


def test_inflate_raw_is_bounded(ns):
    comp = ns["t_deflate"](b"\x00" * 100000, 9)
    assert "max_out" in _err(ns["t_inflate"](comp, 99999))
    assert len(_ok(ns["t_inflate"](comp, 100000))) == 100000
    assert "ends early" in _err(ns["t_inflate"](comp[:-1], 100000))
    assert "malformed" in _err(ns["t_inflate"](b"\xff\xff\xff", 100))
    # bytes after the end of the stream are ignored, as a zip member's are
    assert _ok(ns["t_inflate"](ns["t_deflate"](b"abc", 6) + b"\x01\x02\x03", 3)) == b"abc"
    assert _ok(ns["t_inflate"](ns["t_deflate"](b"", 6), 0)) == b""
    assert "max_out" in _err(ns["t_inflate"](ns["t_deflate"](b"a", 6), 0))
    assert len(_ok(ns["t_inflate"](comp, 2 ** 70))) == 100000
    assert "negative" in _err(ns["t_inflate"](comp, -1))
    # the malformed text carries zlib's reason only, the same as the ts tier's
    assert _err(ns["t_inflate"](b"\xff\xff\xff", 100)) == (
        "inflate_raw: malformed deflate stream: invalid block type")


@pytest.mark.parametrize("size", [65535, 65536])
def test_level0_block_boundary(ns, size):
    data = bytes(i % 251 for i in range(size))
    comp = ns["t_deflate"](data, 0)
    if size == 65535:
        # exactly one full block, final
        assert comp[:5] == b"\x01\xff\xff\x00\x00" and len(comp) == 5 + 65535
    else:
        # a full non-final block, then a final block of one byte
        assert comp[:5] == b"\x00\xff\xff\x00\x00"
        assert comp[5 + 65535:5 + 65540] == b"\x01\x01\x00\xfe\xff"
    assert _raw_inflate(comp) == data
    assert _ok(ns["t_inflate"](comp, size)) == data


def test_zip_built_in_revl_reads_back(ns):
    blob = ns["t_zip2"](b"word/document.xml", b"<w:document/>" * 50,
                        b"[Content_Types].xml", SMALL)
    zf = zipfile.ZipFile(io.BytesIO(blob))
    assert zf.testzip() is None
    assert zf.read("word/document.xml") == b"<w:document/>" * 50
    assert zf.read("[Content_Types].xml") == SMALL
    assert ns["t_sha"](blob) == hashlib.sha256(blob).hexdigest()


# ------------------------------------------------------------------ ts tier

def _node() -> str | None:
    for cand in ("/opt/homebrew/bin/node", shutil.which("node")):
        if cand and os.path.exists(cand):
            out = subprocess.run([cand, "--version"], capture_output=True, text=True)
            major = int(out.stdout.strip().lstrip("v").split(".")[0] or 0)
            if major >= 22:
                return cand
    return None


NODE = _node()

PROBE = r"""
import('./app.ts').then(m => {
  const h = (s) => Uint8Array.from(Buffer.from(s, 'hex'));
  const x = (b) => Buffer.from(b).toString('hex');
  const inp = JSON.parse(process.env.INPUTS);
  const out = {};
  out.crc = String(m.t_crc(new TextEncoder().encode('123456789')));
  out.sha = [m.t_sha(new Uint8Array(0)), m.t_sha(new TextEncoder().encode('abc')), m.t_sha(h('ff00'))];
  out.deflate = {};
  out.inflate = {};
  for (const [k, v] of Object.entries(inp)) for (const l of [0n, 1n, 6n, 9n]) {
    const c = m.t_deflate(h(v), l);
    out.deflate[k + l] = x(c);
    const r = m.t_inflate(c, BigInt(h(v).length));
    out.inflate[k + l] = r.kind === 'Ok' ? x(r.value) : 'ERR ' + r.value;
  }
  out.pyinflate = {};
  const pyc = JSON.parse(process.env.PYCOMP);
  for (const [k, v] of Object.entries(pyc)) {
    const r = m.t_inflate(h(v), BigInt(h(inp[k]).length));
    out.pyinflate[k] = r.kind === 'Ok' ? x(r.value) : 'ERR ' + r.value;
  }
  out.boundary = {};
  for (const n of [65535, 65536]) {
    const d = new Uint8Array(n); for (let i = 0; i < n; i++) d[i] = i % 251;
    out.boundary[n] = x(m.t_deflate(d, 0n));
  }
  const z = m.t_deflate(new Uint8Array(100000), 9n);
  out.bound = [m.t_inflate(z, 99999n), m.t_inflate(z.subarray(0, z.length - 1), 100000n),
               m.t_inflate(h('ffffff'), 100n),
               m.t_inflate(Uint8Array.from([...m.t_deflate(h('616263'), 6n), 1, 2, 3]), 3n),
               m.t_inflate(z, -1n),
               m.t_inflate(m.t_deflate(h('61'), 6n), 0n),
               m.t_inflate(m.t_deflate(new Uint8Array(0), 6n), 0n),
               m.t_inflate(z, 2n ** 70n)].map(r => r.kind + ' ' + (r.kind === 'Err' ? r.value : ''));
  try { m.t_deflate(h('00'), 10n); out.badlevel = 'NO-ERROR' } catch (e) { out.badlevel = e.message }
  const zip = m.t_zip2(new TextEncoder().encode('a.xml'), new TextEncoder().encode('<a/>'.repeat(40)),
                       new TextEncoder().encode('b.txt'), h(inp.small));
  out.zip = x(zip);
  out.zipsha = m.t_sha(zip);
  // no process.getBuiltinModule (a page): each host-reaching fn names itself
  const saved = process.getBuiltinModule;
  process.getBuiltinModule = undefined;
  out.nohost = {};
  try { m.t_deflate(h('00'), 6n); out.nohost.deflate = 'NO-ERROR' } catch (e) { out.nohost.deflate = e.message }
  try { m.t_sha(h('00')); out.nohost.sha = 'NO-ERROR' } catch (e) { out.nohost.sha = e.message }
  try { const r = m.t_inflate(h('0300'), 10n); out.nohost.inflate = r.kind + ' ' + r.value }
  catch (e) { out.nohost.inflate = 'THREW ' + e.message }
  out.nohost.crc = String(m.t_crc(h('00')));
  out.nohost.level0 = x(m.t_deflate(h('00'), 0n));
  process.getBuiltinModule = saved;
  console.log('JSON|' + JSON.stringify(out));
});
"""


@pytest.fixture(scope="module")
def ts_out(tmp_path_factory, ns):
    if NODE is None:
        if "ts" in os.environ.get("REVL_REQUIRE_TIERS", "").split(","):
            pytest.fail("REVL_REQUIRE_TIERS names ts but node >= 22 is not on PATH")
        pytest.skip("node >= 22 is not on PATH")
    d = tmp_path_factory.mktemp("compress_ts")
    main = _tree(d)
    out_dir = d / "out"
    out_dir.mkdir()
    (d / "runtime.ts").write_text(
        (ROOT / "backends" / "typescript" / "runtime.ts").read_text(encoding="utf-8"),
        encoding="utf-8")
    text = TS_EMIT.emit(compile_files([str(main)]))
    if isinstance(text, dict):
        text = "\n".join(v for v in text.values() if isinstance(v, str))
    (out_dir / "app.ts").write_text(text, encoding="utf-8")
    env = dict(os.environ, INPUTS=json.dumps({k: v.hex() for k, v in INPUTS.items()}),
               PYCOMP=json.dumps({k: ns["t_deflate"](v, 9).hex() for k, v in INPUTS.items()}))
    proc = subprocess.run([NODE, "--experimental-strip-types", "-e", PROBE],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(out_dir), env=env)
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("JSON|")]
    assert lines, (proc.stdout[-2000:], proc.stderr[-2000:])
    return json.loads(lines[0][5:])


def test_ts_known_answers(ts_out):
    assert int(ts_out["crc"]) == 0xCBF43926
    assert ts_out["sha"] == [
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        hashlib.sha256(b"\xff\x00").hexdigest(),
    ]


def test_ts_round_trips_and_cross_inflates_with_py(ns, ts_out):
    for name, data in INPUTS.items():
        for level in LEVELS:
            comp = bytes.fromhex(ts_out["deflate"][f"{name}{level}"])
            # ts output inflates on py, through the host and through inflate_raw
            assert _raw_inflate(comp) == data, (name, level)
            assert _ok(ns["t_inflate"](comp, len(data))) == data, (name, level)
            # and ts's own inflate_raw round-trips it
            assert ts_out["inflate"][f"{name}{level}"] == data.hex(), (name, level)
            if level == 0:
                # stored blocks are written in revl: identical bytes on both tiers
                assert comp == ns["t_deflate"](data, level), (name, level)


def test_py_output_inflates_on_ts(ns, ts_out):
    for name, data in INPUTS.items():
        assert ts_out["pyinflate"][name] == data.hex(), name


def test_ts_inflate_bound_and_level(ts_out):
    over, early, bad, trailing, neg, zero_over, zero_empty, huge = ts_out["bound"]
    assert trailing.startswith("Ok"), trailing
    assert neg.startswith("Err") and "negative" in neg
    assert zero_over.startswith("Err") and "max_out" in zero_over
    assert zero_empty.startswith("Ok"), zero_empty
    assert huge.startswith("Ok"), huge
    assert bad == "Err inflate_raw: malformed deflate stream: invalid block type"
    assert over.startswith("Err") and "max_out" in over
    assert early.startswith("Err") and "ends early" in early
    assert bad.startswith("Err") and "malformed" in bad
    assert "deflate_raw" in ts_out["badlevel"]


def test_ts_zip_reads_back(ts_out):
    blob = bytes.fromhex(ts_out["zip"])
    zf = zipfile.ZipFile(io.BytesIO(blob))
    assert zf.testzip() is None
    assert zf.read("a.xml") == b"<a/>" * 40
    assert zf.read("b.txt") == SMALL
    assert ts_out["zipsha"] == hashlib.sha256(blob).hexdigest()


def test_ts_level0_boundary_matches_py(ns, ts_out):
    for n in (65535, 65536):
        data = bytes(i % 251 for i in range(n))
        assert bytes.fromhex(ts_out["boundary"][str(n)]) == ns["t_deflate"](data, 0), n


def test_ts_without_host_builtin_names_the_function(ts_out):
    nohost = ts_out["nohost"]
    assert nohost["deflate"].startswith("deflate_raw: "), nohost
    assert nohost["sha"].startswith("sha256_bytes: "), nohost
    # inflate_raw returns Err rather than throwing
    assert nohost["inflate"].startswith("Err inflate_raw: "), nohost
    # crc32 and level 0 need no host module
    assert int(nohost["crc"]) == zlib.crc32(b"\x00")
    assert bytes.fromhex(nohost["level0"]) == b"\x01\x01\x00\xfe\xff\x00"
