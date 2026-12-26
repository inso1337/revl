"""Issue #4394 (PERF-45): a placement boot pays one compile, not N.

Every py process of a placement used to compile the whole composition from
`spec["files"]` at boot, so an N-process placement performed N identical
full-composition compiles. The conductor now seeds the whole-compile cache
(`revl.compile_cache`) with its plan-time compile, and each child boots
through `compile_cached`, serving its running manifest from that entry: the
entry is content-keyed and every read it records is re-hashed before it is
served, so a hit is the IR a cold compile gives, and a miss (cache off,
changed sources, a sandboxed boot whose mounts read differently) compiles
cold exactly as before.

The unit tests hold `compile_cached`/`note_compile` to the cache contract; the
last test boots a real two-process placement and counts, across the process
boundary, how many times a child actually compiled.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_cache  # noqa: E402
from revl import compiler as _compiler  # noqa: E402
from revl import placement  # noqa: E402
from revl.errors import RevlError  # noqa: E402

LEAF = 'pub fn double(n: Int) -> Int {\n  return n * 2\n}\n'
MID = ('use "./leaf.rvl" { double }\n\n'
       'pub fn quad(n: Int) -> Int {\n  return double(double(n))\n}\n')
MAIN = ('use "./mid.rvl" { quad }\n\n'
        'test "quad two" {\n  assert quad(2) == 8\n}\n')

def _flags() -> dict:
    """The placement-boot flags key, resolved inside each test so this
    module still IMPORTS on the base commit (where the key does not exist)
    and the boot test there fails on its assertion, not on a collection
    error."""
    return compile_cache.PLACEMENT_BOOT_FLAGS


def _type_exact(a, b, path: str = "") -> str | None:
    """None when `a` and `b` are equal node for node WITH the same types, so
    a served (JSON round-tripped) IR cannot drift from a cold one (a tuple
    coming back as a list, a key changing type)."""
    if type(a) is not type(b):
        return f"{path}: {type(a).__name__} != {type(b).__name__}"
    if isinstance(a, dict):
        if set(a) != set(b):
            return f"{path}: keys differ: {set(a) ^ set(b)}"
        for key in a:
            problem = _type_exact(a[key], b[key], f"{path}.{key}")
            if problem:
                return problem
    elif isinstance(a, (list, tuple)):
        if len(a) != len(b):
            return f"{path}: length differs"
        for index, (x, y) in enumerate(zip(a, b)):
            problem = _type_exact(x, y, f"{path}[{index}]")
            if problem:
                return problem
    elif a != b:
        return f"{path}: {a!r} != {b!r}"
    return None


def _entries(cache: Path) -> list[Path]:
    directory = cache / "compile"
    if not directory.is_dir():
        return []
    return sorted(directory.glob("compile-*.json"))


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A main -> mid -> leaf group in its own directory, with the cache
    rooted in a per-test directory and every compile counted."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "leaf.rvl").write_text(LEAF, encoding="utf-8")
    (src / "mid.rvl").write_text(MID, encoding="utf-8")
    (src / "main.rvl").write_text(MAIN, encoding="utf-8")
    cache = tmp_path / "cache"
    monkeypatch.setenv("REVL_CACHE_DIR", str(cache))
    monkeypatch.delenv("REVL_COMPILE_CACHE", raising=False)
    monkeypatch.chdir(src)
    calls = {"compile": 0}
    real_compile = _compiler.compile_files

    def counting_compile(*args, **kwargs):
        calls["compile"] += 1
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(_compiler, "compile_files", counting_compile)
    return src, cache, calls


def test_the_conductor_store_serves_the_next_compile(project):
    """The conductor's shape: one cold compile (with its report), stored;
    the next compile over the same roots is served and compiles nothing."""
    src, cache, calls = project
    files = ["main.rvl"]
    report: dict = {}
    ir = _compiler.compile_files(files, report=report)
    assert calls["compile"] == 1
    compile_cache.note_compile(
        compile_cache.compile_key(files, _flags()), ir, report)
    assert len(_entries(cache)) == 1

    served = compile_cache.compile_cached(files, _flags())
    assert calls["compile"] == 1, "a served boot must not compile"
    assert _type_exact(served, ir) is None
    assert json.dumps(served, sort_keys=True) == json.dumps(ir, sort_keys=True)


def test_a_miss_compiles_once_and_then_serves(project):
    src, cache, calls = project
    files = ["main.rvl"]
    first = compile_cache.compile_cached(files, _flags())
    assert calls["compile"] == 1
    assert len(_entries(cache)) == 1
    second = compile_cache.compile_cached(files, _flags())
    assert calls["compile"] == 1, "the second call over unchanged sources is served"
    assert _type_exact(first, second) is None


def test_a_changed_used_file_is_a_miss(project):
    src, cache, calls = project
    files = ["main.rvl"]
    compile_cache.compile_cached(files, _flags())
    assert calls["compile"] == 1
    (src / "leaf.rvl").write_text(
        'pub fn double(n: Int) -> Int {\n  return n * 3\n}\n', encoding="utf-8")
    compile_cache.compile_cached(files, _flags())
    assert calls["compile"] == 2, "a changed read is a miss, never a stale hit"


def test_the_cache_off_compiles_cold_and_writes_nothing(project, monkeypatch):
    src, cache, calls = project
    monkeypatch.setenv("REVL_COMPILE_CACHE", "off")
    files = ["main.rvl"]
    compile_cache.compile_cached(files, _flags())
    compile_cache.compile_cached(files, _flags())
    assert calls["compile"] == 2
    assert _entries(cache) == []


def test_a_refusal_is_never_stored(project):
    src, cache, calls = project
    (src / "main.rvl").write_text("component Main {\n", encoding="utf-8")
    with pytest.raises(RevlError):
        compile_cache.compile_cached(["main.rvl"], _flags())
    assert _entries(cache) == []


def test_a_none_key_stores_nothing(project):
    """`note_compile` with a None key (the cache off, or an unreadable named
    file) is a no-op, so a conductor whose cache is off boots as before."""
    src, cache, calls = project
    report: dict = {}
    ir = _compiler.compile_files(["main.rvl"], report=report)
    compile_cache.note_compile(None, ir, report)
    assert _entries(cache) == []


# ---------------------------------------------------------------------------
# the real two-process boot, with compiles counted across the process boundary
# ---------------------------------------------------------------------------

APP = """\
service Cache { fn get(key: Str) -> Str }

