"""The self-hosted host-body file and host-module ref resolution
(selfhost/hostref.rvl, wave 2 of the self-host rewrite, #84): compiled by revl,
emitted through the python backend, executed, and cross-checked against the
reference helpers in src/revl/hostfile.py and src/revl/hostref.py.

Class: oracle. The reference stays until the reference wave deletes it.

Corpus: tests/fixtures/selfhost_hostref_corpus.json holds every input the
existing hostfile and hostref tests hand the reference's text-level helpers
(recorded from tests/test_extern_host_file_396.py, test_extern_host_ref_396b.py,
test_extern_host_jail_residuals_412.py, test_in_memory_jail_symlinked_root_1776.py,
test_multi_root_stdlib_ref_410.py, test_stdlib_ref_plug_failclosed_410.py,
test_asset_runtime_load_459.py, test_bundle.py, test_fs_confinement_escapes.py,
test_windows_paths_1939_1940_1944.py, test_rescore_no_self_score.py and
test_admission_use_confinement.py, temporary directories renamed; the
containment calls are a 1-in-18 sample of about 7,300), plus the hand-written
SAMPLE below. A refusal compares the RevlError message and hint; a success
compares the result. The working directory is pinned to the recorded one, and
the case fold follows the platform as the reference's does.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, hostfile, hostref  # noqa: E402
from revl.errors import RevlError  # noqa: E402

CORPUS = json.loads(
    (ROOT / "tests" / "fixtures" / "selfhost_hostref_corpus.json").read_text(encoding="utf-8"))
CWD = "/repo"
FOLD = sys.platform in ("darwin", "win32")
# The Unicode version of the printable table selfhost/hostref.rvl carries
# (Python 3.12). Checks that depend on it run only on a Python with these tables.
UNICODE_TABLES_VERSION = "15.0.0"
same_unicode = pytest.mark.skipif(
    unicodedata.unidata_version != UNICODE_TABLES_VERSION,
    reason=f"the printable table is Unicode {UNICODE_TABLES_VERSION}; "
           f"this Python carries {unicodedata.unidata_version}")

_ODD = ["", "/abs/x.py", "a/../b.py", "a\\..\\b", "ok/x.py", "it's.py", "q\"'.py",
        "tab\tx", "nl\nx", "\x7f", "\u00a0x", "\u2028", "caf\u00e9/x", "\U0001f600",
        "\u3000", "\u0600", "\U000e0041", "\u0378", "\ud800", "\U0010ffff", "\x85\xad"]
SAMPLE = (
    [{"fn": "normalize_body", "text": t} for t in
     ["\n\n\tA\n\t  B\n\n", "  a\n \n  b", "", "\n\n", "x\r\n  y", "    a\n\t b", "\n  only\n"]]
    + [{"fn": f, "written": w, "backend": "py", "decl": d}
       for f in ("file_written", "ref_written") for w in _ODD for d in ("h", "h__m12")]
    + [{"fn": "ref_written", "written": "", "backend": "ts", "decl": "x__m1y"},
       {"fn": "ref_written", "written": "/a", "backend": "ts", "decl": "a__m3__m4"}]
    + [{"fn": "asset_written", "written": w} for w in _ODD]
    + [{"fn": "validate_specifier", "path": p, "backend": b, "decl": "e__m2"}
       for b, ps in (("py", ["a/b.py", "a/class.py", "1a.py", "a-b/c.py", "x.txt", "a/b/__init__.py",
                             "async.py", "a..b.py", ".py", "a/b.c.py", "x.PY"]),
                     ("ts", ["host/engine.ts", "host/engine", ".hidden", "a/..b", "a.b/c", "...", "x.", "a/.b.ts"]),
                     ("go", ["x"]))
       for p in ps]
    + [{"fn": "dotted_module", "path": p} for p in ["a/b.py", "a.py", "a", "a/b/c.pyc", ".py", ""]]
    + [{"fn": "contained", "child": c, "root": r} for c, r in
       [("/foo/bar", "/foo"), ("/foobar", "/foo"), ("/foo", "/foo/"), ("foo", "/foo"), ("/Foo/x", "/foo"),
        ("/a/./b", "/a"), ("/", "/"), ("//a", "/a"), ("a/b", "a"), ("", ""), ("/a", ""), ("/a/b", "/a/./")]]
    + [{"fn": "pick_root_lexical", "key": "/r/a/b/x.py", "roots": rs} for rs in
       [["/r", "/r/a"], ["/r/a", "/r"], ["/s"], [], ["r"], ["/r/a/", "/r/./a/b"], ["/R"]]]
    + [{"fn": "lexical_roots", "roots": ["a", "/b/../c", "."], "install_root": i} for i in (None, "inst", "/i/")]
    + [{"fn": "body_file_memory", "module_dir": d, "written": w, "backend": "py", "decl": "f__m9",
        "sources": {"/m/x.py": "\n    a\n      b\n", "/repo/rel/x.py": "z"}}
       for d, w in [("/m", "x.py"), ("/m", "y.py"), ("/m", "../m/x.py"), ("rel", "x.py"), ("/m", "./x.py"), ("/", "")]]
    + [{"fn": "ref_memory", "path": p, "backend": b, "decl": "f", "module_dir": "/r/app", "roots": rs,
        "root_kind": k, "sources": {"/r/app/h.py": "1", "/r/lib/class/h.py": "2", "/r/app/h.ts": "3", "/r/app/h": "4"}}
       for p, b, rs, k in [("h.py", "py", ["/r"], None), ("../lib/class/h.py", "py", ["/r"], None),
                           ("h.py", "py", ["/r/app", "/r"], None), ("h.py", "py", ["/s"], None),
                           ("h.py", "py", ["/s"], "stdlib"), ("g.py", "py", ["/r"], "stdlib"),
                           ("h.ts", "ts", ["/r"], None), ("h", "ts", ["/r"], None), ("h", "py", ["/r"], None)]]
    + [{"fn": "asset_memory", "written": w, "module_dir": "/r/app", "roots": rs, "root_kind": k,
        "sources": {"/r/app/a.css": "body{}", "/r/b.js": ""}}
       for w, rs, k in [("a.css", ["/r"], None), ("../b.js", ["/r"], None), ("../b.js", ["/r/app"], None),
                        ("../b.js", ["/r/app"], "stdlib"), ("c.css", ["/r"], None), ("./a.css", ["/r/app/"], None)]]
    + [{"fn": "ir_refs", "ir": ir} for ir in
       [{}, {"externs": None}, {"externs": [{"name": "a"}]},
        {"externs": [{"name": "a", "refs": {"ts": {"path": "x.ts", "symbol": "s", "sha256": "0"}}},
                     {"refs": {"py": {"path": "p/q.py", "symbol": "s", "sha256": "1", "root": "stdlib"}}},
                     {"name": "b", "refs": {"py": {"path": "r.py", "symbol": "t", "sha256": "2"}}}]},
        {"externs": [{"name": "a", "refs": {"py": None}}]},
        {"externs": [{"name": "a", "refs": {"py": {"symbol": "s", "sha256": "0"}}}]},
        {"externs": [{"name": "a", "refs": {"py": {"path": "a.py", "sha256": "0"}}}]},
        {"externs": [{"name": "a", "refs": {"py": {"path": "a.py", "symbol": "s"}}}]}]]
    + [{"fn": "ref_written_memory", "path": p, "backend": b, "decl": "f", "module_dir": "/r/app", "roots": rs,
        "install_root": i, "sources": {"/r/app/h.py": "1", "/r/lib/h.py": "2", "/i/h.ts": "3"}}
       for p, b, rs, i in [("h.py", "py", ["/r"], None), ("", "py", ["/r"], None), ("/h.py", "py", ["/r"], None),
                           ("../lib/h.py", "py", ["r", "/r/app"], None), ("h.py", "py", ["/r"], "/r/app"),
                           ("../../i/h.ts", "ts", ["/r"], "/i/"), ("../../i/h.ts", "ts", ["/r"], None),
                           ("x.py", "py", [], None)]]
    + [{"fn": "asset_written_memory", "written": w, "module_dir": "/r/app", "roots": rs, "install_root": i,
        "sources": {"/r/app/a.css": "a", "/i/b.js": "b"}}
       for w, rs, i in [("a.css", ["/r"], None), ("", ["/r"], None), ("/a.css", ["/r"], None),
                        ("a.css", ["/r"], "/r/app"), ("../../i/b.js", ["/r"], "/i"), ("../../i/b.js", ["/r"], None),
                        ("a.css", [], None)]]
)


def _exec_emitted() -> dict:
    ir = compile_files([str(ROOT / "selfhost" / "hostref.rvl")])
    spec = importlib.util.spec_from_file_location(
        "hostref_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_hostref.py", "exec"), namespace)
    finally:
        if had_runtime:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def port():
    return _exec_emitted()


def _refused(call):
    """The reference outcome: ("refused", message, hint) or ("ok", value)."""
    try:
        return ("ok", call())
    except RevlError as exc:
        return ("refused", exc.message, exc.hint or "")


def _check(r):
    return lambda: ("refused", r["message"], r["hint"]) if r["refused"] else ("ok", None)


def _resolved(r):
    return ("refused", r["message"], r["hint"]) if r["refused"] else ("ok", (r["value"], r["sha256"]))


def _pair(port, rec):  # noqa: PLR0911
    fn = rec["fn"]
    if fn == "normalize_body":
        return hostfile.normalize_body(rec["text"]), port["normalize_body"](rec["text"])
    if fn in ("file_written", "ref_written"):
        mod = hostfile if fn == "file_written" else hostref
        want = _refused(lambda: mod._reject_bad_written_path(rec["written"], rec["backend"], rec["decl"], "f", 1))
        got = port["file_path_refusal" if fn == "file_written" else "ref_path_refusal"](
            rec["written"], rec["backend"], rec["decl"])
        return want, _check(got)()
    if fn == "asset_written":
        want = _refused(lambda: hostref._reject_bad_asset_path(SimpleNamespace(written=rec["written"], line=1), "f"))
        return want, _check(port["asset_path_refusal"](rec["written"]))()
    if fn == "validate_specifier":
        want = _refused(lambda: hostref._validate_specifier(rec["path"], rec["backend"], rec["decl"], "f", 1))
        return want, _check(port["validate_specifier"](rec["path"], rec["backend"], rec["decl"]))()
    if fn == "dotted_module":
        return hostref.dotted_module(rec["path"]), port["dotted_module"](rec["path"])
    if fn == "contained":
        return hostfile._contained(rec["child"], rec["root"]), port["contained"](rec["child"], rec["root"], FOLD)
    if fn == "pick_root_lexical":
        want = hostref._pick_root_lexical(rec["key"], rec["roots"]) or ""
        return want, port["pick_root_lexical"](rec["key"], rec["roots"], CWD, FOLD)
    if fn == "lexical_roots":
        want = hostref._lexical_roots(rec["roots"], rec["install_root"])
        return want, port["lexical_roots"](rec["roots"], rec["install_root"] or "", CWD)
    if fn == "body_file_memory":
        args = (rec["sources"], rec["module_dir"], rec["written"], rec["backend"], rec["decl"])
        want = _refused(lambda: hostfile.read_body_file_memory(*args, "f", 1))
        return want, _resolved(port["body_file_memory"](*args, CWD, FOLD))
    if fn == "ref_memory":
        body = SimpleNamespace(path=rec["path"], backend=rec["backend"], line=1)

        def call():
            hostref._resolve_ref_memory(body, rec["decl"], rec["module_dir"], rec["sources"], rec["roots"],
                                        "f", rec["root_kind"])
            return (body.rel_path, body.sha256)
        got = port["ref_memory_in"](rec["sources"], rec["module_dir"], rec["path"], rec["backend"], rec["decl"],
                                    rec["roots"], rec["root_kind"] or "", CWD, FOLD)
        return _refused(call), _resolved(got)
    if fn == "asset_memory":
        node = SimpleNamespace(written=rec["written"], line=1)

        def call():
            hostref._resolve_asset_memory(node, rec["module_dir"], rec["sources"], rec["roots"], "f",
                                          rec["root_kind"])
            return (node.rel_path, node.sha256)
        got = port["asset_memory_in"](rec["sources"], rec["module_dir"], rec["written"], rec["roots"],
                                      rec["root_kind"] or "", CWD, FOLD)
        return _refused(call), _resolved(got)
    if fn == "ref_written_memory":
        body = SimpleNamespace(path=rec["path"], backend=rec["backend"], line=1)
        kind = "stdlib" if rec["install_root"] is not None else None

        def call():  # the virtual arm of resolve_refs for one body
            hostref._reject_bad_written_path(body.path, body.backend, rec["decl"], "f", 1)
            hostref._resolve_ref_memory(body, rec["decl"], rec["module_dir"], rec["sources"],
                                        hostref._lexical_roots(rec["roots"], rec["install_root"]), "f", kind)
            return (body.rel_path, body.sha256)
        got = port["ref_memory"](rec["sources"], rec["module_dir"], rec["path"], rec["backend"], rec["decl"],
                                 rec["roots"], rec["install_root"] or "", CWD, FOLD)
        return _refused(call), _resolved(got)
    if fn == "asset_written_memory":
        node = SimpleNamespace(written=rec["written"], line=1)
        kind = "stdlib" if rec["install_root"] is not None else None

        def call():  # the virtual arm of resolve_assets for one asset
            hostref._reject_bad_asset_path(node, "f")
            hostref._resolve_asset_memory(node, rec["module_dir"], rec["sources"],
                                          hostref._lexical_roots(rec["roots"], rec["install_root"]), "f", kind)
            return (node.rel_path, node.sha256)
        got = port["asset_memory"](rec["sources"], rec["module_dir"], rec["written"], rec["roots"],
                                   rec["install_root"] or "", CWD, FOLD)
        return _refused(call), _resolved(got)
    if fn == "ir_refs":
        try:
            want = ("ok", [{k: v for k, v in r.items() if v is not None} for r in hostref.ir_refs(rec["ir"])])
        except KeyError as exc:
            want = ("refused", str(exc))
        r = port["ir_refs"](rec["ir"])
        return want, (("refused", r["message"]) if r["refused"] else ("ok", [dict(m) for m in r["refs"]]))
    raise AssertionError(f"unknown corpus function {fn}")


def _id(i, rec):
    return f"{i:03d}-{rec['fn']}"


@pytest.mark.parametrize("rec", CORPUS + SAMPLE, ids=[_id(i, r) for i, r in enumerate(CORPUS + SAMPLE)])
def test_selfhosted_hostref_matches_reference(port, rec, monkeypatch):
    monkeypatch.setattr(os, "getcwd", lambda: CWD)
    want, got = _pair(port, rec)
    assert got == want


def test_corpus_covers_every_function_and_both_outcomes(port, monkeypatch):
    """Every ported function is exercised, and the checks both refuse and pass,
    so neither half of the oracle is vacuous."""
    monkeypatch.setattr(os, "getcwd", lambda: CWD)
    recs = CORPUS + SAMPLE
    assert {r["fn"] for r in recs} == {
        "normalize_body", "file_written", "ref_written", "asset_written", "validate_specifier",
        "dotted_module", "contained", "pick_root_lexical", "lexical_roots", "body_file_memory",
        "ref_memory", "asset_memory", "ir_refs", "ref_written_memory", "asset_written_memory"}
    outcomes = {_pair(port, r)[0][0] for r in recs
                if r["fn"] in ("file_written", "ref_written", "ref_memory", "asset_memory", "body_file_memory",
                               "ref_written_memory", "asset_written_memory", "ir_refs")}
    assert outcomes == {"ok", "refused"}


def _nonprintable_ranges() -> list[int]:
    """The code points the running Python's `str.isprintable` rejects, as flat
    inclusive [first, last] pairs: what selfhost/hostref.rvl carries as data."""
    out: list[int] = []
    start = None
    for c in range(0x110000):
        bad = not chr(c).isprintable()
        if bad and start is None:
            start = c
        elif not bad and start is not None:
            out += [start, c - 1]
            start = None
    if start is not None:
        out += [start, 0x10FFFF]
    return out


@same_unicode
def test_the_printable_table_is_this_pythons(port):
    """The repr port's table of non-printable code points is the one the running
    Python computes, on a Python with the same Unicode tables."""
    assert list(port["nonprintable_ranges"]()) == _nonprintable_ranges()


@same_unicode
def test_repr_matches_at_every_table_boundary(port):
    """`repr` of each code point on either side of every range edge."""
    table = _nonprintable_ranges()
    points = sorted({p for edge in table for p in (edge - 1, edge, edge + 1) if 0 <= p <= 0x10FFFF})
    text = "".join(chr(p) for p in points)
    for i in range(0, len(text), 64):
        chunk = text[i:i + 64]
        assert port["py_repr"](chunk) == repr(chunk)
