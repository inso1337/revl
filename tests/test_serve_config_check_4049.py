"""`revl serve --config` checks the host table the way `revl run --config` does
(issue #4049).

`revl run` types the table through `composition.configure_rows_from_host`
before a runtime is touched. `revl serve` left that to `Session.load`, so a bad
value surfaced as a traceback out of the boot, or not at all on an interpreter
with no cordis. The refusal tests fail on the base commit; the valid table pins
what stays.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.__main__ import main  # noqa: E402

MODULE = """
service Database { fn url() -> Str  fn pool() -> Int }

component SqliteDatabase provides db: Database {
  config { url: Str, tags: List[Str], pool: Int = 4 }
  provide db {
    fn url() = config.url
    fn pool() = config.pool
  }
}
"""

BOOT = """
service Database { fn url() -> Str }

boot component Env provides db: Database {
  config { url: Str in ["a", "b"] }
  provide db { fn url() = config.url }
}
"""


@pytest.fixture
def boots(monkeypatch):
    """The configs that reached a boot; the serve loops are replaced, so the
    test needs no runtime."""
    from revl.mcp import composed, http_face
    seen = []

    def boot(ir, config=None, **_kwargs):
        seen.append(config)
        return 0

    monkeypatch.setattr(composed, "serve_composition", boot)
    monkeypatch.setattr(http_face, "serve_http", boot)
    return seen


def _file(path: Path, value) -> str:
    path.write_text(json.dumps(value), encoding="utf-8")
    return str(path)


def _main(tmp_path, capsys, argv, config=None, env=None, source=MODULE):
    module = tmp_path / "m.rvl"
    module.write_text(source, encoding="utf-8")
    argv = [*argv, str(module)]
    if config is not None:
        argv += ["--config", _file(tmp_path / "host.json", config)]
    if env is not None:
        argv += ["--env", _file(tmp_path / "env.json", env)]
    code = main(argv)
    return code, capsys.readouterr().err


@pytest.mark.parametrize("transport", ["--mcp", "--http"])
@pytest.mark.parametrize("table, sentence", [
    ({"url": "u", "tags": ["t"], "pool": "big"},
     "config field `pool` of component `SqliteDatabase` is declared `Int` but "
     "the host config supplies `Str`"),
    ({"url": "u", "tags": [1]},
     "config field `tags` of component `SqliteDatabase` is declared "
     "`List[Str]` but the host config supplies `List[Int]`"),
    ({"url": "u", "tags": ["t"], "poool": 4},
     "`poool` is not a config field of `SqliteDatabase`"),
    ({"tags": ["t"], "pool": "big"},
     "config field `pool` of component `SqliteDatabase` is declared `Int`"),
], ids=["type", "nested", "undeclared", "type-before-missing"])
def test_serve_refuses_a_bad_host_table_with_the_sentence_run_prints(
        tmp_path, capsys, boots, transport, table, sentence):
    config = {"SqliteDatabase": table}
    code, err = _main(tmp_path, capsys, ["serve", transport], config)
    assert code == 1
    assert boots == []
    assert sentence in err
    run_code, run_err = _main(tmp_path, capsys, ["run", "--plan"], config)
    assert run_code != 0
    assert run_err.startswith(err)


@pytest.mark.parametrize("transport", ["--mcp", "--http"])
def test_serve_still_boots_a_valid_host_table(tmp_path, capsys, boots,
                                              transport):
    config = {"SqliteDatabase": {"url": "u", "tags": ["t"], "pool": 7}}
    code, err = _main(tmp_path, capsys, ["serve", transport], config)
    assert code == 0, err
    assert boots == [config]


def test_serve_keeps_the_missing_required_config_sentence(tmp_path, capsys,
                                                          boots):
    code, err = _main(tmp_path, capsys, ["serve", "--mcp"],
                      {"SqliteDatabase": {"tags": ["t"]}})
    assert code == 1
    assert boots == []
    assert 'SqliteDatabase is missing required config "url" (Str)' in err


def test_serve_still_holds_a_boot_component_to_its_bound(tmp_path, capsys,
                                                         boots):
    """`in`/`under` exist only on a boot component, whose door is `--env`."""
    code, err = _main(tmp_path, capsys, ["serve", "--mcp"], env={"url": "z"},
                      source=BOOT)
    assert code == 1
    assert boots == []
    assert "the injected value is not one of them" in err
    code, err = _main(tmp_path, capsys, ["serve", "--mcp"], env={"url": "a"},
                      source=BOOT)
    assert code == 0, err
    assert boots == [{"Env": {"url": "a"}}]
