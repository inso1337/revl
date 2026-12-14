"""Issue #3182: a host body replaced under the same extern name, class and
backends is drift.

`diff_backends` compares the backend NAME set, so `@py { return "a" }` becoming
`@py { return "b" }` printed "authority-drift: clean", `revl diff` printed "no
structural change" and the changelog, migrate plan and canary barrier saw no
widening. Each audit extern entry now carries a `body_digests` map and
`audit_diff.diff_bodies` reports a moved digest as `body:<extern>:<backend>`,
which every gated consumer reads.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl.audit_diff import (  # noqa: E402
    audit_report, diff_bodies, evaluate, extern_body_digests,
    widening_from_audits)
from revl.changelog import derive_changelog  # noqa: E402
from revl.composition_diff import diff  # noqa: E402
from revl.mcp.canary import authority_diff, judge_authority  # noqa: E402
from revl.migrate import authority  # noqa: E402

_SRC = """\
extern emission fn engine_run(argv_json: Str) -> Str = @py {{
    return "{py}"
}}{ts}
service Ops {{ emission fn go(u: Str) -> Str }}
component Runner provides ops: Ops {{
  provide ops {{
    fn go(u) {{ return emit engine_run(u) }}
  }}
}}
"""
_TS = ' = @ts {{\n    return "{ts}";\n}}'


def _src(py="a", ts=None):
    return _SRC.format(py=py, ts=_TS.format(ts=ts) if ts is not None else "")


BEFORE = _src("a")
AFTER = _src("b")


def _audit(src):
    return audit_report(compile_source(src))


def test_the_audit_entry_carries_a_digest_per_inline_body():
    entry = _audit(_src("a", "x"))["externs"][0]
    assert sorted(entry["body_digests"]) == ["py", "ts"]
    assert all(len(d) == 64 for d in entry["body_digests"].values())
    assert entry["body_digests"] != _audit(_src("b", "x"))["externs"][0][
        "body_digests"]


def test_json_audit_matches_the_report_entry(tmp_path, capsys):
    path = tmp_path / "a.rvl"
    path.write_text(_src("a", "x"))
    assert main(["audit", str(path), "--json"]) == 0
    cli = json.loads(capsys.readouterr().out)["externs"]
    assert cli == _audit(_src("a", "x"))["externs"]


def test_an_extern_with_no_host_code_has_no_digests():
    assert extern_body_digests({"name": "x"}) == {}
    assert extern_body_digests({"name": "x", "refs": {"py": {}}}) == {}


def test_diff_bodies_reports_a_replaced_body():
    assert diff_bodies(_audit(BEFORE), _audit(AFTER)) == {
        "bodies_replaced": ["body:engine_run:py"]}
    assert diff_bodies(_audit(BEFORE), _audit(BEFORE)) == {
        "bodies_replaced": []}


def test_a_new_backend_is_not_also_a_replaced_body():
    assert diff_bodies(_audit(BEFORE), _audit(_src("a", "x"))) == {
        "bodies_replaced": []}


def test_a_baseline_without_digests_is_not_comparable():
    prev = _audit(BEFORE)
    for ext in prev["externs"]:
        del ext["body_digests"]
    assert diff_bodies(prev, _audit(AFTER)) == {"bodies_replaced": []}


def test_audit_diff_fails_on_a_replaced_body(tmp_path, capsys):
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps(_audit(BEFORE)))
    after = tmp_path / "after.rvl"
    after.write_text(AFTER)
    assert main(["audit", str(after), "--diff", str(prev)]) == 1
    out = capsys.readouterr().out
    assert "body:engine_run:py" in out
    assert "clean" not in out
    assert main(["audit", str(after), "--diff", str(prev),
                 "--accept", "body:engine_run:py"]) == 0


def test_the_gate_and_the_update_path_share_the_bucket():
    result = evaluate(_audit(BEFORE), _audit(AFTER))
    assert result["unacknowledged"] == ["body:engine_run:py"]
    assert widening_from_audits(_audit(BEFORE), _audit(AFTER))[
        "bodiesReplaced"] == ["body:engine_run:py"]


def test_revl_diff_reports_a_replaced_body(tmp_path, capsys):
    before = tmp_path / "before.rvl"
    before.write_text(BEFORE)
    after = tmp_path / "after.rvl"
    after.write_text(AFTER)
    assert main(["diff", str(before), str(after)]) == 0
    out = capsys.readouterr().out
    assert "no structural change" not in out
    assert "`engine_run` replaced its `py` backend body" in out
    assert "~ Runner  (changed)" in out


def test_composition_diff_carries_the_bucket():
    delta = diff(compile_source(BEFORE), compile_source(AFTER))
    assert delta["crossings"]["bodies_replaced"] == ["body:engine_run:py"]
    assert delta["changed"]
    assert delta["components"]["changed"] == ["Runner"]


def test_the_canary_barrier_sees_a_replaced_body():
    result = authority_diff(compile_source(BEFORE), compile_source(AFTER))
    assert "body:engine_run:py" in result["diff"]["capability"]


def test_the_changelog_breaks_on_a_replaced_body():
    doc = derive_changelog(compile_source(BEFORE), compile_source(AFTER),
                           no_semver=True)
    facts = [ln["fact"] for ln in doc["breaking"]]
    assert "body.replaced:engine_run:py" in facts


def test_a_whitespace_only_edit_is_a_replaced_body():
    assert diff_bodies(_audit(BEFORE), _audit(BEFORE.replace(
        'return "a"', 'return  "a"')))["bodies_replaced"] == [
            "body:engine_run:py"]


def test_the_migrate_plan_widens_on_a_replaced_body():
    result = authority(compile_source(BEFORE), compile_source(AFTER))
    assert result["widened"] == ["body:engine_run:py"]
    assert authority(compile_source(BEFORE), compile_source(BEFORE))[
        "widened"] == []


def test_the_canary_judge_refuses_a_replaced_body():
    verdict = judge_authority(compile_source(BEFORE), compile_source(AFTER))
    assert verdict["widened"] is True
    assert judge_authority(compile_source(BEFORE),
                           compile_source(BEFORE))["widened"] is False


def test_the_changelog_lede_and_level_for_a_replaced_body():
    doc = derive_changelog(compile_source(BEFORE), compile_source(AFTER),
                           no_semver=True)
    line = next(ln for ln in doc["breaking"]
                if ln["fact"] == "body.replaced:engine_run:py")
    assert line["lede"] is True


# ------------------------------------------------------------ host-module refs

_INLINE = 'extern pure fn engine(x: Str) -> Str = @py { return x }\n'
_REF = ('extern pure fn engine(x: Str) -> Str\n'
        '    = @py ref do_engine from "host/engine.py"\n')


def _ref_audit(tmp_path, source, host_text="def do_engine(x):\n    return x\n"):
    host = tmp_path / "host" / "engine.py"
    host.parent.mkdir(parents=True, exist_ok=True)
    host.write_text(host_text, encoding="utf-8")
    path = tmp_path / "m.rvl"
    path.write_text(source, encoding="utf-8")
    return audit_report(compile_files([str(path)]))


def test_a_ref_pin_is_digested_and_a_moved_pin_is_a_replaced_body(tmp_path):
    before = _ref_audit(tmp_path, _REF)
    assert list(before["externs"][0]["body_digests"]) == ["py"]
    assert diff_bodies(before, _ref_audit(tmp_path, _REF)) == {
        "bodies_replaced": []}
    moved = _ref_audit(tmp_path, _REF,
                       "def do_engine(x):\n    return x + x\n")
    assert diff_bodies(before, moved) == {
        "bodies_replaced": ["body:engine:py"]}


def test_swapping_an_inline_body_for_a_ref_is_a_replaced_body(tmp_path):
    inline = _ref_audit(tmp_path, _INLINE)
    ref = _ref_audit(tmp_path, _REF)
    assert inline["externs"][0]["backends"] == ref["externs"][0]["backends"]
    assert diff_bodies(inline, ref) == {"bodies_replaced": ["body:engine:py"]}
    assert diff_bodies(ref, inline) == {"bodies_replaced": ["body:engine:py"]}
    assert evaluate(inline, ref)["widened"] is True


def test_a_baseline_digest_missing_from_the_new_entry_is_replaced():
    prev = {"externs": [{"name": "x", "backends": ["py"],
                         "body_digests": {"py": "a" * 64}}]}
    new = {"externs": [{"name": "x", "backends": ["py"]}]}
    assert diff_bodies(prev, new) == {"bodies_replaced": ["body:x:py"]}
    gone = {"externs": [{"name": "x", "backends": []}]}
    assert diff_bodies(prev, gone) == {"bodies_replaced": []}
