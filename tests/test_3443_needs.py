"""Issue #3443 slice 1: a host body declares the packages it needs.

`needs { py: [...], ts: [...] }` after the return type and `reaches` names each
package a host body imports: a bare string is the import name, a record
`{ module, dist, spec }` adds the distribution a version is read from and a
range checked only when written. `revl doctor FILES...` resolves every declared
package as a check row, so a missing one is found before a run instead of at
the first call. A py `spec` without `dist` can never be checked and is refused
at compile time (NEEDS_UNMET).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from revl import compile_source
from revl import doctor
from revl.diagnostics import OTHER_CODES
from revl.errors import RevlError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_doctor import FakeProber  # noqa: E402


def _extern(needs: str) -> str:
    return ("extern pure fn transcribe(path: Str) -> Str\n"
            "  reaches [fs.read]\n"
            f"  needs {needs}\n"
            "  = @py { return path }\n"
            "  = @ts { return path; }\n")


def _needs(source: str) -> dict:
    return compile_source(source)["externs"][0]["needs"]


def _doctor_json(tmp_path: Path, source: str) -> dict:
    app = tmp_path / "app.rvl"
    app.write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "doctor", str(app), "--json", "--no-smoke"],
        capture_output=True, text=True, cwd=tmp_path, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _need_rows(report: dict) -> list[dict]:
    return [c for c in report["checks"] if c["name"].startswith("needs ")]


def test_needs_lowers_to_the_ir():
    needs = _needs(_extern(
        '{ py: [{ module: "faster_whisper", dist: "faster-whisper", spec: ">= 1.0" },'
        ' "numpy"], ts: [{ module: "whisper-node", spec: "^1" }] }'))
    assert needs == {
        "py": [{"module": "faster_whisper", "dist": "faster-whisper", "spec": ">= 1.0"},
               {"module": "numpy", "dist": None, "spec": None}],
        "ts": [{"module": "whisper-node", "dist": None, "spec": "^1"}],
    }


def test_an_omitted_clause_writes_no_key():
    ir = compile_source("extern pure fn f(n: Int) -> Int = @py { return n }\n")
    assert "needs" not in ir["externs"][0]


def test_a_py_spec_without_dist_is_refused_at_compile_time():
    with pytest.raises(RevlError) as info:
        compile_source(_extern('{ py: [{ module: "faster_whisper", spec: ">= 1.0" }] }'))
    err = info.value
    assert err.code == "NEEDS_UNMET"
    assert "transcribe" in err.plain and "faster_whisper" in err.plain
    assert "NEEDS_UNMET" in OTHER_CODES


@pytest.mark.parametrize("needs, fragment", [
    ('{ go: ["x"] }', "tier `go`"),
    ('{ py: ["a"], py: ["b"] }', "twice"),
    ('{ py: [{ dist: "d" }] }', "without `module`"),
    ('{ py: [{ module: "m", version: "1" }] }', "`version`"),
])
def test_malformed_clauses_are_parse_errors(needs, fragment):
    with pytest.raises(RevlError) as info:
        compile_source(_extern(needs))
    assert fragment in str(info.value)


def test_doctor_reports_a_missing_module_naming_the_extern(tmp_path):
    rows = _need_rows(_doctor_json(tmp_path, _extern('{ py: ["no_such_module_3443"] }')))
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "missing"
    assert "no_such_module_3443" in row["detail"] and "`transcribe`" in row["detail"]
    assert "not installed" in row["detail"]


def test_doctor_accepts_a_present_module_without_version(tmp_path):
    rows = _need_rows(_doctor_json(tmp_path, _extern('{ py: ["json"] }')))
    assert [r["status"] for r in rows] == ["ok"]


def test_doctor_checks_a_version_against_the_distribution(tmp_path):
    ok = _need_rows(_doctor_json(tmp_path, _extern(
        '{ py: [{ module: "pytest", dist: "pytest", spec: ">= 1" }] }')))
    assert [r["status"] for r in ok] == ["ok"]
    bad = _need_rows(_doctor_json(tmp_path, _extern(
        '{ py: [{ module: "pytest", dist: "pytest", spec: ">= 999" }] }')))
    assert [r["status"] for r in bad] == ["missing"]
    assert f"found {pytest.__version__}" in bad[0]["detail"]


def test_doctor_without_files_adds_no_needs_rows():
    report = doctor.diagnose(FakeProber())
    assert not [c for c in report.checks if c.name.startswith("needs ")]


def test_ts_needs_read_the_nearest_package_json(tmp_path):
    ir = {"externs": [{"name": "t", "needs": {"ts": [
        {"module": "whisper-node", "dist": None, "spec": "^1"},
        {"module": "absent-pkg", "dist": None, "spec": None}]}}]}
    sub = tmp_path / "src"
    pj = tmp_path / "node_modules" / "whisper-node" / "package.json"
    prober = FakeProber(texts={pj: json.dumps({"version": "1.4.2"})})
    rows = doctor.check_needs(prober, ir, {"ts"}, sub)
    assert [(r.status, r.version) for r in rows] == [(doctor.OK, "1.4.2"),
                                                     (doctor.MISSING, None)]
    prober = FakeProber(texts={pj: json.dumps({"version": "2.0.0"})})
    rows = doctor.check_needs(prober, ir, {"ts"}, sub)
    assert rows[0].status is doctor.MISSING and "found 2.0.0" in rows[0].detail


def test_an_unavailable_tier_is_a_warn_not_silence():
    ir = {"externs": [{"name": "t", "needs": {"ts": [
        {"module": "x", "dist": None, "spec": None}]}}]}
    rows = doctor.check_needs(FakeProber(), ir, {"py"}, Path("."))
    assert [r.status for r in rows] == [doctor.WARN]


@pytest.mark.parametrize("version, spec, expected", [
    ("1.2.0", ">= 1.0", True), ("0.9", ">= 1.0", False),
    ("1.5.0", "^1", True), ("2.0.0", "^1", False),
    ("0.2.5", "^0.2.1", True), ("0.3.0", "^0.2.1", False),
    ("1.4.9", "~=1.4.5", True), ("1.5.0", "~=1.4.5", False),
    ("1.2.9", "~1.2.3", True), ("1.3.0", "~1.2.3", False),
    ("3.1", ">=1, <2 || >= 3", True), ("8.3.4", ">=7.0,!=8.3.4", False),
    ("1.0", "nonsense", None),
    # wildcards and partial versions are prefix ranges, on both tiers
    ("1.4.5", "== 1.4.*", True), ("1.5.0", "== 1.4.*", False),
    ("1.4.5", "!= 1.4.*", False),
    ("1.5.0", "1.x", True), ("2.0.0", "1.x", False),
    ("1.5.0", "1", True), ("2.0.0", "1", False),
    ("1.2.7", "1.2", True), ("1.3.0", "1.2", False),
    ("1.2.0", "1.2.0", True), ("1.2.1", "1.2.0", False),
    ("1.2.0", "==1.2", True), ("1.2.7", "==1.2", False),
    ("1.9.0", "<=1.x", True), ("2.0.0", "<=1.x", False),
    ("2.0.0", ">1.x", True), ("1.9.0", ">1.x", False),
    ("0.5.0", "^0.x", True), ("1.0.0", "^0.x", False),
    ("1.0.0", "~1.x", True), ("2.0.0", "~1.x", False),
    ("3.0.0", "*", True), ("3.0.0", "x", True),
    # py: an installed pre-release is compared like any release (PEP 440)
    ("1.2.0rc1", ">= 1.0", True), ("1.2.0rc1", ">= 1.2.0rc1", True),
    ("2.0rc1", ">= 1.0", True), ("2.0rc1", "> 1.4", True), ("2.0rc1", "!= 1.2", True),
    ("2.0.dev3", ">= 1.0", True), ("2.0.dev3", "> 1.4", True), ("2.0.dev3", "!= 1.2", True),
    ("2.5.0.dev20240901", ">= 1.0", True), ("2.5.0.dev20240901", "> 1.4", True),
    ("2.5.0.dev20240901", "!= 1.2", True),
    ("1.2.0+local", ">= 1", True), ("1.2.0.post1", ">= 1.2", True),
    # exact equality compares the suffix too
    ("1.4.5.post1", "==1.4.5", False), ("1.4.5", "==1.4.5", True),
    ("1.4.5+local", "==1.4.5", True), ("1.4.5.post1", "!=1.4.5", True),
])
def test_version_satisfies(version, spec, expected):
    assert doctor.version_satisfies(version, spec) is expected


@pytest.mark.parametrize("version, spec, expected", [
    # ts (npm semver): a pre-release satisfies a range only when it names one
    ("1.2.0-beta.1", "^1", False), ("1.2.0-beta.1", ">= 1.0", False),
    ("1.2.0-beta.1", ">= 1.2.0-beta.0", True), ("1.5.0", "^1", True),
])
def test_version_satisfies_on_ts(version, spec, expected):
    assert doctor.version_satisfies(version, spec, "ts") is expected


def test_selfhost_lowers_needs_like_the_reference():
    """D4: the self-host producer carries the same `needs` key."""
    from test_selfhost_lower_ir import _exec_emitted  # noqa: PLC0415
    lower_to_ir = _exec_emitted()["lower_to_ir"]
    source = (_extern('{ py: [{ module: "faster_whisper", dist: "faster-whisper",'
                      ' spec: ">= 1.0" }, "numpy"], ts: [{ module: "w", spec: "^1" }] }')
              + "extern pure fn plain(n: Int) -> Int\n= @py { return n }\n")
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert "externs" in native, "the externs section was dropped"
    assert native["externs"] == reference["externs"]


def test_audit_lists_needs_per_extern():
    from revl.audit_diff import audit_report  # noqa: PLC0415
    ir = compile_source(_extern('{ py: [{ module: "a", dist: "a-dist", spec: ">= 1" }, "b"] }'))
    entry = audit_report(ir)["externs"][0]
    assert entry["needs"] == ir["externs"][0]["needs"]


# ------------------------------------------------ the preflight before boot

def _app(needs: str) -> str:
    return ("pub extern pure fn one() -> Int\n"
            f"  needs {needs}\n"
            "  = @py { return 1 }\n"
            "service Run { fn once() -> Int }\n"
            "component R provides run: Run {\n"
            "  provide run {\n"
            "    fn once() = one()\n"
            "  }\n"
            "}\n")


def _revl(tmp_path: Path, source: str, *argv: str) -> subprocess.CompletedProcess:
    app = tmp_path / "app.rvl"
    app.write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "revl", *argv, str(app)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        cwd=tmp_path, timeout=120, check=False)


_HAS_CORDIS = importlib.util.find_spec("cordis") is not None


def _passed_the_preflight(proc: subprocess.CompletedProcess) -> None:
    """The needs preflight let the run through: no refusal on stderr, and the
    run reached the boot (with cordis, the load banner; without it, the boot
    stage's own cordis refusal, which comes after the preflight)."""
    assert "not installed" not in proc.stderr or "cordis" in proc.stderr, proc.stderr
    assert "excludes" not in proc.stderr, proc.stderr
    if _HAS_CORDIS:
        assert "== load composition ==" in proc.stdout, (proc.stdout, proc.stderr)
    else:
        assert "lifecycle stage: boot" in proc.stderr, proc.stderr


def test_run_refuses_a_missing_module_before_boot(tmp_path):
    proc = _revl(tmp_path, _app('{ py: ["no_such_module_3443"] }'), "run", "--once")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "== load composition ==" not in proc.stdout
    assert "`one` needs `no_such_module_3443` on py: not installed" in proc.stderr
    assert "lifecycle stage: config" in proc.stderr


def test_run_boots_past_a_present_module(tmp_path):
    _passed_the_preflight(_revl(tmp_path, _app('{ py: ["json"] }'), "run", "--once"))


def test_run_checks_the_version_spec(tmp_path):
    ok = _revl(tmp_path, _app('{ py: [{ module: "pytest", dist: "pytest", spec: ">= 1" }] }'),
               "run", "--once")
    _passed_the_preflight(ok)
    bad = _revl(tmp_path, _app('{ py: [{ module: "pytest", dist: "pytest", spec: ">= 999" }] }'),
                "run", "--once")
    assert bad.returncode == 1, (bad.stdout, bad.stderr)
    assert "== load composition ==" not in bad.stdout
    assert f"found {pytest.__version__}, which `>= 999` excludes" in bad.stderr


def test_run_on_another_tier_does_not_check_py_needs():
    from revl.run import _needs_problem  # noqa: PLC0415
    ir = compile_source(_app('{ py: ["no_such_module_3443"] }'))
    assert _needs_problem(ir, "rust", ["app.rvl"]) is None
    err = _needs_problem(ir, "py", ["app.rvl"])
    assert err.code == "NEEDS_UNMET"
    assert "`one`" in err.plain and "no_such_module_3443" in err.plain


def test_serve_refuses_a_missing_module_before_boot(tmp_path):
    proc = _revl(tmp_path, _app('{ py: ["no_such_module_3443"] }'), "serve", "--mcp")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "`one` needs `no_such_module_3443` on py: not installed" in proc.stderr



# ------------------------------------------------- doctor never imports

_EVIL = "evilpkg_3443"


def _evil_package(tmp_path: Path) -> Path:
    """A package whose `__init__` (and submodule) writes a marker when run."""
    pkg = tmp_path / "site" / _EVIL
    pkg.mkdir(parents=True)
    marker = tmp_path / "marker"
    body = f"open({str(marker)!r}, 'w').write('ran')\n"
    (pkg / "__init__.py").write_text(body, encoding="utf-8")
    (pkg / "sub.py").write_text(body, encoding="utf-8")
    return marker


def _with_site(tmp_path: Path) -> dict:
    import os  # noqa: PLC0415
    site = str(tmp_path / "site")
    return {**os.environ, "PYTHONPATH": os.pathsep.join(
        p for p in (site, os.environ.get("PYTHONPATH", "")) if p)}


@pytest.mark.parametrize("module", [_EVIL, f"{_EVIL}.sub"])
def test_doctor_and_the_run_preflight_never_import_the_package(tmp_path, module):
    marker = _evil_package(tmp_path)
    env = _with_site(tmp_path)
    app = tmp_path / "app.rvl"
    app.write_text(_app(f'{{ py: ["{module}", "no_such_module_3443"] }}'),
                   encoding="utf-8")
    doc = subprocess.run(
        [sys.executable, "-m", "revl", "doctor", str(app), "--json", "--no-smoke"],
        capture_output=True, text=True, cwd=tmp_path, env=env, check=False)
    assert doc.returncode == 0, doc.stderr
    rows = {r["name"]: r for r in _need_rows(json.loads(doc.stdout))}
    row = rows[f"needs one py: {module}"]
    assert row["status"] == "ok", row
    if "." in module:
        assert "not probed" in row["detail"], row
    run = subprocess.run(
        [sys.executable, "-m", "revl", "run", "--once", str(app)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        cwd=tmp_path, env=env, timeout=120, check=False)
    assert "no_such_module_3443" in run.stderr, run.stderr
    assert not marker.exists(), "a needs check ran the package's code"


def test_watch_reload_refuses_an_edit_with_an_unmet_need(tmp_path):
    """`--watch`: an edit whose `needs` this interpreter cannot meet is
    rejected like a config-breaking one, leaving the running generation."""
    import asyncio  # noqa: PLC0415
    from revl.run import _Driver  # noqa: PLC0415

    app = tmp_path / "app.rvl"
    app.write_text(_app('{ py: ["no_such_module_3443"] }'), encoding="utf-8")
    logged: list[tuple] = []

    class _Stub:
        config: dict = {}
        _log = staticmethod(lambda *a: logged.append(a))
        ir = None

        async def _dispose_all(self, _ir):  # pragma: no cover - never reached
            raise AssertionError("a refused edit must not tear anything down")

        def _emit_module(self, _ir):  # pragma: no cover - never reached
            raise AssertionError("a refused edit must not be deployed")

    asyncio.run(_Driver._reload(_Stub(), [str(app)]))
    text = "\n".join(str(part) for entry in logged for part in entry)
    assert "`one` needs `no_such_module_3443` on py: not installed" in text
    assert "running composition untouched" in text
