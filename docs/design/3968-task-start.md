# 3968: start an async call without awaiting it

Issue #3968. Status: decided. The surface word is `start` (option A), chosen on
2026-12-23.

## Does `spawn` already offer this?

No. `spawn` instantiates a component (an acquisition with an undo); it does
not start a call. Calls on a spawned instance go through the same req-target
path as any other, and the emitters auto-await every async op call site
(`_in_async and not _in_arrow`). A bare `emit w.turn("a")` lowers to an
await of the emission. Timers fire a body on a tick; they cannot start a
task per item. So on main an activation or a provide method that calls an
async op blocks until that op returns, and nothing else in the component
runs meanwhile. A new surface is needed.

## The surface (common to all options)

- `Task[T]`: the handle of a started call whose awaited value is `T`.
  Methods: `done() -> Bool`, `result() -> Opt[Result[T, Str]]` (None while
  running, `Some(Ok(v))` on success, `Some(Err(e))` on failure or
  cancellation), `cancel() -> Bool` (true if it was still running).
- `await t` on a handle waits until the task settles (an `await` is a
  statement, as everywhere else in a method body, so the value is then read
  through `result()`); a failed or cancelled task faults the awaiting method.
- Only inside a provide-method body, only as the initializer of a `let`
  or `var`, so a handle is always bound: a task nobody can read is not
  expressible by accident.
- Ownership: the handle is adopted by the method's Frame. When the frame is
  disposed (clean unload, abort, swap) every running task of the component
  is cancelled and `task <label> cancelled on unload` is recorded.
  A started task's handle therefore cannot outlive its component. What
  cancelling reaches in the host differs by tier (docs/stdlib-2.0.md §Task).
- Keeping a handle (decided): a component may keep the handles of its running
  tasks in its own `Map` and read or cancel them from a later method call. A
  handle still does not cross a service boundary.
- Unread failure: when a task fails and nobody called `result()` or awaited
  it, the runtime records `task <label> failed unread: <cause>` and lists the
  task in the frame's task residue, so `assert no_residue` in a lifecycle
  test reports it by label and cause.
- Checks: the started expression is lowered exactly as the awaited call
  would be (same req-target, same grant lookup, same G4 emission reach), so
  a missing grant is refused at check time with the usual sentence.

## Options considered

### A. `start` as a contextual word at the head of a `let` initializer (chosen)

```revl fragment
fn tick() {
  let a = start w.turn("a", 3)
  let b = start w.turn("b", 1)
  await a
  let r = b.result()
}
```

- Parser: one lookahead in `stmt()` after `=`: `start` followed by an
  identifier or `emit`. No new keyword, `start` stays usable as a name.
  A bare `start ...` statement is refused with a hint to bind it.
- Lowering: one IR node `{"kind":"start","inner":<call>,"label":..}`; the
  inner call is lowered through the existing call path, so grants and
  emission reach come for free. The A1 suspension predicate prunes `start`
  (starting is not a suspension; awaiting the handle is).
- py emitter: one branch renders `_revl_frame.start(<inner>, label)` with
  the await seed suppressed under it; runtime adds `Task` and `Frame.start`.
- ts emitter: the same branch renders `_revl_frame.start(() => <inner>, label)`:
  the frame makes the call, inside the task's own async context. Arguments that
  are not literals are evaluated by the body first and handed in; runtime adds
  `RevlTask` and `Frame.start`.
- Cost: about 30 lines across parser and lowering, one anchor to rename.

### B. `async` as the prefix

```revl sketch
fn tick() {
  let a = async w.turn("a", 3)
  let b = async w.turn("b", 1)
  await a
}
```

- Parser: `async` is already a keyword (`async fn`), so the lookahead is a
  keyword test, the same shape as A. It reads as the dual of `await`.
- Lowering and emitters: identical to A.
- Cost: same as A, but `async` now means two things (a declaration
  modifier and a start operator), and `let f = async fn ...` lambdas, if
  they ever come, would collide.

### C. `spawn` overload

```revl sketch
fn tick() {
  let a = spawn w.turn("a", 3)
  await a
}
```

- Parser: `spawn` is already parsed as a component instantiation
  (`spawn Worker { ... }`). Overloading it means disambiguating on the
  shape after the name (a call versus a block), in `pure_expr` rather than
  `stmt`.
- Lowering: the `spawn` lowering must branch on the two shapes, and the
  realm/instance checks it performs must be skipped for a call.
- Emitters: identical to A once the IR node exists.
- Cost: about 30 lines more than A, and one word for two unrelated
  ownership models (a realm instance with undo versus a running call).

## Decision

A. One new contextual word whose meaning is only "run this and give me the
handle". The parser reads it at four sites (the `let` initializer, and the
three refusals: in an activation body, as a bare statement, nested in an
argument), all through one helper (`_at_start_head`). The lowering, the
emitters and the runtime name the node `start` and the type `Task`.
