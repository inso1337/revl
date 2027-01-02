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
  6. an argv[0] outside the row's `allow` is `Err` and nothing is forked;
  7. argv is never re-parsed by a shell;
  8. the environment and the working directory are the command's own;
  9. `revl audit` lists every verb with its `proc.*` token, and `sh` is still
     the opaque `emission` it was; the ts tier refs every extern.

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

    def make(allow=("sh",), cwd_under=None) -> Host:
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
    counts = [int(n) for n in (tmp_path / "counts").read_text(encoding="utf-8").split()]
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
        {"ProcHost": {"allow": ["sh"], "cwd_under": str(tmp_path)}}), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "revl", "run", "--config", "config.json", "leaver.rvl",
         str(SHELL)],
        input="leave.go()\n", capture_output=True, text=True, cwd=tmp_path, timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    pgid = int((tmp_path / "pgid").read_text(encoding="utf-8").split()[0])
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
    host = host_factory(allow=("/bin/",))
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
    table = h.open_table(["/bin/echo"], str(tmp_path))
    raw = h.run_argv(table, _cmd(["/bin/sh", "-c", "true"]))
    assert raw["ok"] is False
    assert forks == [] and table.spawned == 0
    h.close_table(table)


@needs_cordis
def test_argv_is_never_parsed_by_a_shell(host_factory, tmp_path):
    marker = tmp_path / "injected"
    host = host_factory(allow=("printf",))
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
    host = host_factory(allow=("printf",))
    got = host.call("run", _cmd(["printf", "real"], env={"PATH": str(tmp_path)}))
    assert got.value["out"] == "real"
    assert not marker.exists()


@needs_cordis
def test_the_environment_is_the_commands_own(host_factory, monkeypatch):
    monkeypatch.setenv("REVL_3511_PARENT_ONLY", "leak")
    host = host_factory(allow=("/usr/bin/env",))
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
    host = host_factory(allow=("/bin/pwd",))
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


def test_audit_names_every_crossing_and_sh_is_unchanged(tmp_path, capsys):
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
    assert sh["class"] == "emission" and not sh.get("capabilities")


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
