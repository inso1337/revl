"""`revl.host.load`: compile a composition, emit it for the Python tier and execute
the result as a module object (issue #3998).

A host program (a CLI command, a console route, a test driver) that wants the
functions and components of a `.rvl` composition as Python objects calls this
one function instead of repeating compile, emit and exec itself. The backend
emitter it uses is the one every in-process runner of the py tier shares
(`placement.backend_emit_module`).

This module is not imported by `revl/__init__.py` on purpose: it executes
emitted code, which imports the runtime, and `import revl` (the compile path)
must not reach the runtime (issue #1780; `tools/affected_tests.py` holds the
layering). Import it as `from revl.host import load`.

Only the py tier yields a module object in this process. The other tiers
(ts, rust, go, wasm, ...) run in their own toolchain, so `tier` names any of
them only to refuse it with a sentence that says so.
"""

from __future__ import annotations

import hashlib
import os
import sys
import types
from typing import Iterable, Union

from ._paths import python_backend_first
from .compiler import compile_files
from .errors import RevlError
from .placement import backend_emit_module
from .refusal import refusals

PathArg = Union[str, "os.PathLike[str]"]

#: Set on every module `load` makes: the only `sys.modules` entries a later
#: `load` under the same name may replace.
_MARK = "__revl_host_load__"


def _paths(path) -> list[str]:
    if isinstance(path, (str, os.PathLike)):
        return [os.fspath(path)]
    paths = [os.fspath(p) for p in path]
    if not paths:
        raise ValueError("revl.host.load needs at least one .rvl file")
    return paths


def load(path: "PathArg | Iterable[PathArg]", tier: str = "py", *,
         name: str | None = None,
         cache_dir: "PathArg | None" = None) -> types.ModuleType:
    """Compile the composition at `path`, emit it for `tier` and return the
    executed module.

    `path` is one `.rvl` file or a list of files compiled together as one
    composition (as `revl.compile_files` takes them). The returned module holds
    what the py emitter writes; each top-level `fn` is a Python function of
    the same name. It is registered in `sys.modules` under `name` (by default
    `revl_loaded_<stem>_<hash>`, the hash taken over the absolute paths), as
    the other in-process py runners register theirs. A second load under the
    same name replaces a module an earlier `load` made; a name `sys.modules`
    holds for any other module (`sys`, `json`, the caller's own) is refused
    with `ValueError` and nothing is replaced. Paths are not checked for a
    `.rvl` suffix, as with `compile_files`.

    `cache_dir` opts in to the compiler's per-file unit cache (the one
    `compile_files(..., cache_dir=...)` keeps): a file is parsed again only
    when its text, its path or the compiler version changed, and the document
    is the one a cold compile gives. The emit and exec run on every call. With
    no `cache_dir` nothing is read from or written to disk beyond the sources.

    Raises `revl.RevlError` with the compiler's message when the composition
    does not compile or the py emitter refuses it, and `ValueError` for a tier
    that has no module object in a Python process.
    """
    if tier != "py":
        raise ValueError(
            f"revl.host.load cannot load the {tier!r} tier: only the py tier "
            "yields a module object in this Python process; the other tiers "
            "run in their own toolchain (`revl run --backend <tier>`)")
    paths = _paths(path)
    if name is None:
        digest = hashlib.sha256(
            "\0".join(os.path.abspath(p) for p in paths).encode()).hexdigest()
        stem = os.path.splitext(os.path.basename(paths[0]))[0]
        safe = "".join(c if c.isalnum() else "_" for c in stem)
        name = f"revl_loaded_{safe}_{digest[:12]}"
    previous = sys.modules.get(name)
    if previous is not None and vars(previous).get(_MARK) is not True:
        raise ValueError(
            f"revl.host.load will not replace the module {name!r}: "
            "sys.modules holds it and an earlier load did not make it; "
            "pass another `name`")

    ir = compile_files(paths, cache_dir=None if cache_dir is None
                       else os.fspath(cache_dir))

    # The one py emitter module every in-process runner of the tier shares,
    # bound under its own name so no other backend's `emit` can answer.
    emit = backend_emit_module("python")
    try:
        source = emit.emit(ir)
    except refusals(emit) as error:
        raise RevlError(paths[0], 1, f"the py emitter refused: {error}") from None

    # The emitted module imports the py runtime by its bare name `runtime`,
    # which lives in the python backend directory.
    python_backend_first()
    module = types.ModuleType(name)
    setattr(module, _MARK, True)
    sys.modules[name] = module
    try:
        exec(compile(source, f"<revl-load {paths[0]}>", "exec"), module.__dict__)
    except BaseException:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
        raise
    return module
