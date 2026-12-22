"""The `@go` and `@java` bodies of the host externs the self-host's shared helpers
read (issue #3143): stdlib/value.rvl's accessors, emit_shared.rvl's `num_str`
and emit_py_core.rvl's `py_repr` / `mangle_with`.

Each body is built into one probe program per tier and run over the same inputs
as the `@py` body, which is the reference: every result must be the value the
`@py` body returns. Results cross the process boundary as a small tag text (a
float by its bits, a string by its UTF-8 hex) so no JSON number or escape rule
of either host decides the comparison.

The go tier keeps a record in a Go map, which has no insertion order, so its
bodies read a record's keys in ascending byte order (the go record caveat in
stdlib/json.rvl's header); its expected values are the `@py` body's over the
same record with its keys sorted.
"""
from __future__ import annotations

import re
import shutil
import struct
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

from test_selfhost_host_extern_bodies_3143 import (  # noqa: E402
    JSONV, _externs, _py_fn, _samples)

VALUE = _externs(ROOT / "stdlib" / "value.rvl")
SHARED = _externs(ROOT / "selfhost" / "emit_shared.rvl")
PYCORE = _externs(ROOT / "selfhost" / "emit_py_core.rvl")

TARGETS = [("value", n, VALUE[n]) for n in VALUE] + [
    ("shared", "num_str", SHARED["num_str"]),
    ("pycore", "py_repr", PYCORE["py_repr"]),
    ("pycore", "mangle_with", PYCORE["mangle_with"]),
]

RECORDS = [{"b": 1, "a": None, "k": [1, "x"], "z": {"q": 2.5}}, {"name": "n", "kind": "lit"},
           {"é": True, "a": False}]
VALUES = JSONV + RECORDS
NAMES = ["a", "b", "k", "kind", "zz", ""]


# Python's `\d` is Nd and its `\w` a letter, any number or `_`: superscript
# two and a Roman numeral are word characters, a combining mark and a connector
# punctuation are not, and only a decimal digit counts in `_ov<N>`.
TEMP_NAMES = ["_ov\u00b2", "_ov\u216b", "_ov\u0663", "_ov\uff11", "_effect_\u0661",
              "_revl\u0301", "_revl\u00b2", "_revl\u203f", "_revl\u216b", "_Revl\u00e9",
              "_REVL\u65e5", "__revl\u00aa", "_ov1\u0301"]


def _sets(name: str, params: list) -> list[list]:
    if name == "mangle_with":
        return _samples(name, params, "go") + [[n, False, False, True] for n in TEMP_NAMES]
    if not name.startswith("value_"):
        return _samples(name, params, "go")
    types = [t for _, t in params]
    if types == ["Value"]:
        return [[v] for v in VALUES]
    if types == ["Value", "Str"]:
        return [[v, n] for v in VALUES for n in NAMES]
    if types == ["Value", "Int"]:
        return [[v, i] for v in VALUES for i in (-1, 0, 1, 2, 5)]
    raise KeyError(name)


def test_every_targeted_extern_has_a_go_and_a_java_body():
    missing = [f"{f}: {n} lacks @{t}" for f, n, (_, _, b) in TARGETS
               for t in ("go", "java") if t not in b]
    assert not missing, "\n".join(missing)
    assert len(TARGETS) == 18


def test_newline_is_revl_with_no_host_body():
    assert "newline" not in SHARED
    text = (ROOT / "selfhost" / "emit_shared.rvl").read_text(encoding="utf-8")
    assert "pub fn newline() -> Str { return str_newline() }" in text


# ------------------------------------------------------------------ tagging
def _bits(f: float) -> str:
    return str(struct.unpack("<Q", struct.pack("<d", f))[0])


