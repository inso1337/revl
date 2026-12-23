"""Issue #4085: the words reserved only in strict mode code (`public`,
`private`, `protected`, `interface`, `package`, `implements`) on the ts tier.

An ES module is strict, so node refuses a binding of one of those names. The
emitter renames it like any other reserved word. Property names and tag strings
are not bindings and keep their spelling, or a lookup would miss.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files, compile_source  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402

DOC = ROOT / "tests" / "noncensus_corpus" / "emit_ts_strict_names.rvl"
VITEST = ROOT / "backends" / "typescript" / "node_modules" / ".bin" / "vitest"
WORDS = ("implements", "interface", "package", "private", "protected", "public")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")

#: One program per binding place, `W` standing for the word. Each `t(1n)` is 2.
POSITIONS = {
    "parameter": "pub fn t(W: Int) -> Int { return W + 1 }",
    "let": "pub fn t(x: Int) -> Int { let W = x + 1\n return W }",
    "var": "pub fn t(x: Int) -> Int { var W = x\n W = W + 1\n return W }",
    "match_bind": (
        "fn o(x: Int) -> Opt[Int] { return Some(x) }\n"
        "pub fn t(x: Int) -> Int { return match o(x) { Some(W) => W + 1, None => 0 } }"),
    "arrow_parameter": "pub fn t(x: Int) -> Int { let f = (W: Int) => W + 1\n return f(x) }",
    "loop_bind": "pub fn t(x: Int) -> Int { var s = x\n for (W of [1]) { s = s + W }\n return s }",
    "destructuring": (
        "type B = { W: Int }\n"
        "pub fn t(x: Int) -> Int { let b: B = { W: x }\n let { W } = b\n return W + 1 }"),
    "function": "fn W(x: Int) -> Int { return x + 1 }\npub fn t(x: Int) -> Int { return W(x) }",
    "extern": (
        "extern pure fn W(x: Int) -> Int = @ts { return x + 1n }\n"
        "pub fn t(x: Int) -> Int { return W(x) }"),
    "extern_parameter": (
        "extern pure fn q(W: Int) -> Int = @ts { return W_ + 1n }\n"
        "pub fn t(x: Int) -> Int { return q(x) }"),
    "case": (
        "type C = W(Int) | Other\n"
        "pub fn t(x: Int) -> Int { let c: C = W(x + 1)\n"
        " return match c { W(v) => v, _ => 0 } }"),
}


def _node(tmp_path, source: str, expression: str) -> str:
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(source + f"\nconsole.log(String({expression}));\n", encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@needs_node
@pytest.mark.parametrize("position", sorted(POSITIONS))
def test_a_strict_mode_word_binds_under_node(tmp_path, position):
    """All six words at one binding place, in one module."""
    parts = []
    for word in WORDS:
        src = re.sub(r"\bW(_?)\b", rf"{word}\1", POSITIONS[position])
        # one module per word would cost six node starts; keep the names apart
        src = re.sub(r"\b([toqBC])\b", rf"\1_{word}", src)
        parts.append(src.replace("Other", f"Other_{word}"))
    module = backend_emitter("typescript").emit(compile_source("\n".join(parts)))
    calls = ", ".join(f"t_{word}(1n)" for word in WORDS)
    assert _node(tmp_path, module, f"[{calls}]") == ",".join(["2"] * 6)


@needs_node
@pytest.mark.parametrize("word", ["eval", "arguments"])
def test_an_extern_parameter_strict_mode_cannot_bind(tmp_path, word):
    src = POSITIONS["extern_parameter"].replace("W", word)
    module = backend_emitter("typescript").emit(compile_source(src))
    assert _node(tmp_path, module, "t(1n)") == "2"


@needs_node
@pytest.mark.parametrize("expression, expected", [
    ("bindings(1n, [2n, 3n])", "8"),
    ("fields(4n)", "14"),
    ("calls(2n)", "7"),
    ("tag(7n)", "7"),
])
def test_the_corpus_document_runs(tmp_path, expression, expected):
    ir = {**compile_files([str(DOC)]), "components": [], "services": {}, "tests": []}
    module = backend_emitter("typescript").emit(ir)
    assert _node(tmp_path, module, expression) == expected


def test_property_names_and_tags_keep_their_spelling():
    out = backend_emitter("typescript").emit(compile_files([str(DOC)]))
    assert 'p["package"]' in out and '"public": bigint' in out       # record field
    assert '{ kind: "private"; value: bigint }' in out                # ADT tag
    assert 'case "private":' in out
    assert 'ctx.provide("public"' in out and "ctx.public.get(" in out  # service key
    assert "$revl_root.package.put(" in out
    assert '"private"?: bigint' in out and '{"private": 5n}' in out    # config field


@pytest.mark.skipif(shutil.which("node") is None or not VITEST.exists(),
                    reason="vitest not installed in backends/typescript")
@pytest.mark.parametrize("names", [
    pytest.param({}, id="strict_words"),
    # words the emitter already renamed, whose key and config field it lost
    pytest.param({"public": "delete", "private": "static", "package": "new"}, id="keywords"),
    # the component itself: `load` names the declared object
    pytest.param({"Source": "protected", "Relay": "delete"}, id="components"),
])
def test_keys_and_config_fields_reach_the_component(tmp_path, names):
    source = "service" + DOC.read_text(encoding="utf-8").split("\nservice", 1)[1]
    source = source.split("extern pure", 1)[0] + "component" + source.split("\ncomponent", 1)[1]
    for old, new in names.items():
        source = re.sub(rf"\b{old}\b", new, source)
    path = tmp_path / "keys.rvl"
    path.write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "test", str(path), "--backend", "ts"],
        capture_output=True, text=True, cwd=ROOT)
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, output[-2000:]
    assert "skip" not in output.lower(), output[-2000:]
