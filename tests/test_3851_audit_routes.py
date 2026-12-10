"""issue #3851: `revl audit` carries the route table, in JSON and plain text.

`revl audit --json` gains a `routes` key — one entry per routed operation:
method, path, op (`Service.op`), the handling component, the credential the
route binds (`auth`, absent when none), and the capabilities the handler can
reach (its injected `requires` plus its emissions' capability labels). The
interchange `schema_version` is bumped MINOR (additive member). The plain-text
audit prints the same table, so "what can GET /private/notes reach, and does
it need a credential" is answered without reading the IR. A route-free
composition carries no `routes` key at all, keeping its audit byte-identical.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from revl import compile_files
from revl.audit_diff import audit_report
from revl.interchange import INTERCHANGE_VERSION, stamp

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / "examples" / "app" / "private_notes.rvl"
PUBLIC = ROOT / "examples" / "app" / "notes.rvl"

ROUTE_FREE = """\
service Store { fn get() -> Str }

component Probe provides s: Store {
  provide s { fn get() = "x" }
}
"""


def _revl_audit(args: list[str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "revl", "audit", *args],
                          cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=300)


def test_audit_json_carries_the_route_table_with_auth_and_handler():
    ir = compile_files([str(PRIVATE)])
    routes = audit_report(ir)["routes"]
    by_path = {r["path"]: r for r in routes}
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


def test_public_routes_carry_no_auth_key():
    ir = compile_files([str(PUBLIC)])
    routes = audit_report(ir).get("routes") or []
    assert routes, "notes.rvl declares routes"
    assert all("auth" not in r for r in routes), routes
    assert {r["component"] for r in routes} == {"NotesHttp"}


def test_route_free_composition_has_no_routes_key():
    ir = compile_files([str(PRIVATE)])  # sanity: has routes
    assert "routes" in audit_report(ir)
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "plain.rvl"
        src.write_text(ROUTE_FREE, encoding="utf-8")
        ir2 = compile_files([str(src)])
    assert "routes" not in audit_report(ir2)


def test_cli_json_matches_audit_report_and_bumps_schema_minor():
    result = _revl_audit([str(PRIVATE), "--json"])
    assert result.returncode == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["schema_version"] == INTERCHANGE_VERSION == "1.1"
    assert doc["kind"] == "revl.interchange"
    # the versioned document's body is exactly the audit report (additive
    # header discipline), routes included
    ir = compile_files([str(PRIVATE)])
    body = {k: v for k, v in doc.items() if k not in ("schema_version", "kind")}
    assert body == audit_report(ir)
    assert stamp(audit_report(ir))["routes"] == body["routes"]


def test_plain_text_audit_prints_the_route_table():
    result = _revl_audit([str(PRIVATE)])
    assert result.returncode == 0, result.stderr
    assert "routes:" in result.stdout
    line = next(l for l in result.stdout.splitlines()
                if l.strip().startswith("GET /private/notes "))
    assert "PrivateNotesApi.list_private_notes" in line
    assert "PrivateNotesHttp" in line
    assert "auth bearer" in line
    assert "reaches auth, store" in line
