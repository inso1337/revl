"""Issue #3438: `revl call`, one operation called once with an exit status.

WHAT WAS MISSING. Nothing booted a composition, called one operation with
typed arguments, printed the value as data, tore down and returned the outcome
as the exit status. `revl run` evaluates a Python expression at a prompt and
prints an object repr; `revl act` exits 0 on an `Err`. An operator command
therefore needed a serve / POST / stop wrapper just to get an exit code.

WHAT HOLDS NOW. `revl call FILES... key.method [ARG...]`:

  * before boot, `key.method` is resolved against the IR and an unknown key or
    operation is refused with exit 2 naming the operations the key provides;
  * the arguments are parsed against the declared parameter types and a
    mismatch is refused with exit 2 naming the parameter, still before boot;
  * a `Secret` parameter is refused on the command line (exit 2);
  * stdout carries exactly the result as JSON (an `Ok` unwrapped, a `Unit`
    nothing); the lifecycle trace goes to stderr (`--quiet` silences it);
  * exit 0 for a value or `Ok`, 1 for `Err` (its payload on stderr) or a
    failed boot; the composition is torn down either way;
  * there is no gate by default, so an `Err` keeps its effects; `--gate` runs
    the call as one `revl act` action and aborts it on `Err`, which undoes the
    witnessed effects.

Each check is a real `python -m revl call` subprocess on the py tier.
"""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the py tier needs the cordis-py runtime (backends/python/setup.sh)",
)

SOURCE = """type Stash = { path: Str, bak: Str }
type FsError = { code: Str }
extern pure fn unstash(w: Stash) -> Unit = @py {
    import os
    if os.path.exists(w['bak']):
        os.replace(w['bak'], w['path'])
    return
}
extern witnessed[fs] fn stash_path(p: Str) -> Result[Stash, FsError]
  undo unstash(result) = @py {
    import os
    bak = p + '.bak'
    os.replace(p, bak)
    return Ok({'path': p, 'bak': bak})
}
service Launcher {
  fn start(name: Str) -> Result[Int, Str]
  fn double(count: Int) -> Int
  fn login(token: Secret[Str]) -> Bool
  fn nothing()
  emission fn stash_then_fail(p: Str) -> Result[Int, Str]
}
component L provides launcher: Launcher {
  provide launcher {
    fn start(name) {
      if (name == "bad") { return Err("no") }
      return Ok(3)
    }
    fn double(count) = count * 2
    fn login(token) = true
    fn nothing() { }
    fn stash_then_fail(p) {
      effect stash_path(p)
      return Err("no")
    }
  }
}
"""

#: the #3436 boot failure: the host body spells `true`, so `Once` settles
#: FAILED while loading.
BOOT_FAIL = """pub extern emission[store] fn broken() -> Result[Bool, Str]
  = @py {
    return Ok(true)
  }
service Run { emission fn once() -> Result[Bool, Str] }
component R provides run: Run {
  provide run {
    fn once() { return emit broken() }
  }
}
component Once requires run: Run { emit run.once() }
"""

#: a `Secret` reached through a record field, a list element, a variant
#: payload and a nested record under an `Opt`
NESTED_SECRET = """type Cred = { user: Str, pw: Secret[Str] }
type Box = Has(Secret[Str]) | Empty
type Wrap = { inner: Cred }
service S {
  fn rec(c: Cred) -> Int
  fn lst(xs: List[Secret[Str]]) -> Int
  fn boxed(b: Box) -> Int
  fn nest(w: Opt[Wrap]) -> Int
  fn plain(n: Int) -> Int
}
component C provides s: S {
  provide s {
    fn rec(c) = 1
    fn lst(xs) = 1
    fn boxed(b) = 1
    fn nest(w) = 1
    fn plain(n) = n
  }
}
"""

