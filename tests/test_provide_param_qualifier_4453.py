"""Issue #4453: the self-host gate stripped the taint qualifier from BOTH
sides of the provide-method parameter compatibility check, so it admitted a
qualified annotation the reference refuses.

The reference normalises a service operation's parameter types in place
during taint extraction (`extract_and_normalize` rewrites `method.params` to
`strip_qualifiers` of each) and then compares the provide method's annotation
AS WRITTEN against the normalised declared type. The self-host's
`a6_param_msg` stripped the annotation too, so `v: Secret[Str]` compared equal
to a declared `v: Str` and the gate admitted what the reference refuses with
T1. The fix compares the annotation as written and keeps the declared-side
strip.

Every REFUSAL case asserts the gate's `admit_src` wire is
`T1|<the reference's exact message>` — the message compared live against the
reference compiler's `RevlError.message`, so a wording drift on either side
fails here. ADMISSION cases assert both trees admit, so the fix cannot become
a false refusal.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402
from revl.errors import RevlError  # noqa: E402


def _emitted() -> dict:
    """`selfhost/lower.rvl` compiled and run under the python backend - the
    same harness `tests/test_selfhost_lower.py` uses."""
    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower_4453", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_lower.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def gate():
    return _emitted()["admit_src"]


def _case(svc_ty: str, ann_ty: str) -> str:
    """One provide-method parameter annotation against a service declaration."""
    return (
        f"service Store {{ fn put(k: Str, v: {svc_ty}) -> Bool }}\n"
        "component C provides store: Store {\n"
        "  provide store {\n"
        f"    fn put(k: Str, v: {ann_ty}) -> Bool {{ return true }}\n"
        "  }\n"
        "}\n"
    )


def _ref_message(src: str) -> str:
    """The reference's refusal message; fails the test if it admits."""
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "case.rvl")
    return excinfo.value.message


# (name, service-declared type, provide-method annotation). The reference
# refuses every annotation that carries a qualifier, even when the service
# declared the same qualified type: the declared side is normalised, the
# annotation is compared as written.
REFUSALS = [
    ("secret-ann-plain-decl", "Str", "Secret[Str]"),
    ("secret-ann-secret-decl", "Secret[Str]", "Secret[Str]"),
    ("untrusted-ann-plain-decl", "Str", "Untrusted[Str]"),
    ("untrusted-ann-untrusted-decl", "Untrusted[Str]", "Untrusted[Str]"),
    ("secret-ann-in-list", "List[Str]", "List[Secret[Str]]"),
    ("secret-ann-in-list-both", "List[Secret[Str]]", "List[Secret[Str]]"),
    ("plain-mismatch", "Str", "Int"),
]

ADMISSIONS = [
    ("plain-both", "Str", "Str"),
    ("stripped-ann-secret-decl", "Secret[Str]", "Str"),
    ("stripped-ann-untrusted-decl", "Untrusted[Str]", "Str"),
    ("stripped-ann-in-list", "List[Secret[Str]]", "List[Str]"),
    ("int-both", "Int", "Int"),
]


@pytest.mark.parametrize(("name", "svc_ty", "ann_ty"), REFUSALS)
def test_refusal_matches_the_reference(gate, name, svc_ty, ann_ty):
    src = _case(svc_ty, ann_ty)
    expected = _ref_message(src)
    assert gate(src) == f"T1|{expected}", name


@pytest.mark.parametrize(("name", "svc_ty", "ann_ty"), ADMISSIONS)
def test_admission_matches_the_reference(gate, name, svc_ty, ann_ty):
    src = _case(svc_ty, ann_ty)
    compile_source(src, "case.rvl")  # the reference admits; raises otherwise
    assert gate(src) == "", name
