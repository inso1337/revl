"""revl: a research language for spatiotemporal composability.

Importing the package does not import the compiler (issue #4064). A process
that only runs emitted code reaches the package for a path
(`revl._paths.python_backend_first`) or for one small module, and the parser,
the checker and the lowering would cost it most of its start. So the public
names below are loaded on first use, by the module `__getattr__` (PEP 562), and
are ordinary attributes from then on: every spelling (`revl.compile_files`,
`from revl import compile_files`, `import *`) gives the one object its home
module defines.
"""

from importlib import import_module as _import_module
from typing import TYPE_CHECKING as _TYPE_CHECKING

from ._paths import backends_root as _backends_root

if _TYPE_CHECKING:
    # Also what puts the compiler on the static import graph of
    # `tools/affected_tests.py`, which reads import statements at any depth.
    from .admit_profile import AdmissionProfile
    from .compiler import compile_files, compile_source
    from .errors import RevlError
    from .fmt import migrate_source
    from .manifest import manifest_wire

__all__ = ["compile_files", "compile_source", "migrate_source", "RevlError",
           "AdmissionProfile", "manifest_wire", "_backends_root"]

#: Public name -> the module that defines it.
_HOMES = {
    "compile_files": "compiler",
    "compile_source": "compiler",
    "migrate_source": "fmt",
    "RevlError": "errors",
    "AdmissionProfile": "admit_profile",
    "manifest_wire": "manifest",
}

#: The submodules a plain `import revl` left behind as attributes while it
#: imported the compiler (`import revl; revl.parser`). They still resolve, on
#: first use. The set is closed: a new module is imported by its own name.
_SUBMODULES = frozenset({
    "_doc_text", "admission", "admit_profile", "attest", "compiler",
    "decode_grammar", "diagnostics", "emission_analysis", "errors", "fmt",
    "gen_types", "holes", "hostfile", "hostref", "lexer", "lower", "manifest",
    "model_answer", "model_council", "model_profile", "model_route",
    "operator_text", "ownership", "parser", "plain", "realm_placeholders",
    "resources", "retention", "taint", "type_arity", "type_schema",
    "typecheck", "ui_family", "why",
})


def __getattr__(name: str):
    if name in _HOMES:
        value = getattr(_import_module(f"{__name__}.{_HOMES[name]}"), name)
        # `setdefault`: threads racing here all answer with one binding.
        return globals().setdefault(name, value)
    if name in _SUBMODULES:
        return _import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list:
    return sorted(set(globals()) | set(__all__) | _SUBMODULES)