def _tag(x) -> str:
    if x is None:
        return "N"
    if x is True:
        return "T"
    if x is False:
        return "F"
    if isinstance(x, int):
        return f"i{x}"
    if isinstance(x, float):
        return f"f{_bits(x)}"
    if isinstance(x, str):
        return "s" + x.encode().hex()
    if isinstance(x, (list, tuple)):
        return "[" + ",".join(_tag(e) for e in x) + "]"
    return "{" + ",".join(k.encode().hex() + ":" + _tag(v) for k, v in x.items()) + "}"


def _sorted(x):
    if isinstance(x, dict):
        return {k: _sorted(x[k]) for k in sorted(x)}
    if isinstance(x, list):
        return [_sorted(e) for e in x]
    return x


def _want(sorted_records: bool) -> list[str]:
    out = []
    for _, name, (params, ret, b) in TARGETS:
        fn = _py_fn(b["py"], params)
        for args in _sets(name, params):
            r = fn(*[_sorted(a) for a in args] if sorted_records else args)
            if ret.startswith("Opt["):
                out.append("O-" if r is None else "O+" + _tag(r))
            elif ret == "Float":
                out.append(_tag(float(r)))
            else:
                out.append(_tag(r))
    return out


def _cases():
    for f, name, (params, ret, b) in TARGETS:
        yield f"{f}_{name}", params, ret, b, _sets(name, params)


def _check(got: list[str], want: list[str]):
    labels = [(cid, a) for cid, _, _, _, sets in _cases() for a in sets]
    assert len(got) == len(want), (len(got), len(want))
    bad = [(labels[i], want[i], got[i]) for i in range(len(want)) if got[i] != want[i]]
    assert not bad, bad[:5]


# ---------------------------------------------------------------------- go
GO_TYPES = {"Value": "any", "Any": "any", "Str": "string", "Int": "int64", "Bool": "bool",
            "Float": "float64", "List[Str]": "[]string", "List[Value]": "[]any",
            "Opt[Value]": "RevlOpt[any]"}


def _go_lit(v) -> str:
    if v is None:
        return "nil"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return f"int64({v})"
    if isinstance(v, float):
        return f"math.Float64frombits({_bits(v)})"
    if isinstance(v, str):
        return '"' + "".join(c if 0x20 <= ord(c) < 0x7f and c not in '"\\' else
                             f"\\U{ord(c):08x}" for c in v) + '"'
    if isinstance(v, list):
        return "[]any{" + ", ".join(_go_lit(e) for e in v) + "}"
    return "map[string]any{" + ", ".join(f"{_go_lit(k)}: {_go_lit(x)}" for k, x in v.items()) + "}"


