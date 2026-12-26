"""Issue #4292: recover never runs a compensation extern named by a Python
keyword — `del('T1')` stays residue on every recover with "names no host body
in this composition binding".

The WAL records the revl spelling of the call's method, but the py emitter
binds every module-level user name under its injective append-`_` rename
(`del` -> `del_`, `del_` -> `del__`; backends/python/emit.py `_mangle`), so
`runtime._resolve_call`'s raw `getattr(module, method)` both misses
keyword-named externs AND can capture the wrong body: a revl `del_` call
raw-looked-up finds the `del` binding when both identifiers exist. The
resolver now looks module owners up under the emitter's own rename
(`_ident(name, "extern name")` at the def site), applied unconditionally —
identical to the raw spelling for every name that collides with nothing —
through a lazy, file-guarded import of this backend's `emit` module. Service
providers are untouched: a provided method keeps its contract name as an
alias, so the raw lookup is already correct there.

The end-to-end test mirrors tests/test_recover_real_world_1477.py: the crash
and each recover run in a fresh subprocess, and the outside system (a log
file the host bodies append to) shows whether the compensation ran.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
BACKEND = ROOT / "backends" / "python"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import runtime  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the WAL is written by a live cordis-py composition; install the "
           "pinned fork with `sh backends/python/setup.sh`")


def _module(**bindings):
    """A fake emitted module: attribute name -> the host body bound there."""
    mod = types.ModuleType("fake_emitted")
    for name, body in bindings.items():
        setattr(mod, name, body)
    return mod


def test_a_keyword_named_extern_resolves_through_the_emitters_rename():
    mod = _module(del_=lambda line: ("DEL", line))
    target = runtime._resolve_call(
        mod, {}, {"receiver": None, "method": "del", "args": ["T1"]})
    assert target is not None
    assert target("T1") == ("DEL", "T1")


def test_the_rename_is_injective_so_a_call_never_captures_the_wrong_body():
    """Revl `del` and revl `del_` are distinct identifiers the emitter maps to
    `del_` and `del__`. A raw lookup of the WAL's `del_` spelling would find
    the `del` body — the wrong host body — so the resolver must apply the
    rename itself, not fall back to it."""
    mod = _module(del_=lambda line: ("DEL", line),
                 del__=lambda line: ("DEL_", line))
    target = runtime._resolve_call(
        mod, {}, {"receiver": None, "method": "del_", "args": ["T1"]})
    assert target is not None
    assert target("T1") == ("DEL_", "T1")


def test_a_plain_name_resolves_exactly_as_before():
    mod = _module(remove=lambda line: ("REMOVE", line))
    target = runtime._resolve_call(
        mod, {}, {"receiver": None, "method": "remove", "args": ["T1"]})
    assert target is not None and target("T1") == ("REMOVE", "T1")


def test_a_deferred_emission_naming_itself_as_receiver_resolves():
    mod = _module(del_=lambda line: ("DEL", line))
    target = runtime._resolve_call(
        mod, {}, {"receiver": "del", "method": "del", "args": ["T1"]})
    assert target is not None and target("T1") == ("DEL", "T1")


def test_an_unknown_name_still_answers_none():
    mod = _module(remove=lambda line: None)
    assert runtime._resolve_call(
        mod, {}, {"receiver": None, "method": "nope", "args": []}) is None


def test_a_service_provider_keeps_its_contract_name_lookup():
    """Provided methods keep the contract spelling as an alias, so the raw
    lookup is already correct there and the rename must not disturb it."""
    provider = types.SimpleNamespace(withdraw=lambda t: ("WITHDRAW", t))
    target = runtime._resolve_call(
        None, {"tickets": provider},
        {"receiver": "tickets", "method": "withdraw", "args": ["T1"]})
    assert target is not None and target("T1") == ("WITHDRAW", "T1")


# ------------------------------------------------------------- end to end

def _host(line: str, ret: str = "None") -> str:
    return (f"    import os\n"
            f"    with open(os.environ['REVL_R_LOG'], 'a', encoding='utf-8') as f:\n"
            f"        f.write({line} + chr(10))\n"
            f"    return {ret}\n")


#: Every emission the crashed activation made has a declared compensation, and
#: the crash is not itself a crossing (it exits inside a witnessed effect, so
#: no inverse was registered for it). The compensation extern is named `del` —
#: a Python keyword — which the emitter binds as `del_` while the WAL records
#: the revl spelling `del`.
COMPOSITION = f"""
extern emission fn note(t: Str) -> Unit = @py {{
{_host("'note:' + t")}}}
extern pure fn del(t: Str) -> Unit = @py {{
{_host("'removed:' + t")}}}
type Gone = {{ at: Str }}
type Down = {{ code: Str }}
extern pure fn back(g: Gone) -> Unit = @py {{
    return None
}}
extern witnessed[proc] fn die() -> Result[Gone, Down] undo back(result) = @py {{
    import os
    os._exit(3)
}}
component Agent {{
  emit note("boot") compensate del("boot")
  effect die()
}}
"""


def _revl(args: list, cwd: Path, log: Path) -> subprocess.CompletedProcess:
    code = ("import sys\nfrom revl.__main__ import main\n"
            f"sys.exit(main({args!r}))\n")
    path = os.pathsep.join(p for p in (str(ROOT / "src"),
                                       os.environ.get("PYTHONPATH")) if p)
    env = dict(os.environ, REVL_R_LOG=str(log), PYTHONPATH=path)
    return subprocess.run([sys.executable, "-c", code], cwd=str(cwd), env=env,
                          capture_output=True, text=True, timeout=600)


def _records(wal: Path) -> list:
    return [json.loads(line) for line in wal.read_text(encoding="utf-8").splitlines()
            if line.strip()]


@needs_cordis
def test_a_real_recover_runs_a_keyword_named_compensation(tmp_path):
    (tmp_path / "agent.rvl").write_text(COMPOSITION, encoding="utf-8")
    log = tmp_path / "world.log"
    proc = _revl(["run", "agent.rvl", "--wal", "run.wal"], tmp_path, log)
    assert proc.returncode == 3, proc.stderr[-3000:]
    assert log.read_text(encoding="utf-8").splitlines() == ["note:boot"]
    wal = tmp_path / "run.wal"
    # the WAL records the revl spelling of the compensation's method
    descriptors = [r for r in _records(wal)
                   if r.get("record") == "discharge-descriptor"]
    assert [d["call"]["method"] for d in descriptors] == ["del"]

    proc = _revl(["recover", "--wal", "run.wal", "--composition", "agent.rvl",
                  "--json"], tmp_path, log)
    report = json.loads(proc.stdout) if proc.stdout.strip() else None

    assert proc.returncode == 0, proc.stderr[-2000:]
    # the outside system: the keyword-named compensation ran, once
    assert log.read_text(encoding="utf-8").splitlines() == [
        "note:boot", "removed:boot"]
    assert report["world"] == "real"
    assert [e["referent"] for e in report["compensationsRan"]] == ["del('boot')"]
    assert report["residue"]["clean"] is True
    assert report["residue"]["outstanding"] == []
    # the runtime's `aborted` record settles the seq, so a second recover
    # runs nothing
    [aborted] = [r for r in _records(wal) if r["record"] == "aborted"]
    assert len(aborted["replayed"]) == 1

    again = _revl(["recover", "--wal", "run.wal", "--composition", "agent.rvl",
                   "--json"], tmp_path, log)
    assert log.read_text(encoding="utf-8").splitlines() == [
        "note:boot", "removed:boot"]
    report2 = json.loads(again.stdout) if again.stdout.strip() else None
    assert report2["compensationsRan"] == []
