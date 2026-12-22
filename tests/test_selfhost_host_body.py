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
import unicodedata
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
    with pytest.raises(ValueError) as raised:
        reference.check_host_body("cobol", body)
    # an unknown backend is refused, with the reference's error text
    assert check("cobol", body, "") == str(raised.value)
    assert check("", "", "") == "unknown host body backend ''"


# ------------------------------------------------ regex-flag letters

def _python_alpha_ranges() -> list[int]:
    """The non-ASCII code points where `str.isalpha()` holds under the
    running Python's Unicode data, as flat inclusive [first, last] pairs."""
    flat: list[int] = []
    start = None
    for code in range(128, sys.maxunicode + 2):
        alpha = code <= sys.maxunicode and chr(code).isalpha()
        if alpha and start is None:
            start = code
        elif not alpha and start is not None:
            flat += [start, code - 1]
            start = None
    return flat


def _pinned_alpha_ranges() -> list[int]:
    from revl._alpha_u15 import ALPHA_RANGES
    return [code for pair in ALPHA_RANGES for code in pair]


def test_twin_and_reference_read_the_same_letter_table(twin):
    """Regex-flag letters are pinned to one Unicode 15.0.0 table that the
    reference (`revl._alpha_u15`) and the twin (`alpha_ranges`) both read,
    so the verdict does not follow the running Python's Unicode version."""
    from revl import _alpha_u15
    assert _alpha_u15.UNICODE_VERSION == "15.0.0"
    assert twin["alpha_ranges"]() == _pinned_alpha_ranges(), (
        "the two letter tables differ; regenerate both with `python3 "
        "tests/test_selfhost_host_body.py --write-alpha`")


@pytest.mark.skipif(unicodedata.unidata_version != "15.0.0",
                    reason="the pinned letter table is Unicode 15.0.0; this "
                           f"Python has {unicodedata.unidata_version}")
def test_pinned_letter_table_is_unicode_15_letters():
    assert _pinned_alpha_ranges() == _python_alpha_ranges(), (
        "src/revl/_alpha_u15.py has drifted from Unicode 15.0.0 "
        "str.isalpha(); regenerate it and the alpha_ranges table in "
        "selfhost/host_body.rvl with `python3 tests/test_selfhost_host_body.py "
        "--write-alpha` on a Python whose Unicode data is 15.0.0")


_FLAG_CHARS = ["\u00e9", "\u2460", "\u0301", "\U0001f600", "\u00b2",
               "\u0661", "\u200b", "\u00aa", "\u2160", "\u00d7",
               "\u203f", "\u4e2d", "\ufffd", "\u00ad", "g", "i", "z"]
_FLAG_PRE = ["", "{", "x = ", "return ", "a\n", "(", "`${", "if (a) "]
_FLAG_RE = ["/x/", "/}/", "/[/]/g", "/a/gi"]
_FLAG_MID = ["", "g", "_", "$", "\\", "1", "1.", "0x1", "1n", "08.", ".",
             " "]
_FLAG_KW = ["return", "in", "typeof", "of", "yield", "x", "if", "new", ""]
_FLAG_POST = [" /}/", " /{/", "/}/", " / 2", " /}/ }", "(a) /}/", "\n/}/",
              "", " /`/"]
_FLAG_SUF = ["", "}", "}`", ")"]


def _flag_bodies(count: int, seed: int) -> list[str]:
    import random
    rnd = random.Random(seed)
    out = []
    for _ in range(count):
        tail = "".join(rnd.choice(_FLAG_CHARS)
                       for _ in range(rnd.randint(0, 3)))
        out.append(rnd.choice(_FLAG_PRE) + rnd.choice(_FLAG_RE) + tail
                   + rnd.choice(_FLAG_MID) + rnd.choice(_FLAG_KW)
                   + rnd.choice(_FLAG_POST) + rnd.choice(_FLAG_SUF))
    return out


def test_regex_flag_letters_match_the_reference(twin):
    check = twin["check_host_body"]
    mismatches = []
    for body in _flag_bodies(4000, 4089):
        want = _reference_text("ts", body)
        if check("ts", body, "") != want:
            mismatches.append(body)
    assert not mismatches, mismatches[:5]


@pytest.mark.parametrize("letter", ["\u00e9", "\u2460", "\u00d7", "\u00ad",
                                    "\u0661", "\ufffd", "\u4e2d", "\u00aa"])
