"""Issue #3968: start an async call without awaiting it.

`let t = start <call>` in a provide-method body binds a `Task[T]` handle
(docs/design/3968-task-start.md, docs/stdlib-2.0.md §Task). This file holds
the frontend half (parse, lowering, types, the refusals) and the py reference
tier's execution half on cordis: two started calls overlap, `result()` walks
its three states, `cancel()` stops a task, disposing the component cancels
the running ones and reports them, and a failure nobody read is residue.

The probe from the issue is refused on the base tree with "expected a statement
(...), found 'w'"; the tests that start a task fail there. A few others are
controls: a user's own `Task` or `start` names keep their meaning.
"""

from __future__ import annotations

import asyncio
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


# -- the host loop's documents (both tiers; the ts file imports them) ----------
#
# The externs keep their state in the emitted module (`_turn`, `_log`, `_gate`
# on py; `globalThis.__revl3968` on ts), so every observation is asserted in
# the language and the two tiers run one text.

_HOST = r"""
// the ambient "current turn": a ContextVar on py, an AsyncLocalStorage on ts
extern emission fn set_turn(id: Str) -> Bool
  = @py {
    import contextvars
    v = globals().setdefault("_turn", contextvars.ContextVar("turn", default="none"))
    v.set(id)
    return True
  }
  = @ts {
    const g = ((globalThis as any).__revl3968 ??= { log: [], gate: [] })
    g.als ??= new ((globalThis as any).process.getBuiltinModule('node:async_hooks').AsyncLocalStorage)()
    g.als.enterWith(id)
    return true
  }

extern emission fn current_turn() -> Str
  = @py {
    import contextvars
    v = globals().setdefault("_turn", contextvars.ContextVar("turn", default="none"))
    return v.get()
  }
  = @ts { return (globalThis as any).__revl3968?.als?.getStore() ?? "none" }

// the current turn as seen by blocking work: a thread on py, a timer callback
// on ts. What the work sets there must not come back.
extern emission async fn turn_off_loop(tag: Str) -> Str
  = @py {
    import asyncio, contextvars
    v = globals().setdefault("_turn", contextvars.ContextVar("turn", default="none"))
    def work():
        seen = v.get()
        v.set("from-thread-" + tag)
        return seen
    return await asyncio.to_thread(work)
  }
  = @ts {
    const g = (globalThis as any).__revl3968
    return await new Promise<string>((done) => setTimeout(() => {
      const seen = g.als.getStore() ?? "none"
      g.als.enterWith("from-thread-" + tag)
      done(seen)
    }, 1))
  }

// a host call that only returns once `release` is called, the way a child
// process waited on from a thread does: nothing interrupts it
extern emission async fn child(tag: Str) -> Str
  = @py {
    import asyncio, threading
    log = globals().setdefault("_log", [])
    gate = globals().setdefault("_gate", threading.Event())
    def work():
        gate.wait(30)
        log.append("returned:" + tag)
        return tag
    log.append("began:" + tag)
    try:
        return await asyncio.to_thread(work)
    finally:
        log.append("cleanup:" + tag)
  }
  = @ts {
    const g = ((globalThis as any).__revl3968 ??= { log: [], gate: [] })
    g.log.push("began:" + tag)
    try {
      return await new Promise<string>((done) => g.gate.push(() => {
        g.log.push("returned:" + tag)
        done(tag)
      }))
    } finally {
      g.log.push("cleanup:" + tag)
    }
  }

extern emission async fn open_gate(n: Int) -> Bool
  = @py {
    import asyncio, threading
    log = globals().setdefault("_log", [])
    gate = globals().setdefault("_gate", threading.Event())
    gate.set()
    for _ in range(3000):
        if len([x for x in log if x.startswith("returned:")]) >= n:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    return True
  }
  = @ts {
    const g = ((globalThis as any).__revl3968 ??= { log: [], gate: [] })
    for (const open of g.gate.splice(0)) open()
    await new Promise((done) => setTimeout(done, 20))
    return true
  }

// how many entries of one kind the host has logged, after the loop has run
extern emission async fn logged(prefix: Str) -> Int
  = @py {
    import asyncio
    await asyncio.sleep(0.02)
    return len([x for x in globals().setdefault("_log", []) if x.startswith(prefix)])
  }
  = @ts {
    await new Promise((done) => setTimeout(done, 5))
    const g = ((globalThis as any).__revl3968 ??= { log: [], gate: [] })
    return BigInt(g.log.filter((x: string) => x.startsWith(prefix)).length)
  }

extern emission async fn explode(x: Str) -> Str
  = @py { raise RuntimeError("boom " + x) }
  = @ts { throw new Error("boom " + x) }
"""

