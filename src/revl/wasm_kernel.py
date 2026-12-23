'''A kernel: a hot pure function whose body is a pinned, import-free wasm module.

docs/design/kernel-class.md defines the class. An `extern pure fn` is a claim
by its author; a kernel is the one shape of that claim this module can check
before a byte of it runs:

  * PINNED: the artifact's sha256 must equal the pin, the same shape the IR
    records for a host body file (`body_files`: path + sha256, item 396). The
    hash is compared FIRST, so bytes nobody reviewed are never parsed;
  * IMPORT-FREE: the module's import section must be empty. A kernel that
    imports nothing can reach no host surface: no effect, no secret, no
    network, no clock, no dynamic loading. Any import is refused, whatever it
    names;
  * MEMORY-BOUNDED: every linear memory and every table must declare a
    maximum, a memory's maximum must fit the pin's `memory_max_bytes`, and a
    shared (threads) or 64-bit memory is refused. At run time the store
    carries the same ceiling, so `memory.grow` past it fails instead of
    growing;
  * DETERMINISTIC: the engine canonicalizes NaNs and threads are refused, so
    the remaining sources of nondeterminism in core wasm are closed.

Each refusal is a `KernelRefused` carrying a stable `reason` code, listed in
REFUSAL_REASONS and in the design note.
'''

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Optional

from .errors import RevlError

WASM_PAGE_BYTES = 65536
DEFAULT_KERNEL_FUEL = 1_000_000_000

_CORE_MAGIC = bytes((0x00, 0x61, 0x73, 0x6D, 0x01, 0x00, 0x00, 0x00))
_SHA256_RE = re.compile('[0-9a-f]{64}')

_IMPORT_SECTION = 2
_TABLE_SECTION = 4
_MEMORY_SECTION = 5

REFUSAL_REASONS = (
    'hash',               # the bytes differ from the pinned sha256
    'format',             # not a wasm core module, or a malformed one
    'import',             # the import section is not empty
    'memory-unbounded',   # a memory declares no maximum
    'memory-over',        # a memory's maximum exceeds the pinned ceiling
    'memory-shape',       # a shared (threads) or 64-bit memory
    'table-unbounded',    # a table declares no maximum
)


class KernelRefused(RevlError):
    '''A kernel artifact was refused at load; `reason` is one of
    REFUSAL_REASONS, so a caller can tell a tampered artifact from one that
    asks for more than the profile grants.'''

    def __init__(self, reason: str, message: str,
                 hint: Optional[str] = None) -> None:
        super().__init__('<kernel>', 0, message, hint=hint)
        self.reason = reason


@dataclass(frozen=True)
class KernelPin:
    '''What a reviewer pinned: the artifact path (as `body_files` records it),
    the sha256 of its exact bytes, and the linear-memory ceiling it runs under.
    '''

    path: str
    sha256: str
    memory_max_bytes: int

    def __post_init__(self) -> None:
        if not _SHA256_RE.fullmatch(self.sha256 or ''):
            raise ValueError(
                f'a kernel pin sha256 is 64 lowercase hex digits, '
                f'got {self.sha256!r}')
        if (not isinstance(self.memory_max_bytes, int)
                or self.memory_max_bytes <= 0
                or self.memory_max_bytes % WASM_PAGE_BYTES):
            raise ValueError(
                f'a kernel memory maximum is a positive whole number of '
                f'64 KiB wasm pages, got {self.memory_max_bytes!r}')


@dataclass(frozen=True)
class Kernel:
    '''A kernel that passed every load check; only this is ever run.'''

    pin: KernelPin
    data: bytes


