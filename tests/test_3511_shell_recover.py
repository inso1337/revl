"""`stdlib/shell.rvl` slice 2 (issue #3511): `sh`'s token and crash residue.

What this suite pins:

  1. `sh` carries `emission[proc.sh]`: the IR, `revl audit` (JSON and text),
     and `revl audit --diff` against the audit the previous stdlib gave (`sh`
     unscoped) reports the row change as `host-scope:<component>:sh`, which
     fails the gate until it is accepted. The new differ orders scopes as the
     emission-scope differ does.
  2. A `ProcHost` table writes the process groups it holds to a sidecar in
     the user's state directory (never under `cwd_under`, the children's
     working tree) when it starts a child, drops a group when it lets the
     child go, and removes the file when it closes.
  3. `revl recover --procs` reports the group a killed revl left running (a
     real `revl run` and the bare table in a python process, both
     SIGKILLed), and with `--kill` ends it and clears the record.
  4. recover never signals a group it cannot prove is revl's: a pgid whose
     leader started at another time (the id reused), a leaderless group, a
     record whose revl is still running, a record others may reach, a record
     outside the state directory, a forged fork window (too wide, not
     finite) or pgid, and a leader that runs another program than the one
     recorded. Each refusal has a positive control: the same group, recorded
     as the table records it, is killed.

Every test fails on the base commit: `sh` is unscoped there, `revl recover`
has no `--procs`, the table writes no sidecar, and `revl.proc_residue` and
`audit_diff.diff_host_scopes` do not exist.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

from revl import compile_files  # noqa: E402
from revl.__main__ import main  # noqa: E402

SHELL = ROOT / "stdlib" / "shell.rvl"
IR = compile_files([str(SHELL)])

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the provider runs in a live cordis-py session; install it with "
           "`sh backends/python/setup.sh` and run under its venv",
)


def IN(*values) -> dict:
    return {"kind": "in", "values": list(values)}


def _cmd(argv, *, timeout_ms=60000) -> dict:
    return {"argv": list(argv), "cwd": "", "env": {}, "inherit_env": False,
            "timeout_ms": timeout_ms, "merge_err": False}


def _group_gone(pgid: int, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def _end(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@pytest.fixture(autouse=True)
def state_home(tmp_path_factory, monkeypatch) -> Path:
    """Every table and every recover in this file use a private state dir,
    outside `tmp_path` (which tables here use as cwd_under: a state dir
    inside cwd_under gets no sidecar)."""
    home = tmp_path_factory.mktemp("state")
    monkeypatch.setenv("XDG_STATE_HOME", str(home))
    return home


def _state() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "revl" / "proc"


def _sidecars(directory: Path | None = None) -> list[Path]:
    directory = directory or _state()
    return sorted(directory.glob("*.pgids")) if directory.is_dir() else []


def _recover(capsys, *argv) -> tuple[int, dict]:
    code = main(["recover", "--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def _groups(report: dict) -> list[dict]:
    return [g for f in report["files"] for g in f.get("groups") or []]


# ---------------------------------------------------------------------------
# 1. sh carries proc.sh, and audit --diff shows the row change
# ---------------------------------------------------------------------------

CONSUMER = '''\
use "stdlib/shell.rvl" { sh }

service Tool { emission fn go(cmd: Str) -> Str }

component Runner provides tool: Tool {
  provide tool {
    fn go(cmd: Str) { return emit sh(cmd) }
  }
}
'''


def _sh_rows(document: dict) -> list[dict]:
    return [e for comp in document["boundary"].values()
            for e in comp.get("externs") or [] if e["name"] == "sh"]


def test_sh_carries_the_proc_sh_token(tmp_path, capsys):
    sh = {e["name"]: e for e in IR["externs"]}["sh"]
    assert sh["class"] == "emission"
    assert sh.get("capabilities") == ["proc.sh"]
    consumer = tmp_path / "runner.rvl"
    consumer.write_text(CONSUMER, encoding="utf-8")
    assert main(["audit", str(consumer), str(SHELL), "--json"]) == 0
    rows = _sh_rows(json.loads(capsys.readouterr().out))
    assert rows and all(r.get("capabilities") == ["proc.sh"] for r in rows)
    assert main(["audit", str(consumer), str(SHELL)]) == 0
    assert "sh [proc.sh] (emission, py+ts)" in capsys.readouterr().out


def test_audit_diff_reports_the_sh_row_change(tmp_path, capsys):
    """The baseline is this audit with `sh` unscoped, which is what the
    previous stdlib (`pub extern emission fn sh`) gave: the change is a gated
    row change on a crossing that stays, and `--accept` acknowledges it."""
    consumer = tmp_path / "runner.rvl"
    consumer.write_text(CONSUMER, encoding="utf-8")
    assert main(["audit", str(consumer), str(SHELL), "--json"]) == 0
    before = json.loads(capsys.readouterr().out)
    for row in _sh_rows(before):
        row.pop("capabilities", None)
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps(before), encoding="utf-8")

    assert main(["audit", str(consumer), str(SHELL), "--diff", str(prev)]) == 1
    text = capsys.readouterr().out
    assert "host extern policy token CHANGED" in text
    assert "+ host-scope:Runner:sh" in text
    assert main(["audit", str(consumer), str(SHELL), "--diff", str(prev), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["host_scope_widened"] == ["host-scope:Runner:sh"]
    assert report["unacknowledged"] == ["host-scope:Runner:sh"]
    assert main(["audit", str(consumer), str(SHELL), "--diff", str(prev),
                 "--accept", "host-scope:Runner:sh"]) == 0
    capsys.readouterr()


def test_a_policy_still_naming_sh_is_flagged(tmp_path, capsys):
    """The migration's hazard: a deny rule written against the old token no
    longer matches, and under an allow that covers `proc.sh` it no longer
    refuses. Policy enforcement warns that the rule denies nothing (issue
    #1984), and the same rule on `proc.sh` refuses."""
    from revl.errors import RevlError
    from revl.policy import InertDenyPolicyWarning, enforce, parse_policy
    consumer = tmp_path / "runner.rvl"
    consumer.write_text(CONSUMER, encoding="utf-8")
    assert main(["audit", str(consumer), str(SHELL), "--json"]) == 0
    audit = json.loads(capsys.readouterr().out)
    stale = parse_policy("component Runner may reach proc.*\n"
                         "component Runner may not reach sh\n")
    with pytest.warns(InertDenyPolicyWarning, match="may not reach sh"):
        enforce(stale, audit)                  # fails open, loudly
    fixed = parse_policy("component Runner may reach proc.*\n"
                         "component Runner may not reach proc.sh\n")
    with pytest.raises(RevlError, match="proc.sh"):
        enforce(fixed, audit)


def _extern_audit(comp: str, name: str, caps=None) -> dict:
    row = {"name": name, "class": "emission"}
    if caps is not None:
        row["capabilities"] = caps
    return {"boundary": {comp: {"externs": [row]}}, "externs": []}


@pytest.mark.parametrize("before,after,bucket", [
    (None, ["proc.sh"], "host_scope_widened"),        # its name to a scope: moved
    (["proc.sh"], None, "host_scope_widened"),        # a scope to its name: moved
    (["proc.*"], ["proc.sh"], "host_scope_tightened"),
    (["proc.sh"], ["proc.*"], "host_scope_widened"),
])
def test_the_host_scope_differ_orders_tokens_like_the_scope_differ(before, after, bucket):
    from revl.audit_diff import evaluate, widening_from_audits
    prev, new = _extern_audit("C", "sh", before), _extern_audit("C", "sh", after)
    result = evaluate(prev, new)
    assert result[bucket] == ["host-scope:C:sh"]
    other = ({"host_scope_widened", "host_scope_tightened"} - {bucket}).pop()
    assert result[other] == []
    assert result["widened"] is (bucket == "host_scope_widened")
    assert widening_from_audits(prev, new)["hostScopesWidened"] == (
        ["host-scope:C:sh"] if bucket == "host_scope_widened" else [])


def test_an_unchanged_extern_token_is_not_drift():
    from revl.audit_diff import evaluate
    same = _extern_audit("C", "proc_run", ["proc.run"])
    assert evaluate(same, copy.deepcopy(same))["widened"] is False
    bare = _extern_audit("C", "sh")
    assert evaluate(bare, copy.deepcopy(bare))["host_scope_widened"] == []


# ---------------------------------------------------------------------------
# 2. the table writes the sidecar on spawn and clears it on reap
# ---------------------------------------------------------------------------

def _host():
    import revl_shell_host as h
    return h


def _read_pid(h, table, child, seconds: float = 5.0) -> int:
    heard = ""
    deadline = time.monotonic() + seconds
    while "\n" not in heard and time.monotonic() < deadline:
        heard += h.read_out(table, child, 64)
        time.sleep(0.01)
    return int(heard.split()[0])


def test_the_table_records_each_group_and_clears_it(tmp_path):
    h = _host()
    table = h.open_table([IN("sh")], str(tmp_path))
    try:
        assert _sidecars() == []          # nothing held, nothing written
        child = h.start(table, _cmd(["sh", "-c", "echo $$; sleep 30"]))["child"]
        pgid = _read_pid(h, table, child)
        [path] = _sidecars()
        assert oct(path.stat().st_mode & 0o777) == oct(0o600)
        document = json.loads(path.read_text())
        assert document["revl_proc"] == 1
        assert document["owner"]["pid"] == os.getpid()
        [group] = document["groups"]
        assert group["pgid"] == pgid and group["argv0"] == "sh"
        assert group["program"].endswith("/sh")
        assert group["started"] <= group["spawned"] <= time.time()
        # a run is recorded while it runs and dropped when it returns
        h.run_argv(table, _cmd(["sh", "-c", "true"]))
        assert [g["pgid"] for g in json.loads(path.read_text())["groups"]] == [pgid]
        # a waited child whose group is empty is dropped
        assert h.signal(table, child, "Kill")
        assert h.wait(table, child, 5000)["done"]
        assert json.loads(path.read_text())["groups"] == []
        assert not (tmp_path / ".revl-proc").exists()   # never in cwd_under
    finally:
        h.close_table(table)
        h.take_residue()
    assert not _state().exists()


def _one_row(h, cwd_under: str, work: Path) -> tuple[list[dict], list[dict]]:
    """Open a table, start one child in `work`, close it: the sidecars seen
    while the child ran, then the teardown residue."""
    table = h.open_table([IN("sh")], cwd_under)
    try:
        child = h.start(table, {**_cmd(["sh", "-c", "sleep 30"]), "cwd": str(work)})
        assert child["ok"], child["why"]
        seen = [json.loads(p.read_text()) for p in _sidecars()]
        if seen:
            assert oct(_state().stat().st_mode & 0o777) == oct(0o700)
        assert not (work / ".revl-proc").exists()
    finally:
        h.close_table(table)
    return seen, h.take_residue()


def test_a_row_records_in_the_state_dir_when_it_is_outside_cwd_under(tmp_path, capsys):
    """The positive control for the containment tests: no cwd_under, or one
    beside the state dir, records the group there and nowhere else."""
    from revl import proc_residue
    h = _host()
    assert h.state_dir() == proc_residue.default_dir() == str(_state())
    assert h.SIDECAR_SUFFIX == proc_residue.SIDECAR_SUFFIX
    work = tmp_path / "work"
    work.mkdir()
    for cwd_under in ("", str(work)):
        seen, residue = _one_row(h, cwd_under, work)
        assert [len(doc["groups"]) for doc in seen] == [1]
        assert not _state().exists()
        assert [r.get("no_sidecar") for r in residue] == [None]
    assert "sidecar not written" not in capsys.readouterr().err


def test_no_record_when_the_state_dir_is_inside_cwd_under(tmp_path, state_home, capsys):
    """A row whose children may write where the state dir is (cwd_under "/",
    the state home itself, or a symlink to it) could plant a record: the
    table writes none, says why on stderr once, and its teardown residue says
    recover could not have found it."""
    h = _host()
    work = tmp_path / "work"
    work.mkdir()
    link = tmp_path / "link"
    link.symlink_to(state_home)
    (state_home / "revl" / "proc").mkdir(parents=True, mode=0o700)
    for cwd_under, cwd in (("/", work), (str(state_home), state_home),
                           (str(link), state_home)):
        capsys.readouterr()
        seen, residue = _one_row(h, cwd_under, cwd)
        assert seen == []
        err = capsys.readouterr().err
        assert err.count("process sidecar not written") == 1
        assert f"is inside cwd_under {os.path.realpath(cwd_under)}" in err
        [record] = residue
        assert "inside cwd_under" in record["no_sidecar"]
        assert "kept no crash record" in h.residue_line(record)


def test_no_record_when_the_state_dir_is_inside_the_workspace_root(
        tmp_path, state_home, capsys, monkeypatch):
    """The file workspace root (`REVL_FS_WORKSPACE`) holding the state dir
    lets the program's own file capability plant a record: none is written.
    The control: a workspace root beside the state dir records."""
    h = _host()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("REVL_FS_WORKSPACE", str(state_home.parent))
    seen, residue = _one_row(h, str(work), work)
    assert seen == []
    assert "inside the file workspace root" in capsys.readouterr().err
    assert "workspace root" in residue[0]["no_sidecar"]
    monkeypatch.setenv("REVL_FS_WORKSPACE", str(work))
    seen, residue = _one_row(h, str(work), work)
    assert [len(doc["groups"]) for doc in seen] == [1]
    assert residue[0].get("no_sidecar") is None


@pytest.mark.parametrize("made", [False, True])
def test_a_state_home_symlinked_into_cwd_under_is_contained(tmp_path, capsys,
                                                            monkeypatch, made):
    """The normal first run: `<state>/revl/proc` does not exist yet, and the
    state home is a symlink into cwd_under (its target made or not). The
    check resolves the longest existing prefix, so the table writes nothing,
    inside cwd_under or anywhere."""
    h = _host()
    work = tmp_path / "work"
    work.mkdir()
    inner = work / "inner"
    if made:
        inner.mkdir()
    link = tmp_path / "statelink"
    link.symlink_to(inner)
    monkeypatch.setenv("XDG_STATE_HOME", str(link))
    seen, residue = _one_row(h, str(work), work)
    assert seen == []
    assert f"is inside cwd_under {os.path.realpath(work)}" in capsys.readouterr().err
    assert "inside cwd_under" in residue[0]["no_sidecar"]
    assert not (inner / "revl").exists()


def test_a_relative_dangling_link_resolves_from_its_real_parent(tmp_path, capsys,
                                                               monkeypatch):
    """`out/plink -> W/sub` and `W/sub/statelink -> ../st` (not made yet): the
    kernel walks `../st` from the link's real parent, `W/sub`, so the state
    home is `W/st`, inside cwd_under `W`. Joining the target onto the path
    as written (`out/st`) would place it outside and write the record in W."""
    h = _host()
    w = tmp_path / "W"
    (w / "sub").mkdir(parents=True)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "plink").symlink_to(w / "sub")
    (w / "sub" / "statelink").symlink_to("../st")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "out" / "plink" / "statelink"))
    assert h._resolve_existing(h.state_dir()) == str(w / "st" / "revl" / "proc")
    seen, residue = _one_row(h, str(w), w)
    assert seen == [] and not (w / "st").exists()
    assert "inside cwd_under" in residue[0]["no_sidecar"]
    capsys.readouterr()