# The loop: a tick starts a turn and returns; later calls poll and cancel it.
# The handles live in the component's own `Map` between calls.
_PROBE = r"""
service Probe {
  emission async fn count(prefix: Str) -> Int
  emission async fn release(n: Int) -> Bool
}
component P provides p: Probe {
  provide p {
    async fn count(prefix) {
      let n = emit logged(prefix)
      return n
    }
    async fn release(n) {
      let r = emit open_gate(n)
      return r
    }
  }
}
"""

_LOOP = _HOST + _PROBE + r"""
service Host {
  emission fn begin(id: Str) -> Bool
  emission fn boom(id: Str) -> Bool
  emission fn poll(id: Str) -> Str
  emission fn stop(id: Str) -> Bool
  fn held() -> Int
}

component H provides h: Host {
  let tasks = effect Map.new() undo tasks.drop()
  provide h {
    fn begin(id) {
      let t = start emit child(id)
      effect tasks.insert(id, t)
      undo tasks.remove(id)
      return true
    }
    fn boom(id) {
      let t = start emit explode(id)
      effect tasks.insert(id, t)
      undo tasks.remove(id)
      return true
    }
    fn poll(id) {
      return match tasks.get(id) {
        Some(t) => match t.result() {
          Some(r) => match r { Ok(v) => `ok ${v}`, Err(e) => `err ${e}` },
          None => "running"
        },
        None => "gone"
      }
    }
    fn stop(id) {
      return match tasks.get(id) { Some(t) => t.cancel(), None => false }
    }
    fn held() = tasks.size()
  }
}
"""

_CONCURRENT = _LOOP + r"""
lifecycle test "three turns run at once while the component serves calls" {
  load P
  load H
  let a = call h.begin("a")
  let b = call h.begin("b")
  let c = call h.begin("c")
  let began = call p.count("began:")
  assert began == 3
  let returned = call p.count("returned:")
  assert returned == 0
  let pa = call h.poll("a")
  let pc = call h.poll("c")
  assert pa == "running" && pc == "running"
  let held = call h.held()
  assert held == 3
  let released = call p.release(3)
  let ra = call h.poll("a")
  let rc = call h.poll("c")
  assert ra == "ok a" && rc == "ok c"
  unload H
  unload P
  assert no_residue
}
"""

_CANCEL_STATES = _LOOP + r"""
lifecycle test "cancel on a running, a cancelled and a finished task" {
  load P
  load H
  let a = call h.begin("a")
  let b = call h.begin("b")
  let first = call h.stop("a")
  assert first
  let again = call h.stop("a")
  assert !again
  let pa = call h.poll("a")
  assert pa == "err cancelled"
  let pb = call h.poll("b")
  assert pb == "running"
  let released = call p.release(2)
  let done = call h.poll("b")
  assert done == "ok b"
  let late = call h.stop("b")
  assert !late
  let still = call h.poll("b")
  assert still == "ok b"
  let dropped = call h.poll("a")
  assert dropped == "err cancelled"
  unload H
  unload P
  assert no_residue
}
"""

_FAILED = _LOOP + r"""
lifecycle test "a failed task leaves the component and the others running" {
  load P
  load H
  let a = call h.begin("a")
  let x = call h.boom("x")
  let began = call p.count("began:")
  let px = call h.poll("x")
  // the cause is the host error's text: python's carries the type name
  assert px == "err RuntimeError: boom x" || px == "err boom x"
  let pa = call h.poll("a")
  assert pa == "running"
  let b = call h.begin("b")
  let released = call p.release(2)
  let ra = call h.poll("a")
  let rb = call h.poll("b")
  assert ra == "ok a" && rb == "ok b"
  unload H
  unload P
  assert no_residue
}
"""

