"""Issue #4449 (PERF-92): the compiled-IR disk cache must survive -p no:cacheprovider.

tests/conftest.py used to call `_compiled_ir.configure(None)` when the cache
provider was off, so every lane running `-p no:cacheprovider` (pre_merge.sh,
the minimal CI job) re-paid the ~6 s self-host compiles each session and could
not share them across xdist workers. `pytest_configure` now falls back to the
rootdir's `.pytest_cache/revl-compiled-ir`, created directly, when the provider
is absent — the same directory the provider would have used.

The provider-on path is pinned by tests/test_compiled_ir_cache_2192.py; this
file pins the provider-off path by driving `pytest_configure` with a config
whose cache is None. The warm-start benefit itself is covered by
`test_the_disk_copy_is_reused_by_a_new_process` in that file.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _compiled_ir  # noqa: E402


class _ProviderOffConfig:
    """The Config surface `pytest_configure` reads, with no cache provider."""

    cache = None

    def __init__(self, rootpath: Path):
        self.rootpath = rootpath

    def addinivalue_line(self, *args) -> None:
        pass


def test_provider_off_still_configures_a_disk_cache(tmp_path, monkeypatch):
    import conftest

    monkeypatch.setattr(_compiled_ir, "_cache_dir", None)
    conftest.pytest_configure(_ProviderOffConfig(tmp_path))
    expected = tmp_path / ".pytest_cache" / "revl-compiled-ir"
    assert _compiled_ir._cache_dir == expected
    assert expected.is_dir()
