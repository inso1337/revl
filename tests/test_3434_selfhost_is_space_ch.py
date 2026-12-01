"""Issue #3434: the self-host `is_space_ch` (selfhost/checker.rvl and
selfhost/types.rvl) compared against the plain strings "\\t", "\\n" and "\\r".
A plain string has only the `\\"` and `\\\\` escapes, so those were two
characters each (a backslash and a letter) and a real tab, LF or CR never
matched. Each file is compiled by revl, emitted through the python backend
and its `is_space_ch` is called with real one-character control strings.
"""

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402


def _exec_emitted(rel: str) -> dict:
    ir = compile_files([str(ROOT / rel)])
    spec = importlib.util.spec_from_file_location(
        "pyemit_3434_" + Path(rel).stem, ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), rel, "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


#: How many `is_space_ch` copies each emitted module holds: checker.rvl's own
#: plus the one from types.rvl it imports, and types.rvl's alone.
COPIES = {"selfhost/checker.rvl": 2, "selfhost/types.rvl": 1}


@pytest.fixture(scope="module", params=sorted(COPIES))
def is_space_ch(request):
    """Every `is_space_ch` in the emitted module: a private name that more than
    one compiled module declares is emitted with a `__m<N>` suffix, and
    checker.rvl pulls in types.rvl, so its namespace holds both copies."""
    ns = _exec_emitted(request.param)
    fns = [v for k, v in ns.items() if re.fullmatch(r"is_space_ch(__m\d+)?", k)]
    assert len(fns) == COPIES[request.param], \
        f"expected {COPIES[request.param]} is_space_ch copies, found {len(fns)}"
    return lambda text: [f(text) for f in fns]


@pytest.mark.parametrize("ch", [" ", chr(9), chr(10), chr(13)],
                         ids=["space", "tab", "lf", "cr"])
def test_real_whitespace_is_space(is_space_ch, ch):
    assert is_space_ch(ch) == [True] * len(is_space_ch(ch))


@pytest.mark.parametrize("text", ["a", "", "\\", "\\t", "\\n", "\\r"],
                         ids=["letter", "empty", "backslash", "bs-t", "bs-n", "bs-r"])
def test_non_whitespace_is_not_space(is_space_ch, text):
    assert is_space_ch(text) == [False] * len(is_space_ch(text))