# A tick is a timer body; it returns while the turn it started still runs.
_TIMER = _LOOP + r"""
component Loop requires h: Host {
  every 10s { emit h.begin("t") }
}

lifecycle test "a tick's task outlives the tick and the timer" {
  load P
  load H
  load Loop
  advance 10s
  let began = call p.count("began:")
  assert began == 1
  let p = call h.poll("t")
  assert p == "running"
  unload Loop
  let still = call h.poll("t")
  assert still == "running"
  let released = call p.release(1)
  let r = call h.poll("t")
  assert r == "ok t"
  unload H
  unload P
  assert no_residue
}
"""

# Unload, then load again: what a swap of the component does to a running task.
_SWAP = _LOOP + r"""
lifecycle test "swapping the component cancels its running task" {
  load P
  load H
  let a = call h.begin("a")
  let began = call p.count("began:")
  assert began == 1
  unload H
  load H
  let gone = call h.poll("a")
  assert gone == "gone"
  let cleaned = call p.count("cleanup:")
  assert cleaned == CLEANED
  let b = call h.begin("b")
  let released = call p.release(2)
  let rb = call h.poll("b")
  assert rb == "ok b"
  unload H
  unload P
  assert no_residue
}
"""

# What cancel reaches, per tier: py interrupts the await (the host's `finally`
# runs at once), ts cannot (it runs when the call ends by itself). On both the
# blocking work runs to its end and its value is dropped.
_CANCEL_CLEANUP = _LOOP + r"""
lifecycle test "cancel cleans up one task and leaves the other running" {
  load P
  load H
  let a = call h.begin("a")
  let b = call h.begin("b")
  let began = call p.count("began:")
  assert began == 2
  let stopped = call h.stop("a")
  assert stopped
  let cleaned = call p.count("cleanup:a")
  assert cleaned == CLEANED
  let others = call p.count("cleanup:b")
  assert others == 0
  let pb = call h.poll("b")
  assert pb == "running"
  let released = call p.release(2)
  let finished = call p.count("returned:a")
  assert finished == 1
  let cleaned_late = call p.count("cleanup:a")
  assert cleaned_late == 1
  let pa = call h.poll("a")
  assert pa == "err cancelled"
  let rb = call h.poll("b")
  assert rb == "ok b"
  unload H
  unload P
  assert no_residue
}
"""

# Each turn and the call that started them keep their own current turn.
_AMBIENT = _HOST + r"""
service Worker { emission async fn turn(id: Str) -> Str }
component W provides w: Worker {
  provide w {
    async fn turn(id) {
      let inherited = emit current_turn()
      let set = emit set_turn(id)
      let early = emit current_turn()
      let held = emit child(id)
      let resumed = emit current_turn()
      let off = emit turn_off_loop(id)
      let last = emit current_turn()
      return `${inherited} ${early} ${resumed} ${off} ${last}`
    }
  }
}

service Host { emission async fn drive() -> Bool }
component H requires w: Worker provides h: Host {
  provide h {
    async fn drive() {
      let mine = emit set_turn("starter")
      let a = start emit w.turn("a")
      let kept = emit current_turn()
      let b = start emit w.turn("b")
      let changed = emit set_turn("starter-later")
      let released = emit open_gate(2)
      await a
      await b
      let now = emit current_turn()
      let ra = a.result() == Some(Ok("starter a a a a"))
      let rb = b.result() == Some(Ok("starter b b b b"))
      return kept == "starter" && now == "starter-later" && ra && rb
    }
  }
}

lifecycle test "each task keeps its own current turn" {
  load W
  load H
  let ok = call h.drive()
  assert ok
  unload H
  unload W
  assert no_residue
}
"""

# Thousands of turns from one activation.
_CHURN = _HOST + _PROBE + r"""
extern emission async fn quick(x: Int) -> Int
  = @py { return x }
  = @ts { return x }

service Host { emission fn churn(n: Int) -> Int }
component H provides h: Host {
  provide h {
    fn churn(n) {
      var i = 0
      while (i < n) {
        let t = start emit quick(i)
        i = i + 1
      }
      return i
    }
  }
}

lifecycle test "three thousand tasks from one activation" {
  load P
  load H
  let n = call h.churn(3000)
  assert n == 3000
  let settled = call p.count("none")
  unload H
  unload P
  assert no_residue
}
"""


