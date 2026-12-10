"""Issue #3870: demo/injection/pay_from_book.rvl's `first_line` split on a
backslash-and-an-n.

`mail.split("\\n")` is a plain string, and a plain string has only the `\\"` and
`\\\\` escapes (docs/strings.md), so `"\\n"` is a backslash followed by an `n` —
the split did nothing and `first_line` returned the whole mail, making the
payment memo the full inbox text instead of its first line.

`first_line` now splits on `str_newline()` from stdlib/str.rvl.

Checked here: `first_line` on a multi-line mail returns exactly its first line
(executed on the py tier against the real runtime).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

from revl import compile_files  # noqa: E402

import runtime as real_runtime  # noqa: E402


def test_first_line_returns_the_first_line_only():
    ir = compile_files([str(ROOT / "demo" / "injection" / "pay_from_book.rvl")])
    spec = importlib.util.spec_from_file_location(
        "pyemit_3870", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = real_runtime
    try:
        ns = {}
        exec(compile(module.emit(ir), "pay_from_book.py", "exec"), ns)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    assert ns["first_line"]("memo line\nsecond line\nthird") == "memo line"
    assert ns["first_line"]("single") == "single"
