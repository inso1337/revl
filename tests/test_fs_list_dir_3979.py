"""`stdlib/fs.rvl`'s directory listing, `list_dir` (issue #3979).

    list_dir(path) -> Result[List[DirEntry], FsError]
    DirEntry = { name: Str, kind: Str, inside: Bool }

A program that needed the files in a folder had to write its own `@py` or
`@ts` body, each with its own handling of hidden names, links and order. This
suite pins the one answer the stdlib now gives, on both tiers:

1. THE SHAPE: `list_dir` is `pure` with a stdlib-origin `@ts ref` into the
   shipped host, and its py body resolves through the family-1 guard and lists
   through a listed read helper.
2. THE LISTING: a folder with a file, a subfolder, a hidden file, a link inside
   the jail, a link outside it and a dangling link answers names, kinds,
   `inside` and order exactly; a link is reported as a link and never followed.
3. THE REFUSALS: a missing path is `ENOENT`, a file is `ENOTDIR`, a path
   outside the jail (a traversal, or a link out) is `EOUTSIDE`.
4. TIER PARITY: the same corpus through the REAL emitted py bodies and the
   REAL emitted ts `ref` thunks, over the same workspace.
5. A CONSUMER: a user program `use`s `list_dir` and walks the entries. On base
   the `use` is refused, so this fails there.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from revl.compiler import compile_files

from _backend_import import backend_emitter  # noqa: E402
from _node_capability import node_ts_skip_reason  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_PY = _ROOT / "backends" / "python"
_BACKEND_TS = _ROOT / "backends" / "typescript"
if str(_BACKEND_PY) not in sys.path:
    sys.path.insert(0, str(_BACKEND_PY))
import revl_fs_workspace as ws  # noqa: E402

_FS_RVL = _ROOT / "stdlib" / "fs.rvl"

_NODE_TS_REASON = node_ts_skip_reason(
    "node is required to run the emitted ts list_dir thunk")
_needs_node = pytest.mark.skipif(
    _NODE_TS_REASON is not None, reason=_NODE_TS_REASON or "")


def _build_workspace(base: Path) -> Path:
    """`base/ws` (the root) beside `base/outside` (what must stay unlisted)."""
    root = base / "ws"
    outside = base / "outside"
    (root / "box" / "sub").mkdir(parents=True)
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    (outside / "dir").mkdir()
    box = root / "box"
    (box / "a.txt").write_text("alpha\n", encoding="utf-8")
    (box / "Zed.txt").write_text("zed\n", encoding="utf-8")
    (box / ".hidden").write_text("h\n", encoding="utf-8")
    (box / "sub" / "inner.txt").write_text("i\n", encoding="utf-8")
    os.symlink(box / "a.txt", box / "link_in")
    os.symlink(outside / "secret.txt", box / "link_out")
    os.symlink(box / "gone.txt", box / "dangling_in")
    os.symlink(outside / "gone.txt", box / "dangling_out")
    os.symlink(box / "sub", box / "sub_link")
    os.symlink(outside / "dir", root / "dir_out")
    return root


@pytest.fixture
def workspace(tmp_path):
    return _build_workspace(tmp_path)


#: The listing of `box`, in order: UTF-8 byte order, so `.hidden` and the
#: upper-case `Zed.txt` come before the lower-case names.
_BOX = [
    {"name": ".hidden", "kind": "file", "inside": True},
    {"name": "Zed.txt", "kind": "file", "inside": True},
    {"name": "a.txt", "kind": "file", "inside": True},
    {"name": "dangling_in", "kind": "link", "inside": True},
    {"name": "dangling_out", "kind": "link", "inside": False},
    {"name": "link_in", "kind": "link", "inside": True},
    {"name": "link_out", "kind": "link", "inside": False},
    {"name": "sub", "kind": "dir", "inside": True},
    {"name": "sub_link", "kind": "link", "inside": True},
]

_SUB = [{"name": "inner.txt", "kind": "file", "inside": True}]

#: One corpus, run on both tiers over the SAME workspace on disk.
_CASES: list[str] = [
    "box",
    "box/sub",
    "box/sub_link",           # a link inside the jail to a dir inside it
    "box/missing",            # a missing path
    "box/a.txt",              # a file, not a directory
    "box/link_out",           # a link out: refused, never listed
    "dir_out",                # a link to an outside directory
    "..",                     # the parent: outside
    "../outside",             # a traversal: outside
]


def _entry(e) -> dict:
    if isinstance(e, dict):
        return {k: e[k] for k in ("name", "kind", "inside")}
    return {k: getattr(e, k) for k in ("name", "kind", "inside")}


def _normalise(result) -> dict:
    if type(result).__name__ == "Ok":
        return {"kind": "Ok", "value": [_entry(e) for e in result.value]}
    v = result.value
    code = v["code"] if isinstance(v, dict) else v.code
    return {"kind": "Err", "code": code}


def _py_answers(root: Path, monkeypatch) -> dict:
    monkeypatch.setenv(ws.WORKSPACE_ENV, str(root))
    ir = compile_files([str(_FS_RVL)])
    src = backend_emitter("python").emit(ir)
    mod = types.ModuleType("revl_fs_list_dir_gen")
    sys.modules[mod.__name__] = mod
    try:
        exec(compile(src, "<fs list_dir artifact>", "exec"), mod.__dict__)
        return {case: _normalise(mod.list_dir(case)) for case in _CASES}
    finally:
        sys.modules.pop("revl_fs_list_dir_gen", None)


def _ts_answers(root: Path) -> dict:
    generated = _BACKEND_TS / "tests" / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    module = generated / "fs_list_dir_3979.ts"
    ir = compile_files([str(_FS_RVL)])
    module.write_text(
        backend_emitter("typescript").emit(ir, runtime_import="../../runtime.ts"),
        encoding="utf-8")
    harness = generated / "_fs_list_dir_3979_harness.ts"
    harness.write_text(
        ";(globalThis as any).__REVL_STDLIB_REF_ROOT__ = process.argv[2]\n"
        "const cases = JSON.parse(process.argv[3]) as string[]\n"
        "const mod = await import('./fs_list_dir_3979.ts')\n"
        "const norm = (r: any) => r.kind === 'Ok'\n"
        "  ? { kind: 'Ok', value: Array.from(r.value, (e: any) =>\n"
        "      ({ name: e.name, kind: e.kind, inside: e.inside })) }\n"
        "  : { kind: 'Err', code: r.value.code }\n"
        "const out: Record<string, unknown> = {}\n"
        "for (const c of cases) out[c] = norm(mod.list_dir(c))\n"
        "process.stdout.write(JSON.stringify(out))\n",
        encoding="utf-8")
    env = dict(os.environ, **{ws.WORKSPACE_ENV: str(root)})
    proc = subprocess.run(
        ["node", str(harness), str(_ROOT), json.dumps(_CASES)],
        capture_output=True, text=True, cwd=str(_BACKEND_TS), env=env)
    if proc.returncode != 0:
        raise AssertionError(f"ts list_dir harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


def _check_answers(answers: dict) -> None:
    assert answers["box"] == {"kind": "Ok", "value": _BOX}, answers["box"]
    assert answers["box/sub"] == {"kind": "Ok", "value": _SUB}
    assert answers["box/sub_link"] == {"kind": "Ok", "value": _SUB}
    assert answers["box/missing"] == {"kind": "Err", "code": "ENOENT"}
    assert answers["box/a.txt"] == {"kind": "Err", "code": "ENOTDIR"}
    for outside in ("box/link_out", "dir_out", "..", "../outside"):
        assert answers[outside] == {"kind": "Err", "code": "EOUTSIDE"}, outside


# ===========================================================================
# 1. THE SHAPE
# ===========================================================================

def test_list_dir_is_pure_and_refs_the_shipped_host():
    ir = compile_files([str(_FS_RVL)])
    ext = {e["name"]: e for e in ir["externs"]}["list_dir"]
    assert (ext["class"], tuple(ext.get("capabilities") or ())) == ("pure", ())
    ref = ext["refs"]["ts"]
    assert ref["symbol"] == "fsListDir"
    assert ref["path"] == "backends/typescript/revl_fs_ts.ts"
    assert ref["root"] == "stdlib"
    source = (_BACKEND_TS / "revl_fs_ts.ts").read_text(encoding="utf-8")
    assert "export function fsListDir(" in source


def test_list_dir_body_uses_the_guard_and_a_listed_read_helper():
    assert "list_dir_confined" in ws.READ_HELPERS
    text = _FS_RVL.read_text(encoding="utf-8")
    body = text.split("pub extern pure fn list_dir(")[1].split("= @ts ref")[0]
    assert "target = _ws.resolve_within(path)" in body
    assert "_ws.list_dir_confined(" in body


# ===========================================================================
# 2-3. THE LISTING AND THE REFUSALS, per tier
# ===========================================================================

def test_py_lists_names_kinds_and_order_and_refuses(workspace, monkeypatch):
    _check_answers(_py_answers(workspace, monkeypatch))


@_needs_node
def test_ts_lists_names_kinds_and_order_and_refuses(workspace):
    _check_answers(_ts_answers(workspace))


# ===========================================================================
# 4. TIER PARITY
# ===========================================================================

@_needs_node
def test_py_and_ts_list_the_corpus_identically(workspace, monkeypatch):
    py = _py_answers(workspace, monkeypatch)
    ts = _ts_answers(workspace)
    assert py == ts


# ===========================================================================
# 5. A CONSUMER (fails on base: no `list_dir` to `use`)
# ===========================================================================

_CONSUMER = """use "stdlib/fs.rvl" { list_dir, DirEntry }