# Two started calls of one provide method. The method writes to its component's
# own `Map` before it waits, and calls the host once more after.
_SAME_METHOD = _HOST + _PROBE + r"""
extern emission fn mark(tag: Str) -> Bool
  = @py {
    globals().setdefault("_log", []).append("went-on:" + tag)
    return True
  }
  = @ts {
    ((globalThis as any).__revl3968 ??= { log: [], gate: [] }).log.push("went-on:" + tag)
    return true
  }

service Worker { emission async fn turn(id: Str) -> Str  fn noted(id: Str) -> Bool }
component W provides w: Worker {
  let seen = effect Map.new() undo seen.drop()
  provide w {
    async fn turn(id) {
      effect seen.insert(id, id)
      undo seen.remove(id)
      let held = emit child(id)
      let next = emit mark(id)
      return held
    }
    fn noted(id) = match seen.get(id) { Some(v) => true, None => false }
  }
}

service Host {
  emission fn begin(id: Str) -> Bool
  emission fn poll(id: Str) -> Str
  emission fn stop(id: Str) -> Bool
}
component H requires w: Worker provides h: Host {
  let tasks = effect Map.new() undo tasks.drop()
  provide h {
    fn begin(id) {
      let t = start emit w.turn(id)
      effect tasks.insert(id, t)
      undo tasks.remove(id)
      return true
    }
    fn poll(id) {
      return match tasks.get(id) {
        Some(t) => match t.result() {
          Some(r) => match r { Ok(v) => `ok ${v}`, Err(e) => `err ${e}` },
          None => "running"
        },
        None => "gone"
      }
    }
    fn stop(id) {
      return match tasks.get(id) { Some(t) => t.cancel(), None => false }
    }
  }
}

lifecycle test "two turns of one method, one of them cancelled" {
  load P
  load W
  load H
  let a = call h.begin("a")
  let b = call h.begin("b")
  let began = call p.count("began:")
  assert began == 2
  let returned = call p.count("returned:")
  assert returned == 0
  let stopped = call h.stop("a")
  assert stopped
  let released = call p.release(2)
  let rb = call h.poll("b")
  assert rb == "ok b"
  let pa = call h.poll("a")
  assert pa == "err cancelled"
  let went_b = call p.count("went-on:b")
  assert went_b == 1
  let went_a = call p.count("went-on:a")
  assert went_a == WENT_ON
  let noted = call w.noted("a")
  assert noted
  unload H
  unload W
  unload P
  assert no_residue
}
"""

# A component that goes while its task waits: the order of what is torn down.
_UNLOAD_ORDER = _LOOP + r"""
lifecycle test "unload with a task running" {
  load H
  let a = call h.begin("a")
  unload H
  assert no_residue
}
"""


# A `validated` completion, started: the task awaits it and checks the response.
_VALIDATED = r"""
type Out = { a: Str }
service M {
  emission[m] validatedEXTRA async fn complete(p: Str) -> Out
  async fn key(k: Str) -> Str
}
extern emission[m] async fn raw(p: Str) -> Out
  = @py { return {"a": p} }
  = @ts { return {a: p} }
component P provides m: M {
  provide m {
    async fn complete(p) { return emit raw(p) }
    async fn key(k) = k
  }
}
service Host { emission[m] async fn tick() -> Bool }
component H requires m: M provides h: Host { provide h { async fn tick() {
  var p = "one"
  let t = start emit m.complete(p)
  p = "two"
  let u = start emit m.complete(m.key("k"))
  await t
  await u
  let r = t.result()
  let s = u.result()
  return r == Some(Ok({ a: "one" })) && s == Some(Ok({ a: "k" }))
} } }
lifecycle test "a validated completion, started" {
  load P
  load H
  let ok = call h.tick()
  assert ok
  unload H
  unload P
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
    """A `Task[T]` does not cross a service boundary: a service signature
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
    assert "`Task[Str]` in the return of `Host.tick`: a started task's handle does not cross a service boundary" in msg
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
    assert "`Task[Str]` in the field `Box.t`: a started task's handle does not cross a service boundary" in msg
    variant = """
type Out = Some2(Task[Str]) | None2
service S { fn go() -> Int }
component C provides s: S { provide s { fn go() { return 1 } } }
"""
    msg = _refusal(variant, "variant.rvl")
    assert "`Task[Str]` in the payload of `Out.Some2`" in msg


# -- the host loop (py) -------------------------------------------------------


def _green(src: str, name: str, tmp_path) -> str:
    result = _run_emitted_lifecycle(src, name, tmp_path)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert result.stdout.count("PASS") == 1, result.stdout
    return result.stdout


