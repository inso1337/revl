"""`Bytes.length()` is the byte count on every tier (issue #4020).

On java a `Bytes` value is a `byte[]`, and the `revlLength` overload set had no
member for it: the call resolved to `revlLength(Object)`, which measured
`String.valueOf(byte[])`, the identity text `[B@hash` (11 characters whatever
the content), so an empty `Bytes` reported 11 where every other tier said 0.

Each tier builds AND runs the same program and asserts the same values; a tier
that disagrees fails its own run. The `Bytes` values come from a per-tier
extern, since `stdlib/bytes.rvl`'s constructor has only @py and @ts bodies.
cargo and javac are slow, so those two run only with REVL_CROSS_TIER_SLOW=1,
the same split tests/test_2285_str_char_control_cross_tier.py uses.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

#: wasm `Bytes` is `[u32 len][bytes]`, written at a fixed address like the
#: `@wasm` origin bodies of backends/wasm/test_secret_leaf_sinks_1577.py.
PROGRAM = """\
extern pure fn empty_bytes() -> Bytes
  = @py { return b'' }
  = @ts { return new Uint8Array(0) }
  = @rs { Vec::new() }
  = @go { return []byte{} }
  = @java { return new byte[0]; }
  = @wasm { (i32.store (i32.const 6100) (i32.const 0)) (i32.const 6100) }

extern pure fn three_bytes() -> Bytes
  = @py { return bytes([1, 2, 3]) }
  = @ts { return new Uint8Array([1, 2, 3]) }
  = @rs { vec![1u8, 2, 3] }
  = @go { return []byte{1, 2, 3} }
  = @java { return new byte[] {1, 2, 3}; }
  = @wasm { (i32.store (i32.const 6200) (i32.const 3)) (i32.store8 (i32.const 6204) (i32.const 1)) (i32.store8 (i32.const 6205) (i32.const 2)) (i32.store8 (i32.const 6206) (i32.const 3)) (i32.const 6200) }

fn count(b: Bytes) -> Int { return b.length() }
fn count_prop(b: Bytes) -> Int { return b.length }

test "an empty Bytes has length 0" {
  assert empty_bytes().length() == 0
  assert count(empty_bytes()) == 0
  assert count_prop(empty_bytes()) == 0
}

test "a 3-byte Bytes has length 3" {
  assert three_bytes().length() == 3
  assert count(three_bytes()) == 3
  assert count_prop(three_bytes()) == 3
}
"""

TIERS = ("py", "ts", "go", "wasm")
SLOW_TIERS = ("rust", "java")


@pytest.fixture(scope="module")
def ir():
    return compile_source(PROGRAM, "bytes_length_4020.rvl")


def _check(tier: str, ir: dict) -> None:
    status, message = RUNNERS[tier](ir)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier}: {message}"


@pytest.mark.parametrize("tier", TIERS)
def test_bytes_length_is_the_byte_count(tier: str, ir: dict):
    _check(tier, ir)


@pytest.mark.skipif(not os.environ.get("REVL_CROSS_TIER_SLOW"),
                    reason="set REVL_CROSS_TIER_SLOW=1 (cargo/javac are slow)")
@pytest.mark.parametrize("tier", SLOW_TIERS)
def test_bytes_length_is_the_byte_count_slow(tier: str, ir: dict):
    _check(tier, ir)
