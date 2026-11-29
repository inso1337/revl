"""The function-size ratchet holds (issue #2202, stage 0).

The hot-spot files' largest functions may only shrink; a function not in
`tests/fixtures/function_size_budget.json` may not exceed the limit, and a
ceiling rises only with a `raised` record. The synthetic cases below pin each
rule against a temporary tree, the last test runs it on the repository.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("function_sizes", ROOT / "tools" / "function_sizes.py")
fs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fs)


def _fn(name: str, body_lines: int, indent: str = "") -> str:
    body = "".join(f"{indent}    x{i} = {i}\n" for i in range(body_lines))
    return f"{indent}def {name}():\n{body}"


def _tree(tmp_path: Path, source: str) -> Path:
    (tmp_path / "hot.py").write_text(source)
    return tmp_path


def _budget(**entries) -> dict:
    return {"limit": 10, "files": {"hot.py": entries}}


def _entry(recorded: int, ceiling: int | None = None, raised: list | None = None) -> dict:
    return {"recorded": recorded, "ceiling": recorded if ceiling is None else ceiling,
            "raised": raised or []}


def test_measure_names_methods_nested_and_duplicates():
    src = ("class K:\n" + _fn("m", 2, "    ") + _fn("f", 3) + _fn("f", 1)
           + "def outer():\n" + _fn("inner", 1, "    ") + "    if x and y:\n        pass\n")
    sizes = fs.measure(src)
    assert sizes["K.m"] == (3, 0)
    assert sizes["f"] == (4, 0) and sizes["f#2"] == (2, 0)
    assert sizes["outer.inner"] == (2, 0)
    assert sizes["outer"][1] == 2  # the if and the `and`


def test_at_or_under_ceiling_passes(tmp_path):
    root = _tree(tmp_path, _fn("big", 19) + _fn("small", 5))
    assert fs.check(_budget(big=_entry(20)), root) == []


def test_shrunk_or_removed_function_passes(tmp_path):
    root = _tree(tmp_path, _fn("big", 14))
    assert fs.check(_budget(big=_entry(20), gone=_entry(30)), root) == []


def test_listed_function_growth_fails(tmp_path):
    root = _tree(tmp_path, _fn("big", 20))
    errors = fs.check(_budget(big=_entry(20)), root)
    assert len(errors) == 1 and "big grew to 21 lines, ceiling 20" in errors[0]


def test_new_function_over_limit_fails(tmp_path):
    root = _tree(tmp_path, _fn("big", 19) + _fn("fresh", 11))
    errors = fs.check(_budget(big=_entry(20)), root)
    assert len(errors) == 1 and "fresh is 12 lines, over the 10-line limit" in errors[0]


def test_quiet_raise_fails(tmp_path):
    root = _tree(tmp_path, _fn("big", 24))
    errors = fs.check(_budget(big=_entry(20, ceiling=25)), root)
    assert len(errors) == 1 and "a raise needs a `raised` entry" in errors[0]


def test_recorded_raise_passes(tmp_path):
    root = _tree(tmp_path, _fn("big", 24))
    raised = [{"to": 25, "why": "the new provide arm", "pr": 4000}]
    assert fs.check(_budget(big=_entry(20, ceiling=25, raised=raised)), root) == []


def test_malformed_or_downward_raise_fails(tmp_path):
    root = _tree(tmp_path, _fn("big", 10))
    bad = [{"to": 25, "why": "", "pr": 4000}]
    down = [{"to": 15, "why": "x", "pr": 1}]
    assert fs.check(_budget(big=_entry(20, ceiling=25, raised=bad)), root)
    assert fs.check(_budget(big=_entry(20, ceiling=15, raised=down)), root)


def test_tighten_lowers_and_drops_but_never_raises(tmp_path):
    root = _tree(tmp_path, _fn("a", 14) + _fn("b", 5) + _fn("c", 29))
    budget = fs.tighten(_budget(a=_entry(20), b=_entry(20), c=_entry(20)), root)
    assert budget["files"]["hot.py"] == {"a": _entry(15), "c": _entry(20)}


def test_repository_holds_the_budget():
    budget = fs.load_budget()
    assert budget["limit"] == 150
    assert "src/revl/lower.py" in budget["files"]
    errors = fs.check(budget)
    assert errors == [], "\n".join(errors) + (
        "\nShrink the function, or raise its ceiling with a `raised` record "
        "{to, why, pr} in tests/fixtures/function_size_budget.json.")


def test_budget_file_is_well_formed():
    budget = json.loads((ROOT / "tests" / "fixtures" / "function_size_budget.json").read_text())
    for rel, entries in budget["files"].items():
        assert (ROOT / rel).is_file(), rel
        for fn, entry in entries.items():
            assert set(entry) == {"recorded", "ceiling", "raised"}, (rel, fn)
            assert entry["recorded"] > budget["limit"], (rel, fn)
