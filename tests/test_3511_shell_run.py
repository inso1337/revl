"""`stdlib/shell.rvl`'s argv runner and child table (issue #3511), py tier.

`Procs` runs a host command as an argv list with its environment, working
directory and a required bound, and tells an exit code from a signal from the
bound; `start` gives a handle on a running child. `ProcHost` provides it over
`backends/python/revl_shell_host.py`. What this suite pins:

  1. `run(["sh", "-c", "echo hi; exit 3"])` is `Exited(3)` with `out == "hi\\n"`;
  2. `run(["sh", "-c", "sleep 30 & wait"])` with a 200 ms bound is `TimedOut`
     within a second, and nothing of its process group is left;
  3. `run_all` returns in the order asked and runs at most `at_most` at once;
  4. a started child writing 1 MiB completes, and `read_out` drains it;
  5. a child left running at teardown is reported as residue, then reaped,
     and so is the live group of a child whose leader was already reaped;
  6. an argv[0] outside the row's `allow` is `Err` and nothing is forked; the
     row writes `allow` in the boot contract's bound grammar, a relative
     `under` prefix or argv[0] path is refused, a bare name runs as the
     absolute path found on revl's own PATH, and a symlink cannot lead `cwd`
     out of `cwd_under`;
  7. argv is never re-parsed by a shell;
  8. the environment and the working directory are the command's own;
  9. the capture bound is on what is held, `wait` forgets a finished child,
     and a bound above 24 hours is refused;
 10. `revl audit` lists every verb with its `proc.*` token, and `sh` carries
     `proc.sh` (tests/test_3511_shell_recover.py pins its audit row change);
     the ts tier refs every extern.

Every test fails on the base commit: `Procs`, `ProcHost` and the table do not
exist there.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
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


@pytest.fixture(autouse=True)
def _private_state_dir(tmp_path_factory, monkeypatch):
    """A table records its groups in the user's state directory (the crash
    residue sidecar); keep this file's tables out of the real one. Not under
    `tmp_path`, which the rows here use as cwd_under: a state directory
    inside cwd_under gets no sidecar."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


def IN(*values) -> dict:
    """`in [...]` as the compiler lowers it."""
    return {"kind": "in", "values": list(values)}


def UNDER(prefix: str) -> dict:
    """`under "<prefix>"` as the compiler lowers it."""
    return {"kind": "under", "prefix": prefix}


def _cmd(argv, *, cwd="", env=None, inherit_env=False, timeout_ms=5000,
         merge_err=False) -> dict:
    return {"argv": list(argv), "cwd": cwd, "env": dict(env or {}),
            "inherit_env": inherit_env, "timeout_ms": timeout_ms,
            "merge_err": merge_err}


def _tag(value) -> str:
    return type(value).__name__


def _ended(outcome) -> tuple:
    ended = outcome["ended"]
    name = _tag(ended)
    return (name, ended.value) if hasattr(ended, "value") else (name,)


