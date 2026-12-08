"""Issue #3968: start an async call without awaiting it.

`let t = start <call>` in a provide-method body binds a `Task[T]` handle
(docs/design/3968-task-start.md, docs/stdlib-2.0.md §Task). This file holds
the frontend half (parse, lowering, types, the refusals) and the py reference
tier's execution half on cordis: two started calls overlap, `result()` walks
its three states, `cancel()` stops a task, disposing the component cancels
the running ones and reports them, and a failure nobody read is residue.

Every test here fails on the base tree: the probe from the issue is refused
there with "expected a statement (...), found 'w'".
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from revl import compile_source
from revl.errors import RevlError, RevlErrors

ROOT = Path(__file__).resolve().parents[1]


def _emit(backend: str, ir):
    spec = importlib.util.spec_from_file_location(
        f"revl_{backend}_emit_3968", ROOT / "backends" / backend / "emit.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m.emit(ir)


def _refusal(src: str, filename: str = "t3968.rvl") -> str:
    with pytest.raises((RevlError, RevlErrors)) as info:
        compile_source(src, filename)
    return str(info.value)


_WORKER = """
service Worker { async fn long(name: Str) -> Str  async fn short(name: Str) -> Str  fn plain(name: Str) -> Str }

component W provides w: Worker {
  provide w {
    async fn long(name) {
      await Job.run(name)
      await Job.run(name)
      await Job.run(name)
      return name
    }
    async fn short(name) {
      await Job.run(name)
      return name
    }
    fn plain(name) = name
  }
}
"""

# The probe from the issue, as written there: start two turns, let them run
# side by side, read one back.
_ISSUE_PROBE = _WORKER + """
// a call that never returns on its own: what a component leaves running
extern emission async fn hang(x: Str) -> Str
  = @py {
    import asyncio
    await asyncio.Event().wait()
    return x
  }
  = @ts { return new Promise(() => {}) }

service Host { async fn tick() -> Bool  async fn states() -> Bool  async fn stop() -> Bool  emission fn leave() -> Bool }

component H requires w: Worker provides h: Host {
  provide h {
    async fn tick() {
      let a = start w.long("a")
      let b = start w.short("b")
      let early = a.done() || b.done()
      await a
      let r = a.result()
      let bdone = b.done()
      return !early && bdone && r == Some(Ok("a"))
    }
    async fn states() {
      let t = start w.short("s")
      let before = match t.result() { Some(r) => false, None => true }
      await t
      let later = t.result() == Some(Ok("s"))
      return before && later && t.done()
    }
    async fn stop() {
      let t = start w.long("c")
      await Job.run("gap")
      let stopped = t.cancel()
      let again = t.cancel()
      let r = t.result()
      return stopped && !again && t.done() && r == Some(Err("cancelled"))
    }
    fn leave() {
      let t = start emit hang("z")
      return !t.done()
    }
  }
}
"""

_LIFECYCLE = """
lifecycle test "two started calls overlap" {
  load W
  load H
  let ok = call h.tick()
  assert ok
  unload H
  unload W
  assert no_residue
}

lifecycle test "result is None, then Some(Ok)" {
  load W
  load H
  let ok = call h.states()
  assert ok
  unload H
  unload W
  assert no_residue
}

lifecycle test "cancel stops a task" {
  load W
  load H
  let ok = call h.stop()
  assert ok
  unload H
  unload W
  assert no_residue
}

lifecycle test "dispose cancels the running task" {
  load W
  load H
  let ok = call h.leave()
  assert ok
  unload H
  unload W
  assert no_residue
}
"""

_FAILING = """
extern emission async fn explode(x: Str) -> Str
  = @py { raise RuntimeError("boom " + x) }
  = @ts { throw new Error("boom " + x) }

service Host { emission async fn read() -> Bool  emission async fn ignore() -> Bool }