def test_one_regex_flag_letter_matches_the_reference(twin, letter):
    for body in [f"x = /}}/{letter}in /}}/", f"x = /x/{letter}typeof /}}/ }}",
                 f"return /x/{letter} /{{/"]:
        assert twin["check_host_body"]("ts", body, "") == _reference_text(
            "ts", body)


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
        try:
            want = _reference_text(backend, body)
        except ValueError as exc:  # an unknown backend
            want = str(exc)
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


def test_a_long_java_body_with_escapes_is_scanned_quickly(twin):
    import time
    body = ("int a = 1; \\u0041 x;\n" * 2000)
    started = time.monotonic()
    got = twin["check_host_body"]("java", body, "")
    assert got == _reference_text("java", body)
    assert time.monotonic() - started < 30


# ------------------------------------------- the letter-table generator

_ALPHA_MODULE = ROOT / "src" / "revl" / "_alpha_u15.py"
_ALPHA_RVL = ROOT / "selfhost" / "host_body.rvl"
_ALPHA_CHUNK = 500  # even, so no pair is split
_ALPHA_HEADER = '''"""Generated data: the non-ASCII letters of Unicode 15.0.0.

Do not edit by hand. Regenerate with
`python3 tests/test_selfhost_host_body.py --write-alpha` on a Python whose
Unicode data is 15.0.0 (Python 3.12); it rewrites this file and the
`alpha_ranges` table in selfhost/host_body.rvl.

Inclusive (first, last) code point pairs, in ascending order, of every
code point above U+007F where `str.isalpha()` holds under Unicode 15.0.0.
The host-body scanner (`revl.host_body`) reads a TypeScript regex flag
letter from this table, so its verdict does not depend on the Unicode
version of the Python running it. The self-host twin
(selfhost/host_body.rvl, `alpha_ranges`) holds the same pairs, and
tests/test_selfhost_host_body.py checks that the two are identical.
"""
'''


def _rows(items: list[str], indent: str, width: int) -> list[str]:
    rows, row = [], ""
    for item in items:
        if row and len(indent + row + " " + item) > width:
            rows.append(indent + row)
            row = item
        else:
            row = item if not row else row + " " + item
    if row:
        rows.append(indent + row)
    return rows


def _write_alpha() -> None:
    if unicodedata.unidata_version != "15.0.0":
        raise SystemExit(
            "--write-alpha needs Unicode 15.0.0 data (Python 3.12); this "
            f"Python has {unicodedata.unidata_version}")
    flat = _python_alpha_ranges()
    pairs = [f"({flat[k]}, {flat[k + 1]})," for k in range(0, len(flat), 2)]
    module = (_ALPHA_HEADER + '\nUNICODE_VERSION = "15.0.0"\n\nALPHA_RANGES = (\n'
              + "\n".join(_rows(pairs, "    ", 79)) + "\n)\n")
    _ALPHA_MODULE.write_text(module, encoding="utf-8")
    # one list literal per chunk: the frontier scan bounds the items at one
    # bracket level
    chunks = [flat[k:k + _ALPHA_CHUNK] for k in range(0, len(flat), _ALPHA_CHUNK)]
    names = [f"alpha_ranges_{k}" for k in range(len(chunks))]
    joined = f"{names[0]}()" + "".join(f".concat({n}())" for n in names[1:])
    block = ("// BEGIN alpha_ranges\npub fn alpha_ranges() -> List[Int] {\n"
             f"  return {joined}\n}}\n")
    for name, chunk in zip(names, chunks):
        numbers = [f"{code}," for code in chunk]
        numbers[-1] = numbers[-1].rstrip(",")
        block += (f"\nfn {name}() -> List[Int] {{\n  return [\n"
                  + "\n".join(_rows(numbers, "    ", 100)) + "\n  ]\n}\n")
    rvl = _ALPHA_RVL.read_text(encoding="utf-8")
    begin = rvl.index("// BEGIN alpha_ranges\n")
    end = rvl.index("// END alpha_ranges\n")
    _ALPHA_RVL.write_text(rvl[:begin] + block + rvl[end:], encoding="utf-8")
    print(f"wrote {len(pairs)} ranges to {_ALPHA_MODULE.relative_to(ROOT)} "
          f"and {_ALPHA_RVL.relative_to(ROOT)}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-alpha"]:
        _write_alpha()
    else:
        raise SystemExit(
            "usage: python3 tests/test_selfhost_host_body.py --write-alpha")
