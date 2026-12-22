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


# The stage-0 snapshot of main (`--snapshot`, base f20de88c4). `recorded` may
# never change; a ceiling moves only through the entry's `raised` history.
FROZEN = {
    "src/revl/lower.py": {
        "_lower_provide": 1019,
        "_check_and_lower": 829,
        "_lower_externs": 762,
        "_lower_component": 745,
        "_lower_component_pure_expr_node": 737,
        "_lower_pure_expr_node": 468,
        "_lower_component._dispatch_action": 310,
        "_link": 288,
        "_walk_inverse_emissions": 259,
        "Env.__init__": 252,
        "_refuse_effect_position_bound_externs_in_fn_body": 215,
        "_check_spawn_attenuation": 209,
        "_lower_pure_stmt": 204,
        "_check_cache_declarations": 195,
        "_lower_subscribe_step": 187,
        "_check_kernel_boundary": 169,
        "_lower_fns": 162,
        "_method_route_ir": 153,
    },
    "backends/python/emit.py": {
        "emit": 591,
        "_ComponentEmitter._expr": 462,
        "_expr": 236,
        "_emit_externs": 188,
        "_render_builtin": 173,
        "_ComponentEmitter._method_step": 171,
        "_ComponentEmitter._body_step": 160,
        "_ComponentEmitter.__init__": 158,
    },
    "backends/rust/emit.py": {
        "_render_expr": 646,
        "_emit_host_stubs": 393,
        "_emit_step": 372,
        "_revl_record_preamble": 253,
        "_emit_bridge": 216,
        "_method_body_lines": 207,
        "_emit_component_new": 205,
        "_revl_teardown_preamble": 199,
        "_revl_timer_preamble": 177,
        "_v3_builtin": 172,
        "_emit_v3_lifecycle_tests": 171,
        "_V3Ctx.__init__": 154,
    },
    "src/revl/parser.py": {
        "Parser.stmt": 371,
        "Parser.extern_decl": 315,
        "Parser._parse_program": 242,
        "Parser.service": 222,
        "Parser.effect_form": 190,
        "Parser._primary": 189,
        "Parser.remote_row_decl": 187,
    },
    "src/revl/__main__.py": {
        "_dispatch": 264,
    },
    # Stage 3 moved `_run_audit` out of `__main__.py` unchanged: the frozen
    # value follows the function, so the move does not reset its history.
    "src/revl/cli/audit.py": {
        "_run_audit": 502,
    },
    "backends/typescript/emit.py": {
        "_expr": 596,
        "_component_step": 253,
        "_component": 219,
        "_ts_builtin": 174,
        "_emit_ts_lifecycle_tests": 165,
        "_method_body": 158,
    },
    "backends/go/emit.py": {
        "_emit_v3_combined": 406,
        "_go_v3_expr": 389,
        "_emit": 356,
        "_emit_component_step": 351,
        "_expr": 340,
        "_emit_stc_lifecycle_tests": 234,
        "_emit_v3_go": 215,
        "_emit_component": 193,
        "_emit_method_body": 183,
        "_emit_go_bridge": 180,
        "_go_v3_builtin": 173,
        "_go_v3_stmt": 152,
    },
    "backends/java/emit.py": {
        "_expr": 377,
        "_pin_record_targets": 269,
        "_emit_revl_frame_runtime": 269,
        "_emit_component_modern": 267,
        "_stdlib_helper_source": 197,
        "_emit_component": 166,
        "_method_body_lines": 161,
    },
    "src/revl/mcp/session.py": {
        "Session.__init__": 459,
        "Session._mint_grant": 317,
        "Session._wire_turn": 264,
        "Session._boot": 172,
    },
    "src/revl/cli/parser.py": {
        "build_parser": 3097,
    },
    "src/revl/placement.py": {
        "run_placement": 1870,
        "run_placement.do_swap": 353,
    },
}


def _fn(name: str, body_lines: int, indent: str = "") -> str:
    body = "".join(f"{indent}    x{i} = {i}\n" for i in range(body_lines))
    return f"{indent}def {name}():\n{body}"


def _tree(tmp_path: Path, source: str) -> Path:
    (tmp_path / "hot.py").write_text(source, encoding="utf-8")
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