def _uleb(data: bytes, pos: int, end: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if pos >= end:
            raise KernelRefused('format', 'the kernel module is truncated')
        byte = data[pos]
        pos += 1
        value += (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift > 35:
            raise KernelRefused(
                'format', 'the kernel module has an over-long integer')


def _name(data: bytes, pos: int, end: int) -> tuple[str, int]:
    length, pos = _uleb(data, pos, end)
    if pos + length > end:
        raise KernelRefused('format', 'the kernel module is truncated')
    return data[pos:pos + length].decode('utf-8', 'replace'), pos + length


def _limits(data: bytes, pos: int, end: int) -> tuple[int, Optional[int], int]:
    flags, pos = _uleb(data, pos, end)
    _minimum, pos = _uleb(data, pos, end)
    maximum = None
    if flags & 0x01:
        maximum, pos = _uleb(data, pos, end)
    return flags, maximum, pos


def _check_imports(data: bytes, pos: int, end: int, pin: KernelPin) -> None:
    count, pos = _uleb(data, pos, end)
    if not count:
        return
    module, pos = _name(data, pos, end)
    field, _pos = _name(data, pos, end)
    raise KernelRefused(
        'import',
        f'kernel {pin.path!r} imports {count} host item(s), the first '
        f'{module!r} {field!r}; a kernel module must have an empty import '
        f'section',
        hint='a kernel can reach nothing outside its own module: no effect, '
             'secret, network, clock or loader (docs/design/kernel-class.md)')


def _check_tables(data: bytes, pos: int, end: int, pin: KernelPin) -> None:
    count, pos = _uleb(data, pos, end)
    for index in range(count):
        if pos >= end:
            raise KernelRefused('format', 'the kernel module is truncated')
        if data[pos] in (0x63, 0x64):  # (ref null? <heaptype>)
            pos = _uleb(data, pos + 1, end)[1]
        elif data[pos] in (0x6F, 0x70):  # externref / funcref
            pos += 1
        else:
            raise KernelRefused(
                'format',
                f'kernel {pin.path!r} declares table {index} in a shape this '
                f'loader does not read; refusing rather than guessing')
        _flags, maximum, pos = _limits(data, pos, end)
        if maximum is None:
            raise KernelRefused(
                'table-unbounded',
                f'kernel {pin.path!r} declares table {index} with no maximum; '
                f'every table of a kernel must be bounded')


def _check_memories(data: bytes, pos: int, end: int, pin: KernelPin) -> None:
    count, pos = _uleb(data, pos, end)
    for index in range(count):
        flags, maximum, pos = _limits(data, pos, end)
        if flags & ~0x01:
            raise KernelRefused(
                'memory-shape',
                f'kernel {pin.path!r} declares memory {index} with flags '
                f'0x{flags:02x}; a shared (threads) or 64-bit memory is not '
                f'part of the kernel profile')
        if maximum is None:
            raise KernelRefused(
                'memory-unbounded',
                f'kernel {pin.path!r} declares memory {index} with no '
                f'maximum; a kernel declares its memory ceiling')
        if maximum * WASM_PAGE_BYTES > pin.memory_max_bytes:
            raise KernelRefused(
                'memory-over',
                f'kernel {pin.path!r} declares memory {index} with a maximum '
                f'of {maximum} page(s) ({maximum * WASM_PAGE_BYTES} bytes), '
                f'over the pinned ceiling of {pin.memory_max_bytes} bytes')


def load_kernel(data: bytes, pin: KernelPin) -> Kernel:
    '''Check `data` against `pin` and the kernel profile, or refuse it.

    The hash is checked before anything is parsed: an artifact that is not
    the reviewed one is refused without its structure ever being read.'''
    digest = hashlib.sha256(data).hexdigest()
    if digest != pin.sha256:
        raise KernelRefused(
            'hash',
            f'kernel {pin.path!r} has sha256 {digest}, but its pin is '
            f'{pin.sha256}; the bytes are not the reviewed artifact',
            hint='re-pin only after reviewing the new artifact')
    if not data.startswith(_CORE_MAGIC):
        raise KernelRefused(
            'format', f'kernel {pin.path!r} is not a wasm core module')
    pos = len(_CORE_MAGIC)
    while pos < len(data):
        section_id = data[pos]
        size, start = _uleb(data, pos + 1, len(data))
        end = start + size
        if end > len(data):
            raise KernelRefused(
                'format', f'kernel {pin.path!r} is truncated inside a section')
        if section_id == _IMPORT_SECTION:
            _check_imports(data, start, end, pin)
        elif section_id == _TABLE_SECTION:
            _check_tables(data, start, end, pin)
        elif section_id == _MEMORY_SECTION:
            _check_memories(data, start, end, pin)
        pos = end
    return Kernel(pin=pin, data=data)


def instantiate_kernel(kernel: Kernel, *, fuel: int = DEFAULT_KERNEL_FUEL):
    '''Instantiate a loaded kernel under wasmtime, returning (store, instance).

    The store's memory limit is the pin's ceiling, so a `memory.grow` past it
    returns -1 and the memory stays its size; fuel bounds the work; NaNs are
    canonicalized. Nothing is linked: the instance gets no imports at all.'''
    import wasmtime  # noqa: PLC0415 - optional; only running a kernel needs it

    config = wasmtime.Config()
    config.consume_fuel = True
    config.cranelift_nan_canonicalization = True
    engine = wasmtime.Engine(config)
    module = wasmtime.Module(engine, kernel.data)
    if module.imports:
        raise KernelRefused(
            'import', f'kernel {kernel.pin.path!r} imports host items')
    store = wasmtime.Store(engine)
    store.set_fuel(fuel)
    store.set_limits(memory_size=kernel.pin.memory_max_bytes)
    return store, wasmtime.Instance(store, module, [])