def test_a_state_home_routed_through_a_link_inside_cwd_under_is_refused(
        tmp_path, capsys, monkeypatch):
    """`XDG_STATE_HOME=W/lexlink`, a link inside cwd_under `W` pointing
    outside it: resolved, the state dir is outside, but a writer in W can
    repoint the link, so the path as written counts too. The control, the
    same target named directly, records."""
    h = _host()
    w = tmp_path / "W"
    w.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (w / "lexlink").symlink_to(outside)
    monkeypatch.setenv("XDG_STATE_HOME", str(w / "lexlink"))
    seen, residue = _one_row(h, str(w), w)
    assert seen == [] and not (outside / "revl").exists()
    assert f"{w / 'lexlink'}/revl/proc is inside cwd_under {w}" in capsys.readouterr().err
    assert "inside cwd_under" in residue[0]["no_sidecar"]
    monkeypatch.setenv("XDG_STATE_HOME", str(outside))
    seen, residue = _one_row(h, str(w), w)
    assert [len(doc["groups"]) for doc in seen] == [1]
    assert residue[0].get("no_sidecar") is None


BIND = '''\
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import revl_shell_host as h, revl_fs_workspace as ws
root, work = sys.argv[2], sys.argv[3]
cmd = {"argv": ["sh", "-c", "sleep 30"], "cwd": work, "env": {}, "inherit_env": False,
       "timeout_ms": 60000, "merge_err": False}
d = h.state_dir()
files = lambda: sorted(n for n in os.listdir(d) if n.endswith(".pgids")) if os.path.isdir(d) else []
t = h.open_table([{"kind": "in", "values": ["sh"]}], work)
assert h.start(t, cmd)["ok"]
before = files()
st = os.stat(root)
fd = os.open(root, os.O_RDONLY)
try:
    ws.bind_workspace_root(fd, st.st_dev, st.st_ino, root_label=root)
    bound = "bound"
except Exception as exc:
    bound = type(exc).__name__ + ": " + str(exc)
assert h.start(t, cmd)["ok"]        # the next sidecar write
after = files()
h.close_table(t)
print(json.dumps({"bound": bound, "before": before, "after": after,
                  "residue": h.take_residue()}))
'''