def _group_gone(pgid: int, seconds: float = 2.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


class Host:
    """`ProcHost` loaded in a live session with the row's config."""

    def __init__(self, allow, cwd_under):
        from revl.mcp.session import Session
        self.session = Session()
        self.session.load(copy.deepcopy(IR),
                          {"ProcHost": {"allow": list(allow), "cwd_under": cwd_under}})
        self.report: dict | None = None

    def call(self, method: str, *args):
        return self.session.call("proc", method, list(args), raw=True)["result"]

    def unload(self) -> dict:
        self.report = self.session.unload()
        return self.report


@pytest.fixture
def host_factory(tmp_path):
    made: list[Host] = []

    def make(allow=(IN("sh"),), cwd_under=None) -> Host:
        host = Host(allow, str(tmp_path) if cwd_under is None else cwd_under)
        made.append(host)
        return host

    yield make
    for host in made:
        if host.report is None:
            host.unload()


# ---------------------------------------------------------------------------
# run: the outcome
# ---------------------------------------------------------------------------

@needs_cordis
def test_run_reports_the_exit_code_and_the_output(host_factory):
    host = host_factory()
    got = host.call("run", _cmd(["sh", "-c", "echo hi; echo oops >&2; exit 3"]))
    assert _tag(got) == "Ok", got
    assert _ended(got.value) == ("Exited", 3)
    assert got.value["out"] == "hi\n"
    assert got.value["err"] == "oops\n"
    merged = host.call("run", _cmd(["sh", "-c", "echo hi; echo oops >&2"], merge_err=True))
    assert merged.value["out"] == "hi\noops\n"
    assert merged.value["err"] == ""


@needs_cordis
def test_a_signal_is_told_from_an_exit(host_factory):
    host = host_factory()
    got = host.call("run", _cmd(["sh", "-c", "kill -TERM $$"]))
    assert _ended(got.value) == ("Signaled", 15)


@needs_cordis
def test_a_timeout_kills_the_whole_process_group(host_factory):
    host = host_factory()
    began = time.monotonic()
    got = host.call("run", _cmd(["sh", "-c", "echo $$; sleep 30 & wait"], timeout_ms=200))
    took = time.monotonic() - began
    assert _ended(got.value) == ("TimedOut",)
    assert took < 1.5, took
    pgid = int(got.value["out"].split()[0])
    assert _group_gone(pgid), "the backgrounded sleep outlived the bound"


@needs_cordis
def test_a_bound_is_required(host_factory):
    host = host_factory()
    got = host.call("run", _cmd(["sh", "-c", "true"], timeout_ms=0))
    assert _tag(got) == "Err"
    assert "there is no unbounded run" in got.value


@needs_cordis
def test_what_the_leader_leaves_behind_dies_when_run_returns(host_factory):
    host = host_factory()
    got = host.call("run", _cmd(["sh", "-c", "echo $$; sleep 30 > /dev/null &"]))
    assert _ended(got.value) == ("Exited", 0)
    assert _group_gone(int(got.value["out"].split()[0]))


@needs_cordis
def test_run_all_keeps_the_order_asked_and_the_width(host_factory, tmp_path):
    host = host_factory()
    live = tmp_path / "live"
    live.mkdir()
    # each command counts the commands running beside it (itself included)
    probe = ("touch live/$$; ls live | wc -l >> counts; sleep {0}; rm live/$$; echo {1}")
    cmds = [_cmd(["sh", "-c", probe.format(0.4, "a")]),
            _cmd(["sh", "-c", probe.format(0.1, "b")]),
            _cmd(["sh", "-c", probe.format(0.4, "c")]),
            _cmd(["sh", "-c", probe.format(0.1, "d")])]
    got = host.call("run_all", cmds, 2)
    assert [r.value["out"] for r in got] == ["a\n", "b\n", "c\n", "d\n"]
    counts = [int(n) for n in (tmp_path / "counts").read_text().split()]
    assert max(counts) == 2, counts


# ---------------------------------------------------------------------------
# start: the handle
# ---------------------------------------------------------------------------

@needs_cordis
def test_a_started_child_that_writes_a_mebibyte_completes(host_factory):
    host = host_factory()
    child = host.call("start", _cmd(["sh", "-c", "head -c 1048576 /dev/zero | tr '\\0' x"]))
    assert _tag(child) == "Ok", child
    done = host.call("wait", child.value, 5000)
    assert done is not None, "an Opt's Some is the value itself on py"
    assert _ended(done) == ("Exited", 0)
    assert done["out"] == "x" * 1048576


@needs_cordis
def test_read_out_drains_a_running_child(host_factory):
    host = host_factory()
    child = host.call("start", _cmd(["sh", "-c", "head -c 300000 /dev/zero | tr '\\0' y; sleep 30"],
                                    timeout_ms=60000)).value
    heard = ""
    deadline = time.monotonic() + 5
    while len(heard) < 300000 and time.monotonic() < deadline:
        heard += host.call("read_out", child, 65536)
        time.sleep(0.01)
    assert heard == "y" * 300000
    assert host.call("wait", child, 50) is None     # None: still running
    assert host.call("signal", child, host_sig(host, "SigTerm")) is True
    ended = host.call("wait", child, 5000)
    assert _ended(ended) == ("Signaled", 15)


def host_sig(host: Host, name: str):
    """A `Sig` value of the running program, built from its own module."""
    provided = host.session._driver._namespace()["proc"]
    return getattr(sys.modules[type(provided).__module__], name)()


@needs_cordis
def test_a_started_child_dies_at_its_bound(host_factory):
    host = host_factory()
    child = host.call("start", _cmd(["sh", "-c", "sleep 30"], timeout_ms=200)).value
    ended = host.call("wait", child, 3000)
    assert _ended(ended) == ("TimedOut",)


@needs_cordis
def test_a_child_left_running_at_teardown_is_residue_then_reaped(host_factory):
    host = host_factory()
    child = host.call("start", _cmd(["sh", "-c", "echo $$; sleep 30 & wait"], timeout_ms=60000)).value
    pgid = int(_read_until(host, child, "\n").split()[0])
    report = host.unload()
    assert report["checks"].get("children") is False
    assert report["noResidue"] is False
    (record,) = report["detail"]["children"]
    assert record["pgid"] == pgid
    assert record["leader"] == "running"
    assert f"process group {pgid}" in record["line"]
    assert _group_gone(pgid)


@needs_cordis
def test_a_reaped_leaders_live_group_is_residue_then_reaped(host_factory):
    host = host_factory()
    child = host.call("start", _cmd(["sh", "-c", "echo $$; sleep 30 > /dev/null &"],
                                    timeout_ms=60000)).value
    done = host.call("wait", child, 5000)
    assert _ended(done) == ("Exited", 0)
    pgid = int(done["out"].split()[0])
    report = host.unload()
    (record,) = report["detail"]["children"]
    assert (record["pgid"], record["leader"]) == (pgid, "reaped")
    assert _group_gone(pgid)


@needs_cordis
def test_a_clean_teardown_reports_no_children(host_factory):
    host = host_factory()
    host.call("run", _cmd(["sh", "-c", "true"]))
    report = host.unload()
    assert "children" not in report["checks"]
    assert report["noResidue"] is True


LEAVER = '''\
use "stdlib/shell.rvl" { Procs, Cmd }

service Leave { emission fn go() -> Str }

component Leaver requires proc: Procs provides leave: Leave {
  provide leave {
    fn go() {
      let r = emit proc.start({ argv: ["sh", "-c", "echo $$ > pgid; echo up; sleep 30 & wait"],
                                cwd: "", env: Map.empty(), inherit_env: false,
                                timeout_ms: 60000, merge_err: false })
      let child = match r { Ok(c) => c, Err(_) => 0 }
      // hold the call until the child has written its group id
      var heard = ""
      var tries = 0
      while (heard == "" && child != 0 && tries < 500) {
        let none = emit proc.wait(child, 10)
        heard = emit proc.read_out(child, 64)
        tries = tries + 1
      }
      return heard
    }
  }
}
'''


@needs_cordis
def test_revl_run_reports_a_child_left_at_teardown_then_reaps_it(tmp_path):
    """`revl run`'s teardown names the killed group as a FAIL check, and the
    run does not claim it left nothing behind."""
    import subprocess
    (tmp_path / "leaver.rvl").write_text(LEAVER, encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps(
        {"ProcHost": {"allow": [IN("sh")], "cwd_under": str(tmp_path)}}), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "revl", "run", "--config", "config.json", "leaver.rvl",
         str(SHELL)],
        input="leave.go()\n", capture_output=True, text=True, cwd=tmp_path, timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    pgid = int((tmp_path / "pgid").read_text().split()[0])
    lines = [line for line in done.stdout.splitlines() if "children" in line]
    assert len(lines) == 1, done.stdout[-2000:]
    assert "FAIL" in lines[0] and f"process group {pgid}" in lines[0]
    assert "RESIDUE LEFT" in done.stdout
    assert _group_gone(pgid)


def _read_until(host: Host, child, mark: str, seconds: float = 5.0) -> str:
    heard = ""
    deadline = time.monotonic() + seconds
    while mark not in heard and time.monotonic() < deadline:
        heard += host.call("read_out", child, 4096)
        time.sleep(0.01)
    return heard


# ---------------------------------------------------------------------------
# the gates: allow, argv, env, cwd
# ---------------------------------------------------------------------------

@needs_cordis
def test_an_argv0_outside_allow_is_refused_and_nothing_is_forked(host_factory, tmp_path):
    marker = tmp_path / "forked"
    host = host_factory(allow=(UNDER("/bin/"),))
    for argv in (["touch", str(marker)],
                 ["/usr/bin/touch", str(marker)],
                 ["/bin/../usr/bin/touch", str(marker)]):
        for verb in ("run", "start"):
            got = host.call(verb, _cmd(argv))
            assert _tag(got) == "Err", (verb, argv)
            assert "is outside the row's allow bound" in got.value
            assert 'under "/bin/"' in got.value
    assert not marker.exists()


@needs_cordis
def test_an_empty_allow_admits_nothing(host_factory):
    host = host_factory(allow=())
    got = host.call("run", _cmd(["sh", "-c", "true"]))
    assert _tag(got) == "Err"
    assert "admits nothing" in got.value


def test_a_refused_command_never_reaches_the_fork(tmp_path, monkeypatch):
    import subprocess

    import revl_shell_host as h
    forks: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: forks.append(a))
    table = h.open_table([IN("/bin/echo")], str(tmp_path))
    raw = h.run_argv(table, _cmd(["/bin/sh", "-c", "true"]))
    assert raw["ok"] is False
    assert forks == [] and table.spawned == 0
    h.close_table(table)