#: a body that blocks long enough to be interrupted
NAP = """extern emission fn nap(ms: Int) -> Int = @py {
    import time
    time.sleep(ms / 1000)
    return ms
}
service P { emission fn nap(ms: Int) -> Int }
component C provides p: P {
  provide p { fn nap(ms) { let n = emit nap(ms)  return n } }
}
"""

#: a witnessed file move, then a body that blocks: the gated call to stop
GATED_NAP = """type Stash = { path: Str, bak: Str }
type FsError = { code: Str }
extern pure fn unstash(w: Stash) -> Unit = @py {
    import os
    if os.path.exists(w['bak']):
        os.replace(w['bak'], w['path'])
    return
}
extern witnessed[fs] fn stash_path(p: Str) -> Result[Stash, FsError]
  undo unstash(result) = @py {
    import os
    bak = p + '.bak'
    os.replace(p, bak)
    return Ok({'path': p, 'bak': bak})
}
extern local fn nap(ms: Int) -> Int = @py {
    import time
    time.sleep(ms / 1000)
    return ms
}
service G { emission fn stash_nap(p: Str, ms: Int) -> Int }
component C provides g: G {
  provide g {
    fn stash_nap(p, ms) {
      effect stash_path(p)
      let n = nap(ms)
      return n
    }
  }
}
"""

#: polymorphic recursion: each level names the type at a bigger argument
POLY = """type Lst[T] = { head: T, next: Opt[Lst[List[T]]] }
service S { fn count(xs: Lst[Int]) -> Int }
component C provides s: S { provide s { fn count(xs) = 1 } }
"""

DEADLINE_S = 120
LOADED = "== load composition =="


def _call(tmp_path, *argv, source: str = SOURCE,
          stdin: str | None = None) -> subprocess.CompletedProcess:
    rvl = tmp_path / "op.rvl"
    rvl.write_text(source, encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", ""))
               if p)}
    return subprocess.run(
        [sys.executable, "-P", "-m", "revl", "call", str(rvl), *argv],
        input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True, text=True,
        timeout=DEADLINE_S, cwd=str(tmp_path), env=env)


def test_ok_prints_the_unwrapped_value_and_exits_zero(tmp_path):
    proc = _call(tmp_path, "launcher.start", "good")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout == "3\n", proc.stdout
    # the lifecycle trace is on stderr, and the composition was torn down
    assert LOADED in proc.stderr, proc.stderr
    assert "UNLOADING -> DISPOSED" in proc.stderr, proc.stderr


def test_err_exits_one_with_the_payload_on_stderr(tmp_path):
    proc = _call(tmp_path, "launcher.start", "bad", "--quiet")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert proc.stdout == "", proc.stdout
    assert proc.stderr.strip() == "no", proc.stderr


def test_quiet_leaves_one_line_on_stdout_and_nothing_on_stderr(tmp_path):
    proc = _call(tmp_path, "launcher.double", "4", "--quiet")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout == "8\n", proc.stdout
    assert proc.stderr == "", proc.stderr


def test_unit_result_prints_nothing(tmp_path):
    proc = _call(tmp_path, "launcher.nothing", "--quiet")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout == "", proc.stdout


def test_wrongly_typed_argument_is_refused_before_boot(tmp_path):
    proc = _call(tmp_path, "launcher.double", "abc")
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "count" in proc.stderr, proc.stderr
    assert LOADED not in proc.stdout + proc.stderr


def test_unknown_operation_is_refused_before_boot_naming_what_exists(tmp_path):
    proc = _call(tmp_path, "launcher.stop")
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "`launcher.stop` is not an operation of `launcher`" in proc.stderr
    assert "start" in proc.stderr and "double" in proc.stderr, proc.stderr
    assert "UNKNOWN_OPERATION" in proc.stderr, proc.stderr
    assert LOADED not in proc.stdout + proc.stderr


def test_unknown_key_is_refused_before_boot_naming_the_keys(tmp_path):
    proc = _call(tmp_path, "nope.start")
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "nope" in proc.stderr and "launcher" in proc.stderr, proc.stderr
    assert LOADED not in proc.stdout + proc.stderr


