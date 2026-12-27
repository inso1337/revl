"""The stdlib FS module's DISK-IDENTITY observations — `same_file` and
`relation` (stdlib/fs.rvl, backends/python/revl_fs_workspace.py,
backends/typescript/revl_fs_ts.ts).

# Why this surface exists

An application that lets an operator grant a directory at runtime must refuse a
directory that is or contains the application's own state directory, is inside
it, is the user's home or the filesystem root, or overlaps another grant. The
same directory can be spelled many ways — a symlink, `/var` against
`/private/var` on macOS, `..` through a link, a case-only difference on a
case-insensitive volume, a bind mount, a hard link — so a lexical check on
resolved strings misses some of them. `same_file`/`relation` answer from file
identity instead: each spelling is strict-realpath'd, then every prefix from
the filesystem root down is stat'ed and the `(dev, ino)` chains compared.

These two are `pure` and observation-only, but deliberately NOT confined to the
workspace root (the grant check compares against paths outside any session
jail); they read identity only, never content, and every failure — a dangling
link, a missing path, an unresolvable name — is a named `FsError`, never a
guessed `Disjoint`/`false`.

# What this suite pins

1. THE SHAPE. Both externs are `pure`, ref their own ts entry point, and their
   `@py` bodies call only the two listed identity read helpers.
2. THE FIXTURES, on BOTH tiers, executed rather than claimed: one case corpus
   over one on-disk tree, run through the REAL emitted py bodies and the REAL
   emitted ts `ref` thunks, diffed record for record — symlinked spelling, a
   link into a sibling, `..` through a link, `/var` against `/private/var`
   (where the host has it), a case-only difference (where the volume is
   case-insensitive), a hard link, and the refusals.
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

#: The two identity externs, and the ts entry point each refs.
_IDENTIFIERS = {
    "same_file": "fsSameFile",
    "relation": "fsRelation",
}

_NODE_TS_REASON = node_ts_skip_reason(
    "node is required to run the emitted ts identity thunks")
_needs_node = pytest.mark.skipif(
    _NODE_TS_REASON is not None, reason=_NODE_TS_REASON or "")


# ===========================================================================
# 1. THE SHAPE: pure, own entry point, listed helpers only
# ===========================================================================

def test_the_identity_externs_are_pure_and_ref_their_own_entry_points():
    """Observation costs nothing at either gate, and the ts tier goes through
    the SAME module the mutations do, by `ref`: no `globalThis`, no guess."""
    ir = compile_files([str(_FS_RVL)])
    classes = {e["name"]: e["class"] for e in ir["externs"]}
    for name in _IDENTIFIERS:
        assert classes[name] == "pure", name
    refs = {e["name"]: e["refs"]["ts"] for e in ir["externs"]}
    for name, symbol in _IDENTIFIERS.items():
        assert refs[name]["symbol"] == symbol, name
        assert refs[name]["path"] == "backends/typescript/revl_fs_ts.ts", name
        assert refs[name]["root"] == "stdlib", name
    source = (_BACKEND_TS / "revl_fs_ts.ts").read_text(encoding="utf-8")
    for symbol in _IDENTIFIERS.values():
        assert f"export function {symbol}(" in source, symbol


def test_the_py_bodies_call_only_the_listed_identity_helpers():
    """The generic family scan (tests/test_fs_confinement_families.py) already
    covers this; stated here where the surface is: the two bodies reach the
    filesystem only through `same_file_identity` / `path_relation`, both listed
    in `READ_HELPERS`, and nothing else."""
    assert set(ws.READ_HELPERS) >= {"same_file_identity", "path_relation"}
    text = _FS_RVL.read_text(encoding="utf-8")
    for name, helper in (("same_file", "_ws.same_file_identity("),
                         ("relation", "_ws.path_relation(")):
        body = text.split(f"pub extern pure fn {name}(")[1].split("= @ts ref")[0]
        assert helper in body, name
        assert "resolve_within" not in body, \
            f"{name} must not be confined to the jail: the grant check " \
            "compares against paths outside any session workspace"


# ===========================================================================
# 2. THE FIXTURES: one tree, one corpus, both tiers, diffed
# ===========================================================================

def _build_tree(base: Path) -> Path:
    """The operator-grant scenario's tree under `base`:

    - `state/` — the application's own state directory, with `sub/` and `f.txt`;
    - `grant/` — a candidate grant directory, a SIBLING of `state`;
    - `link_to_state` — an absolute symlink to `state`;
    - `rel_link` — a relative symlink to `state`;
    - `state/sibling_link` — a link pointing OUT into the sibling `grant`;
    - `grant/hard.txt` — a hard link to `state/f.txt`;
    - `dangling` — a symlink whose target does not exist.
    """
    state = base / "state"
    (state / "sub").mkdir(parents=True)
    grant = base / "grant"
    grant.mkdir()
    (state / "f.txt").write_text("x", encoding="utf-8")
    os.symlink(state, base / "link_to_state")
    os.symlink("state", base / "rel_link")
    os.symlink(grant, state / "sibling_link")
    os.link(state / "f.txt", grant / "hard.txt")
    os.symlink(base / "missing", base / "dangling")
    return base


def _corpus(base: Path) -> list[dict]:
    """The case list. `@B@` is substituted with the real base directory by each
    runner. `same` is the expected `same_file` answer; `relation` the expected
    `PathRelation` case; `err` the expected refusal code when the pair must be
    refused rather than answered."""
    b = "@B@"
    cases = [
        # a symlinked spelling of the same directory (absolute and relative)
        {"a": f"{b}/state", "b": f"{b}/link_to_state", "same": True, "relation": "Same"},
        {"a": f"{b}/state", "b": f"{b}/rel_link", "same": True, "relation": "Same"},
        # a link pointing into a sibling resolves to that sibling
        {"a": f"{b}/state/sibling_link", "b": f"{b}/grant", "same": True, "relation": "Same"},
        # `..` through a link: the `..` applies to the link's RESOLVED target
        {"a": f"{b}/link_to_state/../grant", "b": f"{b}/grant", "same": True, "relation": "Same"},
        # a hard link: two names, one inode
        {"a": f"{b}/state/f.txt", "b": f"{b}/grant/hard.txt", "same": True, "relation": "Same"},
        # containment, both directions, by identity not by string prefix
        {"a": f"{b}/state", "b": f"{b}/state/sub", "same": False, "relation": "Contains"},
        {"a": f"{b}/state/sub", "b": f"{b}/state", "same": False, "relation": "Within"},
        # the filesystem root contains everything
        {"a": "/", "b": f"{b}/state", "same": False, "relation": "Contains"},
        # two disjoint siblings
        {"a": f"{b}/state", "b": f"{b}/grant", "same": False, "relation": "Disjoint"},
        # refusals, never a guessed answer
        {"a": f"{b}/dangling", "b": f"{b}/state", "err": "ENOENT"},
        {"a": f"{b}/missing", "b": f"{b}/state", "err": "ENOENT"},
        {"a": "nul\x00byte", "b": f"{b}/state", "err": "EINVAL"},
    ]
    # /var against /private/var: the same directory through a symlink on macOS
    if os.path.isdir("/private/var") and os.path.realpath("/var") == "/private/var":
        cases.append({"a": "/var", "b": "/private/var", "same": True, "relation": "Same"})
    # a case-only difference on a case-insensitive volume (the macOS default
    # for the tmp volume): detect it rather than assume it. On a case-sensitive
    # volume the upper-case spelling does not exist at all — that absence IS
    # the answer, not an error.
    (base / "caseprobe").write_text("p", encoding="utf-8")
    try:
        try:
            insensitive = (os.stat(base / "CASEPROBE").st_ino
                           == os.stat(base / "caseprobe").st_ino)
        except FileNotFoundError:
            insensitive = False
        if insensitive:
            cases.append({"a": f"{b}/STATE", "b": f"{b}/state",
                          "same": True, "relation": "Same"})
    finally:
        os.unlink(base / "caseprobe")
    return cases


def _err_record(value) -> dict:
    if isinstance(value, dict):
        return {k: value[k] for k in ("code", "message", "path")}
    return {k: getattr(value, k) for k in ("code", "message", "path")}


def _case_name(value) -> str:
    """A `PathRelation` value as its case name, on either tier: a py nullary
    case is the emitted class itself, a ts one a `{ kind }` object."""
    if isinstance(value, dict):
        return value["kind"]
    if isinstance(value, type):
        return value.__name__
    return type(value).__name__


def _normalise(result, base: str) -> dict:
    def fold(v):
        return v.replace(base, "@B@") if isinstance(v, str) else v

    if type(result).__name__ == "Ok":
        value = result.value
        if isinstance(value, bool) or isinstance(value, str):
            return {"kind": "Ok", "value": fold(value)}
        return {"kind": "Ok", "value": _case_name(value)}
    return {"kind": "Err", "value": {k: fold(v)
                                     for k, v in _err_record(result.value).items()}}


def _py_module():
    """The REAL stdlib/fs.rvl emitted to py and loaded. Bodies run against the
    shipped guard, not a stub."""
    ir = compile_files([str(_FS_RVL)])
    src = backend_emitter("python").emit(ir)
    mod = types.ModuleType("revl_fs_identity_gen")
    sys.modules[mod.__name__] = mod
    exec(compile(src, "<fs identity artifact>", "exec"), mod.__dict__)
    return mod


def _py_answers(base: Path) -> list[dict]:
    real_base = os.path.realpath(str(base))
    mod = _py_module()
    try:
        out = []
        for case in _corpus(base):
            a = case["a"].replace("@B@", real_base)
            b = case["b"].replace("@B@", real_base)
            out.append({
                "a": case["a"], "b": case["b"],
                "same_file": _normalise(mod.same_file(a, b), real_base),
                "relation": _normalise(mod.relation(a, b), real_base),
            })
        return out
    finally:
        sys.modules.pop("revl_fs_identity_gen", None)


def _ts_answers(base: Path) -> list[dict]:
    """The same corpus through the REAL emitted ts `ref` thunks, under node —
    the shipped door (`__REVL_STDLIB_REF_ROOT__` set to the repo root exactly as
    the placement runner self-derives it), not a hand-written import."""
    generated = _BACKEND_TS / "tests" / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    module = generated / "fs_identity.ts"
    module.write_text(
        backend_emitter("typescript").emit(compile_files([str(_FS_RVL)]),
                                           runtime_import="../../runtime.ts"),
        encoding="utf-8")

    cases = [{"a": c["a"], "b": c["b"]} for c in _corpus(base)]
    harness = generated / "_fs_identity_harness.ts"
    harness.write_text(
        ";(globalThis as any).__REVL_STDLIB_REF_ROOT__ = process.argv[2]\n"
        "const base = process.argv[3]\n"
        "const cases = JSON.parse(process.argv[4]) as { a: string, b: string }[]\n"
        "const mod = await import('./fs_identity.ts')\n"
        "const out = cases.map((c) => {\n"
        "  const a = c.a.split('@B@').join(base)\n"
        "  const b = c.b.split('@B@').join(base)\n"
        "  return { a: c.a, b: c.b, same_file: mod.same_file(a, b),\n"
        "           relation: mod.relation(a, b) }\n"
        "})\n"
        "process.stdout.write(JSON.stringify(out))\n",
        encoding="utf-8")

    env = dict(os.environ, **{ws.WORKSPACE_ENV: str(base)})
    proc = subprocess.run(
        ["node", str(harness), str(_ROOT), os.path.realpath(str(base)),
         json.dumps(cases)],
        capture_output=True, text=True, cwd=str(_BACKEND_TS), env=env)
    if proc.returncode != 0:
        raise AssertionError(f"ts identity harness failed:\n{proc.stderr}")

    real_base = os.path.realpath(str(base))

    def fold(v):
        return v.replace(real_base, "@B@") if isinstance(v, str) else v

    out = []
    for row in json.loads(proc.stdout):
        folded = {"a": row["a"], "b": row["b"]}
        for name in ("same_file", "relation"):
            r = row[name]
            value = r["value"]
            folded[name] = {
                "kind": r["kind"],
                "value": ({k: fold(value[k]) for k in ("code", "message", "path")}
                          if r["kind"] == "Err" else
                          (fold(value) if isinstance(value, (bool, str))
                           else value["kind"])),
            }
        out.append(folded)
    return out


@pytest.fixture
def tree(tmp_path):
    return _build_tree(tmp_path)


def test_py_answers_the_fixtures_as_specified(tree):
    """The py tier's table, written out — the oracle the ts tier is diffed
    against."""
    answers = {(row["a"], row["b"]): row for row in _py_answers(tree)}

    def expect(a, b, same=None, relation=None, err=None):
        row = answers[(a, b)]
        for name, got in (("same_file", row["same_file"]),
                          ("relation", row["relation"])):
            if err is not None:
                assert got["kind"] == "Err" and got["value"]["code"] == err, \
                    (a, b, name, got)
            elif name == "same_file":
                assert got == {"kind": "Ok", "value": same}, (a, b, got)
            else:
                assert got == {"kind": "Ok", "value": relation}, (a, b, got)

    b = "@B@"
    # a symlinked spelling of the same directory, absolute and relative
    expect(f"{b}/state", f"{b}/link_to_state", same=True, relation="Same")
    expect(f"{b}/state", f"{b}/rel_link", same=True, relation="Same")
    # a link pointing into a sibling
    expect(f"{b}/state/sibling_link", f"{b}/grant", same=True, relation="Same")
    # `..` through a link
    expect(f"{b}/link_to_state/../grant", f"{b}/grant", same=True, relation="Same")
    # a hard link
    expect(f"{b}/state/f.txt", f"{b}/grant/hard.txt", same=True, relation="Same")
    # containment by identity, both directions, and the filesystem root
    expect(f"{b}/state", f"{b}/state/sub", same=False, relation="Contains")
    expect(f"{b}/state/sub", f"{b}/state", same=False, relation="Within")
    expect("/", f"{b}/state", same=False, relation="Contains")
    # disjoint siblings
    expect(f"{b}/state", f"{b}/grant", same=False, relation="Disjoint")
    # refusals: a dangling link, a missing path, a NUL — never Disjoint/false
    expect(f"{b}/dangling", f"{b}/state", err="ENOENT")
    expect(f"{b}/missing", f"{b}/state", err="ENOENT")
    expect("nul\x00byte", f"{b}/state", err="EINVAL")
    # the refusal names the caller's own spelling, never a resolved target
    # (the stored record folds the base back to `@B@`)
    row = answers[(f"{b}/dangling", f"{b}/state")]
    assert row["relation"]["value"]["path"] == f"{b}/dangling"
    # platform fixtures, when the host has them
    if os.path.isdir("/private/var") and os.path.realpath("/var") == "/private/var":
        expect("/var", "/private/var", same=True, relation="Same")


def test_identity_queries_need_no_workspace_root(tree, monkeypatch):
    """The grant check runs against paths outside any session jail, so the two
    externs must not depend on `REVL_FS_WORKSPACE` at all — an unconfigured root
    is not even an error for them."""
    monkeypatch.delenv(ws.WORKSPACE_ENV, raising=False)
    real_base = os.path.realpath(str(tree))
    mod = _py_module()
    try:
        r = mod.relation("/", os.path.join(real_base, "state"))
        assert type(r).__name__ == "Ok"
        assert _case_name(r.value) == "Contains"
        s = mod.same_file(os.path.join(real_base, "state"),
                           os.path.join(real_base, "link_to_state"))
        assert type(s).__name__ == "Ok" and s.value is True
    finally:
        sys.modules.pop("revl_fs_identity_gen", None)


def test_identity_queries_never_mutate_the_tree(tree):
    """Observation is observation: nothing is created, linked or removed."""
    before = sorted(str(p.relative_to(tree)) for p in tree.rglob("*"))
    _py_answers(tree)
    assert sorted(str(p.relative_to(tree)) for p in tree.rglob("*")) == before


@_needs_node
def test_py_and_ts_answer_the_fixtures_identically(tree):
    """The tier-parity claim, executed: same tree, same corpus, same Ok/Err
    kind, same Bool / PathRelation case, same `code`/`message`/`path` on every
    refusal."""
    py = _py_answers(tree)
    ts = _ts_answers(tree)
    assert [(r["a"], r["b"]) for r in ts] == [(r["a"], r["b"]) for r in py]
    mismatches = [(p["a"], p["b"], p, t)
                  for p, t in zip(py, ts) if p != t]
    assert not mismatches, "py<->ts identity divergence:\n" + "\n".join(
        f"  {a!r} vs {b!r}\n    py={json.dumps(p, sort_keys=True)}"
        f"\n    ts={json.dumps(t, sort_keys=True)}"
        for a, b, p, t in mismatches)