component H provides h: Host {
  provide h {
    async fn read() {
      let t = start emit explode("x")
      await Job.run("w")
      return match t.result() {
        Some(v) => match v { Ok(s) => false, Err(e) => e.indexOf("boom") >= 0 },
        None => false
      }
    }
    async fn ignore() {
      let t = start emit explode("y")
      await Job.run("w")
      return t.done()
    }
  }
}
"""

_FAIL_READ = _FAILING + """
lifecycle test "a failure read is Some(Err)" {
  load H
  let ok = call h.read()
  assert ok
  unload H
  assert no_residue
}
"""

_FAIL_UNREAD = _FAILING + """
lifecycle test "a failure nobody read is residue" {
  load H
  let ok = call h.ignore()
  assert ok
  unload H
  assert no_residue
}
"""


# -- the frontend --------------------------------------------------------------

def test_the_issue_probe_is_accepted():
    ir = compile_source(_ISSUE_PROBE, "probe.rvl")
    host = [c for c in ir["components"] if c["name"] == "H"][0]
    tick = host["body"][0]["methods"][0]
    first = tick["body"][0]
    assert first["step"] == "let" and first["name"] == "a"
    assert first["value"]["kind"] == "start"
    assert first["value"]["label"] == "w.long"
    inner = first["value"]["inner"]
    assert inner == {"kind": "call", "target": {"kind": "req", "name": "w"},
                     "method": "long", "args": [{"kind": "lit", "value": "a"}]}
    # the handle's verbs lower as builtins on the bound name
    early = tick["body"][2]["value"]
    assert early["left"] == {"kind": "builtin", "method": "done",
                             "target": {"kind": "name", "id": "a"}, "args": []}
    # `await a` is the ordinary await step on the handle
    assert tick["body"][3] == {"step": "await", "expr": {"kind": "name", "id": "a"}}


def test_a_sync_method_may_start_a_task():
    # starting is not a suspension of the starting body (A1 prunes `start`)
    ir = compile_source(_ISSUE_PROBE, "probe.rvl")
    host = [c for c in ir["components"] if c["name"] == "H"][0]
    leave = [m for m in host["body"][0]["methods"] if m["name"] == "leave"][0]
    assert leave["body"][0]["value"]["kind"] == "start"


def test_job_run_can_be_started():
    src = """
service Host { fn poke() -> Bool }
component H provides h: Host {
  provide h {
    fn poke() {
      let t = start Job.run("poke")
      return !t.done()
    }
  }
}
"""
    ir = compile_source(src, "job.rvl")
    value = ir["components"][0]["body"][0]["methods"][0]["body"][0]["value"]
    assert value["kind"] == "start" and value["label"] == "Job.run"
    assert value["inner"]["fn"] == "Job.run"


def test_the_handle_is_typed_task_of_the_value():
    # `Task[Str]`: `result()` is `Opt[Result[Str, Str]]`, so an Int annotation
    # on it is a type mismatch, and a List verb on the handle is refused
    base = _WORKER + """
service Host { async fn tick() -> Int }
component H requires w: Worker provides h: Host {
  provide h {
    async fn tick() {
      let t = start w.short("s")
      await t
      %s
    }
  }
}
"""
    msg = _refusal(base % 'let n: Int = t.result()\n      return n')
    assert "Opt[Result[Str, Str]]" in msg and "Int" in msg
    msg = _refusal(base % 'return t.length()')
    assert "builtin `length` needs a Str/Bytes/List receiver, got `Task[Str]`" in msg
    msg = _refusal(base % 'return t.pop()')
    assert "no builtin method `pop` on `Task[Str]`" in msg


def test_start_is_contextual():
    # the word is read as the task form only before a call; everywhere else,
    # including a `let` whose initializer is the name itself, it is a name
    src = """
fn bump(start: Int) -> Int { return start + 1 }
service Host { fn n() -> Int  fn t() -> Bool }
component H provides h: Host {
  provide h {
    fn n() {
      let start = 1
      let again = start
      return bump(start) + again
    }
    fn t() {
      let start = start Job.run("x")
      return start.done()
    }
  }
}
test "start as a name" { assert bump(1) == 2 }
"""
    ir = compile_source(src, "name.rvl")
    methods = ir["components"][0]["body"][0]["methods"]
    assert methods[0]["body"][0]["value"] == {"kind": "lit", "value": 1}
    assert methods[0]["body"][1]["value"] == {"kind": "name", "id": "start"}
    assert methods[1]["body"][0]["value"]["kind"] == "start"


def test_start_is_refused_in_an_activation_body():
    src = _WORKER + """
component H requires w: Worker {
  let t = start w.long("a")
}
"""
    msg = _refusal(src)
    assert "`start` is only allowed in a provide method body" in msg


def test_a_bare_start_statement_must_bind():
    src = _WORKER + """