@needs_cordis
def test_argv_is_never_parsed_by_a_shell(host_factory, tmp_path):
    marker = tmp_path / "injected"
    host = host_factory(allow=(IN("printf"),))
    hostile = f"a b; touch {marker} $(touch {marker}) `touch {marker}`"
    got = host.call("run", _cmd(["printf", "%s|", hostile, "two words"], inherit_env=True))
    assert got.value["out"] == f"{hostile}|two words|"
    assert not marker.exists()


@needs_cordis
def test_the_commands_path_cannot_swap_the_admitted_program(host_factory, tmp_path):
    marker = tmp_path / "swapped"
    fake = tmp_path / "printf"
    fake.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    fake.chmod(0o755)
    host = host_factory(allow=(IN("printf"),))
    got = host.call("run", _cmd(["printf", "real"], env={"PATH": str(tmp_path)}))
    assert got.value["out"] == "real"
    assert not marker.exists()


@needs_cordis
def test_the_environment_is_the_commands_own(host_factory, monkeypatch):
    monkeypatch.setenv("REVL_3511_PARENT_ONLY", "leak")
    host = host_factory(allow=(IN("/usr/bin/env"),))
    alone = host.call("run", _cmd(["/usr/bin/env"], env={"WHO": "revl"}))
    assert alone.value["out"].splitlines() == ["WHO=revl"]
    laid = host.call("run", _cmd(["/usr/bin/env"], env={"WHO": "revl"}, inherit_env=True))
    lines = laid.value["out"].splitlines()
    assert "WHO=revl" in lines and "REVL_3511_PARENT_ONLY=leak" in lines


