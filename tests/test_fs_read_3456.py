"""`stdlib/fs.rvl`'s content reads — `read_text` and `read_bytes` (issue #3456).

# Why this surface exists

stdlib/fs.rvl had mutations, `lexists` and `is_dir`, and NO read: every
product wrote its own `read_text` extern, and each decided for itself what a
file that is not valid UTF-8 means — one decoded with replacement characters,
another answered an empty string, so a caller could not tell "empty file"
from "not text" from "not there". The two externs added here close that:

    read_bytes(path) -> Result[Bytes, FsError]
    read_text(path)  -> Result[Str, FsError]

both `pure` (observation only, like `lexists`/`is_dir`), both routed through
the SAME family-1 `resolve_within` guard every other fs call uses, and both
answering with distinct `FsError` codes:

  * `ENOENT`   — the name is missing
  * `EACCES`   — the process cannot read it
  * `ENOTFILE` — the target is not a regular file
  * `EENCODING` — the bytes are not valid UTF-8 (read_text ONLY)
  * `EOUTSIDE` / `EWORKSPACE` / `EINVAL` — the same refusals `resolve_within` gives

# What this suite pins

1. THE ACCEPTANCE, on BOTH tiers, executed rather than claimed: a file with
   one invalid byte answers `EENCODING` from `read_text` on py and on ts; an
   empty file answers `Ok("")`; `read_bytes` answers the raw bytes.
2. THE DISTINCT ERRORS: missing / not readable / not a file / outside each
   answer their own code, on both tiers.
3. THE SHAPE: both externs are `pure` (observation, no capability, no
   inverse) with stdlib-origin `@ts ref`s into the shipped host, and the
   bodies reach the filesystem only through listed read helpers — the generic
   scan of that is tests/test_fs_confinement_families.py.
4. TIER PARITY: one corpus run through the REAL emitted py bodies and the
   REAL emitted ts `ref` thunks over the SAME workspace, diffed record for
   record.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from revl.compiler import compile_files, compile_source
from revl.errors import RevlError

from _backend_import import backend_emitter  # noqa: E402
from _node_capability import node_ts_skip_reason  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_PY = _ROOT / "backends" / "python"
_BACKEND_TS = _ROOT / "backends" / "typescript"
if str(_BACKEND_PY) not in sys.path:
    sys.path.insert(0, str(_BACKEND_PY))
import revl_fs_workspace as ws  # noqa: E402

_FS_RVL = _ROOT / "stdlib" / "fs.rvl"

#: The two content-read externs and the shipped ts entry points each refs.
_READERS = {
    "read_bytes": "fsReadBytes",
    "read_text": "fsReadText",
}

_NODE_TS_REASON = node_ts_skip_reason(
    "node is required to run the emitted ts read thunks")
_needs_node = pytest.mark.skipif(
    _NODE_TS_REASON is not None, reason=_NODE_TS_REASON or "")


# ===========================================================================
# the workspace and the two tier runners
# ===========================================================================

def _build_workspace(base: Path) -> Path:
    """`base/ws` (the root) beside `base/outside` (what must stay unreadable)."""
    root = base / "ws"
    outside = base / "outside"
    (root / "sub").mkdir(parents=True)
    outside.mkdir()
    (root / "a.txt").write_text("alpha\n", encoding="utf-8")
    (root / "empty.txt").write_bytes(b"")
    # ONE invalid byte: 0xe9 is not valid UTF-8 on its own.
    (root / "bad.txt").write_bytes(b"caf\xe9\n")
    (root / "bin.dat").write_bytes(bytes(range(256)))
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    os.symlink(outside / "secret.txt", root / "link_out")
    return root


@pytest.fixture
def workspace(tmp_path):
    return _build_workspace(tmp_path)


def _py_module(root: str):
    """The REAL stdlib/fs.rvl emitted to py and loaded, with the workspace root
    configured. Bodies run against the shipped guard, not a stub."""
    ir = compile_files([str(_FS_RVL)])
    src = backend_emitter("python").emit(ir)
    mod = types.ModuleType("revl_fs_read_gen")
    sys.modules[mod.__name__] = mod
    exec(compile(src, "<fs read artifact>", "exec"), mod.__dict__)
    return mod


def _err_record(value) -> dict:
    if isinstance(value, dict):
        return {k: value[k] for k in ("code", "message", "path")}
    return {k: getattr(value, k) for k in ("code", "message", "path")}


def _bytes_of(value) -> list[int]:
    """The Ok payload of `read_bytes`, whatever the tier's byte container is."""
    if isinstance(value, (bytes, bytearray)):
        return list(value)
    return [int(b) for b in value]        # ts Uint8Array