def _bind_after_open(root: Path, work: Path, state_home: Path) -> dict:
    """In a fresh process (a binding is once per process): open a table in
    `work`, start a child, bind `root` as the workspace, start another."""
    out = subprocess.run(
        [sys.executable, "-c", BIND, str(ROOT / "backends" / "python"), str(root), str(work)],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "XDG_STATE_HOME": str(state_home), "REVL_FS_WORKSPACE": ""})
    assert out.returncode == 0, out.stderr
    return {**json.loads(out.stdout), "err": out.stderr}


def test_opening_a_table_does_not_block_a_later_workspace_binding(tmp_path, state_home):
    """Reading the workspace root for the sidecar check is a peek: a table
    opened first leaves `bind_workspace_root` free (the embedding API), and
    a root beside the state dir keeps the sidecar."""
    work = tmp_path / "work"
    work.mkdir()
    got = _bind_after_open(work, work, state_home)
    assert got["bound"] == "bound"
    assert len(got["before"]) == 1 and got["after"] == got["before"]
    assert [r.get("no_sidecar") for r in got["residue"]] == [None, None]


def test_a_root_bound_after_open_that_holds_the_state_dir_drops_the_sidecar(
        tmp_path, state_home):
    """The containment check runs on every sidecar write: a workspace root
    bound after the open that holds the state dir removes the sidecar, stops
    the writes, says so once, and the residue notes it."""
    work = tmp_path / "work"
    work.mkdir()
    got = _bind_after_open(state_home.parent, work, state_home)
    assert got["bound"] == "bound"
    assert len(got["before"]) == 1 and got["after"] == []
    assert got["err"].count("process sidecar not written") == 1
    assert "inside the file workspace root" in got["err"]
    assert all("workspace root" in (r.get("no_sidecar") or "") for r in got["residue"])
    assert len(got["residue"]) == 2