GO_MAIN = r'''
type RevlOpt[T any] struct {
	Value T
	Ok    bool
}

func tag(x any) string {
	if x == nil {
		return "N"
	}
	rv := reflect.ValueOf(x)
	switch rv.Kind() {
	case reflect.Bool:
		if rv.Bool() {
			return "T"
		}
		return "F"
	case reflect.Int64:
		return "i" + strconv.FormatInt(rv.Int(), 10)
	case reflect.Float64:
		return "f" + strconv.FormatUint(math.Float64bits(rv.Float()), 10)
	case reflect.String:
		return "s" + hex.EncodeToString([]byte(rv.String()))
	case reflect.Slice:
		parts := make([]string, rv.Len())
		for i := range parts {
			parts[i] = tag(rv.Index(i).Interface())
		}
		return "[" + strings.Join(parts, ",") + "]"
	case reflect.Map:
		keys := make([]string, 0)
		for _, k := range rv.MapKeys() {
			keys = append(keys, k.String())
		}
		sort.Strings(keys)
		parts := make([]string, len(keys))
		for i, k := range keys {
			parts[i] = hex.EncodeToString([]byte(k)) + ":" + tag(rv.MapIndex(reflect.ValueOf(k)).Interface())
		}
		return "{" + strings.Join(parts, ",") + "}"
	}
	return "?"
}

func opt(o RevlOpt[any]) string {
	if !o.Ok {
		return "O-"
	}
	return "O+" + tag(o.Value)
}

func run(f func() string) (s string) {
	defer func() {
		if r := recover(); r != nil {
			s = "PANIC"
		}
	}()
	return f()
}

func main() {
%s
}
'''


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")
def test_go_bodies_match_the_py_bodies(tmp_path):
    imports = {"fmt", "math", "reflect", "sort", "strconv", "strings", "encoding/hex"}
    funcs, calls = [], []
    for cid, params, ret, b, sets in _cases():
        body = textwrap.dedent(b["go"].strip("\n"))
        imports |= set(re.findall(r"//revl:import (\S+)", body))
        sig = ", ".join(f"{n} {GO_TYPES[t]}" for n, t in params)
        funcs.append(f"func f_{cid}({sig}) {GO_TYPES[ret]} {{\n{body}\n}}")
        wrap = "opt" if ret.startswith("Opt[") else "tag"
        for a in sets:
            args = ", ".join(_go_lit(x) for x in a)
            calls.append(f"\tfmt.Println(run(func() string {{ return {wrap}(f_{cid}({args})) }}))")
    src = ("package main\n\nimport (\n" + "".join(f'\t"{i}"\n' for i in sorted(imports))
           + ")\n\n" + "\n\n".join(funcs) + GO_MAIN % "\n".join(calls))
    (tmp_path / "main.go").write_text(src, encoding="utf-8")
    (tmp_path / "go.mod").write_text("module probe\n\ngo 1.21\n", encoding="utf-8")
    proc = subprocess.run(["go", "run", "."], cwd=tmp_path, capture_output=True, text=True,
                          env={**__import__("os").environ, "GOFLAGS": "-mod=mod"})
    assert proc.returncode == 0, proc.stderr[-3000:]
    _check(proc.stdout.splitlines(), _want(sorted_records=True))


# -------------------------------------------------------------------- java
JAVA_TYPES = {"Value": "Object", "Any": "Object", "Str": "String", "Int": "long",
              "Bool": "boolean", "Float": "double", "List[Str]": "java.util.List<String>",
              "List[Value]": "java.util.List<Object>", "Opt[Value]": "java.util.Optional<Object>"}


def _java_str(s: str) -> str:
    out = []
    for c in s:
        o = ord(c)
        if c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c in '"\\':
            out.append("\\" + c)
        elif 0x20 <= o < 0x7f:
            out.append(c)
        else:
            out.append("".join(f"\\u{u:04x}" for u in struct.unpack(
                f"<{len(c.encode('utf-16-le')) // 2}H", c.encode("utf-16-le"))))
    return '"' + "".join(out) + '"'


