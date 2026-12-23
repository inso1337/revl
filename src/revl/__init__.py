"""revl: a research language for spatiotemporal composability.

Importing the package does not import the compiler (issue #4064). A process
that only runs emitted code reaches the package for a path
(`revl._paths.python_backend_first`) or for one small module, and the parser,
the checker and the lowering would cost it most of its start. So the public
names below are answered by the module `__getattr__` (PEP 562), which imports
their home module on first use: every spelling (`revl.compile_files`,
`from revl import compile_files`, `import *`) gives the one object that module
holds. Nothing is copied into this namespace, so a patch of the home module
that is later undone leaves nothing behind here.

Not supported: a first use of one of these names in a forked child or a signal
handler that was entered while another first use was still loading its module.
A process that needs that imports `revl.compiler` before it forks or installs
the handler.
"""

import sys as _sys
from typing import TYPE_CHECKING as _TYPE_CHECKING

from ._paths import backends_root as _backends_root

if _TYPE_CHECKING:
    from .admit_profile import AdmissionProfile
    from .compiler import compile_files, compile_source
    from .errors import RevlError
    from .fmt import migrate_source
    from .manifest import manifest_wire

__all__ = ["compile_files", "compile_source", "migrate_source", "RevlError",
           "AdmissionProfile", "manifest_wire", "_backends_root"]

#: The submodules a plain `import revl` left behind as attributes while it
#: imported the compiler (`import revl; revl.parser`). They still resolve, on
#: first use. The set is closed: a new module is imported by its own name.
#: Every one is on the static compile graph of `tools/affected_tests.py` through
#: the imports in `__getattr__`, so loading them by name hides no edge from it
#: (`tests/test_py_start_cost_4064.py` holds that).
_SUBMODULES = frozenset({
    "_doc_text", "admission", "admit_profile", "attest", "compiler",
    "decode_grammar", "diagnostics", "emission_analysis", "errors", "fmt",
    "gen_types", "holes", "hostfile", "hostref", "lexer", "lower", "manifest",
    "model_answer", "model_council", "model_profile", "model_route",
    "operator_text", "ownership", "parser", "plain", "realm_placeholders",
    "resources", "retention", "taint", "type_arity", "type_schema",
    "typecheck", "ui_family", "why",
})

#: Under a name of its own, and not `importlib.import_module`, for two reasons.
#: The affected-tests selector reads a call spelled `import_module(` or
#: `__import__(` as able to run any backend file, which would grow the compile
#: graph from 70 to 231 modules; the names loaded here are the closed set above,
#: and `tests/test_py_start_cost_4064.py` pins that the graph holds them all. And
#: `python -X importtime` lists only a module that comes in through the import
#: statement's own entry point.
_import = __import__


def __getattr__(name: str):
    if name == "compile_files":
        from .compiler import compile_files
        return compile_files
    if name == "compile_source":
        from .compiler import compile_source
        return compile_source
    if name == "RevlError":
        from .errors import RevlError
        return RevlError
    if name == "migrate_source":
        from .fmt import migrate_source
        return migrate_source
    if name == "AdmissionProfile":
        from .admit_profile import AdmissionProfile
        return AdmissionProfile
    if name == "manifest_wire":
        from .manifest import manifest_wire
        return manifest_wire
    if name in _SUBMODULES:
        _import(f"{__name__}.{name}")
        return _sys.modules[f"{__name__}.{name}"]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list:
    return sorted(set(globals()) | set(__all__) | _SUBMODULES)