@needs_cordis
def test_the_working_directory_is_stated_and_confined(host_factory, tmp_path):
    inside = tmp_path / "inside"
    inside.mkdir()
    real = os.path.realpath(inside)
    host = host_factory(allow=(IN("/bin/pwd"),))
    here = host.call("run", _cmd(["/bin/pwd"], cwd=str(inside)))
    assert os.path.realpath(here.value["out"].strip()) == real
    root = host.call("run", _cmd(["/bin/pwd"]))
    assert os.path.realpath(root.value["out"].strip()) == os.path.realpath(tmp_path)
    out = host.call("run", _cmd(["/bin/pwd"], cwd="/"))
    assert _tag(out) == "Err" and "is outside the row's cwd_under" in out.value
    climb = host.call("run", _cmd(["/bin/pwd"], cwd=f"{tmp_path}/inside/../.."))
    assert _tag(climb) == "Err"


@needs_cordis
def test_no_working_directory_is_refused_not_inherited(host_factory):
    host = host_factory(cwd_under="")
    got = host.call("run", _cmd(["sh", "-c", "pwd"]))
    assert _tag(got) == "Err"
    assert "no working directory" in got.value


# ---------------------------------------------------------------------------
# the row's `allow` in the boot contract's bound grammar
# ---------------------------------------------------------------------------

ROW = """
composition App {
  row @proc from "stdlib/shell.rvl" provides proc
    config { allow: [under "/usr/bin/", in ["sh", "/bin/pwd"]], cwd_under: "%s" }
}
"""


def test_a_row_writes_allow_in_the_bound_grammar(tmp_path):
    from revl.composition import resolve_file
    doc = tmp_path / "app.rvl"
    doc.write_text(ROW % tmp_path, encoding="utf-8")
    (row,) = resolve_file(str(doc), str(tmp_path)).rows
    assert row.config["allow"] == [UNDER("/usr/bin/"), IN("sh", "/bin/pwd")]