component MemCache provides cache: Cache {
  provide cache { fn get(key) = "v:" + key }
}

component Consumer requires cache: Cache {}
"""

TOML = """\
[processes.provider]
components = ["MemCache"]

[processes.consumer]
components = ["Consumer"]
"""

# Written to a directory on the child's PYTHONPATH: every python child the
# conductor spawns imports it at startup (site imports `sitecustomize`) and
# wraps `revl.compiler.compile_files` with a counter that appends the CALLER's
# name to the file `REVL_TEST_COMPILE_COUNTER` names. The wrap is test-only:
# nothing in src reads that variable. The caller is what tells the boot
# compile (`run` on the old code, `compile_cached` on a miss now) apart from
# the boot-wiring re-admission (`seam_readmission`), which recompiles against
# the running manifest by design and is not this issue's compile.
SITE_CUSTOMIZE = '''\
import os
import sys
import traceback

_counter = os.environ.get("REVL_TEST_COMPILE_COUNTER")
if _counter:
    try:
        from revl import compiler as _compiler
        _real = _compiler.compile_files

        def _counting(*args, **kwargs):
            caller = traceback.extract_stack(limit=3)[-2].name
            with open(_counter, "a", encoding="utf-8") as _handle:
                _handle.write("compile " + caller + "\\n")
            return _real(*args, **kwargs)

        _compiler.compile_files = _counting
    except Exception:
        pass
'''

#: The callers a BOOT compile can hide behind: `run` directly (the pre-fix
#: code) or `compile_cached` (a miss now). `seam_readmission` is the
#: boot-wiring re-admission, a different compile this issue does not touch.
BOOT_CALLERS = frozenset({"run", "compile_cached"})


def _compile_lines(counter: Path, callers=None) -> list[str]:
    if not counter.exists():
        return []
    lines = [line for line in counter.read_text(encoding="utf-8").splitlines()
             if line.startswith("compile ")]
    if callers is not None:
        lines = [line for line in lines if line.split()[1] in callers]
    return lines


def test_a_two_process_boot_compiles_once(tmp_path, monkeypatch, capsys):
    """Boot a real provider/consumer placement over a live seam. The
    conductor compiles once at plan time and stores the entry; NEITHER child
    may pay the boot compile — both serve their running manifest from it.
    (The consumer still runs its `seam_readmission` re-admission compile,
    which is item 337's gate, not this issue's compile.) The positive control
    re-boots with the cache off, where both children must compile through
    `compile_cached`, proving the counter was actually watching. The cache,
    the hooks and the counter live OUTSIDE the composition's directory: an
    entry records the listing digest of every directory its reads came from,
    so a cache dir inside that directory would invalidate its own entry."""
    if not placement._cordis_py_installed():
        pytest.skip("cordis-py runtime not installed (sh backends/python/setup.sh)")
    proj = tmp_path / "proj"
    proj.mkdir()
    app = proj / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    toml = proj / "app.toml"
    toml.write_text(TOML, encoding="utf-8")
    cache = tmp_path / "cache"
    counter = tmp_path / "compiles.txt"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "sitecustomize.py").write_text(SITE_CUSTOMIZE, encoding="utf-8")

    monkeypatch.setenv("REVL_CACHE_DIR", str(cache))
    monkeypatch.delenv("REVL_COMPILE_CACHE", raising=False)
    monkeypatch.setenv("REVL_TEST_COMPILE_COUNTER", str(counter))
    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(hooks), *inherited]))

    rc = placement.run_placement([str(app)], str(toml), once=True)
    assert rc == 0, capsys.readouterr().err
    assert _compile_lines(counter, BOOT_CALLERS) == [], (
        "no child may pay the boot compile: both serve the conductor's entry")
    assert len(_entries(cache)) == 1, "exactly the conductor's entry is stored"

    # positive control: the same boot with the cache off compiles cold in
    # every child through `compile_cached`, so the zero above is the cache
    # working, not a counter that never ran.
    counter.write_text("", encoding="utf-8")
    monkeypatch.setenv("REVL_COMPILE_CACHE", "off")
    rc = placement.run_placement([str(app)], str(toml), once=True)
    assert rc == 0, capsys.readouterr().err
    assert len(_compile_lines(counter, {"compile_cached"})) == 2, (
        "both children compile cold through the cached door")