service Host { async fn tick() -> Bool }
component H requires w: Worker provides h: Host {
  provide h {
    async fn tick() {
      start w.long("a")
      return true
    }
  }
}
"""
    msg = _refusal(src)
    assert "`start` must bind its handle: `let t = start …`" in msg


def test_start_nested_in_an_argument_is_refused():
    src = _WORKER + """
service Host { async fn tick() -> Str }
component H requires w: Worker provides h: Host {
  provide h {
    async fn tick() {
      let r = w.plain(start w.long("a"))
      return r
    }
  }
}
"""
    msg = _refusal(src)
    assert "`start` must head a `let` initializer" in msg


def test_start_of_a_plain_call_is_refused():
    src = _WORKER + """
service Host { async fn tick() -> Str }
component H requires w: Worker provides h: Host {
  provide h {
    async fn tick() {
      let t = start w.plain("a")
      return "x"
    }
  }
}
"""
    msg = _refusal(src)
    assert "`start` on `w.plain`, which is not an async call" in msg


def test_a_started_call_carries_the_awaited_calls_checks():
    """The same two G4 refusals, word for word, whether the call is awaited
    or started: an emission needs its `emit` marker, and a plain method may
    not reach one."""
    head = """
service Worker { emission async fn post(x: Str) -> Str }
service Host { async fn tick() -> Str }
component H requires w: Worker provides h: Host {
  provide h {
    async fn tick() {
      %s
    }
  }
}
"""
    unmarked_awaited = _refusal(head % 'let r = w.post("x")\n      return r')
    unmarked_started = _refusal(head % 'let t = start w.post("x")\n      await t\n      return "ok"')
    assert "call to emission `w.post` must be marked `emit` (G4)" in unmarked_awaited
    assert unmarked_awaited.split(":", 2)[2] == unmarked_started.split(":", 2)[2]

    plain_awaited = _refusal(head % 'let r = emit w.post("x")\n      return r')
    plain_started = _refusal(head % 'let t = start emit w.post("x")\n      await t\n      return "ok"')
    assert "`Host.tick` is declared plain, but this implementation reaches `w.post`" in plain_awaited
    assert plain_awaited.split(":", 2)[2].split("\n")[0] == \
        plain_started.split(":", 2)[2].split("\n")[0]


def test_the_py_emission_is_importable_and_names_the_frame():
    text = _emit("python", compile_source(_ISSUE_PROBE + _LIFECYCLE, "probe.rvl"))
    compile(text, "probe.py", "exec")
    assert "_revl_frame.start(_revl_ctx.w.long('a'), 'w.long')" in text
    assert "a.done()" in text and "a.result()" in text
    assert "t.cancel()" in text


# -- live execution on the cordis-py reference runtime ----------------------

def _run_emitted_lifecycle(src: str, filename: str, tmp_path) -> subprocess.CompletedProcess:
    pytest.importorskip(
        "cordis",
        reason="cordis-py runtime not installed (run `sh backends/python/setup.sh`)")
    for module in ("runtime.py", "confidential.py"):
        (tmp_path / module).write_text(
            (ROOT / "backends" / "python" / module).read_text(encoding="utf-8"))
    (tmp_path / "app.py").write_text(_emit("python", compile_source(src, filename)))
    (tmp_path / "driver.py").write_text(
        "import warnings\n"
        "warnings.simplefilter('error', RuntimeWarning)\n"
        "import runtime\n"
        "runtime.add_trace(lambda event: print('TRACE', event))\n"
        "import app\n"
        "for _name, _fn in app.REVL_TESTS:\n"
        "    _fn()\n"
        "    print('PASS', _name)\n")
    return subprocess.run(
        [sys.executable, "driver.py"], cwd=tmp_path,
        capture_output=True, text=True, timeout=120)


def test_overlap_states_cancel_and_dispose_run_green_on_cordis(tmp_path):
    result = _run_emitted_lifecycle(_ISSUE_PROBE + _LIFECYCLE, "probe.rvl", tmp_path)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert result.stdout.count("PASS") == 4, result.stdout
    trace = result.stdout
    # the started calls were reported as tasks, with their labels
    assert "TRACE task w.long start" in trace
    assert "TRACE task w.short done" in trace
    # cancel: the handle settled, and the cancellation reached the job the
    # worker was awaiting (asyncio cancellation propagates)
    assert "TRACE task w.long cancelled" in trace
    assert "TRACE job.run c cancelled" in trace
    assert "TRACE job.run c done" not in trace
    # dispose: the task `leave()` left running was cancelled on unload and
    # said so
    assert "TRACE task hang cancelled on unload" in trace


def test_a_failure_read_through_result_is_some_err(tmp_path):
    result = _run_emitted_lifecycle(_FAIL_READ, "fail_read.rvl", tmp_path)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert result.stdout.count("PASS") == 1, result.stdout
    assert "TRACE task explode failed: RuntimeError: boom x" in result.stdout
    assert "failed unread" not in result.stdout


def test_a_failure_nobody_read_is_reported_as_residue(tmp_path):
    result = _run_emitted_lifecycle(_FAIL_UNREAD, "fail_unread.rvl", tmp_path)
    assert result.returncode != 0, result.stdout
    assert "TRACE task explode failed: RuntimeError: boom y" in result.stdout
    assert "TRACE task explode failed unread: RuntimeError: boom y" in result.stdout
    assert "started tasks failed unread: H.explode: RuntimeError: boom y" in result.stderr


# ---------------------------------------------------------------- the name `Task`

_USER_TASK = """
service Task { emission[net] fn run(p: Str) -> Int  fn done(x: Int) -> Bool }
component Worker provides task: Task {
  provide task { fn run(p) { return 1 }  fn done(x) { return true } }
}
service Sup { emission fn go(p: Str) -> Int }
component Supervisor provides sup: Sup {
  provide sup {
    fn go(p: Str) {
      let w = effect spawn Worker with { } undo w.dispose()
      let f = (t: Task, s: Str) => emit t.run(s)
      let r = f(w.task, p)
      return r
    }
  }
}
type TaskRow = { id: Int }
type Task2 = Task
fn row_id(t: TaskRow) -> Int { return t.id }
"""


def test_a_user_service_or_type_named_task_keeps_its_own_methods():
    """The control, green on base too: `Task` is the handle's type head only
    when it is the applied `Task[T]` a `start` binds. A service, record or
    alias a user names `Task` keeps its own methods (`t.run`, `t.done(1)`) and
    its own well-formedness; the self-host corpus names a service `Task` in
    a dozen documents, and the first cut of this feature refused them."""
    compile_source(_USER_TASK, "user_task.rvl")
    src = (
        "type Task = { id: Int }\n"
        "fn f(t: Task) -> Int { return t.id }\n"
    )
    compile_source(src, "record_task.rvl")
    # a service `Task` whose own `done` takes an argument: not the builtin
    svc = (
        "service Task { fn done(x: Int) -> Bool }\n"
        "service H { fn tick() -> Bool }\n"
        "component Host requires t: Task provides h: H {\n"
        "  provide h { fn tick() { return t.done(1) } }\n"
        "}\n"
    )
    compile_source(svc, "service_task.rvl")


# ------------------------------------------------- the review's three regressions

_OPS_NAMED_LIKE_THE_VERBS = """
service Job2 { fn cancel() -> Bool  fn done(x: Int) -> Bool  fn result() -> Int }
component Worker provides j: Job2 {
  provide j { fn cancel() { return true }  fn done(x) { return true }  fn result() { return 1 } }
}
service Sup { fn go() -> Bool }
component Supervisor provides sup: Sup {
  provide sup {
    fn go() {
      let w = effect spawn Worker with { } undo w.dispose()
      let f = (t: Job2) => t.cancel()
      let g = (t: Job2, x: Int) => t.done(x)
      let a = w.j.cancel()
      let b = w.j.result()
      return f(w.j) && g(w.j, 1) && a && b == 1
    }
  }
}
"""


def test_task_verbs_on_a_non_task_receiver_dispatch_to_the_service():
    """`cancel`, `done` and `result` take the builtin row only on a `Task[...]`
    receiver. A service op of the same name reached through a spawned
    instance or a service-typed arrow parameter dispatches as it did before
    the handle existed (the first cut refused both: "builtin `cancel` needs a
    Task receiver", "builtin `done` takes 0 argument(s), 1 given")."""
    ir = compile_source(_OPS_NAMED_LIKE_THE_VERBS, "ops.rvl")
    text = _emit("python", ir)
    # the arrows call the service op on their parameter, with its own arity
    assert "lambda t: t.cancel()" in text and "lambda t, x: t.done(x)" in text
    # the spawned instance's ops dispatch by name through the instance
    assert "_fv['cancel']" in text and "_fv['result']" in text
    assert "_revl_frame.start" not in text


_START_AS_A_NAME = """
service Host { fn go(start: Int) -> Int }
component H provides h: Host {
  provide h {
    fn go(start) {
      var count = 0
      let n = start
      count = n + 1
      return count + start
    }
  }
}
fn f(start: Int) -> Int {
  var count = start
  count = count + 1
  return count
}
"""


def test_a_variable_named_start_at_the_end_of_a_line_is_a_name():
    """`let n = start` followed by a line that begins with an identifier is a
    binding of the variable `start`, not the task word: the word needs its
    call on the same line. The first cut read `start` + newline + `count` as
    `start count` and refused both bodies."""
    ir = compile_source(_START_AS_A_NAME, "name.rvl")
    assert "_revl_frame.start" not in _emit("python", ir)
    # the control: the same tokens on one line are the task word
    msg = _refusal(_WORKER + """
service Host { fn tick() -> Bool }
component H requires w: Worker provides h: Host {
  provide h { fn tick() { let n = start count("a")  return n.done() } }
}
""")
    assert "`count` is not a declared requirement of H" in msg


_ASYNC_ARGUMENT = _WORKER.replace(
    "service Worker { async fn long(name: Str) -> Str  async fn short(name: Str) -> Str  fn plain(name: Str) -> Str }",
    "service Worker { async fn long(name: Str) -> Str  async fn short(name: Str) -> Str  fn plain(name: Str) -> Str  async fn get(k: Str) -> Str }",
).replace(
    "    fn plain(name) = name\n",
    "    fn plain(name) = name\n    async fn get(k) { await Job.run(k)  return k }\n",
)


def test_an_async_argument_of_a_started_call_is_awaited_by_the_body():
    """Only the started call's own await seed stays out; its arguments are the
    body's and keep theirs, so `start w.long(w.get("k"))` awaits `w.get`
    before the task starts (the first cut passed the unawaited coroutine as
    the Str). The A1 colour walk sees the argument too, so a sync method may
    not write it, and a plain callee with an async argument is not a task."""
    assert "async fn get(k: Str)" in _ASYNC_ARGUMENT, "fixture rewrite missed"
    ok = _ASYNC_ARGUMENT + """
service Host { async fn tock() -> Bool }
component H requires w: Worker provides h: Host {
  provide h { async fn tock() { let a = start w.long(w.get("k"))  await a  return a.done() } }
}
"""
    text = _emit("python", compile_source(ok, "arg.rvl"))
    assert "_revl_frame.start(_revl_ctx.w.long((await _revl_ctx.w.get('k'))), 'w.long')" in text
    sync = _ASYNC_ARGUMENT + """
service Host { fn tick() -> Bool }
component H requires w: Worker provides h: Host {
  provide h { fn tick() { let a = start w.long(w.get("k"))  return !a.done() } }
}
"""
    msg = _refusal(sync, "sync.rvl")
    assert "`Host.tick` is declared sync, but this implementation reaches async operation `w.get`" in msg
    plain = _ASYNC_ARGUMENT + """
service Host { async fn tock() -> Bool }
component H requires w: Worker provides h: Host {
  provide h { async fn tock() { let a = start w.plain(w.get("k"))  return a.done() } }
}
"""
    msg = _refusal(plain, "plain.rvl")
    assert "`start` on `w.plain`, which is not an async call" in msg
    assert "an async call in an argument is awaited by the body" in msg


def test_a_task_handle_does_not_cross_a_service_or_handoff_boundary():
    """A `Task[T]` stays in the method that started it: a service signature
    naming it (another component could cancel the task, and the tiers
    disagree on what a returned handle is) and a hand-off state naming it
    are refused with a stated sentence."""
    escape = _WORKER + """
service Host { async fn tick() -> Task[Str] }
component H requires w: Worker provides h: Host {
  provide h { async fn tick() { let t = start w.long("a")  return t } }
}
"""
    msg = _refusal(escape, "escape.rvl")
    assert "`Task[Str]` in the return of `Host.tick`: a started task's handle stays in the method that started it" in msg
    param = "service Host { fn take(t: Task[Str]) -> Bool }\n"
    msg = _refusal(param, "param.rvl")
    assert "`Task[Str]` in a parameter of `Host.take`" in msg
    handoff = _WORKER + """
service Host { fn tick() -> Bool }
component H requires w: Worker provides h: Host {
  handoff h: Task[Str]
  provide h { fn tick() { return true } }
}
"""
    msg = _refusal(handoff, "handoff.rvl")
    assert "`Task[Str]` in the hand-off state of `h`" in msg


_CANCEL_BEFORE_FIRST_TICK = """
service Host { async fn stop_now() -> Bool }
component H provides h: Host {
  provide h {
    async fn stop_now() {
      let t = start Job.run("c")
      let ok = t.cancel()
      return ok
    }
  }
}

lifecycle test "cancel before the first tick" {
  load H
  let ok = call h.stop_now()
  assert ok == true
  unload H
  assert no_residue
}
"""


def test_cancel_before_the_first_tick_reaches_the_job(tmp_path):
    """A `Job.run` handle cancelled before the task's first tick: `_drive` has
    not awaited it, so no CancelledError would reach it; the task tells the
    handle directly and the job records its cancellation (the first cut left
    it pending)."""
    result = _run_emitted_lifecycle(_CANCEL_BEFORE_FIRST_TICK, "early.rvl", tmp_path)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "TRACE task Job.run cancelled" in result.stdout
    assert "TRACE job.run c cancelled" in result.stdout
    assert "TRACE job.run c done" not in result.stdout


# ------------------------------------------------ the second review's three

def test_a_user_type_named_task_may_cross_a_service_signature():
    """The crossing refusal names the applied `Task[T]` only: a record or a
    service a document calls `Task` is still that document's own type in a
    signature (the first fix refused both heads)."""
    record = """
type Task = { id: Int }
service S { fn get() -> Task }
component C provides s: S { provide s { fn get() { return { id: 1 } } } }
"""
    assert compile_source(record, "rec.rvl")["components"]
    service = """
service Task { fn run(p: Str) -> Int }
service S { fn go(t: Task) -> Int }
component C provides s: S { provide s { fn go(t) { return 1 } } }
"""
    assert compile_source(service, "svc.rvl")["components"]


def test_the_started_expression_must_be_the_call_itself():
    """`start` takes the call, not a value computed from one: a method on the
    call's value, a comparison or a conditional over it is awaited by the
    body and would hand the frame a plain value (py then fails the task with
    a TypeError, ts resolves it: the tiers would diverge)."""
    body = _WORKER + """
service Host { async fn tock() -> Bool }
component H requires w: Worker provides h: Host {
  provide h { async fn tock() {
%s
    return true } }
}
"""
    for kind, line in (("builtin", '    let a = start w.long("a").length()'),
                       ("bin", '    let a = start w.long("a") == "a"'),
                       ("if", '    let c = true\n    let a = start c ? w.long("a") : w.short("b")')):
        msg = _refusal(body % line, f"{kind}.rvl")
        assert f"`start` on a `{kind}` expression, not a call: the started expression must be the call itself" in msg
        assert "compute from the handle's `result()`" in msg
    # a call through an arrow local is named, and refused for the ordinary reason
    msg = _refusal(body % '    let f = (k: Str) => k\n    let a = start f("d")', "arrow.rvl")
    assert "`start` on a call to `f`, which is not an async call" in msg


def test_a_task_handle_does_not_hide_in_a_record_or_a_variant():
    """A record field or a variant payload naming `Task[T]` would carry the
    handle through a signature that names only the record; both are refused
    where they are declared."""
    record = _WORKER + """
type Box = { t: Task[Str] }
service Host { async fn tick() -> Box }
component H requires w: Worker provides h: Host {
  provide h { async fn tick() { let t = start w.long("a")  return { t: t } } }
}
"""
    msg = _refusal(record, "box.rvl")
    assert "`Task[Str]` in the field `Box.t`: a started task's handle stays in the method that started it" in msg
    variant = """
type Out = Some2(Task[Str]) | None2
service S { fn go() -> Int }
component C provides s: S { provide s { fn go() { return 1 } } }
"""
    msg = _refusal(variant, "variant.rvl")
    assert "`Task[Str]` in the payload of `Out.Some2`" in msg