def _normalise(result, root: str) -> dict:
    def fold(v):
        return v.replace(root, "@ROOT@") if isinstance(v, str) else v

    if type(result).__name__ == "Ok":
        value = result.value
        if isinstance(value, str):
            value = fold(value)
        else:
            value = _bytes_of(value)
        return {"kind": "Ok", "value": value}
    return {"kind": "Err", "value": {k: fold(v)
                                     for k, v in _err_record(result.value).items()}}


#: One corpus, run on both tiers over the SAME workspace on disk. `@ROOT@` is
#: substituted with the workspace root by each runner.
_CASES: list[str] = [
    "a.txt",                    # ordinary text
    "empty.txt",                # empty file
    "bad.txt",                  # one invalid UTF-8 byte
    "bin.dat",                  # all 256 byte values
    "sub",                      # a directory
    "missing.txt",              # a name that does not exist
    "link_out",                 # a symlink pointing OUT of the root (must #1)
    "..",                       # the parent: outside
    "../outside/secret.txt",    # a traversal, outside
    "/etc/hosts",               # absolute, outside
]


def _py_answers(root: Path, monkeypatch) -> list[dict]:
    monkeypatch.setenv(ws.WORKSPACE_ENV, str(root))
    real_root = os.path.realpath(str(root))
    mod = _py_module(real_root)
    try:
        out = []
        for case in _CASES:
            arg = case.replace("@ROOT@", real_root)
            out.append({
                "input": case,
                "read_bytes": _normalise(mod.read_bytes(arg), real_root),
                "read_text": _normalise(mod.read_text(arg), real_root),
            })
        return out
    finally:
        sys.modules.pop("revl_fs_read_gen", None)


def _ts_answers(root: Path) -> list[dict]:
    """The same corpus through the REAL emitted ts `ref` thunks, under node —
    the shipped door (`__REVL_STDLIB_REF_ROOT__` set to the repo root), not a
    hand-written import."""
    generated = _BACKEND_TS / "tests" / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    module = generated / "fs_read_3456.ts"
    ir = compile_files([str(_FS_RVL)])
    module.write_text(
        backend_emitter("typescript").emit(ir, runtime_import="../../runtime.ts"),
        encoding="utf-8")

    harness = generated / "_fs_read_3456_harness.ts"
    harness.write_text(
        ";(globalThis as any).__REVL_STDLIB_REF_ROOT__ = process.argv[2]\n"
        "const root = process.argv[3]\n"
        "const cases = JSON.parse(process.argv[4]) as string[]\n"
        "const mod = await import('./fs_read_3456.ts')\n"
        "const bytesOf = (v: any) => Array.from(v as Uint8Array, (b) => Number(b))\n"
        "const norm = (r: any) => r.kind === 'Ok'\n"
        "  ? { kind: 'Ok', value: typeof r.value === 'string'\n"
        "      ? r.value : bytesOf(r.value) }\n"
        "  : { kind: 'Err', value: { code: r.value.code, message: r.value.message,\n"
        "                           path: r.value.path } }\n"
        "const out = cases.map((c: string) => {\n"
        "  const arg = c.split('@ROOT@').join(root)\n"
        "  return { input: c, read_bytes: norm(mod.read_bytes(arg)),\n"
        "           read_text: norm(mod.read_text(arg)) }\n"
        "})\n"
        "process.stdout.write(JSON.stringify(out))\n",
        encoding="utf-8")

    env = dict(os.environ, **{ws.WORKSPACE_ENV: str(root)})
    proc = subprocess.run(
        ["node", str(harness), str(_ROOT), os.path.realpath(str(root)),
         json.dumps(_CASES)],
        capture_output=True, text=True, cwd=str(_BACKEND_TS), env=env)
    if proc.returncode != 0:
        raise AssertionError(f"ts read harness failed:\n{proc.stderr}")

    real_root = os.path.realpath(str(root))

    def fold(v):
        return v.replace(real_root, "@ROOT@") if isinstance(v, str) else v

    out = []
    for row in json.loads(proc.stdout):
        folded = {"input": row["input"]}
        for name in _READERS:
            r = row[name]
            folded[name] = {
                "kind": r["kind"],
                "value": ({k: fold(v) for k, v in r["value"].items()}
                          if r["kind"] == "Err" else
                          fold(r["value"]) if isinstance(r["value"], str)
                          else r["value"]),
            }
        out.append(folded)
    return out


# ===========================================================================
# 1. THE SHAPE: pure observers, stdlib-origin refs, listed read helpers
# ===========================================================================