# ---------------------------------------------------------------------------
# 3. recover reports and ends the group a killed revl left
# ---------------------------------------------------------------------------

HOLDER = '''\
import sys, time
sys.path.insert(0, sys.argv[2])
import revl_shell_host as h
t = h.open_table([{"kind": "in", "values": ["sh"]}], sys.argv[1])
r = h.start(t, {"argv": ["sh", "-c", "echo $$ > pgid; sleep 30 & wait"], "cwd": "",
                "env": {}, "inherit_env": False, "timeout_ms": 600000,
                "merge_err": False})
print("up" if r["ok"] else r["why"], flush=True)
time.sleep(600)
'''


def _wait_for(path: Path, seconds: float = 30.0) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text()
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def _kill_holder(tmp_path: Path) -> int:
    """A python process holding a table with one live child group, SIGKILLed.
    Returns the group id."""
    script = tmp_path / "holder.py"
    script.write_text(HOLDER, encoding="utf-8")
    holder = subprocess.Popen([sys.executable, str(script), str(tmp_path),
                               str(ROOT / "backends" / "python")],
                              cwd=tmp_path, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "up"
        pgid = int(_wait_for(tmp_path / "pgid").split()[0])
    finally:
        holder.kill()
        holder.wait()
    return pgid


def test_recover_reports_then_kills_the_group_a_killed_process_left(tmp_path, capsys):
    pgid = _kill_holder(tmp_path)
    try:
        assert not _group_gone(pgid, 0.3)        # the table never closed
        code, report = _recover(capsys, "--procs")
        assert code == 1 and report["residue"] is True
        [row] = _groups(report)
        assert row["pgid"] == pgid and row["state"] == "orphaned"
        assert len(row["members"]) >= 2           # sh and its sleep
        assert not _group_gone(pgid, 0.3)        # reporting signals nothing
        assert len(_sidecars()) == 1      # and changes nothing

        code, report = _recover(capsys, "--procs", "--kill")
        assert code == 0 and report["residue"] is False
        assert [g["state"] for g in _groups(report)] == ["killed"]
        assert _group_gone(pgid)
        assert not _state().exists()
        assert _recover(capsys, "--procs") == (
            0, {"dir": str(_state()), "files": [], "residue": False})
    finally:
        _end(pgid)


def test_recover_text_names_the_group(tmp_path, capsys):
    pgid = _kill_holder(tmp_path)
    try:
        assert main(["recover", "--procs"]) == 1
        text = capsys.readouterr().out
        assert f'group {pgid} ("sh"): STILL RUNNING' in text
        assert "RESIDUE LEFT" in text
    finally:
        _end(pgid)


LEAVER = '''\
use "stdlib/shell.rvl" { Procs, Cmd }

service Leave { emission fn go() -> Str }

component Leaver requires proc: Procs provides leave: Leave {
  provide leave {
    fn go() {
      let r = emit proc.start({ argv: ["sh", "-c", "echo $$ > pgid; echo up; sleep 30 & wait"],
                                cwd: "", env: Map.empty(), inherit_env: false,
                                timeout_ms: 600000, merge_err: false })
      return match r { Ok(_) => "started", Err(why) => why }
    }
  }
}
'''


@needs_cordis
def test_recover_kills_the_group_a_killed_revl_run_left(tmp_path, capsys):
    """A real `revl run` holding a started child, SIGKILLed: its teardown
    never runs, the group keeps running, and `revl recover --procs` finds and
    ends it."""
    (tmp_path / "leaver.rvl").write_text(LEAVER, encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps(
        {"ProcHost": {"allow": [IN("sh")], "cwd_under": str(tmp_path)}}), encoding="utf-8")
    revl = subprocess.Popen(
        [sys.executable, "-m", "revl", "run", "--config", "config.json", "leaver.rvl",
         str(SHELL)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        text=True, cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    pgid = 0
    try:
        revl.stdin.write("leave.go()\n")
        revl.stdin.flush()
        pgid = int(_wait_for(tmp_path / "pgid", 120).split()[0])
        [path] = _sidecars()
        assert json.loads(path.read_text())["owner"]["pid"] == revl.pid
        code, report = _recover(capsys, "--procs")
        assert code == 0 and report["files"][0]["state"] == "owner-running"
    finally:
        revl.kill()
        revl.wait()
    try:
        assert not _group_gone(pgid, 0.3)
        code, report = _recover(capsys, "--procs")
        assert code == 1 and [g["pgid"] for g in _groups(report)] == [pgid]
        code, report = _recover(capsys, "--procs", "--kill")
        assert code == 0 and [g["state"] for g in _groups(report)] == ["killed"]
        assert _group_gone(pgid)
    finally:
        _end(pgid)


# ---------------------------------------------------------------------------
# 4. what recover never signals
# ---------------------------------------------------------------------------

def _dead_pid() -> int:
    done = subprocess.Popen(["true"])
    done.wait()
    return done.pid


def _plant(root: Path, groups: list[dict], *, owner_pid=None, opened=None,
           mode=0o600, directory: Path | None = None, name="planted") -> Path:
    """A record as a table writes it, in the state directory unless
    `directory` says otherwise. `root` is unused but names the test's tree."""
    directory = directory or _state()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{name}.pgids"
    path.write_text(json.dumps({
        "revl_proc": 1,
        "owner": {"pid": owner_pid or _dead_pid(),
                  "opened": opened if opened is not None else time.time() - 7200},
        "groups": groups}), encoding="utf-8")
    path.chmod(mode)
    return path


def _group(pgid: int, argv0: str, started: float, spawned: float) -> dict:
    return {"pgid": pgid, "argv0": argv0, "program": "/bin/" + argv0,
            "started": started, "spawned": spawned}


def test_a_reused_pgid_is_never_killed(tmp_path, capsys):
    """The record's group ended and the system gave its id to a process revl
    did not start: the live leader started at another time, so recover
    leaves it alone, and knows the recorded group is gone."""
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        hour_ago = time.time() - 3600
        _plant(tmp_path, [_group(other.pid, "sleep", hour_ago, hour_ago + 0.01)])
        code, report = _recover(capsys, "--procs", "--kill")
        assert [g["state"] for g in _groups(report)] == ["reused"]
        assert code == 0 and report["residue"] is False
        assert other.poll() is None and not _group_gone(other.pid, 0.3)
        assert _sidecars() == []          # the record is settled
    finally:
        other.kill()
        other.wait()


ORPHAN = '''\
import subprocess, time
before = time.time()
p = subprocess.Popen(["sleep", "30"], start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(p.pid, before, time.time(), flush=True)
'''


def test_the_same_group_with_its_recorded_start_is_killed(tmp_path, capsys):
    """The positive control for the reuse test: the same kind of group, with
    the fork window it really had, is proven and killed. Its parent exits
    first, as a killed revl does, so the system reaps it."""
    pgid, before, after = _orphan()
    try:
        _plant(tmp_path, [_group(pgid, "sleep", before, after)])
        code, report = _recover(capsys, "--procs", "--kill")
        assert [g["state"] for g in _groups(report)] == ["killed"]
        assert code == 0 and _group_gone(pgid)
        assert _sidecars() == []
    finally:
        _end(pgid)


def _orphan() -> tuple[int, float, float]:
    """A `sleep` group whose parent has exited, as a killed revl's children
    are: `(pgid, before, after)` around its fork."""
    out = subprocess.run([sys.executable, "-c", ORPHAN], capture_output=True,
                         text=True, check=True).stdout.split()
    return int(out[0]), float(out[1]), float(out[2])


def _kill_states(capsys, *argv) -> tuple[int, list[str]]:
    code, report = _recover(capsys, "--procs", *argv, "--kill")
    return code, [g["state"] for g in _groups(report)]


def test_a_forged_wide_window_is_refused(tmp_path, capsys):
    """A record that admits every start time (`started: 0, spawned: 1e12`)
    proves nothing: an untrusted record, never signalled. The control, the
    same group with the window its fork really had, is killed."""
    pgid, before, after = _orphan()
    try:
        path = _plant(tmp_path, [_group(pgid, "sleep", 0, 1e12)])
        code, states = _kill_states(capsys)
        assert states == ["untrusted-record"] and code == 1
        assert not _group_gone(pgid, 0.3)
        assert len(_sidecars()) == 1               # kept, not acted on
        assert main(["recover", "--procs"]) == 1
        assert "untrusted record" in capsys.readouterr().out
        path.unlink()
        _plant(tmp_path, [_group(pgid, "sleep", before, after)])
        assert _kill_states(capsys) == (0, ["killed"])
        assert _group_gone(pgid)
    finally:
        _end(pgid)


def test_many_narrow_windows_for_one_pgid_are_refused(tmp_path, capsys):
    """Each record's window is 2 s, but 1801 of them for one pgid cover the
    last hour, so together they admit any start time: every record of a pgid
    recorded more than once is untrusted, and the group is never signalled.
    The control, one record with the window the fork really had, is killed."""
    pgid, before, after = _orphan()
    try:
        now = time.time()
        path = _plant(tmp_path, [{**_group(pgid, "sleep", now - 3600 + 2 * i,
                                           now - 3600 + 2 * i + 2)}
                                 for i in range(1801)])
        code, states = _kill_states(capsys)
        assert set(states) == {"untrusted-record"} and len(states) == 1801
        assert code == 1 and not _group_gone(pgid, 0.3)
        path.unlink()
        _plant(tmp_path, [_group(pgid, "sleep", before, after)])
        assert _kill_states(capsys) == (0, ["killed"])
        assert _group_gone(pgid)
    finally:
        _end(pgid)


def test_one_pgid_in_two_files_is_refused(tmp_path, capsys):
    """Two files each holding a true-looking record for one group: a table
    never holds two live children with one group id, so both records are
    untrusted and nothing is signalled. Dropping one file is the control."""
    pgid, before, after = _orphan()
    try:
        _plant(tmp_path, [_group(pgid, "sleep", before, after)], name="a")
        second = _plant(tmp_path, [_group(pgid, "sleep", before, after)], name="b")
        assert _kill_states(capsys) == (1, ["untrusted-record", "untrusted-record"])
        assert not _group_gone(pgid, 0.3)
        assert len(_sidecars()) == 2
        second.unlink()
        assert _kill_states(capsys) == (0, ["killed"])
        assert _group_gone(pgid)
    finally:
        _end(pgid)


def test_a_file_over_the_group_cap_is_refused_whole(tmp_path, capsys):
    """A file recording more groups than a table could hold is refused whole,
    its one true record included. The control is that record alone."""
    from revl.proc_residue import MAX_GROUPS_PER_FILE
    pgid, before, after = _orphan()
    try:
        filler = [_group(10_000_000 + i, "sleep", before, after)
                  for i in range(MAX_GROUPS_PER_FILE)]
        path = _plant(tmp_path, [_group(pgid, "sleep", before, after)] + filler)
        code, report = _recover(capsys, "--procs", "--kill")
        [entry] = report["files"]
        assert entry["state"] == "untrusted" and "groups" in entry["why"]
        assert code == 1 and not _group_gone(pgid, 0.3)
        assert path.exists()
        path.unlink()
        _plant(tmp_path, [_group(pgid, "sleep", before, after)])
        assert _kill_states(capsys) == (0, ["killed"])
    finally:
        _end(pgid)


class _Group:
    """A fake process group for `_end_group`: how it answers each signal,
    and when it empties. `reaped_after` counts probes (signal 0) answered
    EPERM, as a macOS group holding only unreaped zombies does, before it is
    gone; None never empties."""

    def __init__(self, *, refuse=(), reaped_after=None):
        self.refuse, self.reaped_after, self.sent, self.dead = set(refuse), reaped_after, [], False

    def killpg(self, pgid, sig):
        self.sent.append(int(sig))
        if self.dead:
            raise ProcessLookupError(pgid)
        if int(sig) == signal.SIGTERM:
            return None
        if int(sig) == 0 and self.reaped_after is not None:
            if self.reaped_after <= 0:
                self.dead = True
                raise ProcessLookupError(pgid)
            self.reaped_after -= 1
            raise PermissionError(pgid)
        if int(sig) in self.refuse or int(sig) == 0:
            raise PermissionError(pgid)
        return None


@pytest.mark.parametrize("group,killed,kill_sent", [
    # the leader dies of the TERM; its zombie makes the group refuse the
    # SIGCONT and the probes (EPERM) until it is reaped: killed, no KILL
    (lambda: _Group(refuse={signal.SIGCONT}, reaped_after=3), True, False),
    # reaped only after the grace: the KILL is refused, then it empties
    (lambda: _Group(refuse={signal.SIGCONT, signal.SIGKILL}, reaped_after=10 ** 9), None, True),
    # the control: a group that never empties is not killed
    (lambda: _Group(refuse={signal.SIGCONT}), False, True),
])
def test_a_group_that_refuses_signals_while_it_is_reaped(monkeypatch, group, killed, kill_sent):
    """On macOS a TERMed leader is a zombie until it is reaped, and a group of
    zombies answers EPERM. That is not a failed kill: recover waits, bounded,
    for the group to empty, and reports `kill-failed` only for a group that
    still has members at the end."""
    from revl import proc_residue
    g = group()
    if killed is None:           # empties once the KILL has been tried
        real = g.killpg

        def killpg(pgid, sig):
            if int(sig) == signal.SIGKILL:
                g.reaped_after = 2
            return real(pgid, sig)
        monkeypatch.setattr(proc_residue.os, "killpg", killpg)
        killed = True
    else:
        monkeypatch.setattr(proc_residue.os, "killpg", g.killpg)
    monkeypatch.setattr(proc_residue, "KILL_GRACE_S", 0.2)
    assert proc_residue._end_group(4242) is killed
    assert g.sent[:2] == [signal.SIGTERM, signal.SIGCONT]
    assert (signal.SIGKILL in g.sent) is kill_sent
    if killed:                   # never signalled after it was seen empty
        assert g.sent[-1] == 0 and g.dead


@pytest.mark.parametrize("started,spawned", [
    ("-Infinity", "Infinity"), ("0", "Infinity"), ("NaN", "1"),
])
def test_a_non_finite_window_is_refused(tmp_path, capsys, started, spawned):
    pgid, before, after = _orphan()
    try:
        directory = _state()
        directory.mkdir(mode=0o700, parents=True)
        path = directory / "inf.pgids"
        path.write_text(
            '{"revl_proc": 1, "owner": {"pid": %d, "opened": 0}, "groups": '
            '[{"pgid": %d, "argv0": "sleep", "program": "/bin/sleep", '
            '"started": %s, "spawned": %s}]}' % (_dead_pid(), pgid, started, spawned),
            encoding="utf-8")
        path.chmod(0o600)
        assert _kill_states(capsys) == (1, ["untrusted-record"])
        assert not _group_gone(pgid, 0.3)
        path.unlink()
        _plant(tmp_path, [_group(pgid, "sleep", before, after)])
        assert _kill_states(capsys) == (0, ["killed"])
    finally:
        _end(pgid)


@pytest.mark.parametrize("pgid", [0, 1, -5, "7", True, 2.5])
def test_a_pgid_that_names_no_single_group_is_refused(tmp_path, capsys, pgid):
    """0 would be recover's own group, 1 launchd or init, a negative id a
    broadcast."""
    now = time.time()
    _plant(tmp_path, [{"pgid": pgid, "argv0": "sleep", "program": "/bin/sleep",
                       "started": now, "spawned": now}])
    assert _kill_states(capsys) == (1, ["untrusted-record"])


def test_a_record_under_cwd_under_is_never_acted_on(tmp_path, capsys):
    """A record a child could have written, in its own working tree: `--kill`
    reports it and signals nothing. The same record in the state directory is
    acted on."""
    pgid, before, after = _orphan()
    try:
        work = tmp_path / "work" / ".revl-proc"
        _plant(tmp_path, [_group(pgid, "sleep", before, after)], directory=work)
        code, report = _recover(capsys, "--procs", str(work), "--kill")
        assert "state directory" in report["kill_refused"]
        assert [g["state"] for g in _groups(report)] == ["orphaned"]
        assert code == 1 and not _group_gone(pgid, 0.3)
        assert len(_sidecars(work)) == 1
        assert main(["recover", "--procs", str(work), "--kill"]) == 1
        assert "not killing" in capsys.readouterr().out
        _plant(tmp_path, [_group(pgid, "sleep", before, after)])
        assert _kill_states(capsys) == (0, ["killed"])
        assert _group_gone(pgid)
    finally:
        _end(pgid)


def test_a_leader_running_another_program_is_report_only(tmp_path, capsys):
    """The window matches but the leader runs `sleep`, not the recorded
    program: reported with the manual kill command, not signalled. The
    control, the same group recorded with its program, is killed."""
    pgid, before, after = _orphan()
    try:
        path = _plant(tmp_path, [{**_group(pgid, "cat", before, after),
                                  "program": "/bin/cat"}])
        code, report = _recover(capsys, "--procs", "--kill")
        [row] = _groups(report)
        assert row["state"] == "mismatch" and code == 1
        assert os.path.basename(row["comm"]) == "sleep"
        assert not _group_gone(pgid, 0.3)
        assert main(["recover", "--procs"]) == 1
        assert f"kill -TERM -{pgid}" in capsys.readouterr().out
        path.unlink()
        _plant(tmp_path, [_group(pgid, "sleep", before, after)])
        assert _kill_states(capsys) == (0, ["killed"])
    finally:
        _end(pgid)


def test_a_leaderless_group_is_reported_not_killed(tmp_path, capsys):
    before = time.time()
    leader = subprocess.Popen(["sh", "-c", "sleep 30 & echo $!"], start_new_session=True,
                              stdout=subprocess.PIPE, text=True)
    after = time.time()
    pgid = leader.pid
    try:
        member = int(leader.stdout.readline())
        leader.wait()
        _plant(tmp_path, [_group(pgid, "sh", before, after)])
        code, report = _recover(capsys, "--procs", "--kill")
        [row] = _groups(report)
        assert row["state"] == "leaderless" and row["members"] == [member]
        assert code == 1 and report["residue"] is True
        assert not _group_gone(pgid, 0.3)
        assert len(_sidecars()) == 1      # kept for a later look
        assert main(["recover", "--procs"]) == 1
        assert f"kill -TERM -{pgid}" in capsys.readouterr().out
    finally:
        _end(pgid)


def test_a_running_revls_record_is_left_alone(tmp_path, capsys):
    before = time.time()
    mine = subprocess.Popen(["sleep", "30"], start_new_session=True)
    after = time.time()
    try:
        _plant(tmp_path, [_group(mine.pid, "sleep", before, after)],
               owner_pid=os.getpid(), opened=time.time())
        code, report = _recover(capsys, "--procs", "--kill")
        assert code == 0 and report["files"][0]["state"] == "owner-running"
        assert mine.poll() is None
        assert len(_sidecars()) == 1
    finally:
        mine.kill()
        mine.wait()


@pytest.mark.parametrize("mode", [0o622, 0o606])
def test_a_record_others_may_write_is_not_read(tmp_path, capsys, mode):
    before = time.time()
    mine = subprocess.Popen(["sleep", "30"], start_new_session=True)
    after = time.time()
    try:
        _plant(tmp_path, [_group(mine.pid, "sleep", before, after)], mode=mode)
        code, report = _recover(capsys, "--procs", "--kill")
        assert code == 1 and report["files"][0]["state"] == "untrusted"
        assert mine.poll() is None
    finally:
        mine.kill()
        mine.wait()


def test_no_process_listing_changes_nothing(tmp_path, capsys, monkeypatch):
    """Without `ps` every group would read as ended and `--kill` would drop
    records of groups that still run: recover stops instead."""
    before = time.time()
    mine = subprocess.Popen(["sleep", "30"], start_new_session=True)
    after = time.time()
    try:
        _plant(tmp_path, [_group(mine.pid, "sleep", before, after)])
        empty = tmp_path / "no-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        assert main(["recover", "--procs", "--kill"]) == 1
        assert capsys.readouterr().err.startswith("error: ")
        assert mine.poll() is None
        assert len(_sidecars()) == 1
    finally:
        mine.kill()
        mine.wait()


def test_procs_and_wal_do_not_mix(tmp_path, capsys):
    assert main(["recover", "--procs", str(tmp_path), "--wal", str(tmp_path / "w")]) == 2
    assert main(["recover", "--kill", "--wal", str(tmp_path / "w")]) == 2
    assert main(["recover"]) == 2
    capsys.readouterr()
