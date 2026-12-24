"""The module link in revl (`selfhost/link.rvl`) against the reference loader.

`link_sources(root, paths, texts)` takes a document and the text of every file
it can reach, and returns ONE source text: the document's `use` closure merged
in the order the reference merges it (`revl.compiler._ModuleLoader` and
`_compile_files`). This module is the differential oracle for that claim.

The corpus is every file of `selfhost/` and every other `.rvl` document in the
tree that carries a top-level `use`. For each document the reference admits:

  * `lower_to_ir_at(link_sources(...))`, the native producer run on the merged
    text, is byte-equal to the reference `compile_files` IR. `manifest` is left
    out on both sides, as in tests/test_selfhost_lower_ir.py: the native
    producer writes none;
  * the reference frontend itself, handed the merged text in place of the
    document (`compile_files([doc], sources={doc: merged})`), gives the
    `compile_files` IR of the original. That holds whatever the native producer
    covers, so it separates a wrong merge from a producer gap.

A document the link cannot merge the way the reference does is refused by name
and nothing is lowered. Every such document is listed in `COLLISIONS` with the
name the refusal carries; the list is what the privacy rename has to empty.

Documents where the IRs differ are listed with the first differing path, so
an entry fails as soon as either side moves:

  * `PROVENANCE`: an `assert` step records the file and line it was written
    at, and a `continue` step its line. The merge keeps every line of the root
    where it was, so the root's own steps agree. A step of a USED module cannot
    agree: one merged text has one file name and one line numbering. For these
    documents the IRs are compared with `file` and `line` taken off every
    step, and must then be equal;
  * `PRODUCER_GAPS`: the reference frontend reproduces the reference IR from
    the merged text and the native producer does not, so the difference is
    the producer's and not the merge's;
  * `ORIGIN`: the reference frontend refuses the merged text under a rule
    that depends on which module a declaration came from (here: the bearer
    credential of the installed `stdlib/auth.rvl`).

A `use` resolves as the reference resolves it: beside the importing file, then
under each directory of the reference's search path, which the tests pass to
`link_sources_on`. Nothing is matched by the tail of its path.

The scope table (`SCOPE_CASES`) is 40 small documents with the reference's
verdict on each: a function of another module called, read as a value or
written in a template hole, types, externs, case names, chains and resolution.
Every case the reference refuses is refused by the link. That is a claim about
these cases; a shape that is not in the table is not covered by it. The line
map (`link_line_map`) says which file and line each merged line was written
at.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from revl import compile_files  # noqa: E402
from revl._paths import relpath_or_abs  # noqa: E402
from revl.compiler import _default_search_path  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402

REFUSAL = "REFUSED|LINK|"
_USE = re.compile(r'^use "([^"]+)"', re.M)
_PRUNED = {".git", "node_modules", "target", "__pycache__", ".venv", "venv",
           "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def _documents() -> list[str]:
    """Every self-host file, and every other document with a top-level `use`."""
    found = {p.relative_to(ROOT).as_posix() for p in (ROOT / "selfhost").glob("*.rvl")}
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in _PRUNED and not d.startswith("."))
        for name in files:
            if not name.endswith(".rvl"):
                continue
            path = Path(base) / name
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if _USE.search(text):
                found.add(path.relative_to(ROOT).as_posix())
    return sorted(found)


DOCUMENTS = _documents()

# Documents the reference refuses, with the words the link's refusal carries.
REFERENCE_REFUSED = {
    "examples/rejections/v2_use_cycle.rvl": "import cycle: ",
    "examples/rejections/v2_use_missing.rvl":
        "cannot find imported module `./does_not_exist.rvl`",
    "examples/rejections/v2_use_private.rvl": "`helper` is module-private in ",
}

# Documents the reference compiles and the link refuses: the name two modules of
# the merge both declare (the reference renames the private one apart), or the
# name one module calls without importing it.
COLLISIONS: dict[str, str] = {
    "bench/compilers/worker.rvl": "host_key_collision_markers",
    "bench/compilers/worker_native.rvl": "is_space",
    "selfhost/checker.rvl": "starts_with",
    "selfhost/compile.rvl": "newline",
    "selfhost/emit_go.rvl": "is_go_language_keyword",
    "selfhost/emit_go_comp.rvl": "is_go_language_keyword",
    "selfhost/emit_go_module.rvl": "is_go_language_keyword",
    "selfhost/emit_py.rvl": "newline",
    "selfhost/emit_rust.rvl": "rstrip",
    "selfhost/emit_ts_temporal.rvl": "local_ident",
    "selfhost/hostref.rvl": "utf8_encode_scalar",
    "selfhost/lower.rvl": "BlkR",
    "selfhost/unit_cache.rvl": "utf8_encode_scalar",
    "tools/host_ratchet.rvl": "count_nl",
}

# The self-host documents among them: what the privacy rename has to clear
# before the self-host links itself.
SELFHOST_COLLISIONS = 11

# A used module's `assert` (file, line) or `continue` (line): the first
# differing path. Equal once `file` and `line` are taken off every step.
PROVENANCE: dict[str, str] = {
    "selfhost/link.rvl": "/tests[13]/body[1]/file",
    "selfhost/parser.rvl": "/tests[12]/body[1]/file",
}

# The native producer differs from the reference on the merged text, and the
# reference frontend does not: first differing path.
PRODUCER_GAPS: dict[str, str] = {
    "demo/injection/pay_from_book.rvl": "/components[0]",
    "examples/app/notes.rvl": "/services/NotesApi/methods",
    "examples/app/notes_sqlite.rvl": "/services/NotesApi/methods",
    "examples/app/private_notes.rvl": "/services/PrivateNotesApi/methods",
    "examples/app/private_notes_sqlite.rvl": "/services/PrivateNotesApi/methods",
    "examples/memory_service.rvl": "/components[0]",
    # lower.rvl stamps `unique` on a push after an assert call; the reference does not (#4277)
    "selfhost/kernel_boundary.rvl": "/tests[2]/body[1]/body[1]/body[2]",
    "stdlib/asset.rvl": "/externs[0]",
    "stdlib/channel.rvl": "/",
    "stdlib/socket.rvl": "/services/Wire/methods/take/capabilities",
    # lower.rvl leaves out every test after an extern (#4317)
    "tests/rvl/recover_seqless.rvl": "/",
    "tests/fixtures/gate_used_module_service/ok_crossing_used_service_3640.rvl":
        "/services/Beat/methods/beat/capabilities",
}

# The merged text cannot carry where a declaration came from: what the
# reference frontend says of the merged text.
ORIGIN: dict[str, str] = {
    "examples/app/private_notes.rvl": "Reach the user data through that step",
    "examples/app/private_notes_sqlite.rvl": "Reach the user data through that step",
}

# Merged sources large enough that lowering them natively under the python tier
# takes minutes: run by the full gate, deselected by the fast lanes.
SLOW = {
    "selfhost/emit_go_core.rvl", "selfhost/emit_java.rvl",
    "selfhost/emit_rust_core.rvl", "selfhost/emit_ts.rvl",
    "selfhost/emit_ts_core.rvl", "selfhost/emit_wasm.rvl",
} | {doc for doc in COLLISIONS if doc.startswith("selfhost/")}


def _params(docs):
    return [pytest.param(d, marks=pytest.mark.slow) if d in SLOW else d for d in docs]


ADMITTED = [d for d in DOCUMENTS if d not in REFERENCE_REFUSED]
LINKED = [d for d in ADMITTED if d not in COLLISIONS]


# ---------------------------------------------------------------- harness

def _exec_emitted(rel: str) -> dict:
    ir = compiled_ir(ROOT / rel)
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_link", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), Path(rel).stem + "_emitted.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def link_ns():
    return _exec_emitted("selfhost/link.rvl")


# The reference's search path (`REVL_IMPORT_PATH`, then the directory that
# holds `stdlib/`): a `use` that is not beside its importer resolves under one
# of these and nowhere else.
BASES = list(_default_search_path())


@pytest.fixture(scope="module")
def link_sources(link_ns):
    based = link_ns["link_sources_on"]
    return lambda root, paths, texts: based(root, paths, texts, BASES)


@pytest.fixture(scope="module")
def link_line_map(link_ns):
    spans = link_ns["link_line_map"]
    return lambda root, paths, texts: spans(root, paths, texts, BASES)


@pytest.fixture(scope="module")
def lower_to_ir_at():
    return _exec_emitted("selfhost/lower.rvl")["lower_to_ir_at"]


def _closure_from_disk(path: str) -> dict[str, str]:
    """The files a document names, for a document the reference refuses (it
    reports no reads then). Importer-relative only, which is all the refused
    documents use."""
    reads: dict[str, str] = {}
    todo = [path]
    while todo:
        current = todo.pop()
        if current in reads or not os.path.exists(current):
            continue
        reads[current] = Path(current).read_text(encoding="utf-8")
        for target in _USE.findall(reads[current]):
            todo.append(os.path.normpath(os.path.join(os.path.dirname(current), target)))
    return reads


def _without_manifest(ir: dict) -> dict:
    return {key: value for key, value in ir.items() if key != "manifest"}


@functools.lru_cache(maxsize=None)
def _reference(rel: str):
    """`(ir, paths, texts, host_files)`: the reference IR of the document (None
    when it is refused), every module the reference read for it, as it read
    them, and the host files (`ref` and `asset` targets) it read."""
    path = str(ROOT / rel)
    report: dict = {}
    try:
        ir = _without_manifest(compile_files([path], report=report))
        reads = report["disk_reads"]
    except RevlError:
        ir, reads = None, _closure_from_disk(path)
    assert path in reads, rel
    host_files = tuple(report.get("host_file_reads") or ())
    return ir, tuple(reads), tuple(reads.values()), host_files


def _linked(link_sources, rel: str) -> str:
    _ir, paths, texts, _host = _reference(rel)
    return link_sources(str(ROOT / rel), list(paths), list(texts))


def _first_diff(want, got, at: str = "") -> str:
    """The path of the first place two IR values differ, "" when equal."""
    if type(want) is not type(got):
        return at or "/"
    if isinstance(want, dict):
        if list(want) != list(got):
            return at or "/"
        for key in want:
            found = _first_diff(want[key], got[key], f"{at}/{key}")
            if found:
                return found
        return ""
    if isinstance(want, list):
        if len(want) != len(got):
            return at or "/"
        for index, (a, b) in enumerate(zip(want, got)):
            found = _first_diff(a, b, f"{at}[{index}]")
            if found:
                return found
        return ""
    return "" if want == got else (at or "/")


def _without_provenance(node):
    """`node` with `file` and `line` taken off every step."""
    if isinstance(node, dict):
        return {key: _without_provenance(value) for key, value in node.items()
                if not ("step" in node and key in ("file", "line"))}
    if isinstance(node, list):
        return [_without_provenance(value) for value in node]
    return node


def _assert_same_ir(rel: str, want: dict, got: dict) -> None:
    if rel in PROVENANCE:
        assert _first_diff(want, got) == PROVENANCE[rel]
        want, got = _without_provenance(want), _without_provenance(got)
    assert _first_diff(want, got) == ""
    assert json.dumps(got) == json.dumps(want)


def _reference_on_merged(rel: str, merged: str) -> dict:
    """The reference frontend on the merged text, standing in for the document
    at the document's own path. The host files the reference read for the
    original (`ref` and `asset` targets) are supplied with it, since an
    in-memory source reads nothing from disk."""
    path = str(ROOT / rel)
    sources = {path: merged}
    for host_file in _reference(rel)[3]:
        try:
            sources[host_file] = Path(host_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            pass
    return _without_manifest(compile_files([path], sources=sources))


# ---------------------------------------------------------------- the file itself

def test_link_in_file_tests_pass(link_ns):
    tests = link_ns.get("REVL_TESTS")
    own = [name for name, _ in tests if "lex" not in name and "escape" not in name
           and "host body" not in name and "interpolation" not in name
           and "template" not in name]
    assert len(own) >= 13, own
    for _name, fn in tests:
        fn()


def test_the_corpus_holds_the_self_host_and_the_multi_file_documents():
    selfhost = [d for d in DOCUMENTS if d.startswith("selfhost/")]
    assert len(selfhost) >= 22 and "selfhost/link.rvl" in selfhost
    assert len(DOCUMENTS) - len(selfhost) >= 30
    for ledger in (REFERENCE_REFUSED, COLLISIONS, PROVENANCE, PRODUCER_GAPS, ORIGIN):
        assert set(ledger) <= set(DOCUMENTS), sorted(set(ledger) - set(DOCUMENTS))
    assert SLOW <= set(DOCUMENTS)
    assert not set(COLLISIONS) & (set(PROVENANCE) | set(PRODUCER_GAPS) | set(ORIGIN))
    assert not set(PROVENANCE) & set(PRODUCER_GAPS)


# ---------------------------------------------------------------- the oracle

@pytest.mark.parametrize("rel", _params(LINKED))
def test_native_ir_of_the_linked_source_equals_the_reference(
        link_sources, lower_to_ir_at, rel):
    want = _reference(rel)[0]
    assert want is not None, f"the reference refuses {rel}: list it in REFERENCE_REFUSED"
    merged = _linked(link_sources, rel)
    assert not merged.startswith(REFUSAL), merged
    assert not re.search(r"^use ", merged, re.M)
    native = json.loads(lower_to_ir_at(merged, relpath_or_abs(str(ROOT / rel))))
    if rel in PRODUCER_GAPS:
        assert _first_diff(want, native) == PRODUCER_GAPS[rel]
        return
    _assert_same_ir(rel, want, native)


@pytest.mark.parametrize("rel", _params(LINKED))
def test_the_reference_frontend_reads_the_linked_source_as_the_document(
        link_sources, rel):
    """The merge alone, with no native producer in the chain: the reference
    lowers the merged text to the IR it gives the original document."""
    want = _reference(rel)[0]
    merged = _linked(link_sources, rel)
    assert not merged.startswith(REFUSAL), merged
    if rel in ORIGIN:
        with pytest.raises(RevlError) as refused:
            _reference_on_merged(rel, merged)
        assert ORIGIN[rel] in str(refused.value)
        return
    _assert_same_ir(rel, want, _reference_on_merged(rel, merged))


@pytest.mark.parametrize("rel", _params(sorted(COLLISIONS)))
def test_a_collision_refuses_by_name_and_emits_nothing(link_sources, rel):
    want = _reference(rel)[0]
    assert want is not None, "the reference compiles this document"
    merged = _linked(link_sources, rel)
    assert merged.startswith(REFUSAL + f"`{COLLISIONS[rel]}` "), merged
    assert "\n" not in merged, "a refusal is one line, never a partial source"


def test_the_self_host_collision_count_is_pinned():
    """What the privacy rename has to clear before the self-host links itself."""
    selfhost = sorted(d for d in COLLISIONS if d.startswith("selfhost/"))
    assert len(selfhost) == SELFHOST_COLLISIONS, selfhost


@pytest.mark.parametrize("rel", sorted(REFERENCE_REFUSED))
def test_a_document_the_reference_refuses_is_refused(link_sources, rel):
    want = _reference(rel)[0]
    assert want is None
    merged = _linked(link_sources, rel)
    assert merged.startswith(REFUSAL), merged
    assert REFERENCE_REFUSED[rel] in merged


# ---------------------------------------------------------------- written cases

LIB = """\
pub type Item = { qty: Int }