@pytest.mark.parametrize("allow", ['["sh"]', '[under "tools/"]', '[in ["sh"], "sh"]'])
def test_a_row_allow_outside_the_bound_grammar_is_refused(tmp_path, allow):
    from revl.composition import resolve_file
    from revl.errors import RevlError
    doc = tmp_path / "app.rvl"
    doc.write_text(f"""
composition App {{
  row @proc from "stdlib/shell.rvl" provides proc config {{ allow: {allow} }}
}}
""", encoding="utf-8")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    text = str(caught.value)
    assert ("relative prefix" in text) if "under" in allow else ("List[Bound]" in text), text


@needs_cordis
def test_the_row_config_reaches_the_table(tmp_path):
    from revl.composition import compile_composition
    from revl.mcp.session import Session
    doc = tmp_path / "app.rvl"
    doc.write_text(ROW % tmp_path, encoding="utf-8")
    session = Session()
    session.load(compile_composition(str(doc), str(tmp_path)))
    try:
        ok = session.call("proc", "run", [_cmd(["/bin/pwd"])], raw=True)["result"]
        assert os.path.realpath(ok.value["out"].strip()) == os.path.realpath(tmp_path)
        no = session.call("proc", "run", [_cmd(["/bin/echo", "x"])], raw=True)["result"]
        assert _tag(no) == "Err"
        assert 'under "/usr/bin/", in ["sh", "/bin/pwd"]' in no.value
    finally:
        session.unload()


# ---------------------------------------------------------------------------
# security review: paths, PATH, symlinks, the capture bound, wait, the bound
# ---------------------------------------------------------------------------

def _host():
    import revl_shell_host as h
    return h


def test_a_relative_under_prefix_or_path_is_refused(tmp_path):
    h = _host()
    for allow in ([UNDER("tools/")], [IN("tools/x")]):
        with pytest.raises(ValueError):
            h.open_table(allow, str(tmp_path))
    (tmp_path / "tools").mkdir()
    marker = tmp_path / "ran"
    tool = tmp_path / "tools" / "x"
    tool.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    tool.chmod(0o755)
    table = h.open_table([UNDER(str(tmp_path) + "/")], str(tmp_path))
    try:
        raw = h.run_argv(table, _cmd(["tools/x"], cwd=str(tmp_path)))
        assert raw["ok"] is False and "is a relative path" in raw["why"]
        assert not marker.exists() and table.spawned == 0
    finally:
        h.close_table(table)


def test_a_relative_path_entry_on_revls_path_is_skipped(tmp_path, monkeypatch):
    h = _host()
    marker = tmp_path / "swapped"
    fake = tmp_path / "printf"
    fake.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    fake.chmod(0o755)
    # `.` first on revl's own PATH, run from the directory holding the fake
    monkeypatch.setenv("PATH", "." + os.pathsep + os.environ["PATH"])
    monkeypatch.chdir(tmp_path)
    table = h.open_table([IN("printf")], str(tmp_path))
    try:
        raw = h.run_argv(table, _cmd(["printf", "real"]))
        assert raw["out"] == "real"
        assert not marker.exists()
    finally:
        h.close_table(table)


def test_a_symlink_cannot_lead_cwd_out_of_cwd_under(tmp_path):
    h = _host()
    (tmp_path / "work").mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "work" / "esc").symlink_to(tmp_path / "outside")
    table = h.open_table([IN("/bin/pwd")], str(tmp_path / "work"))
    try:
        raw = h.run_argv(table, _cmd(["/bin/pwd"], cwd=str(tmp_path / "work" / "esc")))
        assert raw["ok"] is False and "is outside the row's cwd_under" in raw["why"]
        assert table.spawned == 0
    finally:
        h.close_table(table)


def test_the_capture_bound_is_on_what_is_held(tmp_path):
    h = _host()
    table = h.open_table([IN("sh")], str(tmp_path))
    total = h.OUT_BOUND + 4 * 1024 * 1024
    try:
        child = h.start(table, _cmd(["sh", "-c", f"head -c {total} /dev/zero | tr '\\0' a"],
                                    timeout_ms=60000))["child"]
        got = 0
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            got += len(h.read_out(table, child, 1 << 20))
            ended = h.wait(table, child, 20)
            if ended["done"]:
                got += len(ended["out"])      # what read_out had not consumed
                break
        assert got == total
        assert "dropped" not in ended["out"]
    finally:
        h.close_table(table)