def test_started_turns_run_at_once_while_the_component_serves_calls(tmp_path):
    _green(_CONCURRENT, "concurrent.rvl", tmp_path)


def test_cancel_on_a_running_a_cancelled_and_a_finished_task(tmp_path):
    trace = _green(_CANCEL_STATES, "states.rvl", tmp_path)
    assert trace.count("TRACE task child cancelled") == 1, trace


def test_a_failed_task_leaves_the_component_and_the_others_running(tmp_path):
    trace = _green(_FAILED, "failed.rvl", tmp_path)
    assert "TRACE task explode failed: RuntimeError: boom x" in trace
    assert "failed unread" not in trace


def test_a_ticks_task_outlives_the_tick_and_the_timer(tmp_path):
    trace = _green(_TIMER, "timer.rvl", tmp_path)
    assert "cancelled" not in trace, trace


def test_swapping_the_component_cancels_its_running_task(tmp_path):
    trace = _green(_SWAP.replace("CLEANED", "1"), "swap.rvl", tmp_path)
    assert "TRACE task child cancelled on unload" in trace


def test_cancel_cleans_up_one_task_and_drops_the_threads_result(tmp_path):
    _green(_CANCEL_CLEANUP.replace("CLEANED", "1"), "cleanup.rvl", tmp_path)


def test_each_task_keeps_its_own_current_turn(tmp_path):
    _green(_AMBIENT, "ambient.rvl", tmp_path)


def test_three_thousand_tasks_from_one_activation(tmp_path):
    trace = _green(_CHURN, "churn.rvl", tmp_path)
    assert trace.count("TRACE task quick done") == 3000
    assert "cancelled" not in trace


class _FrameCtx:
    """What `Frame.start` needs of a cordis context: `effect` hands back a
    disposer that runs what the setup generator yielded."""

    def effect(self, setup, label=None):
        inverse = next(setup())
        return lambda: inverse()