fn helper(x: Int) -> Int { return x + 1 }

pub fn bump(i: Item) -> Item { return { qty: helper(i.qty) } }

test "the library bumps" { assert bump({ qty: 1 }).qty == 2 }
"""


def _write(tmp_path: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return str(tmp_path / "main.rvl")


def _link_written(link_sources, tmp_path: Path, files: dict[str, str]) -> str:
    root = _write(tmp_path, files)
    paths = [str(tmp_path / name) for name in files]
    return link_sources(root, paths, list(files.values()))


def test_a_written_two_module_document_links_to_the_reference_ir(
        link_sources, lower_to_ir_at, tmp_path):
    files = {
        "main.rvl": 'use "./lib.rvl" { bump, Item }\n\n'
                    "fn twice(i: Item) -> Item { return bump(bump(i)) }\n\n"
                    'test "twice" { assert twice({ qty: 1 }).qty == 3 }\n',
        "lib.rvl": LIB,
    }
    merged = _link_written(link_sources, tmp_path, files)
    root = str(tmp_path / "main.rvl")
    want = _without_manifest(compile_files([root]))
    native = json.loads(lower_to_ir_at(merged, relpath_or_abs(root)))
    assert [fn["name"] for fn in native["functions"]] == ["twice", "helper", "bump"]
    assert [t["name"] for t in native["tests"]] == ["twice", "the library bumps"]
    # The root's own `assert` keeps its file and line. The used module's does
    # not: the reference records lib.rvl line 7, the merged text has one file
    # name and one numbering. Everything else is byte-equal.
    assert native["tests"][0] == want["tests"][0]
    assert _first_diff(want, native) == "/tests[1]/body[0]/file"
    assert want["tests"][1]["body"][0]["line"] == 7
    assert json.dumps(_without_provenance(native)) == json.dumps(_without_provenance(want))


def test_a_diamond_links_each_module_once_in_path_order(
        link_sources, lower_to_ir_at, tmp_path):
    files = {
        "main.rvl": 'use "./b.rvl" { from_b }\nuse "./a.rvl" { from_a }\n'
                    "fn top() -> Int { return from_a() + from_b() }\n",
        "b.rvl": 'use "./base.rvl" { one }\npub fn from_b() -> Int { return one() }\n',
        "a.rvl": 'use "./base.rvl" { one }\npub fn from_a() -> Int { return one() + 1 }\n',
        "base.rvl": "pub fn one() -> Int { return 1 }\n",
    }
    merged = _link_written(link_sources, tmp_path, files)
    root = str(tmp_path / "main.rvl")
    want = _without_manifest(compile_files([root]))
    native = json.loads(lower_to_ir_at(merged, relpath_or_abs(root)))
    assert json.dumps(native) == json.dumps(want)
    assert [fn["name"] for fn in native["functions"]] == ["top", "from_a", "from_b", "one"]


@pytest.mark.parametrize("main, name", [
    # a private function of the same name in both modules
    ('use "./lib.rvl" { bump, Item }\n'
     "fn helper(x: Int) -> Int { return x * 2 }\n"
     "fn go(i: Item) -> Int { return helper(bump(i).qty) }\n", "helper"),
    # a private type of the same name as a public type of the used module
    ('use "./lib.rvl" { bump }\n'
     "type Item = { label: Str }\n"
     "fn tag(i: Item) -> Str { return i.label }\n", "Item"),
])
def test_a_private_name_collision_refuses_where_the_reference_renames(
        link_sources, tmp_path, main, name):
    files = {"main.rvl": main, "lib.rvl": LIB}
    merged = _link_written(link_sources, tmp_path, files)
    renamed = json.dumps(compile_files([str(tmp_path / "main.rvl")]))
    assert f"{name}__m" in renamed, "the reference compiles this by renaming apart"
    assert merged.startswith(REFUSAL + f"`{name}` is declared by `"), merged
    assert str(tmp_path / "lib.rvl") in merged and "\n" not in merged


def test_a_call_past_the_import_list_refuses_as_the_reference_does(
        link_sources, tmp_path):
    files = {
        "main.rvl": 'use "./lib.rvl" { bump, Item }\n'
                    "fn sneak(x: Int) -> Int { return helper(x) }\n",
        "lib.rvl": LIB,
    }
    merged = _link_written(link_sources, tmp_path, files)
    with pytest.raises(RevlError):
        compile_files([str(tmp_path / "main.rvl")])
    assert merged.startswith(REFUSAL + "`helper` of `"), merged
    assert "is used in" in merged and "\n" not in merged


def test_a_service_import_links_the_service_and_its_types_only(
        link_sources, lower_to_ir_at, tmp_path):
    files = {
        "main.rvl": 'use "./store.rvl" { Store }\n\n'
                    "component App requires store: Store {\n"
                    '  effect store.put({ key: "a", inner: { n: 1 } })'
                    ' undo store.put({ key: "a", inner: { n: 0 } })\n'
                    "}\n",
        "store.rvl": "pub type Inner = { n: Int }\n"
                     "pub type Row = { key: Str, inner: Inner }\n"
                     "pub type Unused = { n: Int }\n"
                     "pub service Store {\n  fn put(row: Row)\n}\n"
                     "component Probe requires store: Store {\n"
                     '  effect store.put({ key: "p", inner: { n: 1 } })'
                     ' undo store.put({ key: "p", inner: { n: 0 } })\n'
                     "}\n",
    }
    merged = _link_written(link_sources, tmp_path, files)
    root = str(tmp_path / "main.rvl")
    want = _without_manifest(compile_files([root]))
    assert list(want["types"]) == ["Inner", "Row"]
    assert [c["name"] for c in want["components"]] == ["App"]
    native = json.loads(lower_to_ir_at(merged, relpath_or_abs(root)))
    assert json.dumps(native) == json.dumps(want)


# ---------------------------------------------------------------- scopes
#
# One merged text has one scope; the reference keeps one per module. Each case
# is a small document, the reference's verdict on it and the link's. What the
# table holds, for the cases in it and no others: a case the reference refuses
# is refused by the link, and where both admit, the merged text lowers to the
# reference IR.

SCOPE_LIB = """\
pub type Item = { qty: Int }
type Hidden = { n: Int }
pub type Open = { n: Int }
type Tok = Circle(Int) | Dot
fn helper(x: Int) -> Int { return x + 1 }
pub fn bump(i: Item) -> Item { return { qty: helper(i.qty) } }
pub fn open_fn(x: Int) -> Int { return x + 2 }
fn tok_n(t: Tok) -> Int { return match t { Circle(n) => n, Dot => 0 } }
pub fn tok_use(x: Int) -> Int { return tok_n(Circle(x)) }
extern pure fn priv_ext(x: Int) -> Int = @py { return x }
pub extern pure fn pub_ext(x: Int) -> Int = @py { return x }
"""
_U = 'use "./lib.rvl" { bump, Item }\n'
_AP = "fn apply(g: (Int) -> Int, x: Int) -> Int { return g(x) }\n"
_B = 'use "./c.rvl" { deep, Deep }\npub fn from_b(x: Int) -> Int { return deep(x) }\n'
_C = ("pub type Deep = { d: Int }\ntype DeepPriv = { d: Int }\n"
      "fn deep_priv(x: Int) -> Int { return x }\n"
      "pub fn deep(x: Int) -> Int { return deep_priv(x) }\n")
_UB = 'use "./b.rvl" { from_b }\n'
_SUB = "pub fn bump(x: Int) -> Int { return x + 1 }\n"


def _lib(main: str, lib: str = SCOPE_LIB) -> dict[str, str]:
    return {"main.rvl": main, "lib.rvl": lib}


def _chain(main: str) -> dict[str, str]:
    return {"main.rvl": main, "b.rvl": _B, "c.rvl": _C}


USED = "` is used in `"
CASE = "` is a variant case in `"
MISSING = "cannot find imported module `"

# name -> (files, the words of the link's refusal or "" where it admits).
SCOPE_CASES: dict[str, tuple[dict[str, str], str]] = {
    # a call of a function the module does not import
    "call_private_fn": (_lib(_U + "fn f(x: Int) -> Int { return helper(x) }\n"), USED),
    "call_private_fn_in_test": (_lib(_U + 'test "t" { assert helper(1) == 2 }\n'), USED),
    "call_public_fn_not_imported": (
        _lib(_U + "fn f(x: Int) -> Int { return open_fn(x) }\n"), USED),
    "call_public_fn_not_imported_in_test": (
        _lib(_U + 'test "t" { assert open_fn(1) == 3 }\n'), ""),
    # the same function read as a value: bound, passed, returned, stored
    "value_private_fn_bound": (
        _lib(_U + "fn f(x: Int) -> Int {\n  let g = helper\n  return g(x)\n}\n"), USED),
    "value_private_fn_passed": (
        _lib(_U + _AP + "fn f(x: Int) -> Int { return apply(helper, x) }\n"), USED),
    "value_private_fn_returned": (
        _lib(_U + "fn pick() -> (Int) -> Int { return helper }\n"), USED),
    "value_private_fn_stored": (
        _lib(_U + "type Box = { g: (Int) -> Int }\n"
                  "fn mk() -> Box { return { g: helper } }\n"), USED),
    "value_public_fn_not_imported": (
        _lib(_U + _AP + "fn f(x: Int) -> Int { return apply(open_fn, x) }\n"), USED),
    # a type of the used module the root does not import: the reference admits
    # it in a signature, a field, a local and a constructor, private or not
    "type_private_in_signature": (_lib(_U + "fn f(h: Hidden) -> Int { return h.n }\n"), ""),
    "type_private_in_field": (
        _lib(_U + "type Wrap = { h: Hidden }\nfn f(w: Wrap) -> Int { return w.h.n }\n"), ""),
    "type_public_not_imported": (_lib(_U + "fn f(h: Open) -> Int { return h.n }\n"), ""),
    "type_private_in_local": (
        _lib(_U + "fn f() -> Int {\n  let h: Hidden = { n: 1 }\n  return h.n\n}\n"), ""),
    "type_private_constructor": (
        _lib(_U + "fn f() -> Int {\n  let t = Circle(1)\n  return 1\n}\n"), ""),
    "type_private_case_as_argument": (
        _lib(_U + "fn f(x: Int) -> Int { return tok_n(Dot) }\n"), USED),
    # externs
    "extern_private_called": (
        _lib(_U + "fn f(x: Int) -> Int { return priv_ext(x) }\n"), USED),
    "extern_private_as_value": (
        _lib(_U + _AP + "fn f(x: Int) -> Int { return apply(priv_ext, x) }\n"), USED),
    "extern_public_not_imported": (
        _lib(_U + "fn f(x: Int) -> Int { return pub_ext(x) }\n"), ""),
    "extern_private_imported": (
        _lib('use "./lib.rvl" { priv_ext }\nfn f(x: Int) -> Int { return priv_ext(x) }\n'),
        "` is module-private in `"),
    "extern_private_called_in_test": (
        _lib(_U + 'test "t" { assert priv_ext(1) == 1 }\n'), USED),
    # a template hole is source
    "template_hole_calls_private_fn": (
        _lib(_U + "fn s(x: Int) -> Str { return `v=${helper(x)}` }\n"), USED),
    # a local binding under the name of a function of the used module
    "parameter_named_like_private_fn_called": (
        _lib(_U + "fn run(helper: (Int) -> Int, x: Int) -> Int { return helper(x) }\n"), ""),
    "local_named_like_private_fn": (
        _lib(_U + "fn f(x: Int) -> Int {\n  let helper = x + 1\n  return helper\n}\n"), ""),
    # one case name on variants of two modules
    "case_name_on_two_variants": (
        _lib(_U + "type Shape = Circle(Str) | Sq\n"
                  'fn nm(s: Shape) -> Str { return match s { Circle(n) => n, Sq => "sq" } }\n'
                  'use "./lib.rvl" { tok_use }\n'
                  'test "t" { assert nm(Circle("a")) == "a"\n assert tok_use(2) == 2 }\n'),
        CASE),
    "case_name_on_two_variants_matched": (
        _lib('use "./lib.rvl" { tok_use }\ntype Shape = Circle(Str) | Sq\n'
             'fn nm(s: Shape) -> Str { return match s { Circle(n) => n, Sq => "sq" } }\n'
             "fn mk() -> Shape { return Sq }\n"
             "fn both(x: Int) -> Int { return tok_use(x) }\n"), CASE),
    # a chain main -> b -> c
    "chain": (_chain(_UB + "fn f(x: Int) -> Int { return from_b(x) }\n"), ""),
    "chain_call_of_deep_fn": (_chain(_UB + "fn f(x: Int) -> Int { return deep(x) }\n"), USED),
    "chain_call_of_deep_fn_in_test": (_chain(_UB + 'test "t" { assert deep(1) == 1 }\n'), ""),
    "chain_value_of_deep_fn": (
        _chain(_UB + _AP + "fn f(x: Int) -> Int { return apply(deep, x) }\n"), USED),
    "chain_value_of_deep_private_fn": (
        _chain(_UB + _AP + "fn f(x: Int) -> Int { return apply(deep_priv, x) }\n"), USED),
    "chain_type_of_deep_module": (_chain(_UB + "fn f(d: Deep) -> Int { return d.d }\n"), ""),
    "chain_private_type_of_deep_module": (
        _chain(_UB + "fn f(d: DeepPriv) -> Int { return d.d }\n"), ""),
    "chain_name_the_middle_does_not_export": (
        _chain('use "./b.rvl" { from_b, deep }\nfn f(x: Int) -> Int { return deep(x) }\n'),
        "` is not a public declaration in `"),
    "chain_call_of_deep_private_fn_in_test": (
        _chain(_UB + 'test "t" { assert deep_priv(1) == 1 }\n'), USED),
    # the used module reaching back into the root
    "used_module_calls_root_extern": (
        _lib('use "./lib.rvl" { calls_root }\n'
             "extern pure fn root_ext(x: Int) -> Int = @py { return x }\n"
             "fn f(x: Int) -> Int { return calls_root(x) }\n",
             "pub fn calls_root(x: Int) -> Int { return root_ext(x) }\n"), ""),
    "used_module_reads_root_fn": (
        _lib('use "./lib.rvl" { g }\nfn root_fn(x: Int) -> Int { return x }\n'
             "fn f(x: Int) -> Int { return g(x) }\n",
             "pub fn g(x: Int) -> Int {\n  let h = root_fn\n  return h(x)\n}\n"), USED),
    "used_module_names_root_type": (
        _lib('use "./lib.rvl" { g }\ntype RootT = { n: Int }\n'
             "fn f(x: Int) -> Int { return g({ n: x }) }\n",
             "pub fn g(r: RootT) -> Int { return r.n }\n"), ""),
    # resolution: a target names a file beside its importer or under a search
    # base, never a file of another directory with the same tail
    "use_of_a_sibling_resolved_by_its_tail": (
        {"main.rvl": 'use "./sub/a.rvl" { fa }\nuse "./lib.rvl" { bump }\n'
                     "fn f(x: Int) -> Int { return bump(fa(x)) }\n",
         "sub/a.rvl": 'use "./lib.rvl" { bump }\npub fn fa(x: Int) -> Int { return bump(x) }\n',
         "sub/lib.rvl": _SUB}, MISSING),
    "bare_use_resolved_by_its_tail": (
        {"main.rvl": 'use "./sub/a.rvl" { fa }\nuse "lib.rvl" { bump }\n'
                     "fn f(x: Int) -> Int { return bump(fa(x)) }\n",
         "sub/a.rvl": 'use "./lib.rvl" { bump }\npub fn fa(x: Int) -> Int { return bump(x) }\n',
         "sub/lib.rvl": _SUB}, MISSING),
    "arrow_body_calls_private_fn": (
        _lib(_U + _AP + "fn f(x: Int) -> Int { return apply((y) => helper(y), x) }\n"), USED),
}

# The cases the reference refuses. Every one of them is refused by the link.
REFERENCE_REFUSES = {
    "call_private_fn", "call_private_fn_in_test", "call_public_fn_not_imported",
    "value_private_fn_bound", "value_private_fn_passed", "value_private_fn_returned",
    "value_private_fn_stored", "value_public_fn_not_imported",
    "type_private_case_as_argument",
    "extern_private_called", "extern_private_as_value", "extern_private_imported",
    "extern_private_called_in_test", "template_hole_calls_private_fn",
    "case_name_on_two_variants", "case_name_on_two_variants_matched",
    "chain_call_of_deep_fn", "chain_value_of_deep_fn", "chain_value_of_deep_private_fn",
    "chain_name_the_middle_does_not_export", "chain_call_of_deep_private_fn_in_test",
    "used_module_reads_root_fn",
    "use_of_a_sibling_resolved_by_its_tail", "bare_use_resolved_by_its_tail",
    "arrow_body_calls_private_fn",
}

# The cases both admit where the reference frontend, handed the MERGED text,
# refuses it under a rule that reads which module a declaration came from, with
# the words of that refusal. The native producer lowers the merged text to the
# reference IR of the document all the same.
#
# The reference refuses a body that binds a name and calls it where a module
# function of that name is visible to the body. `helper` of lib.rvl is not
# visible in main.rvl; in one merged text it is.
ONE_SCOPE = {
    "parameter_named_like_private_fn_called":
        "`helper` is bound here and called in this body",
}


def _reference_verdict(root: str):
    try:
        return _without_manifest(compile_files([root]))
    except RevlError:
        return None


@pytest.mark.parametrize("name", sorted(SCOPE_CASES))
def test_the_link_refuses_each_scope_case_the_reference_refuses(
        link_sources, lower_to_ir_at, tmp_path, name):
    files, needle = SCOPE_CASES[name]
    merged = _link_written(link_sources, tmp_path, files)
    root = str(tmp_path / "main.rvl")
    want = _reference_verdict(root)
    assert (want is None) == (name in REFERENCE_REFUSES), "the reference verdict moved"
    refused = merged.startswith(REFUSAL)
    if want is None:
        assert refused, f"the reference refuses this and the link merged it:\n{merged}"
    assert refused == bool(needle), merged
    if refused:
        assert needle in merged and "\n" not in merged, merged
        assert want is None, "the reference compiles this and the link refuses it"
        return
    assert not re.search(r"^use ", merged, re.M)
    if name in ONE_SCOPE:
        with pytest.raises(RevlError) as one_scope:
            compile_files([root], sources={root: merged})
        assert ONE_SCOPE[name] in str(one_scope.value)
    else:
        on_merged = _without_manifest(compile_files([root], sources={root: merged}))
        assert json.dumps(_without_provenance(on_merged)) == json.dumps(
            _without_provenance(want))
    native = json.loads(lower_to_ir_at(merged, relpath_or_abs(root)))
    assert json.dumps(_without_provenance(native)) == json.dumps(_without_provenance(want))


def test_the_scope_ledgers_name_cases_of_the_table():
    assert REFERENCE_REFUSES <= set(SCOPE_CASES)
    admitted = {name for name, (_files, needle) in SCOPE_CASES.items() if not needle}
    assert admitted == set(SCOPE_CASES) - REFERENCE_REFUSES
    assert set(ONE_SCOPE) <= admitted
    assert len(admitted) == 15 and len(REFERENCE_REFUSES) == 25


# ---------------------------------------------------------------- the line map

def _origin(link_ns, spans, line: int):
    found = link_ns["link_origin"](spans, line)
    return found["file"], found["at"]


def test_the_line_map_carries_a_diagnostic_back_to_the_file_it_was_written_in(
        link_ns, link_sources, link_line_map, tmp_path):
    """A type error on line 4 of the used module. The reference reports line 4
    of the used module; the merged text reports a line of the one file it is.
    The map turns that line back into line 4 of the used module."""
    files = {
        "main.rvl": 'use "./lib.rvl" { bad }\n\n\nfn f() -> Int { return bad() }\n',
        "lib.rvl": '// one\n// two\npub fn bad() -> Int {\n  return "s"\n}\n',
    }
    root = _write(tmp_path, files)
    paths = [str(tmp_path / name) for name in files]
    with pytest.raises(RevlError) as reference:
        compile_files([root])
    assert (os.path.basename(reference.value.filename), reference.value.line) == ("lib.rvl", 4)
    merged = link_sources(root, paths, list(files.values()))
    assert not merged.startswith(REFUSAL)
    with pytest.raises(RevlError) as on_merged:
        compile_files([root], sources={root: merged})
    assert os.path.basename(on_merged.value.filename) == "main.rvl"
    spans = link_line_map(root, paths, list(files.values()))
    assert _origin(link_ns, spans, on_merged.value.line) == (str(tmp_path / "lib.rvl"), 4)
    assert str(on_merged.value).split(": ", 1)[1] == str(reference.value).split(": ", 1)[1]


def _check_line_map(link_ns, merged: str, spans, texts_by_path: dict[str, str]) -> int:
    """Every line of `merged` is covered once, in order, and is the line of
    the file the map names (or blank, where a declaration stayed behind).
    Returns how many lines were compared."""
    lines = merged.split("\n")
    assert lines[-1] == ""
    covered = 0
    for span in spans:
        assert span["line"] == covered + 1, "the spans are contiguous and in order"
        source = texts_by_path[span["file"]].split("\n")
        for k in range(span["count"]):
            got = lines[span["line"] - 1 + k]
            assert got == "" or got == source[span["at"] - 1 + k], (span, k, got)
        covered += span["count"]
    assert covered == len(lines) - 1
    return covered


def test_the_line_map_covers_every_line_of_a_written_merge(
        link_ns, link_sources, link_line_map, tmp_path):
    files = {
        "main.rvl": '// head\nuse "./lib.rvl" {\n  bump,\n  Item\n}\n// mid\n'
                    "fn a(i: Item) -> Item { return bump(i) }\n"
                    'use "./store.rvl" { Store }\n'
                    "component App requires store: Store {\n"
                    '  effect store.put({ key: "a" }) undo store.put({ key: "b" })\n'
                    "}\n",
        "lib.rvl": LIB,
        "store.rvl": "// a store\npub type Unused = { n: Int }\n\n"
                     "pub type Row = {\n  key: Str\n}\n"
                     "pub service Store {\n  fn put(row: Row)\n}\n",
    }
    root = _write(tmp_path, files)
    paths = [str(tmp_path / name) for name in files]
    merged = link_sources(root, paths, list(files.values()))
    assert not merged.startswith(REFUSAL), merged
    spans = link_line_map(root, paths, list(files.values()))
    assert [os.path.basename(s["file"]) for s in spans] == [
        "main.rvl", "store.rvl", "lib.rvl", "store.rvl"]
    _check_line_map(link_ns, merged, spans, dict(zip(paths, files.values())))
    lines = merged.split("\n")
    service = lines.index("pub service Store {") + 1
    assert _origin(link_ns, spans, service) == (str(tmp_path / "store.rvl"), 7)
    row = lines.index("pub type Row = {") + 1
    assert _origin(link_ns, spans, row + 1) == (str(tmp_path / "store.rvl"), 5)
    assert _origin(link_ns, spans, 7) == (root, 7)
    assert _origin(link_ns, spans, len(lines) + 5) == ("", 0)
    assert link_line_map(root, paths[:1], [files["main.rvl"]]) == []


@pytest.mark.parametrize("rel", [d for d in LINKED if d not in SLOW])
def test_the_line_map_of_a_corpus_document_names_every_line(
        link_ns, link_sources, link_line_map, rel):
    _ir, paths, texts, _host = _reference(rel)
    merged = _linked(link_sources, rel)
    spans = link_line_map(str(ROOT / rel), list(paths), list(texts))
    assert spans and spans[0]["file"] == str(ROOT / rel) and spans[0]["at"] == 1
    assert _check_line_map(link_ns, merged, spans, dict(zip(paths, texts))) > 0
