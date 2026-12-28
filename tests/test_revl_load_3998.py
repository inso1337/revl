"""`revl.host.load`: the public Python call that loads a composition (issue #3998).

Claims, and the mutation that makes each fail:

* L1  `load(path)` returns a module whose emitted `fn` is callable and
      correct. Mutation: no `revl.host.load`, or return the IR instead.
* L2  a list of files loads as one composition. Mutation: take only path[0].
* L3  a compile error raises the public `revl.RevlError` carrying the
      compiler's message. Mutation: swallow it, or raise a private type.
* L4  `tier="ts"` is refused with a sentence naming the py tier, before any
      compile. Mutation: emit ts source, or return None.
* L5  the public surface does not carry the private emitter: neither `revl`
      nor `revl.host` has an `_emitter`-shaped name, loading does not import
      `revl.test`, and `import revl` does not import `revl.host` (it runs
      emitted code, so it stays off the compile path, issue #1780).
      Mutation: re-export `revl.test._emitter`, build `load` on top of it, or
      import `revl.host` from `revl/__init__.py`.
* L6  `cache_dir` writes the per-file unit and a second load from it gives
      the same result. Mutation: ignore `cache_dir`.
* L7  the call is documented. Mutation: delete the doc page.
* L8  a document the py emitter refuses raises the public `revl.RevlError`
      with the emitter's message, not the backend's private `EmitError`.
      Mutation: let the emitter's own exception escape.
* L9  `name=` replaces only a module an earlier load made: reloading under
      the same name is allowed, a name held by any other module is refused
      and that module stays in place. Mutation: overwrite `sys.modules[name]`
      unconditionally.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import revl
import revl.host
from revl.host import load

REPO = Path(__file__).resolve().parents[1]

ADD = """type Pt = { x: Int, y: Int }
fn add(a: Int, b: Int) -> Int = a + b
fn mk(x: Int) -> Pt = { x: x, y: x + 1 }
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def test_load_returns_module_with_callable_fn(tmp_path):
    mod = load(_write(tmp_path, "add.rvl", ADD))
    assert mod.add(2, 3) == 5
    assert mod.mk(4) == {"x": 4, "y": 5}
    assert sys.modules[mod.__name__] is mod


def test_load_list_of_files_is_one_composition(tmp_path):
    lib = _write(tmp_path, "lib.rvl", "fn twice(n: Int) -> Int = n * 2\n")
    main = _write(tmp_path, "main.rvl",
                  "fn quad(n: Int) -> Int = n * 4\n")
    mod = load([lib, main], name="revl_load_test_pair")
    assert mod.__name__ == "revl_load_test_pair"
    assert (mod.twice(3), mod.quad(3)) == (6, 12)


def test_compile_error_raises_public_revl_error(tmp_path):
    bad = _write(tmp_path, "bad.rvl", 'fn bad() -> Int = "x"\n')
    with pytest.raises(revl.RevlError) as caught:
        load(bad)
    assert type(caught.value).__module__ == "revl.errors"
    assert "expects `Int`, got `Str`" in str(caught.value)


def test_ts_tier_refused_with_sentence(tmp_path):
    missing = tmp_path / "never_read.rvl"  # refused before any compile
    with pytest.raises(ValueError, match="only the py tier yields a module"):
        load(missing, tier="ts")


def test_public_surface_has_no_private_emitter():
    assert load.__module__ == "revl.host"
    for module in (revl, revl.host):
        assert not [n for n in vars(module) if "_emitter" in n], module
    # loading in a fresh interpreter never imports the private test module
    probe = (
        "import sys, revl, tempfile, os\n"
        "assert 'revl.host' not in sys.modules\n"
        "from revl.host import load\n"
        "d = tempfile.mkdtemp()\n"
        "p = os.path.join(d, 'a.rvl')\n"
        "open(p, 'w').write('fn one() -> Int = 1\\n')\n"
        "assert load(p).one() == 1\n"
        "print('revl.test' in sys.modules)\n")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                         text=True, check=True, cwd=REPO)
    assert out.stdout.strip() == "False"


def test_cache_dir_keeps_unit_and_reloads(tmp_path):
    src = _write(tmp_path, "add.rvl", ADD)
    cache = tmp_path / "cache"
    first = load(src, cache_dir=cache)
    entries = sorted(p.name for p in cache.iterdir())
    assert entries and all(e.startswith("parse-") for e in entries)
    second = load(src, cache_dir=cache)
    assert second.add(20, 22) == first.add(20, 22) == 42
    assert sorted(p.name for p in cache.iterdir()) == entries


def test_documented():
    page = (REPO / "docs" / "python-load.md").read_text()
    assert "from revl.host import load" in page
    assert "load(path, tier=\"py\"" in page
    assert "python-load.md" in (REPO / "docs" / "README.md").read_text()


def test_emitter_refusal_raises_public_revl_error(tmp_path):
    # the py emitter reserves `_revl*` names for its scaffolding; the checker
    # accepts this one, so the refusal comes from the emitter
    src = _write(tmp_path, "scaffold.rvl", "fn _revl_x() -> Int = 1\n")
    with pytest.raises(revl.RevlError) as caught:
        load(src)
    assert type(caught.value) is revl.RevlError
    assert "the py emitter refused" in str(caught.value)
    assert "collides with emitter scaffolding" in str(caught.value)


def test_name_replaces_only_an_earlier_load(tmp_path):
    src = _write(tmp_path, "add.rvl", ADD)
    first = load(src, name="revl_load_test_reload")
    second = load(src, name="revl_load_test_reload")
    assert second is not first
    assert sys.modules["revl_load_test_reload"] is second
    import json
    with pytest.raises(ValueError, match="will not replace the module 'json'"):
        load(src, name="json")
    assert sys.modules["json"] is json
    with pytest.raises(ValueError, match="will not replace the module 'sys'"):
        load(src, name="sys")
    assert sys.modules["sys"] is sys
