"""The self-hosted lexer (selfhost/lexer.rvl, syntax-2.0 §11): compiled by
revl, emitted through the python backend, executed, and cross-checked
token-for-token against the reference lexer (src/revl/lexer.py) over every
tracked `.rvl` file in the tree, including its own source (self-application)."""

import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.lexer import lex as reference_lex  # noqa: E402

def _tracked_rvl() -> list[str]:
    """Every tracked `.rvl` file (selfhost, stdlib, tests, examples, bench,
    backends, ...): the differential corpus is the whole tree, not a sample,
    so a lexer form only one file uses still has an oracle."""
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "*.rvl"],
                         capture_output=True, text=True, check=True).stdout
    return sorted(f for f in out.split("\0") if f)


CORPUS = _tracked_rvl()

# Known divergences, each pinned to its exact shape so a change in either lexer
# fails here instead of passing silently. Key: path; value: (issue, the error
# token text the self-host lexer gives where the reference lexes on).
PINNED = {
    # The reference lexes an Int literal past the 64-bit range and refuses it in
    # the checker (`_reject_int_literal_range`); the self-host refuses it in the
    # lexer (`radix_value`), because its checker and parser hold the literal as
    # an Int. Both refuse the program; only the stage differs.
    "examples/rejections/t20_int_literal_range.rvl":
        ("#4071", "int literal out of 64-bit range"),
}