def _java_lit(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "Boolean.TRUE" if v else "Boolean.FALSE"
    if isinstance(v, int):
        return f"Long.valueOf({v}L)"
    if isinstance(v, float):
        return f"Double.valueOf(Double.longBitsToDouble({struct.unpack('<q', struct.pack('<d', v))[0]}L))"
    if isinstance(v, str):
        return _java_str(v)
    if isinstance(v, list):
        return "L(" + ", ".join(_java_lit(e) for e in v) + ")"
    return "M(" + ", ".join(f"{_java_lit(k)}, {_java_lit(x)}" for k, x in v.items()) + ")"


def _java_arg(v, t: str) -> str:
    if t == "Int":
        return f"{v}L"
    if t == "Bool":
        return "true" if v else "false"
    return _java_lit(v)


JAVA_MAIN = r'''
    static java.util.List<Object> L(Object... xs) {
        return new java.util.ArrayList<>(java.util.Arrays.asList(xs));
    }
    static java.util.Map<String, Object> M(Object... kv) {
        java.util.Map<String, Object> m = new java.util.LinkedHashMap<>();
        for (int i = 0; i < kv.length; i += 2) m.put((String) kv[i], kv[i + 1]);
        return m;
    }
    static String hex(String s) {
        StringBuilder o = new StringBuilder();
        for (byte b : s.getBytes(java.nio.charset.StandardCharsets.UTF_8)) o.append(String.format("%02x", b));
        return o.toString();
    }
    static String tag(Object x) {
        if (x == null) return "N";
        if (x instanceof Boolean b) return b ? "T" : "F";
        if (x instanceof Long n) return "i" + n;
        if (x instanceof Double d) return "f" + Long.toUnsignedString(Double.doubleToRawLongBits(d));
        if (x instanceof String s) return "s" + hex(s);
        if (x instanceof java.util.List<?> l) {
            java.util.List<String> p = new java.util.ArrayList<>();
            for (Object e : l) p.add(tag(e));
            return "[" + String.join(",", p) + "]";
        }
        if (x instanceof java.util.Map<?, ?> m) {
            java.util.List<String> p = new java.util.ArrayList<>();
            for (java.util.Map.Entry<?, ?> e : m.entrySet()) p.add(hex((String) e.getKey()) + ":" + tag(e.getValue()));
            return "{" + String.join(",", p) + "}";
        }
        return "?";
    }
    static String opt(java.util.Optional<Object> o) {
        return o.isPresent() ? "O+" + tag(o.get()) : "O-";
    }
    static void run(java.util.function.Supplier<String> f) {
        String s;
        try { s = f.get(); } catch (RuntimeException e) { s = "PANIC"; }
        System.out.println(s);
    }
'''


def _java_bins() -> tuple[str | None, str | None]:
    from backends.java import javac_gate  # noqa: PLC0415
    return javac_gate._resolve()


@pytest.mark.slow
def test_java_bodies_match_the_py_bodies(tmp_path):
    javac, java = _java_bins()
    if not javac:
        pytest.skip("no JDK")
    funcs, calls = [], []
    for cid, params, ret, b, sets in _cases():
        body = textwrap.dedent(b["java"].strip("\n"))
        sig = ", ".join(f"{JAVA_TYPES[t]} {n}" for n, t in params)
        funcs.append(f"    @SuppressWarnings(\"unchecked\")\n    static {JAVA_TYPES[ret]} f_{cid}({sig}) {{\n{body}\n    }}")
        wrap = "opt" if ret.startswith("Opt[") else "tag"
        for a in sets:
            args = ", ".join(_java_arg(x, t) for x, (_, t) in zip(a, params))
            calls.append(f"        run(() -> {wrap}(f_{cid}({args})));")
    # one `main` per chunk keeps each method under the JVM's 64 KB code limit
    chunks = [calls[i:i + 200] for i in range(0, len(calls), 200)]
    mains = "".join(f"    static void m{i}() {{\n" + "\n".join(c) + "\n    }\n" for i, c in enumerate(chunks))
    src = ("public class Probe {\n" + "\n".join(funcs) + JAVA_MAIN + mains
           + "    public static void main(String[] a) {\n"
           + "".join(f"        m{i}();\n" for i in range(len(chunks))) + "    }\n}\n")
    (tmp_path / "Probe.java").write_text(src, encoding="utf-8")
    build = subprocess.run([javac, "-nowarn", "-d", str(tmp_path), str(tmp_path / "Probe.java")],
                           capture_output=True, text=True)
    assert build.returncode == 0, build.stderr[-3000:]
    proc = subprocess.run([java, "-cp", str(tmp_path), "Probe"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-3000:]
    _check(proc.stdout.splitlines(), _want(sorted_records=False))


# ------------------------------------------- go: a json_parse'd document
JSON = _externs(ROOT / "stdlib" / "json.rvl")
PARSED = '[1, 1.5, -3, 1e2, -0, 0.0, 9007199254740993, {"n": 7, "f": 2.0}]'


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")
def test_go_json_parse_keeps_the_py_int_float_split(tmp_path):
    """The self-host reads its IR through json_parse, so an IR integer must read
    back as an Int on go, as it does on py: `value_kind` "int" and its
    `value_int`, never a float64 with `value_int` 0."""
    bodies = {"json_parse": JSON["json_parse"]}
    bodies.update({n: VALUE[n] for n in ("value_kind", "value_int", "value_list", "value_field")})
    imports = {"fmt"}
    funcs = []
    for name, (params, ret, b) in bodies.items():
        body = textwrap.dedent(b["go"].strip("\n"))
        imports |= set(re.findall(r"//revl:import (\S+)", body))
        sig = ", ".join(f"{n} {GO_TYPES[t]}" for n, t in params)
        funcs.append(f"func {name}({sig}) {GO_TYPES[ret]} {{\n{body}\n}}")
    main = """
func main() {
	doc := json_parse(%s)
	items := value_list(doc)
	items = append(items, value_field(items[len(items)-1], "n"), value_field(items[len(items)-1], "f"))
	for _, x := range items {
		fmt.Println(value_kind(x), value_int(x))
	}
}
""" % _go_lit(PARSED)
    src = ("package main\n\nimport (\n" + "".join(f'\t"{i}"\n' for i in sorted(imports))
           + ")\n\n" + "\n\n".join(funcs) + "\n" + main)
    (tmp_path / "main.go").write_text(src, encoding="utf-8")
    (tmp_path / "go.mod").write_text("module probe\n\ngo 1.21\n", encoding="utf-8")
    proc = subprocess.run(["go", "run", "."], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-3000:]
    kind = _py_fn(VALUE["value_kind"][2]["py"], VALUE["value_kind"][0])
    vint = _py_fn(VALUE["value_int"][2]["py"], VALUE["value_int"][0])
    doc = _py_fn(JSON["json_parse"][2]["py"], JSON["json_parse"][0])(PARSED)
    items = doc + [doc[-1]["n"], doc[-1]["f"]]
    want = [f"{kind(x)} {vint(x)}" for x in items]
    assert proc.stdout.splitlines() == want
    assert want[:3] == ["int 1", "float 0", "int -3"]


OUT_OF_RANGE = ["1e400", "-1e400", "[1, 1e400]", '{"n": -1e400}', "1" + "0" * 400,
                "-" + "9" * 400]


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")
def test_go_json_parse_refuses_a_number_outside_the_float_range(tmp_path):
    """Decoding with UseNumber must not turn `1e400` into +Inf: every tier
    refuses a number outside the Float range (#3465), json_parse with null and
    json_try_parse with Err."""
    funcs, imports = [], {"fmt"}
    for name, sig in (("json_parse", "func json_parse(s string) any"),
                      ("json_try_parse", "func json_try_parse(s string) RevlResult[any, string]")):
        body = textwrap.dedent(JSON[name][2]["go"].strip("\n"))
        imports |= set(re.findall(r"//revl:import (\S+)", body))
        funcs.append(f"{sig} {{\n{body}\n}}")
    calls = "\n".join(
        f"\tfmt.Println(json_parse({_go_lit(t)}) == nil, json_try_parse({_go_lit(t)}).Ok)"
        for t in OUT_OF_RANGE + ["[1, 2.5]"])
    src = ("package main\n\nimport (\n" + "".join(f'\t"{i}"\n' for i in sorted(imports))
           + ")\n\ntype RevlResult[T any, E any] struct {\n\tOkV  T\n\tErrV E\n\tOk   bool\n}\n\n"
           + "\n\n".join(funcs) + "\n\nfunc main() {\n" + calls + "\n}\n")
    (tmp_path / "main.go").write_text(src, encoding="utf-8")
    (tmp_path / "go.mod").write_text("module probe\n\ngo 1.21\n", encoding="utf-8")
    proc = subprocess.run(["go", "run", "."], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-3000:]
    assert proc.stdout.splitlines() == ["true false"] * len(OUT_OF_RANGE) + ["false true"]