def test_secret_parameter_is_refused_on_the_command_line(tmp_path):
    proc = _call(tmp_path, "launcher.login", "hunter2")
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "token" in proc.stderr and "secret" in proc.stderr, proc.stderr
    assert "hunter2" not in proc.stdout + proc.stderr
    assert LOADED not in proc.stdout + proc.stderr


def test_a_secret_comes_through_args_json_on_stdin(tmp_path):
    proc = _call(tmp_path, "launcher.login", "--args-json", "-", "--quiet",
                 stdin='{"token": "hunter2"}')
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout == "true\n", proc.stdout


def test_an_argument_binds_by_name(tmp_path):
    proc = _call(tmp_path, "launcher.double", "--arg", "count=21", "--quiet")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout == "42\n", proc.stdout


def test_failed_boot_exits_one(tmp_path):
    proc = _call(tmp_path, "run.once", source=BOOT_FAIL)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "component(s) FAILED: Once" in proc.stderr, proc.stderr
    assert proc.stdout == "", proc.stdout


def test_without_gate_an_err_keeps_its_effects(tmp_path):
    target = tmp_path / "artifact.txt"
    target.write_text("deliverable", encoding="utf-8")
    proc = _call(tmp_path, "launcher.stash_then_fail", str(target), "--quiet")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert not target.exists() and (tmp_path / "artifact.txt.bak").exists()


def test_gate_aborts_an_err_and_undoes_the_witnessed_write(tmp_path):
    target = tmp_path / "artifact.txt"
    target.write_text("deliverable", encoding="utf-8")
    proc = _call(tmp_path, "launcher.stash_then_fail", str(target), "--gate",
                 "--wal", str(tmp_path / "call.wal"), "--quiet")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert proc.stdout == "", proc.stdout
    assert target.read_text(encoding="utf-8") == "deliverable"
    assert not (tmp_path / "artifact.txt.bak").exists()


def test_gate_commits_an_ok(tmp_path):
    proc = _call(tmp_path, "launcher.start", "good", "--gate",
                 "--wal", str(tmp_path / "call.wal"), "--quiet")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout == "3\n", proc.stdout


@pytest.mark.parametrize("op,arg", [
    ("s.rec", '{"user": "u", "pw": "hunter2"}'),
    ("s.lst", '["hunter2"]'),
    ("s.boxed", '{"$kind": "Has", "$value": "hunter2"}'),
    ("s.nest", '{"inner": {"user": "u", "pw": "hunter2"}}'),
])
def test_a_secret_nested_in_the_type_is_refused_on_the_command_line(
        tmp_path, op, arg):
    proc = _call(tmp_path, op, arg, source=NESTED_SECRET)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "secret" in proc.stderr and "G-SECRET" in proc.stderr, proc.stderr
    assert "hunter2" not in proc.stdout + proc.stderr
    assert LOADED not in proc.stdout + proc.stderr


def test_a_malformed_argument_is_not_echoed(tmp_path):
    # a broken JSON record holding a secret, on a parameter with no secret in
    # its type, and a mistyped scalar: neither text reaches the output
    proc = _call(tmp_path, "s.plain", '{"pw": "hunter2"', source=NESTED_SECRET)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "n expected Int" in proc.stderr, proc.stderr
    assert "hunter2" not in proc.stdout + proc.stderr
    proc = _call(tmp_path, "s.plain", "--arg", "hunter2", source=NESTED_SECRET)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "hunter2" not in proc.stdout + proc.stderr
    proc = _call(tmp_path, "s.plain", "--arg", "pw:hunter2=1",
                 source=NESTED_SECRET)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "hunter2" not in proc.stdout + proc.stderr




