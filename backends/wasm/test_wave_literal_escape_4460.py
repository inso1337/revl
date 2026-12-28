"""Issue #4460: `run_component_str` escapes the argument for the WAVE literal.

Before the fix the argument was interpolated raw into the invoke expression
(`--invoke 'func("...")'`), so a `"` closed the literal early and a `\\`
opened an escape: an argument containing either could break out and inject
WAVE expressions. Safe by convention only until now: the quarantine battery
keeps its probes quote/backslash-free. The fix escapes the argument with the
SAME mapping as the repo's own escaper, tools/build_gate_wasm.py `wave_string`
(:955-975): backslash and quote first, then LF to `\\n`, CR to `\\r`, tab to
`\\t` and every other character below 0x20 to `\\u{...}`. Raw LF is the case
that already bit: wasmtime 47.0.3 refuses a raw newline inside a string token
("invalid token"), so an LF-carrying argument never reached the guest at all,
and the first version of this fix (backslash and quote only) left that hole
open while claiming any argument round-trips.

These tests drive `run_component_str` two ways. Most replace `run_component`
with a capture, so they need no wasmtime: they assert the exact invoke
expression for a battery of arguments against the repo's own `wave_string` as
oracle (no drift between the two escapers), that the escaped literal
round-trips back to the original argument under a model of the REAL WAVE
grammar, and that the size refusal reads the escaped form. One test drives
the real parser end to end when wasmtime and wasm-tools are present
(skipping otherwise, per the wasm tier's policy): the built echoer component
receives each battery argument through the real `wasmtime run --invoke` parse
and echoes it back byte for byte.
"""

import importlib.util
import os
import pathlib
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parent
ROOT = BACKEND.parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(BACKEND))

import canonical  # noqa: E402

EmitError = canonical.EmitError

_REQUIRE = os.environ.get("REVL_REQUIRE_WASMTIME", "").strip().lower() not in (
    "", "0", "false", "no")