def test_wait_forgets_a_finished_child(tmp_path):
    h = _host()
    table = h.open_table([IN("sh")], str(tmp_path))
    try:
        child = h.start(table, _cmd(["sh", "-c", "echo done"]))["child"]
        first = h.wait(table, child, 5000)
        assert first["done"] and first["out"] == "done\n"
        assert child not in table.children
        again = h.wait(table, child, 10)
        assert again["ok"] is False and "no child" in again["why"]
    finally:
        h.close_table(table)


@pytest.mark.parametrize("timeout_ms", [24 * 60 * 60 * 1000 + 1, 2 ** 62])
def test_a_bound_above_the_maximum_is_refused(tmp_path, timeout_ms):
    h = _host()
    table = h.open_table([IN("sh")], str(tmp_path))
    try:
        for verb in (h.run_argv, h.start):
            raw = verb(table, _cmd(["sh", "-c", "true"], timeout_ms=timeout_ms))
            assert raw["ok"] is False and "maximum" in raw["why"]
        assert table.spawned == 0
    finally:
        h.close_table(table)


# ---------------------------------------------------------------------------
# audit, ts refs, and `sh`
# ---------------------------------------------------------------------------

CONSUMER = '''\
use "stdlib/shell.rvl" { Procs, Cmd }

service Check { emission fn go() -> Int }

component Checker requires proc: Procs provides check: Check {
  provide check {
    fn go() {
      let r = emit proc.start({ argv: ["pytest"], cwd: "", env: Map.empty(),
                                inherit_env: false, timeout_ms: 1000,
                                merge_err: true })
      return match r { Ok(c) => c, Err(_) => 0 }
    }
  }
}
'''

CROSSINGS = {
    "proc_run": ("emission", ["proc.run"]),
    "proc_run_all": ("emission", ["proc.run"]),
    "proc_start": ("emission", ["proc.start"]),
    "proc_signal": ("emission", ["proc.signal"]),
    "proc_wait": ("emission", ["proc.wait"]),
    "proc_read_out": ("emission", ["proc.wait"]),
    "proc_open": ("acquire", []),
    "proc_close": ("acquire", []),
}


def test_audit_names_every_crossing_and_sh_carries_proc_sh(tmp_path, capsys):
    consumer = tmp_path / "checker.rvl"
    consumer.write_text(CONSUMER, encoding="utf-8")
    assert main(["audit", str(consumer), str(SHELL), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    externs = {row["name"]: row for row in document["boundary"]["ProcHost"]["externs"]}
    for name, (klass, caps) in CROSSINGS.items():
        assert externs[name]["class"] == klass, name
        assert externs[name].get("capabilities", []) == caps, name
        assert externs[name]["backends"] == ["py", "ts"], name
    assert main(["audit", str(consumer), str(SHELL)]) == 0
    text = capsys.readouterr().out
    assert "proc_start [proc.start] (emission, py+ts)" in text
    assert "proc_close (acquire, py+ts)" in text
    sh = {e["name"]: e for e in IR["externs"]}["sh"]
    assert sh["class"] == "emission" and sh.get("capabilities") == ["proc.sh"]


TS_ENGINE = "backends/typescript/revl_shell_host_ts.ts"
TS_REFS = {
    "proc_open": "openTable", "proc_close": "closeTable", "settled": "settled",
    "proc_run": "runArgv", "proc_run_all": "runAll", "proc_start": "start",
    "proc_signal": "signal", "proc_wait": "wait", "proc_read_out": "readOut",
}


def test_every_extern_refs_the_ts_table():
    digest = hashlib.sha256((ROOT / TS_ENGINE).read_bytes()).hexdigest()
    externs = {e["name"]: e for e in IR["externs"]}
    for name, symbol in TS_REFS.items():
        assert externs[name]["refs"]["ts"] == {"symbol": symbol, "path": TS_ENGINE,
                                               "sha256": digest, "root": "stdlib"}, name


def test_the_table_is_a_trusted_stdlib_host_module():
    from revl.stdlib_hosts import STDLIB_HOST_MODULES
    assert "revl_shell_host" in STDLIB_HOST_MODULES
    import revl_shell_host as h
    assert callable(h.open_table) and callable(h.take_residue)
    # the module still backs `sh`, unchanged: one shell line, stderr folded in
    assert h.run_opaque("echo hi; echo there >&2") == "hi\nthere\n"