pub fn describe(path: Str) -> Str {
  return match list_dir(path) {
    Ok(entries) => render(entries),
    Err(e) => "err:" + e.code
  }
}

fn render(entries: List[DirEntry]) -> Str {
  var out = ""
  for (e of entries) {
    var where = "in"
    if (!e.inside) { where = "out" }
    out = out + e.name + ":" + e.kind + ":" + where + ";"
  }
  return out
}
"""


def test_a_consumer_lists_a_folder_on_py(tmp_path, monkeypatch):
    proj = tmp_path / "consumer"
    proj.mkdir()
    app = proj / "app.rvl"
    app.write_text(_CONSUMER, encoding="utf-8")
    ir = compile_files([str(app)])
    src = backend_emitter("python").emit(ir)
    mod = types.ModuleType("revl_fs_list_dir_consumer_gen")
    sys.modules[mod.__name__] = mod
    root = _build_workspace(tmp_path)
    monkeypatch.setenv(ws.WORKSPACE_ENV, str(root))
    try:
        exec(compile(src, "<fs list_dir consumer artifact>", "exec"),
             mod.__dict__)
        assert mod.describe("box/sub") == "inner.txt:file:in;"
        assert mod.describe("box").startswith(
            ".hidden:file:in;Zed.txt:file:in;a.txt:file:in;")
        assert "link_out:link:out;" in mod.describe("box")
        assert mod.describe("box/missing") == "err:ENOENT"
        assert mod.describe("box/a.txt") == "err:ENOTDIR"
    finally:
        sys.modules.pop("revl_fs_list_dir_consumer_gen", None)
