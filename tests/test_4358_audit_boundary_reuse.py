"""issue #4358 (PERF-8, the audit_diff instance): one `audit_report` runs the
G8 boundary analysis once, not twice.

`audit_report` computed `_boundary(ir)` for its own `boundary` table, and
`_routes_surface` recomputed the identical analysis on the same IR to read the
handler's reached capabilities for the route table. The routes surface now
reads the surface the caller already computed. The report itself is unchanged.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import revl.boundary as boundary_mod
from revl import compile_files
from revl.audit_diff import audit_report

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / "examples" / "app" / "private_notes.rvl"

ROUTE_FREE = """\
service Store { fn get() -> Str }

component Probe provides s: Store {
  provide s { fn get() = "x" }
}
"""


def _counted_report(ir: dict, monkeypatch) -> tuple[dict, list]:
    calls: list = []
    real = boundary_mod._boundary

    def counting(node: dict) -> dict:
        calls.append(node)
        return real(node)

    monkeypatch.setattr(boundary_mod, "_boundary", counting)
    return audit_report(ir), calls


def test_one_audit_report_runs_the_boundary_analysis_once(monkeypatch):
    ir = compile_files([str(PRIVATE)])
    report, calls = _counted_report(ir, monkeypatch)
    assert report["routes"], "private_notes.rvl declares routes"
    assert len(calls) == 1, (
        f"_boundary ran {len(calls)} times for one audit_report")


def test_the_routes_table_is_unchanged(monkeypatch):
    ir = compile_files([str(PRIVATE)])
    report, _calls = _counted_report(ir, monkeypatch)
    by_path = {r["path"]: r for r in report["routes"]}
    assert set(by_path) == {"/private/notes", "/private/notes/{id}"}
    get = by_path["/private/notes/{id}"]
    assert get["method"] == "GET"
    assert get["op"] == "PrivateNotesApi.get_private_note"
    assert get["component"] == "PrivateNotesHttp"
    assert get["auth"] == "bearer"
    assert "store" in get["capabilities"] and "auth" in get["capabilities"]
    lst = by_path["/private/notes"]
    assert lst["op"] == "PrivateNotesApi.list_private_notes"
    assert lst["auth"] == "bearer"


def test_a_route_free_composition_runs_the_analysis_once(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "plain.rvl"
        src.write_text(ROUTE_FREE, encoding="utf-8")
        ir = compile_files([str(src)])
    report, calls = _counted_report(ir, monkeypatch)
    assert "routes" not in report
    assert len(calls) == 1, (
        f"_boundary ran {len(calls)} times for one audit_report")