def test_shrunk_function_passes(tmp_path):
    root = _tree(tmp_path, _fn("big", 14))
    assert fs.check(_budget(big=_entry(20)), root) == []


def test_removed_function_fails_until_tightened(tmp_path):
    root = _tree(tmp_path, _fn("big", 14))
    budget = _budget(big=_entry(20), gone=_entry(30))
    errors = fs.check(budget, root)
    assert len(errors) == 1 and "gone no longer exists" in errors[0] and "--tighten" in errors[0]
    assert fs.check(fs.tighten(budget, root), root) == []


def test_missing_recorded_is_an_error_not_a_crash(tmp_path):
    root = _tree(tmp_path, _fn("big", 14))
    errors = fs.check(_budget(big={"ceiling": 20, "raised": []}), root)
    assert any("needs an int `recorded`" in e for e in errors)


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
    budget = fs.tighten(_budget(a=_entry(20), b=_entry(20), c=_entry(20), d=_entry(20)), root)
    lowered = {"recorded": 20, "ceiling": 15, "raised": [{"to": 15, "tightened": True}]}
    assert budget["files"]["hot.py"] == {"a": lowered, "c": _entry(20)}
    assert fs.check(budget, root) == [
        "hot.py::c grew to 30 lines, ceiling 20"]


def test_quiet_raise_after_tighten_fails(tmp_path):
    root = _tree(tmp_path, _fn("a", 18))
    entry = {"recorded": 20, "ceiling": 20, "raised": [{"to": 15, "tightened": True}]}
    errors = fs.check(_budget(a=entry), root)
    assert len(errors) == 1 and "the history says 15" in errors[0]


def test_hand_added_entry_over_limit_fails():
    budget = _budget(_newfn=_entry(400))
    errors = fs.frozen_errors(budget, {"hot.py": {}})
    assert len(errors) == 1 and "a new entry needs recorded 10" in errors[0]


def test_new_entry_with_limit_and_raise_passes(tmp_path):
    root = _tree(tmp_path, _fn("fresh", 30))
    raised = [{"to": 40, "why": "a new subcommand table", "pr": 4001}]
    budget = _budget(fresh=_entry(10, ceiling=40, raised=raised))
    assert fs.frozen_errors(budget, {"hot.py": {}}) == []
    assert fs.check(budget, root) == []


def test_raising_recorded_and_ceiling_together_fails():
    budget = _budget(big=_entry(25))
    errors = fs.frozen_errors(budget, {"hot.py": {"big": 20}})
    assert len(errors) == 1 and "recorded 25, frozen at 20" in errors[0]


def test_repository_holds_the_budget():
    budget = fs.load_budget()
    assert budget["limit"] == 150
    assert "src/revl/lower.py" in budget["files"]
    errors = fs.check(budget)
    assert errors == [], "\n".join(errors) + (
        "\nShrink the function, or raise its ceiling with a `raised` record "
        "{to, why, pr} in tests/fixtures/function_size_budget.json.")


def test_frozen_entry_dropped_from_budget_fails_until_unfrozen():
    frozen = {"hot.py": {"big": 20}}
    errors = fs.frozen_errors(_budget(), frozen)
    assert len(errors) == 1 and "big left the budget; delete its FROZEN line" in errors[0]
    assert fs.frozen_errors(_budget(), {"hot.py": {}}) == []


def test_re_added_entry_after_drop_counts_as_new():
    # `--tighten` dropped `big` and its FROZEN line went; a hand re-add with
    # the old recorded value is a new entry and needs the limit plus a raise.
    errors = fs.frozen_errors(_budget(big=_entry(20)), {"hot.py": {}})
    assert len(errors) == 1 and "a new entry needs recorded 10" in errors[0]


def test_recorded_values_are_frozen_at_stage_0():
    assert fs.frozen_errors(fs.load_budget(), FROZEN) == []


def test_budget_file_is_well_formed():
    budget = json.loads((ROOT / "tests" / "fixtures" / "function_size_budget.json").read_text(encoding="utf-8"))
    for rel, entries in budget["files"].items():
        assert (ROOT / rel).is_file(), rel
        for fn, entry in entries.items():
            assert set(entry) == {"recorded", "ceiling", "raised"}, (rel, fn)
            assert entry["recorded"] >= budget["limit"], (rel, fn)
