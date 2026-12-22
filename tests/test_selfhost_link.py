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
    "selfhost/checker.rvl": "starts_with",
    "selfhost/compile.rvl": "newline",
    "selfhost/emit_go.rvl": "is_go_language_keyword",
    "selfhost/emit_go_comp.rvl": "is_go_language_keyword",
    "selfhost/emit_go_module.rvl": "is_go_language_keyword",
    "selfhost/emit_py.rvl": "newline",
    "selfhost/emit_rust.rvl": "rstrip",
    "selfhost/lower.rvl": "BlkR",
}

# The self-host documents among them: what the privacy rename has to clear
# before the self-host links itself.
SELFHOST_COLLISIONS = 8

# A used module's `assert` (file, line) or `continue` (line): the first
# differing path. Equal once `file` and `line` are taken off every step.
PROVENANCE: dict[str, str] = {
    "selfhost/link.rvl": "/tests[9]/body[1]/file",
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
    "stdlib/asset.rvl": "/externs[0]",
    "stdlib/channel.rvl": "/",
    "stdlib/socket.rvl": "/services/Wire/methods/take/capabilities",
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


@pytest.fixture(scope="module")
def link_sources(link_ns):
    return link_ns["link_sources"]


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
    assert len(own) >= 9, own
    for _name, fn in tests:
        fn()


def test_the_corpus_holds_the_self_host_and_the_multi_file_documents():
    selfhost = [d for d in DOCUMENTS if d.startswith("selfhost/")]
    assert len(selfhost) >= 21 and "selfhost/link.rvl" in selfhost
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
    assert "is called in" in merged and "\n" not in merged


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