def test_the_readers_are_pure_and_carry_no_capability():
    """Observation costs nothing at either gate: both content reads are
    `pure` with no capability, exactly like `lexists`/`is_dir` — a read
    registers no inverse and mutates nothing."""
    ir = compile_files([str(_FS_RVL)])
    classes = {e["name"]: (e["class"], tuple(e.get("capabilities") or ()))
               for e in ir["externs"]}
    for name in _READERS:
        assert classes[name] == ("pure", ()), \
            f"{name} changed classification; observation must stay pure"


def test_each_reader_refs_its_own_entry_point_in_the_shipped_host():
    """The ts tier goes through the SAME module the mutations do, by `ref`
    with stdlib origin: no `globalThis`, no relative specifier in the body."""
    ir = compile_files([str(_FS_RVL)])
    refs = {e["name"]: e["refs"]["ts"] for e in ir["externs"]}
    for name, symbol in _READERS.items():
        assert refs[name]["symbol"] == symbol
        assert refs[name]["path"] == "backends/typescript/revl_fs_ts.ts"
        assert refs[name]["root"] == "stdlib"
    source = (_BACKEND_TS / "revl_fs_ts.ts").read_text(encoding="utf-8")
    for symbol in _READERS.values():
        assert f"export function {symbol}(" in source


def test_the_reader_bodies_use_only_listed_read_helpers():
    """The py bodies resolve through the family-1 guard and read through the
    two new listed helpers — the generic scan over every extern is
    tests/test_fs_confinement_families.py; this is the reader-specific half."""
    assert {"read_bytes_confined", "read_text_confined"} <= set(ws.READ_HELPERS)
    text = _FS_RVL.read_text(encoding="utf-8")
    for name, helper in (("read_bytes", "_ws.read_bytes_confined("),
                         ("read_text", "_ws.read_text_confined(")):
        body = text.split(f"pub extern pure fn {name}(")[1].split("= @ts ref")[0]
        assert "target = _ws.resolve_within(path)" in body, name
        assert helper in body, name


# ===========================================================================
# 2. THE ACCEPTANCE, py tier
# ===========================================================================

def test_py_read_text_invalid_byte_is_eencoding_empty_is_ok(workspace, monkeypatch):
    """The acceptance on py: one invalid byte -> the not-UTF-8 error; an empty
    file -> `Ok("")`."""
    answers = {row["input"]: row for row in _py_answers(workspace, monkeypatch)}
    bad = answers["bad.txt"]["read_text"]
    assert bad["kind"] == "Err" and bad["value"]["code"] == "EENCODING", bad
    empty = answers["empty.txt"]["read_text"]
    assert empty == {"kind": "Ok", "value": ""}, empty
    ok = answers["a.txt"]["read_text"]
    assert ok == {"kind": "Ok", "value": "alpha\n"}, ok


def test_py_read_bytes_returns_the_raw_bytes(workspace, monkeypatch):
    answers = {row["input"]: row for row in _py_answers(workspace, monkeypatch)}
    raw = answers["bin.dat"]["read_bytes"]
    assert raw == {"kind": "Ok", "value": list(range(256))}, \
        "read_bytes must return the raw bytes, invalid UTF-8 included"
    empty = answers["empty.txt"]["read_bytes"]
    assert empty == {"kind": "Ok", "value": []}, empty
    # read_bytes on the invalid-UTF-8 file is NOT an error: bytes are bytes.
    bad = answers["bad.txt"]["read_bytes"]
    assert bad == {"kind": "Ok", "value": [0x63, 0x61, 0x66, 0xE9, 0x0A]}, bad


def test_py_distinct_errors_for_missing_unreadable_notfile_outside(
        workspace, monkeypatch, tmp_path):
    monkeypatch.setenv(ws.WORKSPACE_ENV, str(workspace))
    real_root = os.path.realpath(str(workspace))
    mod = _py_module(real_root)
    try:
        def code_of(result):
            assert type(result).__name__ == "Err", result
            return _err_record(result.value)["code"]

        assert code_of(mod.read_text("missing.txt")) == "ENOENT"
        assert code_of(mod.read_bytes("missing.txt")) == "ENOENT"
        assert code_of(mod.read_text("sub")) == "ENOTFILE"
        assert code_of(mod.read_text("..")) == "EOUTSIDE"
        assert code_of(mod.read_text("../outside/secret.txt")) == "EOUTSIDE"
        assert code_of(mod.read_text("link_out")) == "EOUTSIDE"
        assert code_of(mod.read_text("/etc/hosts")) == "EOUTSIDE"

        # not readable: chmod 000 on a regular file (skipped when the runner
        # is root, where the mode bits do not gate the read).
        locked = workspace / "locked.txt"
        locked.write_text("x", encoding="utf-8")
        locked.chmod(0)
        try:
            if os.geteuid() == 0:
                pytest.skip("root can read a mode-000 file")
            assert code_of(mod.read_text("locked.txt")) == "EACCES"
            assert code_of(mod.read_bytes("locked.txt")) == "EACCES"
        finally:
            locked.chmod(0o644)
    finally:
        sys.modules.pop("revl_fs_read_gen", None)


