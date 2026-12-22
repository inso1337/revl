"""The self-hosted host-body scanner (selfhost/host_body.rvl) against the
reference (src/revl/host_body.py).

selfhost/host_body.rvl is compiled by revl, emitted through the python
backend and executed. Its `check_host_body` returns the refusal text, "" for
a body that may be spliced; the reference raises that text. The two must
agree byte for byte:

1. on every extern body of every `.rvl` file in the tree, read under each
   brace-checked backend (not only its own), whole and cut short at several
   points (a cut inside a string, comment or template must still be refused:
   the scan fails closed);
2. on every input the reference's own pins feed the scanner
   (tests/test_host_body_scanner.py: #3130, #3131, #3162, #3164, #3166),
   captured by running those tests with a recording scanner;
3. on `body_lines`, for the same bodies.

The reference stays the compiler's scanner; this test only holds the twin to
it.
"""
from __future__ import annotations

import importlib.util
import inspect
import itertools
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_files  # noqa: E402
from revl import host_body as reference  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.lexer import lex  # noqa: E402

BACKENDS = ("ts", "rs", "java", "go", "wasm")
CUTS = 8


@pytest.fixture(scope="module")
def twin() -> dict:
    ir = compile_files([str(ROOT / "selfhost" / "host_body.rvl")])
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_host_body", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_host_body.py", "exec"),
             namespace)
    finally:
        if previous is None:
            del sys.modules["runtime"]
        else:
            sys.modules["runtime"] = previous
    return namespace


def _reference_text(backend: str, body: str, where: str = "") -> str:
    try:
        reference.check_host_body(backend, body, where=where)
    except reference.HostBodyError as exc:
        return str(exc)
    return ""


def _tree_bodies() -> list[str]:
    files = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "*.rvl"],
        check=True, capture_output=True, text=True).stdout.split()
    bodies: dict[str, None] = {}
    for rel in files:
        path = ROOT / rel
        try:
            source = path.read_text(encoding="utf-8")
            tokens = lex(source, rel)
        except (RevlError, UnicodeDecodeError, OSError, ValueError):
            continue
        for tok in tokens:
            if tok.kind == "hostbody":
                bodies[tok.value[1]] = None
    return list(bodies)


TREE = _tree_bodies()


def _cuts(body: str) -> list[str]:
    n = len(body)
    if n < 2:
        return []
    return [body[:max(1, n * k // (CUTS + 1))] for k in range(1, CUTS + 1)]


def test_the_tree_has_extern_bodies_to_compare():
    assert len(TREE) > 400


def test_every_tree_body_gives_the_reference_verdict(twin):
    check = twin["check_host_body"]
    mismatches = []
    refused = 0
    for body in TREE:
        for backend in BACKENDS:
            for text in [body, body.strip()]:
                want = _reference_text(backend, text)
                refused += bool(want)
                got = check(backend, text, "")
                if got != want:
                    mismatches.append((backend, text[:80], want, got))
    assert not mismatches, mismatches[:5]
    assert refused  # bodies read under a foreign host's rules do refuse


def test_cut_bodies_fail_closed_like_the_reference(twin):
    check = twin["check_host_body"]
    mismatches = []
    unterminated = 0
    for body in TREE:
        for backend in BACKENDS:
            for text in _cuts(body):
                want = _reference_text(backend, text)
                unterminated += "ends inside" in want
                got = check(backend, text, "")
                if got != want:
                    mismatches.append((backend, text[-80:], want, got))
    assert not mismatches, mismatches[:5]
    assert unterminated > 100


def test_body_lines_match_the_reference(twin):
    lines = twin["host_body_lines"]
    extra = ["", "\n", "a\r\nb\rc\n", "a\u0085b\u2028c\u2029d\x0be\x0cf\x1cg",
             "x\n\n", "\r"]
    for body in TREE + extra:
        assert lines(body) == reference.body_lines(body), body[:80]


def test_where_and_unknown_backends(twin):
    check = twin["check_host_body"]
    body = "return 1 }"
    assert check("ts", body, "extern `f`") == _reference_text(
        "ts", body, "extern `f`")
    assert check("py", "}}}", "") == ""
    assert not twin["host_body_backend_known"]("cobol")
    with pytest.raises(ValueError):
        reference.check_host_body("cobol", body)


# ------------------------------------------------- the reference's own pins

def _pin_calls() -> list[tuple[str, str]]:
    """Every (backend, body) the reference's pin tests hand the scanner."""
    import test_host_body_scanner as pins

    seen: list[tuple[str, str]] = []
    real = pins.check_host_body

    def recording(backend, body, **kwargs):
        seen.append((backend, body))
        return real(backend, body, **kwargs)

    pins.check_host_body = recording
    try:
        for name, fn in inspect.getmembers(pins, inspect.isfunction):
            if not name.startswith("test_"):
                continue
            params = inspect.signature(fn).parameters
            if "monkeypatch" in params:
                continue  # the step-cap tests patch reference constants
            grids = []
            for mark in getattr(fn, "pytestmark", []):
                if mark.name != "parametrize":
                    continue
                names, values = mark.args[0], mark.args[1]
                if isinstance(names, str):
                    names = [x.strip() for x in names.split(",")]
                rows = []
                for value in values:
                    value = getattr(value, "values", value)
                    if len(names) == 1 and not (
                            isinstance(value, tuple) and len(value) == 1):
                        value = (value,)
                    rows.append(dict(zip(names, value)))
                grids.append(rows)
            for combo in itertools.product(*grids) if grids else [()]:
                kwargs = {}
                for part in combo:
                    kwargs.update(part)
                try:
                    fn(**kwargs)
                except Exception:  # noqa: BLE001 - only the inputs matter
                    pass
    finally:
        pins.check_host_body = real
    return seen


PINS = _pin_calls()


def test_the_reference_pins_are_captured():
    backends = {backend for backend, _ in PINS}
    assert len(PINS) > 200
    assert {"ts", "rs", "java", "go", "wasm"} <= backends


def test_every_pin_gives_the_reference_verdict(twin):
    check = twin["check_host_body"]
    mismatches = []
    for backend, body in PINS:
        if not twin["host_body_backend_known"](backend):
            continue
        want = _reference_text(backend, body)
        got = check(backend, body, "")
        if got != want:
            mismatches.append((backend, body[:80], want, got))
    assert not mismatches, mismatches[:5]


@pytest.mark.parametrize(("backend", "body"), [
    ("ts", "let s = `a ${ {"),       # an open template interpolation
    ("ts", "/* }"),                  # an open block comment
    ("rs", 'let s = r#"}'),          # an open raw string
    ("rs", "/* /* */ }"),            # nested block comment left open
    ("java", 'String s = """\n}'),   # an open text block
    ("go", "s := `}"),               # an open raw string
    ("wasm", "(; (; ;) )"),          # nested block comment left open
])
def test_unterminated_bodies_are_refused_by_both(twin, backend, body):
    want = _reference_text(backend, body)
    assert "ends inside a string, comment or template literal" in want
    assert twin["check_host_body"](backend, body, "") == want