def _exec_emitted(tag: str) -> dict:
    """Compile selfhost/lexer.rvl, emit python, exec. The component in the
    file makes the emitted module import the cordis-py `runtime` adapter;
    the pure functions under test don't touch it, so a lazy stub suffices."""
    ir = compile_files([str(ROOT / "selfhost" / "lexer.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        f"pyemit_selfhost_{tag}", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_lexer.py", "exec"), namespace)
    finally:
        # never leak the stub into other tests' real runtime imports
        if had_runtime:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


def _emitted_lex_src():
    return _exec_emitted("x")["lex_src"]


def _esc(s: str) -> str:
    """Mirror of `esc` in selfhost/lexer.rvl — a part payload containing the
    "|" join separator (e.g. `${a || b}`) would otherwise be unrecoverable."""
    return s.replace("%", "%%").replace("|", "%p")


def _canon_reference(tokens):
    """Reference tokens -> the (kind, text, line) shape the revl lexer
    produces (ints as digits, template parts serialized, eof text "")."""
    out = []
    for t in tokens:
        if t.kind == "eof":
            out.append(("eof", "", t.line))
        elif t.kind == "int":
            out.append(("int", str(t.value), t.line))
        elif t.kind == "float":
            # the reference holds a parsed float, the revl lexer the source
            # text; both must denote the same value, so compare the value
            out.append(("float", repr(float(t.value)), t.line))
        elif t.kind == "template":
            parts = "|".join(
                ("t:" if k == "text" else "v:") + _esc(s) for k, s in t.value)
            out.append(("template", parts, t.line))
        elif t.kind == "hostbody":
            # `selfhost/lexer.rvl` encodes `<backend>{<verbatim body>`
            backend, body = t.value
            out.append(("hostbody", backend + "{" + body, t.line))
        else:
            out.append((t.kind, str(t.value), t.line))
    return out


def _canon_emitted(tokens):
    return [(t["kind"],
             repr(float(t["text"])) if t["kind"] == "float" else t["text"],
             t["line"]) for t in tokens]


@pytest.fixture(scope="module")
def lex_src():
    return _emitted_lex_src()


def test_corpus_is_the_whole_tree():
    assert "selfhost/lexer.rvl" in CORPUS  # the lexer lexes itself
    assert len(CORPUS) > 1000, len(CORPUS)
    assert set(PINNED) <= set(CORPUS)


@pytest.mark.parametrize("rel", CORPUS)
def test_selfhosted_lexer_matches_reference(lex_src, rel):
    source = (ROOT / rel).read_text(encoding="utf-8")
    got = _canon_emitted(lex_src(source))
    errors = [t for t in got if t[0] == "error"]
    try:
        reference = reference_lex(source, rel)
    except RevlError:
        # the reference refuses the file: the self-host lexer must refuse it too
        assert errors, "reference lexer refuses this file, self-host lexer accepts it"
        return
    want = _canon_reference(reference)
    if rel in PINNED:
        issue, text = PINNED[rel]
        assert [t[1] for t in errors] == [text], (issue, errors)
        assert got != want, f"{rel} now matches the reference: drop its PINNED entry ({issue})"
        return
    assert not errors, errors
    assert got == want


def test_selfhosted_lexer_in_file_tests_pass():
    """The .rvl file's own `test` blocks run under the python backend."""
    namespace = _exec_emitted("t")
    tests = namespace.get("REVL_TESTS")
    assert tests and len(tests) >= 3, "expected the file's test blocks in REVL_TESTS"
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()


def test_selfhosted_keyword_set_matches_reference():
    """Close the class, not just the instance.

    `hole` was in the reference KEYWORDS and absent from the revl lexer's
    `keywords()`, and the corpus test above did not catch it — no corpus
    file uses `hole`, so the two lexers agreed on every input they were
    ever asked about. A differential oracle only covers what the corpus
    exercises; a set that must stay equal should be compared as a set.
    """
    from revl.lexer import KEYWORDS

    # Keywords the reference frontend has gained but whose self-host port is a
    # separately-tracked follow-up slice, so `selfhost/lexer.rvl` does not carry
    # them yet. `break`/`continue` landed in the reference at item 379
    # (docs/design/379-break-continue.md) and their self-host port is item 391,
    # done here, so they are no longer pending. Drop an entry from here as its
    # 391 port lands.
    PENDING_SELFHOST_PORT = set()
    expected = set(KEYWORDS) - PENDING_SELFHOST_PORT

    emitted = set(_exec_emitted("kw")["keywords"]())
    assert emitted == expected, {
        "missing from selfhost": sorted(expected - emitted),
        "extra in selfhost": sorted(emitted - expected),
    }


# Interpolation forms the corpus never exercises. The revl lexer used to
# accept only `${ident}` and returned an `error` token for everything else,
# while the reference captures the body as raw brace-balanced source for the
# parser to re-parse (§3.2). Same class of miss as `hole` above: legal input
# nobody happened to lex.
TEMPLATE_CASES = [
    "`sum is ${a + b}!`",
    "`hi ${name}`",
    "`n=${r.count}`",
    "`rec ${ {a: 1} }`",
    "`multi\n${x}\nline`",
    "`plain`",
    "`$ bare`",
    "`${f(1, 2)}`",
]


@pytest.mark.parametrize("src", TEMPLATE_CASES)
def test_selfhosted_lexer_templates_match_reference(lex_src, src):
    got = _canon_emitted(lex_src(src))
    assert "error" not in {k for k, _, _ in got}, got
    assert got == _canon_reference(reference_lex(src, "template_case.rvl"))



# Float literals, which no corpus file contains — the same blind spot `hole`
# and `${a || b}` fell into. `.` starts a fraction only before a digit, so
# `7.div_trunc(2)` must stay an Int and a method call, and `1e` must stay an
# Int beside an ident rather than becoming an error.
NUMBER_CASES = [
    "1.5", "0.0", "1e10", "1E10", "1.5e-3", "1.5e+3", "2.0",
    "7.div_trunc(2)", "1", "1e", "3.", "x.mod(2)", "let a = 1.5 + 2",
]


@pytest.mark.parametrize("src", NUMBER_CASES)
def test_selfhosted_lexer_numbers_match_reference(lex_src, src):
    got = _canon_emitted(lex_src(src))
    assert "error" not in {k for k, _, _ in got}, got
    assert got == _canon_reference(reference_lex(src, "number_case.rvl"))


# Non-decimal integer prefixes (item 381) and `_` digit-group separators
# (item 381), plus single-quoted string literals (item 382) — three lexer-local
# forms the reference lexer accepts that no corpus file exercises, so the
# differential oracle stayed green while the self-host lexer lacked them (the
# same blind-spot family as `hole`, `${a || b}`, and the float cases above).
# The reference normalizes a non-decimal / underscored int to its parsed value
# (`str(int(digits, base))`), so the token TEXT the two lexers must agree on is
# the decimal spelling: `0xFF` -> `255`, `1_000` -> `1000`, not the raw slice.
LITERAL_FORM_CASES = [
    # hex / binary / octal integers, either case for the prefix and a-f digits
    "0xFF", "0xff", "0XFF", "0x0", "0xdead_beef", "0b1010", "0B1010",
    "0o755", "0O17", "0x1_00", "let mask = 0xFF_FF",
    # decimal underscore separators
    "1_000", "1_000_000", "0_0", "1_2_3", "let n = 10_000 + 1",
    # underscores inside a float's parts (int part, fraction, exponent)
    "1_000.5", "3.14_15", "1_0e1_0",
    # single-quoted string literals (same token kind + escapes as `"..."`)
    "'a'", "'hello'", "''", "'a b c'",
    r"'it\'s'",       # \' escapes the closing quote
    r"'back\\slash'",  # \\ is a literal backslash
    r"'not\\nnewline'",  # \\n is a literal backslash + n (`\n` is refused, #3434)
    r'"\d+"',            # a backslash outside `n t r` stays verbatim
    "let s = 'x' + 'y'",
]


@pytest.mark.parametrize("src", LITERAL_FORM_CASES)
def test_selfhosted_lexer_literal_forms_match_reference(lex_src, src):
    got = _canon_emitted(lex_src(src))
    assert "error" not in {k for k, _, _ in got}, got
    assert got == _canon_reference(reference_lex(src, "literal_form_case.rvl"))


# Issue #3434: a plain string holding `\n`, `\t` or `\r` is refused by the
# reference lexer with the column of the backslash. The self-host lexer stops
# at an `error` token whose text is the reference's message, byte for byte.
FALSE_ESCAPE_CASES = [
    r'let s = "a\nb"',
    r"let s = 'a\tb'",
    r'f("x", "a\rb")',
    "// one\n  let s = \"ok\\\\n then \\n\"",
    r'"\t\n"',
]


@pytest.mark.parametrize("src", FALSE_ESCAPE_CASES)
def test_selfhosted_lexer_refuses_a_false_escape_like_the_reference(lex_src, src):
    from revl.errors import RevlError
    with pytest.raises(RevlError) as excinfo:
        reference_lex(src, "false_escape_case.rvl")
    assert excinfo.value.code == "FALSE_ESCAPE"
    got = _canon_emitted(lex_src(src))
    errors = [t for t in got if t[0] == "error"]
    assert errors == [("error", excinfo.value.message, excinfo.value.line)], got


# The Int32 bitwise operators (item 366): the two-char shifts `<<`/`>>` and the
# single-char `&`/`^`/`~` — tokens the reference lexer produces but no corpus
# file exercised, so the differential lexer oracle stayed green while the
# self-host lexer lacked them (the same blind-spot family as `hole` above). `|`
# already lexed (the variant separator), so it is covered by the corpus; the
# combinations below pin that `<<`/`>>` win over `<`/`>`, that `&&`/`||` still
# lex before a lone `&`/`|`, and that `~` lexes as its own prefix token.
BITWISE_CASES = [
    "a & b", "a | b", "a ^ b", "a << b", "a >> b", "~a",
    "a & b | c ^ d", "a << b >> c", "a << b + c", "a | b & c",
    "~a & ~b", "a && b & c", "a || b | c", "x & 0xFF", "1 << 8",
    "flags & MASK | BIT", "a >> 2 << 1", "~ ~ a", "a<<b", "a>>b>=c",
]


@pytest.mark.parametrize("src", BITWISE_CASES)
def test_selfhosted_lexer_bitwise_match_reference(lex_src, src):
    got = _canon_emitted(lex_src(src))
    assert "error" not in {k for k, _, _ in got}, got
    assert got == _canon_reference(reference_lex(src, "bitwise_case.rvl"))


# The loop-control keywords `break`/`continue` (item 379, self-host port item
# 391): now that they are keywords on both sides, each must lex as a `kw` token
# (not `ident`), including when adjacent to punctuation, so a `break;` or a
# `continue }` in a loop body streams the same tokens on both lexers.
LOOP_CONTROL_CASES = [
    "break", "continue", "break;", "continue;",
    "while (c) { break }", "for (x of xs) { continue }",
    "if (c) { break } else { continue }",
    "while (true) { if (x) { break }; i += 1 }",
    "for (x of xs) { if (x < 0) { continue }; total += x }",
]


@pytest.mark.parametrize("src", LOOP_CONTROL_CASES)
def test_selfhosted_lexer_loop_control_match_reference(lex_src, src):
    got = _canon_emitted(lex_src(src))
    assert "error" not in {k for k, _, _ in got}, got
    assert got == _canon_reference(reference_lex(src, "loop_control_case.rvl"))


# Host-body trivia (`_HOST_TRIVIA`): a `}` inside a host string, char literal or
# block comment must not close the body, per backend family. The tree exercised
# only one of these (a rust `'"'` char literal in selfhost/emit_py.rvl, which
# closed the body early on the `"` path alone); each form gets a case here.
HOSTBODY_CASES = [
    '@rs { let q = \'"\'; x("}") }\nfn f() {}',          # char literal holding `"`
    "@rs { let c = '}'; }\nfn f() {}",                   # char literal holding `}`
    "@rs { fn f<'a>(x: &'a str) { } }\nfn g() {}",       # lifetimes are not literals
    "@go { /* } */ x := `}` }\nfn f() {}",               # block comment, raw string
    "@java { char c = '\\''; String s = \"}\"; }\nfn f() {}",
    "@ts { const s = '}' + `}`; /* { */ }\nfn f() {}",    # ts `'` is a string
    "@py { s = '}'; t = \"\"\"\n}\n\"\"\" }\nfn f() {}",  # triple quotes span lines
    "@py { u = '''{''' }\nfn f() {}",
    "@wasm { (; } ;) (i32.const 1) }\nfn f() {}",       # wasm block comment
    "@unknown { /* } */ }\nfn f() {}",                  # unknown backend: C family
    "@rs { x(\"}\n) }\nfn f() {}",                     # a `"` string ends at a newline
    "@ts { // }\n}\nfn f() {}",                         # host line comments are NOT trivia
]


@pytest.mark.parametrize("src", HOSTBODY_CASES)
def test_selfhosted_lexer_host_body_trivia_match_reference(lex_src, src):
    got = _canon_emitted(lex_src(src))
    assert "error" not in {k for k, _, _ in got}, got
    assert got == _canon_reference(reference_lex(src, "hostbody_case.rvl"))


def test_selfhosted_lexer_refuses_an_unterminated_host_body(lex_src):
    src = "@ts { const s = \"x }\n"  # the reference: unterminated @ts host body
    with pytest.raises(RevlError):
        reference_lex(src, "hostbody_case.rvl")
    assert "error" in {t[0] for t in _canon_emitted(lex_src(src))}