# ===========================================================================
# 3. THE ACCEPTANCE, ts tier, and the cross-tier diff
# ===========================================================================

@_needs_node
def test_ts_read_text_invalid_byte_is_eencoding_empty_is_ok(workspace):
    """The acceptance on ts, through the emitted `ref` thunks: one invalid
    byte -> `EENCODING`; an empty file -> `Ok("")`; raw bytes from
    `read_bytes`."""
    answers = {row["input"]: row for row in _ts_answers(workspace)}
    bad = answers["bad.txt"]["read_text"]
    assert bad["kind"] == "Err" and bad["value"]["code"] == "EENCODING", bad
    empty = answers["empty.txt"]["read_text"]
    assert empty == {"kind": "Ok", "value": ""}, empty
    raw = answers["bin.dat"]["read_bytes"]
    assert raw == {"kind": "Ok", "value": list(range(256))}, \
        "read_bytes must return the raw bytes on ts too"
    missing = answers["missing.txt"]["read_text"]
    assert missing["kind"] == "Err" and missing["value"]["code"] == "ENOENT", missing


def _parity_key(row: dict) -> list:
    """What tier parity is compared on: the `Ok` value verbatim, and for `Err`
    the machine `code` — the human `message` and the `path` spelling of an
    errno-derived refusal (ENOENT/EACCES) are host-spelled by design, so they
    are not identical across tiers, exactly as the confinement refusals'
    message is not."""
    out = [row["input"]]
    for name in _READERS:
        r = row[name]
        out.append((r["kind"], r["value"] if r["kind"] == "Ok"
                    else r["value"]["code"]))
    return out


@_needs_node
def test_py_and_ts_answer_the_read_corpus_identically(workspace, monkeypatch):
    """Tier parity, executed: same workspace, same corpus, same `Ok`/`Err`
    kind, same value, same `FsError.code` on every refusal."""
    py = _py_answers(workspace, monkeypatch)
    ts = _ts_answers(workspace)
    assert [r["input"] for r in ts] == [r["input"] for r in py]
    mismatches = [(p["input"], _parity_key(p), _parity_key(t))
                  for p, t in zip(py, ts) if _parity_key(p) != _parity_key(t)]
    assert not mismatches, "py<->ts read divergence:\n" + "\n".join(
        f"  {c!r}\n    py={json.dumps(p, sort_keys=True)}"
        f"\n    ts={json.dumps(t, sort_keys=True)}"
        for c, p, t in mismatches)


# ===========================================================================
# 4. A CONSUMER can use the readers (and on base this fails: no such extern)
# ===========================================================================

_CONSUMER = """use "stdlib/fs.rvl" { read_text, read_bytes }

pub fn slurp(path: Str) -> Str {
  return match read_text(path) {
    Ok(t) => t,
    Err(e) => "err:" + e.code
  }
}

pub fn slurp_bytes(path: Str) -> Int {
  return match read_bytes(path) {
    Ok(b) => b.length(),
    Err(e) => -1
  }
}
"""


def test_a_consumer_compiles_and_reads_on_py(tmp_path, monkeypatch):
    """End to end on py through a user-origin consumer. On base (no
    read_text/read_bytes in stdlib/fs.rvl) the `use` itself is refused, so
    this test fails there."""
    proj = tmp_path / "consumer"
    proj.mkdir()
    app = proj / "app.rvl"
    app.write_text(_CONSUMER, encoding="utf-8")
    ir = compile_files([str(app)])
    src = backend_emitter("python").emit(ir)
    mod = types.ModuleType("revl_fs_read_consumer_gen")
    sys.modules[mod.__name__] = mod
    root = _build_workspace(tmp_path)
    monkeypatch.setenv(ws.WORKSPACE_ENV, str(root))
    try:
        exec(compile(src, "<fs read consumer artifact>", "exec"), mod.__dict__)
        assert mod.slurp("a.txt") == "alpha\n"
        assert mod.slurp("bad.txt") == "err:EENCODING"
        assert mod.slurp("empty.txt") == ""
        assert mod.slurp("missing.txt") == "err:ENOENT"
        assert mod.slurp_bytes("bin.dat") == 256
    finally:
        sys.modules.pop("revl_fs_read_consumer_gen", None)