def _repo_wave_tools():
    """tools/build_gate_wasm.py loaded by path: the repo's own WAVE escaper
    (`wave_string`) and result reader (`unwave_string`), the oracle below."""
    spec = importlib.util.spec_from_file_location(
        "build_gate_wasm", ROOT / "tools" / "build_gate_wasm.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _captured_invoke(monkeypatch, arg: str, func: str = "echo") -> str:
    """Run run_component_str with run_component replaced by a capture."""
    seen = {}

    def fake_run(component_path, invoke, **kwargs):
        seen["invoke"] = invoke
        return '"ok"'

    monkeypatch.setattr(canonical, "run_component", fake_run)
    out = canonical.run_component_str(pathlib.Path("component.wasm"), func, arg)
    assert out == "ok"  # the quoted result is unquoted, as before
    return seen["invoke"]


# The battery: every argument class the escaper must handle. Quotes,
# backslashes, their combinations, the issue's injection shape, LF, CR, tab,
# other control characters below 0x20, DEL (which the repo escaper passes
# through raw), and plain/unicode anchors.
BATTERY = [
    "",
    "plain",
    'a"b',
    "a\\b",
    'a\\"b',
    '""\\\\',
    '"); inject("x',
    "tab\tand\nnewline",
    "cr\rhere",
    "ctl\x01\x0b\x1f",
    "del\x7f",
    "unicode: héllo→world",
]


def _unescape_literal(body: str) -> str:
    """Read a WAVE string-literal body back under the REAL grammar.

    Implements the unescaping tools/build_gate_wasm.py `unwave_string`
    (:977-997) performs on wasmtime's result lines: `\\\\` -> `\\`, `\\"` -> `"`,
    `\\n` -> LF, `\\r` -> CR, `\\t` -> tab, `\\u{hex}` -> the codepoint. It
    rejects what the real parser (wasmtime 47.0.3, probed) rejects: an unknown
    escape, a malformed or out-of-range `\\u{...}`, and a trailing backslash.
    It also rejects any RAW control character below 0x20. The real parser
    tolerates a raw tab or CR but refuses a raw LF ("invalid token"), and the
    repo escaper never emits any raw control character, so one in the body
    means the escaper under test is incomplete, not that the grammar allows
    it. The old model accepted raw LF and mapped any `\\x` to `x`, which
    certified a round trip the real grammar does not provide.
    """
    mapping = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
    out = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\":
            if i + 1 >= len(body):
                raise ValueError("trailing backslash in literal body")
            esc = body[i + 1]
            if esc == "u":
                # body[i] is the backslash, body[i + 1] the 'u', body[i + 2]
                # the '{'; the hex digits run from i + 3 to the closing '}'
                close = body.find("}", i + 3)
                if close == -1:
                    raise ValueError(f"malformed \\u escape in {body!r}")
                hexdigits = body[i + 3:close]
                if (not hexdigits or any(
                        c not in "0123456789abcdefABCDEF" for c in hexdigits)):
                    raise ValueError(f"malformed \\u escape in {body!r}")
                cp = int(hexdigits, 16)
                if cp > 0x10FFFF:
                    raise ValueError(f"\\u escape out of range in {body!r}")
                out.append(chr(cp))
                i = close + 1
                continue
            if esc not in mapping:
                raise ValueError(f"unknown escape \\{esc} in {body!r}")
            out.append(mapping[esc])
            i += 2
            continue
        if ord(ch) < 0x20:
            raise ValueError(f"raw control character {ch!r} in literal body")
        out.append(ch)
        i += 1
    return "".join(out)


def test_plain_argument_keeps_a_byte_identical_expression(monkeypatch):
    """Anchor: an argument with no special character, which is every existing
    caller, sees exactly the expression it saw before the fix."""
    assert _captured_invoke(monkeypatch, "hello") == 'echo("hello")'
    assert _captured_invoke(monkeypatch, "") == 'echo("")'
    assert _captured_invoke(monkeypatch, "x" * 64) == f'echo("{"x" * 64}")'


def test_quote_is_escaped(monkeypatch):
    assert _captured_invoke(monkeypatch, 'a"b') == 'echo("a\\"b")'


def test_backslash_is_escaped(monkeypatch):
    assert _captured_invoke(monkeypatch, "a\\b") == 'echo("a\\\\b")'


def test_control_characters_are_escaped(monkeypatch):
    """LF, CR, tab and the other <0x20 characters take the repo escaper's
    forms. A raw LF argument used to ride the invoke expression unescaped,
    which wasmtime refuses to parse at all."""
    assert _captured_invoke(monkeypatch, "tab\tand\nnewline") == \
        'echo("tab\\tand\\nnewline")'
    assert _captured_invoke(monkeypatch, "cr\rhere") == 'echo("cr\\rhere")'
    assert _captured_invoke(monkeypatch, "ctl\x01\x0b\x1f") == \
        'echo("ctl\\u{1}\\u{b}\\u{1f}")'


def test_escaper_matches_the_repo_escaper_for_every_byte(monkeypatch):
    """No drift, proven by sweep: for every codepoint below 0x80 plus samples
    above, the invoke expression run_component_str builds is exactly the one
    the repo's own wave_string builds."""
    bgw = _repo_wave_tools()
    for cp in list(range(0x80)) + [0xE9, 0x2192, 0x1F600]:
        arg = f"a{chr(cp)}b"
        assert _captured_invoke(monkeypatch, arg) == f"echo({bgw.wave_string(arg)})", \
            f"escaper drift at U+{cp:04X}"


def test_injection_attempt_stays_inside_the_literal(monkeypatch):
    """The issue's exploit shape: the argument tries to close the literal and
    inject a second call. Every quote it carries must arrive escaped, so the
    only structural quotes left are the literal's own."""
    arg = '"); inject("x'
    invoke = _captured_invoke(monkeypatch, arg)
    assert invoke == 'echo("\\"); inject(\\"x")'
    # the literal body, read back under the real grammar, is the argument
    body = invoke[len('echo("'):-len('")')]
    assert _unescape_literal(body) == arg


def test_escaped_literal_round_trips_the_argument(monkeypatch):
    """Battery: whatever the argument holds, the literal body unescapes back
    to it byte for byte under the real grammar model. Every entry must round
    trip; an entry the model rejects (raw control character, bad escape)
    indicts the escaper, not the model."""
    for arg in BATTERY:
        invoke = _captured_invoke(monkeypatch, arg)
        prefix, suffix = 'echo("', '")'
        assert invoke.startswith(prefix) and invoke.endswith(suffix)
        body = invoke[len(prefix):-len(suffix)]
        assert _unescape_literal(body) == arg, f"round trip failed for {arg!r}"


def test_model_rejects_raw_control_characters_and_bad_escapes():
    """The model is not lenient. A raw LF is what wasmtime itself refuses;
    the model refuses every raw character below 0x20 because the repo escaper
    never emits one, so its presence indicts the escaper, not the grammar.
    Unknown escapes, malformed or out-of-range `\\u{...}` and a trailing
    backslash are refused by wasmtime 47.0.3 itself (probed)."""
    for bad in ["a\nb", "a\tb", "a\rb", "a\x01b", "a\\qb", "a\\u{}b",
                "a\\u41b", "a\\u{110000}b", "ab\\"]:
        with pytest.raises(ValueError):
            _unescape_literal(bad)


def test_size_refusal_reads_the_escaped_form(monkeypatch):
    """The refusal guards the argv entry, and the escaped form is what rides
    it: an argument of raw quotes or raw LFs at the raw limit doubles once
    escaped and must be refused with the clean EmitError, not an OS Errno 7
    (or, for LF, a wasmtime parse refusal)."""
    limit = canonical.ARGV_STR_LIMIT
    with pytest.raises(EmitError):
        _captured_invoke(monkeypatch, '"' * limit)
    with pytest.raises(EmitError):
        _captured_invoke(monkeypatch, "\n" * limit)
    # anchors: plain payloads keep the old threshold exactly
    with pytest.raises(EmitError):
        _captured_invoke(monkeypatch, "a" * (limit + 1))
    assert _captured_invoke(monkeypatch, "a" * limit) == f'echo("{"a" * limit}")'


def _toolchain_or_skip():
    if canonical.wasm_tools_binary() is None or canonical.wasmtime_binary() is None:
        if _REQUIRE:
            pytest.fail(
                "wasm-tools and/or wasmtime absent, so the real-parser round "
                "trip cannot run. REVL_REQUIRE_WASMTIME is set (CI), so this "
                "fails instead of skipping.", pytrace=False)
        pytest.skip("wasm-tools/wasmtime not installed "
                    "(set REVL_REQUIRE_WASMTIME=1 to make this a failure)")


def test_real_parser_round_trips_the_argument(monkeypatch, tmp_path):
    """End to end through the REAL parser: the built echoer component receives
    each battery argument via `wasmtime run --invoke` and echoes it back byte
    for byte. On the pre-fix head the LF-carrying argument dies here with
    ComponentTrap (wasmtime refuses the raw newline inside the token), which
    is where the battery reaches it; the capture-based tests above show the
    CR, tab and control arguments mismatch the repo escaper's expression on
    that head too. On the fixed head every entry parses and round-trips."""
    _toolchain_or_skip()
    from revl import compile_source  # lazy: the capture tests above need no revl
    src = (BACKEND / "golden" / "canonical_echoer.revl").read_text(encoding="utf-8")
    res = canonical.emit_component(compile_source(src), service="Echoer")
    component = canonical.build_component(
        res["core_wat"], res["wit"], tmp_path, res["world"], name="echoer")
    canonical.validate_component(component)

    bgw = _repo_wave_tools()
    real_run = canonical.run_component
    seen = {}

    def recording_run(component_path, invoke, **kwargs):
        seen["invoke"] = invoke
        seen["out"] = real_run(component_path, invoke, **kwargs)
        return seen["out"]

    monkeypatch.setattr(canonical, "run_component", recording_run)
    for arg in BATTERY:
        canonical.run_component_str(component, "echo", arg)
        # the exact expression the repo's own escaper builds for this argument
        assert seen["invoke"] == f"echo({bgw.wave_string(arg)})", \
            f"expression drift for {arg!r}"
        # the guest received exactly `arg`: it echoed the argument back, and
        # wasmtime's WAVE result line unescapes to it. run_component_str's own
        # result side strips the outer quotes without unescaping (a
        # pre-existing sibling, out of scope here), so the assertion reads the
        # raw result line the recording wrapper captured.
        assert bgw.unwave_string(seen["out"]) == arg, \
            f"real round trip failed for {arg!r}"
