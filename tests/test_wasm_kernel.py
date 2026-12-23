"""A kernel is a pinned, import-free wasm module with a memory ceiling.

docs/design/kernel-class.md defines the class; `revl.wasm_kernel` is the
loader. The load checks read bytes this file builds by hand, so they need no
toolchain and run in every job that collects the file. The two execution
tests need the `wasmtime` Python package; the `backend-wasm` CI job installs
it and sets REVL_REQUIRE_WASMTIME, so there they fail rather than skip.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.wasm_kernel import (  # noqa: E402
    REFUSAL_REASONS,
    WASM_PAGE_BYTES,
    Kernel,
    KernelPin,
    KernelRefused,
    instantiate_kernel,
    load_kernel,
)

_REQUIRE = os.environ.get("REVL_REQUIRE_WASMTIME", "").strip().lower() not in (
    "", "0", "false", "no")

_MAGIC = b"\0asm\x01\0\0\0"


def _section(section_id: int, payload: bytes) -> bytes:
    assert len(payload) < 0x80
    return bytes((section_id, len(payload))) + payload


def _memory(flags: int, minimum: int, maximum: int | None) -> bytes:
    limits = bytes((flags, minimum)) + (b"" if maximum is None else bytes((maximum,)))
    return _section(5, b"\x01" + limits)


def _module(max_pages: int | None = 2, *, flags: int | None = None,
            imports: bytes = b"", table: bytes = b"") -> bytes:
    """A kernel with one memory (1 page, `max_pages` maximum) exporting
    `grow(pages) -> old size or -1` and `poke(addr) -> addr`, which writes one
    byte at `addr`."""
    if flags is None:
        flags = 0x00 if max_pages is None else 0x01
    types = _section(1, b"\x01\x60\x01\x7f\x01\x7f")
    funcs = _section(3, b"\x02\x00\x00")
    exports = _section(7, b"\x02\x04grow\x00\x00\x04poke\x00\x01")
    grow = b"\x00\x20\x00\x40\x00\x0b"
    poke = b"\x00\x20\x00\x41\x01\x3a\x00\x00\x20\x00\x0b"
    code = _section(10, b"\x02" + bytes((len(grow),)) + grow
                    + bytes((len(poke),)) + poke)
    return (_MAGIC + types + imports + funcs + table
            + _memory(flags, 1, max_pages) + exports + code)


def _pin(data: bytes, pages: int = 2) -> KernelPin:
    return KernelPin(path="score.wasm",
                     sha256=hashlib.sha256(data).hexdigest(),
                     memory_max_bytes=pages * WASM_PAGE_BYTES)


def _refusal(data: bytes, pin: KernelPin) -> KernelRefused:
    with pytest.raises(KernelRefused) as caught:
        load_kernel(data, pin)
    assert caught.value.reason in REFUSAL_REASONS
    return caught.value


def test_a_kernel_matching_its_pin_loads():
    data = _module()
    kernel = load_kernel(data, _pin(data))
    assert kernel.data == data


def test_bytes_that_differ_from_the_pin_are_refused():
    reviewed = _module()
    tampered = bytearray(reviewed)
    tampered[-2] ^= 0x01
    refusal = _refusal(bytes(tampered), _pin(reviewed))
    assert refusal.reason == "hash"
    assert hashlib.sha256(bytes(tampered)).hexdigest() in str(refusal)


def test_the_hash_is_checked_before_anything_is_parsed():
    """Bytes that are not even wasm are refused as a hash mismatch, so the
    structure of an unreviewed artifact is never read."""
    pin = _pin(_module())
    assert _refusal(b"not wasm at all", pin).reason == "hash"


@pytest.mark.parametrize("module, field, desc", [
    (b"wasi_snapshot_preview1", b"fd_write", b"\x00\x00"),   # a function
    (b"env", b"memory", b"\x02\x00\x01"),                      # a memory
    (b"env", b"g", b"\x03\x7f\x00"),                           # a global
])
def test_a_kernel_that_declares_any_import_is_refused(module, field, desc):
    entry = (bytes((len(module),)) + module + bytes((len(field),)) + field
             + desc)
    data = _module(imports=_section(2, b"\x01" + entry))
    refusal = _refusal(data, _pin(data))
    assert refusal.reason == "import"
    assert module.decode() in str(refusal)


def test_an_empty_import_section_is_not_an_import():
    data = _module(imports=_section(2, b"\x00"))
    load_kernel(data, _pin(data))


def test_a_memory_without_a_maximum_is_refused():
    data = _module(max_pages=None)
    assert _refusal(data, _pin(data)).reason == "memory-unbounded"


def test_a_memory_maximum_over_the_pinned_ceiling_is_refused():
    data = _module(max_pages=3)
    assert _refusal(data, _pin(data, pages=2)).reason == "memory-over"


@pytest.mark.parametrize("flags", [0x03, 0x05])  # shared, 64-bit
def test_a_shared_or_64_bit_memory_is_refused(flags):
    data = _module(flags=flags)
    assert _refusal(data, _pin(data)).reason == "memory-shape"


def test_a_table_without_a_maximum_is_refused():
    data = _module(table=_section(4, b"\x01\x70\x00\x01"))
    assert _refusal(data, _pin(data)).reason == "table-unbounded"


def test_a_bounded_table_loads():
    data = _module(table=_section(4, b"\x01\x70\x01\x01\x01"))
    load_kernel(data, _pin(data))


def test_a_truncated_module_is_refused_as_format():
    data = _module()[:-3]
    assert _refusal(data, _pin(data)).reason == "format"


@pytest.mark.parametrize("bad", [
    {"sha256": "ABC"},
    {"memory_max_bytes": 0},
    {"memory_max_bytes": WASM_PAGE_BYTES + 1},
])
def test_a_malformed_pin_is_refused(bad):
    fields = {"path": "k.wasm", "sha256": "0" * 64,
              "memory_max_bytes": WASM_PAGE_BYTES, **bad}
    with pytest.raises(ValueError):
        KernelPin(**fields)


def _wasmtime():
    try:
        import wasmtime  # noqa: PLC0415
    except ImportError:
        if _REQUIRE:
            pytest.fail("wasmtime is not installed and REVL_REQUIRE_WASMTIME is set")
        pytest.skip("wasmtime Python package not installed")
    return wasmtime


def test_an_allocation_past_the_memory_maximum_faults_and_does_not_grow():
    wasmtime = _wasmtime()
    data = _module(max_pages=2)
    store, instance = instantiate_kernel(load_kernel(data, _pin(data, pages=2)))
    exports = instance.exports(store)
    grow, poke = exports["grow"], exports["poke"]
    assert grow(store, 1) == 1                     # 1 -> 2 pages, at the ceiling
    last = 2 * WASM_PAGE_BYTES - 1
    assert poke(store, last) == last               # inside: writes
    assert grow(store, 1) == -1                    # past it: refused
    with pytest.raises(wasmtime.Trap):
        poke(store, 2 * WASM_PAGE_BYTES)           # past it: faults
    assert grow(store, 0) == 2                     # still two pages


def test_the_store_enforces_the_pinned_ceiling_on_its_own():
    """Defence in depth: even a module whose declared maximum is above the pin
    (which `load_kernel` would refuse) cannot grow past the pin once
    instantiated, because the store carries the pinned ceiling too."""
    _wasmtime()
    data = _module(max_pages=4)
    kernel = Kernel(pin=_pin(data, pages=2), data=data)
    store, instance = instantiate_kernel(kernel)
    grow = instance.exports(store)["grow"]
    assert grow(store, 1) == 1
    assert grow(store, 1) == -1
    assert grow(store, 0) == 2
