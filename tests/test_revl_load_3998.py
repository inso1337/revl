"""`revl.load`: the public Python call that loads a composition (issue #3998).

Claims, and the mutation that makes each fail:

* L1  `revl.load(path)` returns a module whose emitted `fn` is callable and
      correct. Mutation: no `revl.load`, or return the IR instead of the module.
* L2  a list of files loads as one composition. Mutation: take only path[0].
* L3  a compile error raises the public `revl.RevlError` carrying the
      compiler's message. Mutation: swallow it, or raise a private type.
* L4  `tier="ts"` is refused with a sentence naming the py tier, before any
      compile. Mutation: emit ts source, or return None.
* L5  the public surface does not carry the private emitter: `revl` has no
      `_emitter`-shaped name, `revl.load` lives outside `revl.test`, and
      loading does not import `revl.test`. Mutation: re-export
      `revl.test._emitter`, or implement `load` on top of it.
* L6  `cache_dir` writes the per-file unit and a second load from it gives
      the same result. Mutation: ignore `cache_dir`.
* L7  the call is documented. Mutation: delete the doc page.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import revl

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
    mod = revl.load(_write(tmp_path, "add.rvl", ADD))
    assert mod.add(2, 3) == 5
    assert mod.mk(4) == {"x": 4, "y": 5}
    assert sys.modules[mod.__name__] is mod


def test_load_list_of_files_is_one_composition(tmp_path):
    lib = _write(tmp_path, "lib.rvl", "fn twice(n: Int) -> Int = n * 2\n")
    main = _write(tmp_path, "main.rvl",
                  "fn quad(n: Int) -> Int = n * 4\n")
    mod = revl.load([lib, main], name="revl_load_test_pair")
    assert mod.__name__ == "revl_load_test_pair"
    assert (mod.twice(3), mod.quad(3)) == (6, 12)


def test_compile_error_raises_public_revl_error(tmp_path):
    bad = _write(tmp_path, "bad.rvl", 'fn bad() -> Int = "x"\n')
    with pytest.raises(revl.RevlError) as caught:
        revl.load(bad)
    assert type(caught.value).__module__ == "revl.errors"
    assert "expects `Int`, got `Str`" in str(caught.value)


def test_ts_tier_refused_with_sentence(tmp_path):
    missing = tmp_path / "never_read.rvl"  # refused before any compile
    with pytest.raises(ValueError, match="only the py tier yields a module"):
        revl.load(missing, tier="ts")


def test_public_surface_has_no_private_emitter():
    assert "load" in revl.__all__
    assert not [n for n in vars(revl) if "emitter" in n.lower()]
    assert revl.load.__module__ == "revl._load"
    loader_names = vars(sys.modules["revl._load"])
    assert "_emitter" not in loader_names
    # loading in a fresh interpreter never imports the private test module
    probe = (
        "import sys, revl, tempfile, os\n"
        "d = tempfile.mkdtemp()\n"
        "p = os.path.join(d, 'a.rvl')\n"
        "open(p, 'w').write('fn one() -> Int = 1\\n')\n"
        "assert revl.load(p).one() == 1\n"
        "print('revl.test' in sys.modules)\n")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                         text=True, check=True, cwd=REPO)
    assert out.stdout.strip() == "False"


def test_cache_dir_keeps_unit_and_reloads(tmp_path):
    src = _write(tmp_path, "add.rvl", ADD)
    cache = tmp_path / "cache"
    first = revl.load(src, cache_dir=cache)
    entries = sorted(p.name for p in cache.iterdir())
    assert entries and all(e.startswith("parse-") for e in entries)
    second = revl.load(src, cache_dir=cache)
    assert second.add(20, 22) == first.add(20, 22) == 42
    assert sorted(p.name for p in cache.iterdir()) == entries


def test_documented():
    page = (REPO / "docs" / "python-load.md").read_text()
    assert "revl.load(path, tier=\"py\"" in page
    assert "python-load.md" in (REPO / "docs" / "README.md").read_text()