def _runtime_module(monkeypatch):
    pytest.importorskip("cordis", reason="cordis-py runtime not installed")
    monkeypatch.syspath_prepend(str(ROOT / "backends" / "python"))
    spec = importlib.util.spec_from_file_location(
        "revl_runtime_3968", ROOT / "backends" / "python" / "runtime.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_settled_tasks_leave_the_frame(monkeypatch):
    runtime = _runtime_module(monkeypatch)

    async def scenario():
        frame = runtime.Frame(_FrameCtx(), "H")

        async def ok():
            return 1

        async def bad():
            raise RuntimeError("no")

        async def forever():
            await asyncio.Event().wait()

        for _ in range(2000):
            await frame.start(ok(), "ok")
        unawaited = [frame.start(ok(), "ok") for _ in range(2000)]
        cancelled = [frame.start(forever(), "forever") for _ in range(2000)]
        for task in cancelled:
            task.cancel()
        unread = frame.start(bad(), "bad")
        running = frame.start(forever(), "forever")
        for _ in range(5):
            await asyncio.sleep(0)
        assert all(task.done() for task in unawaited)
        # what stays: the running one, and the failure nobody has read
        assert frame.tracked_tasks() == [unread, running]
        assert unread.result() is not None
        assert frame.tracked_tasks() == [running]
        running.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert frame.tracked_tasks() == []

    asyncio.run(scenario())


def test_an_abort_cancels_the_running_tasks_and_records_it(monkeypatch):
    runtime = _runtime_module(monkeypatch)
    trace: list = []
    runtime.add_trace(trace.append)

    async def scenario():
        frame = runtime.Frame(_FrameCtx(), "H")

        async def forever():
            await asyncio.Event().wait()

        task = frame.start(forever(), "forever")
        await asyncio.sleep(0)
        frame.abort()
        pending = frame.drain()
        if pending is not None:
            await pending
        assert task.done()
        assert "task forever cancelled on unload" in trace

    asyncio.run(scenario())


def test_two_started_calls_of_one_method_run_side_by_side(tmp_path):
    # py stops the cancelled turn at its await: nothing after it runs. The
    # turn's own `effect ... undo` is the component's, so it stays.
    _green(_SAME_METHOD.replace("WENT_ON", "0"), "same.rvl", tmp_path)


def test_unload_cancels_the_tasks_before_it_drops_the_components_map(tmp_path):
    trace = _green(_UNLOAD_ORDER, "order.rvl", tmp_path)
    cancelled = trace.index("TRACE task child cancelled on unload")
    assert cancelled < trace.index("TRACE map#1.drop"), trace


def test_a_validated_completion_can_be_started(tmp_path):
    for extra in ("", " retry 2"):
        _green(_VALIDATED.replace("EXTRA", extra), "validated.rvl", tmp_path)


def test_nothing_starts_after_the_activation_is_torn_down(monkeypatch):
    runtime = _runtime_module(monkeypatch)
    trace: list = []
    runtime.add_trace(trace.append)
    ran: list = []

    async def scenario():
        async def late():
            ran.append("late")

        for started_before in (True, False):
            frame = runtime.Frame(_FrameCtx(), "H")
            if started_before:
                first = frame.start(asyncio.sleep(0), "first")
                await first
            pending = frame.drain()
            if pending is not None:
                await pending
            task = frame.start(late(), "late")
            for _ in range(3):
                await asyncio.sleep(0)
            assert task.done() and frame.tracked_tasks() == []
        assert ran == []
        assert trace.count("task late cancelled on unload") == 2

    asyncio.run(scenario())


def test_cancelling_a_started_validated_completion_leaves_no_warning(tmp_path):
    """Cancelled before its first tick, the completion's coroutine is closed."""
    src = _VALIDATED.replace("EXTRA", "").replace(
        "  await t\n  await u\n", "  let c = t.cancel()\n  let d = u.cancel()\n")
    src = src.replace(
        'return r == Some(Ok({ a: "one" })) && s == Some(Ok({ a: "k" }))',
        "return c && d")
    result = _run_emitted_lifecycle(src, "cancelled.rvl", tmp_path)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "never awaited" not in result.stderr, result.stderr


# What a method-body `effect` on the component's Map keeps until unload
# (docs/stdlib-2.0.md §Task): `held` calls under distinct or one reused key.
_KEPT = r"""
service P { emission async fn work(k: Str) -> Str }
component W provides p: P { provide p { async fn work(k) = k } }
service Host { emission fn begin(k: Str) -> Bool  emission fn end(k: Str) -> Bool }
component H requires p: P provides h: Host {
  let tasks = effect Map.new() undo tasks.drop()
  provide h {
    fn begin(k) {
      let t = start emit p.work(k)
      effect tasks.insert(k, t) undo tasks.remove(k)
      return true
    }
    fn end(k) {
      let prev = tasks.get(k)
      effect tasks.remove(k) undo tasks.insert(k, prev)
      return true
    }
  }
}
lifecycle test "kept" {
  load W
  load H
CALLS
  unload H
  unload W
  assert no_residue
}
"""


def _kept(keys: list, remove: bool) -> str:
    calls = []
    for i, key in enumerate(keys):
        calls.append(f'  let a{i} = call h.begin("{key}")')
        if remove:
            calls.append(f'  let b{i} = call h.end("{key}")')
    return _KEPT.replace("CALLS", "\n".join(calls))


@pytest.mark.parametrize("keys, remove, entries", [
    (["a", "b", "c", "d"], False, 4),
    # python: removing the handle lets go of both entries (#3304)
    (["a", "b", "c", "d"], True, 0),
    (["a", "a", "a", "a"], True, 0),
    (["a", "a", "a", "a"], False, 1),  # python coalesces an overwritten key
])
def test_teardown_entries_a_stored_handle_keeps(tmp_path, keys, remove, entries):
    src = _kept(keys, remove)
    _run_emitted_lifecycle(src, "kept.rvl", tmp_path)
    driver = (tmp_path / "driver.py").read_text(encoding="utf-8")
    (tmp_path / "driver.py").write_text(driver.replace(
        "import app\n",
        "import app\n"
        "_drain = runtime.Frame.drain\n"
        "def _count(self):\n"
        "    if self.name == 'H':\n"
        "        print('ENTRIES', len(self._adopted))\n"
        "    return _drain(self)\n"
        "runtime.Frame.drain = _count\n"), encoding="utf-8")
    result = subprocess.run([sys.executable, "driver.py"], cwd=tmp_path,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    # one entry is the frame's own, for the tasks
    assert f"ENTRIES {entries + 1}\n" in result.stdout, result.stdout
