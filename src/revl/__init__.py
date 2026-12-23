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

#: Not `importlib.import_module`: `python -X importtime` lists only a module
#: that comes in through the import statement's own entry point.
_import = __import__


def __getattr__(name: str):
    if name in ("compile_files", "compile_source"):
        from .compiler import compile_files, compile_source
    elif name == "RevlError":
        from .errors import RevlError
    elif name == "migrate_source":
        from .fmt import migrate_source
    elif name == "AdmissionProfile":
        from .admit_profile import AdmissionProfile
    elif name == "manifest_wire":
        from .manifest import manifest_wire
    elif name in _SUBMODULES:
        _import(f"{__name__}.{name}")
        return _sys.modules[f"{__name__}.{name}"]
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # `setdefault`: threads racing here all answer with one binding.
    return globals().setdefault(name, locals()[name])


def __dir__() -> list:
    return sorted(set(globals()) | set(__all__) | _SUBMODULES)