def _start(tmp_path, source: str, *argv, live: bool = True) -> subprocess.Popen:
    """`revl call` started in the background. With `live`, returned once the
    composition is live and the call is running (stderr read up to `LOADING
    -> ACTIVE`); without it, at once (the gated path streams no trace)."""
    rvl = tmp_path / "op.rvl"
    rvl.write_text(source, encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", ""))
               if p)}
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "revl", "call", str(rvl), *argv],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, cwd=str(tmp_path), env=env)
    seen = []
    deadline = time.monotonic() + DEADLINE_S
    while live and time.monotonic() < deadline:
        line = proc.stderr.readline()
        if not line:
            break
        seen.append(line)
        if "LOADING -> ACTIVE" in line:
            break
    if live:
        assert any("LOADING -> ACTIVE" in s for s in seen), "".join(seen)
        time.sleep(1.0)
    proc.seen = "".join(seen)
    return proc


def test_one_interrupt_discards_the_result_and_exits_130(tmp_path):
    proc = _start(tmp_path, NAP, "p.nap", "2500")
    proc.send_signal(signal.SIGINT)
    out, err = proc.communicate(timeout=DEADLINE_S)
    err = proc.seen + err
    assert proc.returncode == 130, (out, err)
    assert out == "", out
    assert "UNLOADING -> DISPOSED" in err, err
    assert "interrupted" in err, err


def test_a_second_interrupt_stops_a_blocking_body_at_once(tmp_path):
    proc = _start(tmp_path, NAP, "p.nap", "30000")
    began = time.monotonic()
    proc.send_signal(signal.SIGINT)
    time.sleep(0.3)
    proc.send_signal(signal.SIGINT)
    out, err = proc.communicate(timeout=DEADLINE_S)
    elapsed = time.monotonic() - began
    err = proc.seen + err
    assert elapsed < 2.0, (elapsed, err)
    assert proc.returncode == 130, (out, err)
    assert out == "", out
    assert "UNLOADING -> DISPOSED" in err, err


def test_an_interrupted_gated_call_undoes_its_witnessed_effects(tmp_path):
    target = tmp_path / "artifact.txt"
    target.write_text("deliverable", encoding="utf-8")
    proc = _start(tmp_path, GATED_NAP, "g.stash_nap", str(target), "30000",
                  "--gate", "--wal", str(tmp_path / "call.wal"), live=False)
    # the move has happened before the body blocks
    deadline = time.monotonic() + DEADLINE_S
    while target.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert (tmp_path / "artifact.txt.bak").exists()
    time.sleep(0.5)
    began = time.monotonic()
    proc.send_signal(signal.SIGINT)
    out, err = proc.communicate(timeout=DEADLINE_S)
    assert time.monotonic() - began < 5.0, err
    assert proc.returncode == 130, (out, err)
    assert out == "", out
    assert "Traceback" not in err, err
    assert target.read_text(encoding="utf-8") == "deliverable"
    assert not (tmp_path / "artifact.txt.bak").exists()


def test_a_polymorphically_recursive_type_is_walked_without_overflow(tmp_path):
    proc = _call(tmp_path, "s.count", '{"head": 1, "next": null}', "--quiet",
                 source=POLY)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "RecursionError" not in proc.stderr, proc.stderr
    assert proc.stdout == "1\n", proc.stdout


def test_an_unknown_parameter_name_is_never_printed(tmp_path):
    secret = "aHVudGVyMg=="
    proc = _call(tmp_path, "s.plain", "--arg", f"{secret}=1",
                 source=NESTED_SECRET)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "no such parameter" in proc.stderr and "n" in proc.stderr
    assert "aHVudGVy" not in proc.stdout + proc.stderr
    proc = _call(tmp_path, "s.plain", "--args-json", "-",
                 source=NESTED_SECRET, stdin='{"n": 1, "%s": 2}' % secret)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "no such parameter" in proc.stderr, proc.stderr
    assert "aHVudGVy" not in proc.stdout + proc.stderr
