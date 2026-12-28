// revl cordis/TypeScript backend — host stdlib + adapter glue.
//
// The emitted modules import `host` from here.  Everything is deliberately
// observable: every host call is recorded into `hostLog` (and forwarded to
// subscribers) so the demo and the R1–R4 tests can assert ordering, and every
// acquired resource registers in `liveResources` so R4 (no-residue) can be
// asserted against the host as well as against cordis introspection.
//
// `Pool` and `Job` are NOT placeholders: `Pool` is a real bounded connection
// pool over a deterministic fake database and `Job` is a real cancellable
// asynchronous unit of work.  Their semantics are defined once, for every
// tier, in backends/python/runtime.py under ".. _pool-job-semantics:" — this
// file implements exactly that state machine (same errors, same trace
// strings, same tick count).  Change that text first, then all four tiers.

import type { Context } from 'cordis'
import type { Fiber } from 'cordis'
import type { FiberState } from 'cordis'

// ---------------------------------------------------------------------------
// v2: realm placement (docs/design-v2-realms.md)
//
// cordis v4 compares isolate labels with `===`, and its public type for the
// label is `symbol`.  We therefore keep a process-wide (realm, key) -> symbol
// registry: equal realm strings must resolve to one shared symbol, never to
// separately allocated `Symbol(name)` values (which would compare as distinct
// identities even though the strings match).
//
// The registry is keyed by the key too, not by the realm string alone
// (issue #1543). cordis stores a provision under its isolation label
// (`reflect.provide` writes `store[ctx[isolate][name]]`), so one symbol for a
// whole realm put `isolate db in realm("wa")` and `isolate api in realm("wa")`
// in the same slot, and the second provider failed with `service "api" has
// been registered`.

const realmLabels = new Map<string, symbol>()

/** Process-wide (realm, key) -> label-symbol registry (equal realm strings share a realm). */
export function realmLabel(name: string, key: string): symbol {
  const id = JSON.stringify([name, key])
  let label = realmLabels.get(id)
  if (!label) {
    label = Symbol(`${name}/${key}`)
    realmLabels.set(id, label)
  }
  return label
}

/** An emitted component, including the v2 `isolate` placement field. */
export interface RealmComponent {
  name?: string
  inject?: any
  provide?: string | string[]
  isolate?: Record<string, string>
  apply(ctx: Context, config?: any): any
}

/**
 * Load an emitted component honoring its realm placements: apply
 * `ctx.isolate(key, realmLabel(label, key))` per entry BEFORE `ctx.plugin` — the
 * fiber's context chain is fixed at plugin time, so isolation cannot happen
 * inside `apply`.
 */
export function plug(ctx: Context, component: RealmComponent, config?: any) {
  let scoped: Context = ctx
  for (const [key, realm] of Object.entries(component.isolate ?? {})) {
    scoped = scoped.isolate(key, realmLabel(realm, key))
  }
  return scoped.plugin(component, config)
}

// ---------------------------------------------------------------------------
// instance-parametric components (docs/design-v2-instances.md, phase 2)
//
// A `spawn` acquisition instantiates a component at RUNTIME as a child fiber of
// its spawner. This mirrors the cordis-py reference (backends/python/runtime.py
// `spawn` / `SpawnHandle`) on cordis v4:
//
//   - each key the target provides is isolated into a *fresh LOCAL realm* — an
//     unlabelled `ctx.isolate(key)`, which mints `Symbol(key)` per call
//     (node_modules/cordis/lib/index.js:1417), a distinct identity every spawn.
//     Two instances of one component therefore never collide on a provision
//     (disjoint by construction; no config value known at link time).
//   - the instance is plugged as a *child fiber* of the spawner's context
//     (`scoped.plugin`, registry.d.ts:57 -> `Fiber & PromiseLike<Fiber>`), i.e.
//     its own nested teardown scope, NOT an effect adopted flatly into the
//     spawner's fiber accumulator. Disposing the handle unloads that child now.

/** The value a `spawn` acquisition binds: a live component instance torn down
 * by its own `dispose()`. Because the instance is a child fiber, `dispose()`
 * runs its LIFO teardown *now*, independent of the spawner — a request-scoped
 * instance is reclaimed when the request ends, never deferred to the spawner's
 * teardown. Disposal is idempotent, so the spawner's own inverse
 * (`yield () => s.dispose()`) is a harmless no-op once the instance is gone. */
export class SpawnHandle {
  private disposed = false
  private readonly fiber: Fiber
  readonly component?: string

  // Explicit field assignment, not constructor parameter-properties: Node's
  // native type-stripping (used by tests/test_realm_conformance.py) only
  // erases annotations, it cannot transform the `private`-in-constructor
  // shorthand — which would make importing this runtime fail under `node`.
  constructor(fiber: Fiber, component?: string) {
    this.fiber = fiber
    this.component = component
  }

  /** Unload the instance's fiber (its LIFO teardown). Returns cordis'
   * `Promise<void>` so a caller in an async context can `await` reclamation;
   * the emitted inverse is drained through cordis' disposer protocol, which
   * already awaits a returned promise. */
  dispose(): Promise<void> | void {
    if (this.disposed) return
    this.disposed = true
    return this.fiber.dispose()
  }

  /** Read a provision the instance published, in *its* local realm. Only the
   * spawner (which holds this handle) can reach it — a sibling instance,
   * isolated into a different local realm, cannot (supervision-tree
   * addressing, decision 1/2). */
  get(key: string): any {
    return (this.fiber.ctx as any)[key]
  }

  /** Live-fiber introspection for tests/harness (never named by emitted revl):
   * the instance's fiber state and its committed context. */
  get state() {
    return this.fiber.state
  }

  get ctx(): Context {
    return this.fiber.ctx
  }
}

/** Instantiate `component` at runtime as a child of the spawner, each provided
 * key isolated into a fresh LOCAL realm. Returns a {@link SpawnHandle}. */
export function spawn(
  ctx: Context,
  component: RealmComponent,
  config: any,
  realms: string[],
): SpawnHandle {
  let scoped: Context = ctx
  for (const key of realms ?? []) {
    scoped = scoped.isolate(key) // no label -> a fresh local realm per spawn
  }
  const fiber = scoped.plugin(component, config)
  return new SpawnHandle(fiber, component.name)
}

// ---------------------------------------------------------------------------
// Observability

export const hostLog: string[] = []

const listeners = new Set<(entry: string) => void>()

// ---------------------------------------------------------------------------
// confidentiality: what a declared `Secret[T]` may look like in the host trace
// (roadmap item 421 F6, the typescript peer of backends/python/confidential.py)
//
// A `Secret[T]` declaration authorises disclosure TO THE DECLARED RECEIVER. It
// does not authorise the host trace to keep a copy: `record` interpolates a Map
// key, a `pool.query` sql, a stream item and a component's resolved config
// straight into `hostLog`, which is this tier's shared observability channel —
// exported, and forwarded to any `onHostEvent` subscriber a host installs.
//
// The scrub is placed at `record`, the ONE choke point every trace event passes
// through, not at each call site: an event is a string this file has already
// interpolated into, so a VALUE funnel cannot reach it, and per-printer
// redaction is the discipline this funnel exists to replace. The match is EXACT
// against the values a declared marking registered, never a pattern, so ordinary
// trace is byte-identical and a composition that declares no secret pays one
// empty-set test.

/** Must equal `confidential.REDACTED` / `taint.REDACTED_SECRET` on the py tier:
 *  a polyglot composition should redact to the SAME marker whichever tier
 *  produced the line. */
export const REDACTED_SECRET = '<redacted:secret>'

// A remembered confidential value has to be long enough that an exact match
// means something. Below this a value is a coin flip against ordinary trace
// data ('', '1', 'ok'), and blanket-erasing those would gut the trace for no
// confidentiality gain. Same bound as the py tier's `_MIN_MARKABLE`.
const MIN_MARKABLE = 4

const secretValues = new Set<string>()

/** Every face `value` wears inside host text. The match in `redactText` is
 *  EXACT, which is what keeps ordinary trace byte-identical — but the text it
 *  runs over is already RENDERED, and some of the encoders that render it
 *  ESCAPE what they write: `JSON.stringify` puts the value inside a `"..."`
 *  literal and a `util.inspect`-style rendering inside a `'...'` one. A value
 *  holding a quote, a backslash or a control character matches neither the
 *  escaped bytes NOR (as the raw form) the rendering, so a `Secret[Str]` holding
 *  one crossed every sink verbatim while the identical value without the quote
 *  was scrubbed. The py tier registers the same three faces
 *  (`confidential._renderings`), because a polyglot composition must redact the
 *  same bytes whichever tier rendered them. Escaping only ever EXPANDS, so a
 *  value that cleared MIN_MARKABLE clears it in every face; the extra faces are
 *  registered for such a value only. */
function renderings(value: string): string[] {
  // `JSON.stringify` on a string returns a quoted literal, so the body is the
  // encoder's own output rather than a reimplementation of it.
  const json = JSON.stringify(value)
  return [value, json.slice(1, -1), inspectBody(value)]
}

/** The body of a `'...'` rendering: the delimiter the `inspect`-shaped
 *  renderers this tier prints use, with the escapes JavaScript string syntax
 *  and `util.inspect` agree on. A character both leave raw is covered by the
 *  raw face, so only the rewritten ones need reproducing here. */
function inspectBody(value: string): string {
  const short: Record<string, string> = {
    '\n': '\\n',
    '\r': '\\r',
    '\t': '\\t',
    '\b': '\\b',
    '\f': '\\f',
  }
  let out = ''
  for (const char of value) {
    const code = char.codePointAt(0) ?? 0
    if (char === '\\') out += '\\\\'
    else if (char === "'") out += "\\'"
    else if (char in short) out += short[char]
    else if ((code < 0x20 || code === 0x7f) && code > 0) {
      out += '\\x' + code.toString(16).padStart(2, '0')
    } else out += char
  }
  return out
}

/** Register one already-RENDERED string's faces, under the bound the scalar
 *  path applies. Split out because the byte faces below are renderings rather
 *  than values: they need the bound and the escape faces, not the `typeof`
 *  dispatch. */
function registerText(text: string): void {
  if (text.length >= MIN_MARKABLE) for (const face of renderings(text)) secretValues.add(face)
}

/** Remember one already-rendered value as confidential. Walks a container so a
 *  `Secret[List[Str]]` receiver marks its elements, mirroring py's
 *  `register_secret_tree`. */
function rememberSecret(value: unknown, seen?: Set<unknown>): void {
  if (value === null || value === undefined || typeof value === 'boolean') return
  if (typeof value === 'string') {
    registerText(value)
    return
  }
  if (typeof value === 'number' || typeof value === 'bigint') {
    const form = String(value)
    if (form.length >= MIN_MARKABLE) secretValues.add(form)
    return
  }
  if (typeof value !== 'object') return
  // A value graph can re-enter itself: a parent pointer, a self-referential
  // record, a list that holds itself. Visit each container at most once per
  // walk. A PATH, not a depth -- a cap terminates too, but it also drops the
  // leaves of any legal value deeper than the cap, which is the
  // confidentiality this walk exists to keep. Identity, not equality: two
  // equal-but-distinct nodes must both be marked, and hashing a container to
  // test membership is the work the walk exists to avoid.
  if (seen === undefined) seen = new Set<unknown>()
  if (seen.has(value)) return
  seen.add(value)
  if (Array.isArray(value)) {
    for (const item of value) rememberSecret(item, seen)
    return
  }
  // item 421 F6(f): a byte payload. The object walk below reaches one as its
  // byte NUMBERS, and `String(byte)` is at most three characters — under
  // MIN_MARKABLE — so a `Secret[Bytes]` registered nothing at all and its
  // content crossed every sink verbatim. It wears a different face in each
  // renderer and no one of them is derivable from another: a template literal
  // writes the comma-joined decimals (this tier's `%v`), a host that prints the
  // payload writes the decoded text, and the wire writes a json body. The go
  // tier closes the same three faces off a `[]byte`.
  if (ArrayBuffer.isView(value) && !(value instanceof DataView)) {
    const bytes = new Uint8Array(value.buffer, value.byteOffset, value.byteLength)
    registerText(bytes.join(','))
    registerText(new TextDecoder().decode(bytes))
    // The value's OWN json face, not the view's: a `Buffer` serializes as
    // `{"type":"Buffer","data":[…]}` where a plain `Uint8Array` writes
    // `{"0":…}`, and a sink marshals whichever it was handed.
    registerText(JSON.stringify(value))
    return
  }
  // A revl `Map` is this tier's built-in JS `Map` (emit.py lowers `Map.new()`
  // to `new Map()`), and a `Map`'s entries are not OWN enumerable properties,
  // so the record walk below reads it as `Object.values(map) === []` and
  // registers nothing. A `Secret[Map[K, V]]` receiver is an ordinary
  // author-reachable argument -- the emitter writes `host.markSecret(m)` at the
  // head of the method -- so every value it held crossed every sink
  // `redactText` covers verbatim, `Map.get` and `JSON.stringify` and the
  // `Map(n) { … }` rendering alike. A `Map` renders its own face as `{}` or
  // `[object Map]`, so there is no container face to add here -- the registered
  // leaves are what the renderings that matter are built from.
  //
  // The KEYS are registered too. The values-only rule this branch used to carry
  // cited the record walk below -- "a record's KEYS are field names the author
  // wrote" -- but that is a statement about a RECORD, and a record is a plain
  // object on this tier: it takes the branch below, which reads `Object.values`
  // and so skips its field names by construction. A `Map` is not a record; its
  // keys are the caller's data, and a key the caller chose is as confidential as
  // the value it maps to.
  if (value instanceof Map) {
    for (const key of value.keys()) rememberSecret(key, seen)
    for (const item of value.values()) rememberSecret(item, seen)
    return
  }
  // Values only: a record's KEYS are field names the author wrote, not the
  // declared secret, and erasing them would destroy the trace's shape.
  for (const item of Object.values(value as Record<string, unknown>)) {
    rememberSecret(item, seen)
  }
}

/** The RECEIVER end of a declared crossing: called at the head of a provide
 *  method whose service declares that parameter `Secret[T]`. The emitter reads
 *  the same `params[i].secret` stamp the py tier reads. */
export function markSecret(...values: unknown[]): void {
  for (const value of values) rememberSecret(value)
}

/** The ORIGIN end: the return of an extern whose declared return type was
 *  `Secret[T]`, where the value first enters the value world. Returns its
 *  argument, so a call site wraps with no change in meaning. */
export function secretResult<T>(value: T): T {
  rememberSecret(value)
  return value
}

/** Drop every remembered value (test isolation; also called by `resetHost`). */
export function forgetSecrets(): void {
  secretValues.clear()
}

/** Replace every registered secret in free-form host text by the placeholder.
 *  Longest needle first, so one that contains another leaves no tail behind. */
export function redactText(text: string): string {
  if (secretValues.size === 0 || !text) return text
  let out = text
  for (const needle of [...secretValues].sort((a, b) => b.length - a.length)) {
    if (needle && out.includes(needle)) out = out.split(needle).join(REDACTED_SECRET)
  }
  return out
}

/** Subscribe to host events (returns an unsubscribe function). */
export function onHostEvent(listener: (entry: string) => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** Reset host state between tests. */
export function resetHost(): void {
  hostLog.length = 0
  forgetSecrets()
  liveResources.clear()
  poolCounter = 0
  mapCounter = 0
  jobCounter = 0
  jobHandles.length = 0
  Clock.reset()
  Stream.reset()
}

/** Append one entry to the shared observability trace (`hostLog`) and notify
 * subscribers. Exported so an extern's own `@ts` host body can participate in
 * the same trace every other host builtin uses — useful for a witnessed or
 * compensating extern that wants its crossing to show up in ordering
 * assertions alongside `Pool`/`Map`/`Job` events, without inventing a second
 * ad hoc channel. */
export function record(entry: string): void {
  // The confidentiality funnel (item 421 F6). Every event passes here before it
  // can reach `hostLog` or any subscriber, so a sink added tomorrow reads an
  // already-scrubbed line and cannot leak.
  const scrubbed = redactText(entry)
  // item 259 slice 3: inside a parallel branch the record is buffered in the
  // branch's own sink and replayed in plan order at the join (`revlParallel`).
  const sink = _revlCurrentSink()
  if (sink !== undefined) {
    sink.push(scrubbed)
    return
  }
  hostLog.push(scrubbed)
  for (const listener of listeners) listener(scrubbed)
}

// ---------------------------------------------------------------------------
// item 259 slice 3: checked parallel emissions - the ts runtime fan-out
// ---------------------------------------------------------------------------
//
// The ts port of py's `_revl_parallel` / `_revl_branch` / `_revl_flush` /
// `_revl_raise_first` (backends/python/runtime.py, docs/design/259-checked-
// parallel-emissions.md §4.2). Each branch runs under its own record sink, held
// in an `AsyncLocalStorage` so a `record` made on the branch's own async chain
// lands in that branch's buffer; the join replays the buffers in PLAN order.
// The storage is created on the first group that runs, never at module load
// (see `_uiStorage`): a program with no parallel group runs exactly as before.
// Where the host has no `AsyncLocalStorage` the branches cannot be told apart,
// so `revlParallel` refuses the concurrency and runs them one after another.

type _RevlSinkAls = { getStore(): string[] | undefined; run<T>(store: string[], fn: () => T): T }
let _revlSinkAls: _RevlSinkAls | null | undefined

function _revlSinkStorage(): _RevlSinkAls | null {
  if (_revlSinkAls === undefined) {
    const getBuiltin = (globalThis as any).process?.getBuiltinModule
    const hooks = typeof getBuiltin === 'function' ? getBuiltin('node:async_hooks') : undefined
    _revlSinkAls = hooks?.AsyncLocalStorage ? new hooks.AsyncLocalStorage() : null
  }
  return _revlSinkAls ?? null
}

/** The innermost branch sink, or undefined outside every parallel branch. */
function _revlCurrentSink(): string[] | undefined {
  if (_revlSinkAls === undefined || _revlSinkAls === null) return undefined
  return _revlSinkAls.getStore()
}

/** One parallel branch's captured outcome, replayed at the join in plan order. */
export interface RevlBranchResult {
  ok: boolean
  value: unknown
  error: unknown
  records: string[]
}

async function _revlBranch(thunk: () => unknown, storage: _RevlSinkAls | null): Promise<RevlBranchResult> {
  const records: string[] = []
  const fire = async () => await thunk()
  try {
    const value = storage !== null ? await storage.run(records, fire) : await fire()
    return { ok: true, value, error: undefined, records }
  } catch (error) {
    // a fault is captured, never raised here: every branch is driven to
    // completion and the join raises the first fault in plan order
    return { ok: false, value: undefined, error, records }
  }
}

/** Fire a group's branches concurrently and rejoin, outcomes in PLAN order.
 *  Without an `AsyncLocalStorage` the records could not be kept apart, so the
 *  branches run sequentially instead (same outcomes, no latency gain). */
export async function revlParallel(thunks: Array<() => unknown>): Promise<RevlBranchResult[]> {
  const storage = _revlSinkStorage()
  if (storage === null) {
    const outcomes: RevlBranchResult[] = []
    for (const thunk of thunks) outcomes.push(await _revlBranch(thunk, null))
    return outcomes
  }
  return Promise.all(thunks.map((thunk) => _revlBranch(thunk, storage)))
}

/** Replay one branch's buffered records through `record`, in order; under an
 *  outer branch they land in that branch's sink (a group inside a group). */
export function revlFlush(records: string[]): void {
  for (const entry of records) record(entry)
}

/** Raise the first faulted branch's error in plan order, after every
 *  successful branch's compensation was registered at the join. */
export function revlRaiseFirst(outcomes: RevlBranchResult[]): void {
  for (const outcome of outcomes) {
    if (!outcome.ok) throw outcome.error
  }
}

/** Labels of currently-open host resources (empty ⇔ no residue, R4). */
export const liveResources = new Set<string>()

// ---------------------------------------------------------------------------
// The host-map write journal (issue #1945 part 2, ported to this tier by
// issue #2009)
//
// R4's `liveResources` says a map was dropped. It cannot say the map was
// dropped *having destroyed what a bracketed write overwrote*: `effect
// store.insert(k, v)` / `undo store.remove(k)` on a key that already held a
// value reverses NOTHING — the undo removes the entry the insert overwrote —
// and yet leaves the registry clean, so `assert no_residue` passes. That is
// the hole issue #1945 closed on the py tier and #2009 asks the other tiers to
// close the same way.
//
// The py fold is `backends/python/runtime.py`: `_journal_note` (7400) records,
// for each host-map write running under a bracket, the value the key held
// BEFORE the first such write; `_not_reversed` (7412) reports a `NotReversed`
// residue when that value is not the value the key holds now; `_judge_journal`
// (7428) runs the check at the map's own release (`Map.drop`, 7473), and
// `Frame._journal_begin` (3620) / `Frame._take_journal` (3630) / `Frame._guard`
// (3690) arm the journal around the bracket's forward write and re-arm it
// while the bracket's `undo` runs.
//
// This is the same mechanism, spelled with this tier's idioms. Emitted code
// calls `<frame>.journalBegin()` immediately before a bracket's forward write —
// the emitter's analog of the `_revl_frame._journal_begin()` py emits at
// backends/python/emit.py:2066 (let-effect), :2096 (effect) and :3103
// (provide-method effect) — and every host-map writer consults `journalNote`.
// The journal is CLOSED where the bracket yields its undo, never at the write
// site: py's `Frame._guard` (3690) calls `_take_journal` (3630) on the disposer
// it is handed, and on this tier those two yield sites are `Frame.bracket` (an
// activation-body bracket) and `Frame.guard` (a method-body `ctx.effect`
// disposer, which cordis calls directly and which therefore never reaches
// `bracket`). Both re-arm the journal while the undo runs, so a key only the
// undo writes is judged too — the inverse is part of what the bracket did.
//
// `journalStack` is the port of py's `_JOURNAL` ContextVar (7397): the frames
// whose brackets are writing right now, innermost last. It is a plain module
// array, not an `AsyncLocalStorage`, because a bracket's forward write never
// crosses an `await` on this tier (a bracket's `acquire` is synchronous — the
// async forms in `_await_statement` are `emit`s and plain awaits, not
// acquisitions), so a task-local stack would buy nothing a module stack cannot
// express. An activation frame's own save/restore (`Frame.journalBegin` /
// `Frame.journalTake`) is what makes a raise out of a forward write harmless:
// the next `journalBegin` on that frame discards the stale entry first, exactly
// as py's `_journal_begin` does (runtime.py:3623).
const journalStack: Frame[] = []

/** `(map, key) -> [value before the first bracketed write, the verb]` — py's
 *  `Map._journaled` (7449). First write wins (`setdefault`, py 7407). */
const journaled = new Map<MapHandle, Map<any, [any, string]>>()

/** One message per key a bracketed write failed to reverse, judged at its
 *  map's `drop` — py's `_not_reversed` residue, surfaced here through
 *  `snapshotRuntime` so `assert no_residue` fails on it. */
export const journalMisses: string[] = []

/** py's `_ABSENT` (7393): "the key was not in the map", distinct from a stored
 *  `undefined`/`null`. */
const ABSENT = Symbol('revl-absent')

function journalShown(value: any): string {
  return value === ABSENT ? 'absent' : JSON.stringify(value) ?? String(value)
}

function journalSame(a: any, b: any): boolean {
  return a === ABSENT || b === ABSENT ? a === b : Object.is(a, b)
}

/** A set of `(map, key)` slots (issue #3304): which keys one bracket's forward
 *  write touched, and which keys a frame already holds a coalescible record for.
 *  py spells a slot `(id(store), key)`; a map of sets is the same identity here. */
class SlotSet {
  private readonly slots = new Map<MapHandle, Set<unknown>>()
  private count = 0

  get size(): number {
    return this.count
  }

  has(store: MapHandle, key: unknown): boolean {
    return this.slots.get(store)?.has(key) === true
  }

  add(store: MapHandle, key: unknown): void {
    let keys = this.slots.get(store)
    if (keys === undefined) this.slots.set(store, (keys = new Set()))
    if (keys.has(key)) return
    keys.add(key)
    this.count += 1
  }

  /** The single slot of a one-slot set. */
  only(): [MapHandle, unknown] {
    for (const [store, keys] of this.slots) for (const key of keys) return [store, key]
    throw new Error('empty slot set')
  }

  clear(): void {
    this.slots.clear()
    this.count = 0
  }
}

/** py's `_journal_note` (7400): remember `key`'s value BEFORE this write, if a
 *  bracket is writing. A no-op outside a journal, so an unbracketed method-body
 *  write is exactly as observable as it was before this change. */
function journalNote(store: MapHandle, key: any, verb: string): void {
  if (journalStack.length === 0) return
  // issue #3304: the keys an open bracket's forward write touched, per frame
  // (an `undo` replaying under the journal has no bracket open)
  for (const frame of journalStack) frame.noteBracketSlot(store, key)
  let entries = journaled.get(store)
  if (entries === undefined) journaled.set(store, (entries = new Map()))
  if (entries.has(key)) return
  entries.set(key, [store.peek(key), verb])
}

/** py's `_judge_journal` (7428) — run at the map's own release, before it is
 *  cleared: every key a bracketed write touched must hold, again, the value it
 *  held before that write. */
function journalJudge(store: MapHandle): void {
  const entries = journaled.get(store)
  if (entries === undefined) return
  journaled.delete(store)
  for (const [key, [prior, verb]] of entries) {
    const now = store.peek(key)
    if (journalSame(prior, now)) continue
    journalMisses.push(
      `${store.label} key ${JSON.stringify(key)} held ${journalShown(prior)} before the ` +
        `first bracketed \`${verb}\` of it and ${journalShown(now)} when the map was released: ` +
        'an undo did not reverse its write',
    )
  }
}

// ---------------------------------------------------------------------------
// Host builtins (docs/backend-ir.md §Host builtins)

let poolCounter = 0

/** A bounded connection pool (see backends/python/runtime.py,
 * ".. _pool-job-semantics:").  Real capacity accounting over a
 * deterministic fake database — no driver dependency. */
export class PoolHandle {
  closed = false
  readonly statements: string[] = []
  readonly label: string
  readonly url: string
  readonly size: number
  /** idle connection ids, lowest first (determinism) */
  private idle: number[]
  private checkedOut: number[] = []

  constructor(url: string, size: number) {
    this.url = url
    this.size = size
    this.idle = Array.from({ length: size }, (_, i) => i + 1)
    this.label = `pool#${++poolCounter}(${url})`
    liveResources.add(this.label)
    record(`${this.label}.open size=${size}`)
  }

  private assertOpen(op: string): void {
    if (this.closed) throw new Error(`${this.label}.${op} after close`)
  }

  /** Borrow a connection for the duration of one statement (silent: only an
   * explicit acquire/release is traced, so existing traces are unchanged). */
  private borrow(op: string): number {
    this.assertOpen(op)
    if (this.idle.length === 0) {
      throw new Error(
        `${this.label}.${op} exhausted (size=${this.size}, in_use=${this.checkedOut.length})`,
      )
    }
    const conn = this.idle.shift() as number
    this.checkedOut.push(conn)
    return conn
  }

  private giveBack(conn: number): void {
    this.checkedOut.splice(this.checkedOut.indexOf(conn), 1)
    this.idle.push(conn)
    this.idle.sort((a, b) => a - b)
  }

  capacity(): number {
    return this.closed ? 0 : this.size
  }

  inUse(): number {
    return this.checkedOut.length
  }

  available(): number {
    return this.idle.length
  }

  /** Check out the lowest-numbered idle connection; throws when exhausted. */
  acquire(): number {
    const conn = this.borrow('acquire')
    record(`${this.label}.acquire conn=${conn} ${this.checkedOut.length}/${this.size}`)
    return conn
  }

  release(conn: number): void {
    this.assertOpen('release')
    if (!this.checkedOut.includes(conn)) {
      throw new Error(`${this.label}.release conn=${conn} is not checked out`)
    }
    this.giveBack(conn)
    record(`${this.label}.release conn=${conn} ${this.checkedOut.length}/${this.size}`)
  }

  query(sql: any): any[] {
    const conn = this.borrow('query')
    try {
      record(`${this.label}.query(${sql})`)
      this.statements.push(String(sql))
      return []
    } finally {
      this.giveBack(conn)
    }
  }

  /** Rows affected. This is the one documented host builtin whose result a
   * revl program reads as an `Int` (`emission fn execute(sql: Str) -> Int` in
   * examples/user_cache.rvl), and `Int` is 64-bit — `bigint` on this tier
   * (docs/arithmetic.md). `acquire`/`capacity`/`inUse`/`available` stay
   * `number`: they are harness introspection, not part of the v0 host stdlib
   * surface in docs/backend-ir.md, and no revl program sees them. */
  execute(sql: any): bigint {
    const conn = this.borrow('execute')
    try {
      record(`${this.label}.execute(${sql})`)
      this.statements.push(String(sql))
      return 1n
    } finally {
      this.giveBack(conn)
    }
  }

  close(): void {
    this.assertOpen('close')
    this.checkedOut.length = 0 // a close actually releases
    this.idle.length = 0
    this.closed = true
    liveResources.delete(this.label)
    record(`${this.label}.close`)
  }
}

// ---------------------------------------------------------------------------
// Job — a cancellable asynchronous unit of work (see the semantics block in
// backends/python/runtime.py).  Deterministic: exactly JOB_TICKS microtask
// turns of simulated work, never a timer.

export const JOB_TICKS = 5

export type JobState = 'pending' | 'done' | 'cancelled'

export class JobCancelledError extends Error {}

let jobCounter = 0
const jobHandles: JobHandle[] = []

export class JobHandle implements PromiseLike<string> {
  readonly name: string
  readonly serial: number
  private status: JobState = 'pending'
  private remainingTicks = JOB_TICKS
  private driven: Promise<string> | undefined

  constructor(name: string) {
    this.name = name
    this.serial = ++jobCounter
    jobHandles.push(this)
    record(`job.run ${name} start`)
  }

  state(): JobState {
    return this.status
  }

  get remaining(): number {
    return this.remainingTicks
  }

  /** pending -> cancelled (true); a no-op returning false otherwise. */
  cancel(): boolean {
    if (this.status !== 'pending') return false
    this.status = 'cancelled'
    record(`job.run ${this.name} cancelled`)
    return true
  }

  private async drive(): Promise<string> {
    if (this.status === 'done') return this.name
    if (this.status === 'cancelled') {
      throw new JobCancelledError(`job "${this.name}" cancelled`)
    }
    while (this.remainingTicks > 0) {
      await Promise.resolve()
      // `state()` (not `this.status`) — cancel() may have run during the
      // await, which control-flow narrowing cannot see.
      if (this.state() === 'cancelled') {
        throw new JobCancelledError(`job "${this.name}" cancelled`)
      }
      this.remainingTicks--
    }
    this.status = 'done'
    record(`job.run ${this.name} done`)
    return this.name
  }

  // Thenable, not an eagerly-started Promise: the work begins on the first
  // `await`, matching the lazy tiers (python/rust) tick-for-tick.
  then<T1 = string, T2 = never>(
    onfulfilled?: ((value: string) => T1 | PromiseLike<T1>) | null,
    onrejected?: ((reason: any) => T2 | PromiseLike<T2>) | null,
  ): PromiseLike<T1 | T2> {
    if (!this.driven) this.driven = this.drive()
    return this.driven.then(onfulfilled, onrejected)
  }
}

/** Handles still in flight — a teardown that abandons a job leaves this > 0. */
export function pendingJobs(): number {
  return jobHandles.filter((job) => job.state() === 'pending').length
}

// ---------------------------------------------------------------------------
// Task[T]: the handle of a started call (issue #3968, docs/stdlib-2.0.md §Task)

export type TaskState = 'running' | 'done' | 'failed' | 'cancelled'

/** Awaiting a `Task[T]` whose call failed or was cancelled. */
export class TaskFailedError extends Error {}

/** issue #3968: started tasks that failed with nobody reading the failure,
 * `<component>.<label>: <cause>`, appended when the owning frame is disposed.
 * Part of the runtime snapshot, so `assert no_residue` reports them. */
export const taskResidue: string[] = []

/** The handle `let t = start <call>` binds: `done()`, the non-blocking
 * `result()`, `cancel()`, and `await t`. The call runs from the moment it is
 * started; the frame that started it cancels it on teardown. `result()` is
 * `undefined` while running (revl's `Opt` is host-undefined/value), an `Ok`
 * once the call returned, an `Err` with the cause once it failed or was
 * cancelled. A Promise cannot be interrupted: `cancel()` settles the handle
 * as cancelled, calls the awaitable's own `cancel()` when it has one (a
 * `JobHandle` does), and ignores whatever the awaitable later settles to.
 * Mirrors backends/python/runtime.py `Task`. */
export class RevlTask<T> implements PromiseLike<T> {
  readonly label: string
  private status: TaskState = 'running'
  private value: T | undefined
  private error: string | undefined
  private read = false
  private readonly settled: Promise<void>
  private settle!: () => void
  private inner: PromiseLike<T> | undefined
  private readonly release: () => void

  constructor(call: () => PromiseLike<T>, label: string, release: (task: RevlTask<T>) => void) {
    this.label = label
    // leave the frame's bookkeeping once nothing is left to cancel or to
    // report: the task is settled, and a failure has been read
    this.release = () => {
      if (this.status !== 'running' && (this.status !== 'failed' || this.read)) release(this)
    }
    this.settled = new Promise<void>((resolve) => { this.settle = resolve })
    record(`task ${label} start`)
    let awaitable: PromiseLike<T>
    try {
      awaitable = call()
    } catch (err) {
      awaitable = Promise.reject(err)
    }
    this.inner = awaitable
    Promise.resolve(awaitable).then(
      (value) => this.finish('done', value, undefined),
      (err) => this.finish('failed', undefined, describeError(err)),
    )
  }

  private finish(state: TaskState, value: T | undefined, error: string | undefined): void {
    if (this.status !== 'running') return
    this.status = state
    this.value = value
    this.error = error
    record(`task ${this.label} ${state}` + (state === 'failed' ? `: ${error}` : ''))
    this.settle()
    this.release()
  }

  state(): TaskState {
    return this.status
  }

  wasRead(): boolean {
    return this.read
  }

  cause(): string | undefined {
    return this.error
  }

  done(): boolean {
    return this.status !== 'running'
  }

  result(): { kind: 'Ok'; value: T } | { kind: 'Err'; value: string } | undefined {
    if (this.status === 'running') return undefined
    this.read = true
    this.release()
    if (this.status === 'done') return { kind: 'Ok', value: this.value as T }
    return { kind: 'Err', value: this.error ?? this.status }
  }

  /** running -> cancelled (true); a no-op returning false otherwise. */
  cancel(): boolean {
    if (this.status !== 'running') return false
    this.finish('cancelled', undefined, 'cancelled')
    const cancellable = this.inner as { cancel?: () => unknown }
    if (typeof cancellable.cancel === 'function') cancellable.cancel()
    return true
  }

  then<T1 = T, T2 = never>(
    onfulfilled?: ((value: T) => T1 | PromiseLike<T1>) | null,
    onrejected?: ((reason: any) => T2 | PromiseLike<T2>) | null,
  ): PromiseLike<T1 | T2> {
    this.read = true
    return this.settled
      .then(() => {
        this.release()
        if (this.status === 'done') return this.value as T
        throw new TaskFailedError(`task ${this.label} ${this.status}: ${this.error}`)
      })
      .then(onfulfilled, onrejected)
  }
}

export function jobHandleList(): JobHandle[] {
  return [...jobHandles]
}

// ---------------------------------------------------------------------------
// Time as a coeffect (roadmap item 57, docs/time-coeffect.md)
//
// A timer (`every 30s { … }` / `after 5m { … }`) is a *revertible schedule*:
// arming it registers a firing with the clock, and its inverse is cancellation,
// so the emitted body yields `() => handle.cancel()` and the component's own
// teardown reverts it like any other effect — no orphaned interval outlives the
// activation (a leak would surface through `liveResources`, the same R4 residue
// set Pool/Map use).  The clock is a *coeffect the harness provides*, not
// wall-clock: `Clock.now()` moves only when something calls `Clock.advance(ms)`
// (`revl test`/replay drives it), so a firing is a deterministic timeline step
// (`fires on the 3rd tick`), never a race.  The reference tier mirrors
// backends/python/runtime.py tick-for-tick.
// ---------------------------------------------------------------------------

export type TimerMode = 'every' | 'after'
export type TimerState = 'live' | 'cancelled' | 'done'

let timerCounter = 0
// The live handles only, arm order (issue #3377): cancelling a handle, or an
// `after` firing, releases it, so a host that swaps for hours neither scans
// dead handles on every advance nor keeps the generation that armed them.
const timers: TimerHandle[] = []

export class TimerHandle {
  readonly serial: number
  readonly mode: TimerMode
  readonly intervalMs: number
  private body: (() => void) | null
  private status: TimerState = 'live'
  nextAt: number
  fired = 0

  constructor(mode: TimerMode, intervalMs: number, body: () => void) {
    if (!Number.isInteger(intervalMs) || intervalMs <= 0) {
      throw new Error(`timer interval must be a positive integer (ms), got ${intervalMs}`)
    }
    this.serial = ++timerCounter
    this.mode = mode
    this.intervalMs = intervalMs
    this.body = body
    this.nextAt = Clock.now() + intervalMs
    timers.push(this)
    liveResources.add(this.label)
    record(`${this.label}.schedule ${mode} ${intervalMs}ms`)
  }

  get label(): string {
    return `timer#${this.serial}`
  }

  state(): TimerState {
    return this.status
  }

  /** live -> cancelled (true); a no-op returning false once spent. The derived
   *  inverse the emitted body yields — running it on teardown proves the
   *  schedule leaves no residue. */
  cancel(): boolean {
    if (this.status !== 'live') return false
    this.status = 'cancelled'
    this.release()
    liveResources.delete(this.label)
    record(`${this.label}.cancel`)
    return true
  }

  /** Leave the clock's live list and drop the body (issue #3377). */
  private release(): void {
    const at = timers.indexOf(this)
    if (at >= 0) timers.splice(at, 1) // absent: an `after` body cancelled itself
    this.body = null
  }

  /** @internal — driven only by Clock.advance. */
  fire(now: number): void {
    this.fired += 1
    clockFirings.push([this.serial, now])
    if (clockFirings.length > CLOCK_FIRINGS_CAP) clockFirings.shift()
    record(`${this.label}.fire #${this.fired} at ${now}ms`)
    this.body?.()
    if (this.mode === 'after') {
      // a one-shot's schedule is spent once it fires; release it through the
      // same path as cancel so `liveResources` clears and the teardown's own
      // `handle.cancel()` is a clean no-op.
      this.status = 'done'
      this.release()
      liveResources.delete(this.label)
      record(`${this.label}.cancel`)
    }
  }
}

/** How many of the most recent firings `Clock.firings()` keeps (issue #3377).
 *  The log is a test aid; a host that runs for hours never reads it. */
const CLOCK_FIRINGS_CAP = 1024
const clockFirings: Array<[number, number]> = []
let clockNow = 0

/** The clock coeffect (item 57): time advances only when the harness calls
 *  `advance`, so timer firings are deterministic timeline steps. */
export const Clock = {
  FIRINGS_CAP: CLOCK_FIRINGS_CAP,
  now(): number {
    return clockNow
  },
  /** Advance logical time by `ms`, firing every timer that comes due —
   *  earliest first, ties broken by arm order — re-arming `every` timers across
   *  the whole span. Returns the firing count so a test can assert exactly how
   *  many steps an advance produced. */
  advance(ms: number): number {
    if (!Number.isInteger(ms) || ms < 0) {
      throw new Error(`clock advance must be a non-negative integer (ms), got ${ms}`)
    }
    const target = clockNow + ms
    let count = 0
    // An event loop: an `every` re-arms and may fire again within one advance,
    // and firings interleave across timers in true time order. Bounded because
    // each pass consumes one firing and every nextAt strictly increases.
    for (;;) {
      let next: TimerHandle | undefined
      for (const t of timers) {
        if (t.state() !== 'live' || t.nextAt > target) continue
        if (
          next === undefined ||
          t.nextAt < next.nextAt ||
          (t.nextAt === next.nextAt && t.serial < next.serial)
        ) {
          next = t
        }
      }
      if (next === undefined) break
      clockNow = next.nextAt
      if (next.mode === 'every') next.nextAt += next.intervalMs
      next.fire(clockNow)
      count += 1
    }
    clockNow = target
    return count
  },
  /** Live timers — a teardown that abandons one leaves this > 0. */
  pending(): number {
    return timers.length
  },
  /** Milliseconds from `now()` until the earliest live timer is due, or null
   *  with no live timer. A host pumping `advance` from a real monotonic source
   *  sleeps this long, then advances by it, so a timer fires on its tick
   *  rather than on a fixed slice (issue #3377). */
  nextDue(): number | null {
    if (timers.length === 0) return null
    let earliest = timers[0].nextAt
    for (const t of timers) if (t.nextAt < earliest) earliest = t.nextAt
    return earliest - clockNow
  },
  /** @internal test aid: how many handles the clock holds (live ones only). */
  _held(): number {
    return timers.length
  },
  /** The recorded firing log: `[timerSerial, firedAtMs]` in order, the most
   *  recent `FIRINGS_CAP` firings only. */
  firings(): Array<[number, number]> {
    return clockFirings.map((f) => [f[0], f[1]])
  },
  reset(): void {
    clockNow = 0
    timerCounter = 0
    timers.length = 0
    clockFirings.length = 0
  },
}

export function scheduleEvery(intervalMs: number, body: () => void): TimerHandle {
  return new TimerHandle('every', intervalMs, body)
}

export function scheduleAfter(intervalMs: number, body: () => void): TimerHandle {
  return new TimerHandle('after', intervalMs, body)
}

let mapCounter = 0

export class MapHandle {
  dropped = false
  readonly label: string
  private readonly data = new globalThis.Map<any, any>()

  constructor() {
    this.label = `map#${++mapCounter}`
    liveResources.add(this.label)
    record(`${this.label}.new`)
  }

  private assertLive(op: string): void {
    if (this.dropped) throw new Error(`${this.label}.${op} after drop`)
  }

  get(key: any): any {
    this.assertLive('get')
    record(`${this.label}.get(${key})`)
    // Opt is bare `value | undefined` on this tier (emit.py: the stdlib Map
    // `lookup` answers undefined when absent — "exactly the Opt None case"),
    // so a missing key must read as `undefined`, never `null`: `None == None`
    // is false for `null == undefined` through revlEq. The interop bridge
    // canonicalizes both to JSON null on the wire.
    return this.data.get(key)
  }

  /** The stored value, or `ABSENT` — the journal's "not in the map" reading of
   *  a key (py's `store.data.get(key, _ABSENT)`, 7402). Unlike `get`, this does
   *  not assert liveness: `drop` judges its journal after marking the map
   *  dropped. */
  peek(key: any): any {
    return this.data.has(key) ? this.data.get(key) : ABSENT
  }

  insert(key: any, value: any): void {
    this.assertLive('insert')
    journalNote(this, key, 'insert')
    record(`${this.label}.insert(${key}, ${value})`)
    this.data.set(key, value)
  }

  insert_if_absent(key: any, value: any): boolean {
    // item 397: the atomic compare-and-set. Node runs one event loop, so this
    // synchronous method (no await) is atomic by run-to-completion: no task can
    // interleave between the membership test and the insert. Returns whether it
    // inserted; a `false` (key already present) leaves the existing value
    // untouched.
    this.assertLive('insert_if_absent')
    journalNote(this, key, 'insert_if_absent')
    if (this.data.has(key)) {
      record(`${this.label}.insert_if_absent(${key}) -> false`)
      return false
    }
    this.data.set(key, value)
    record(`${this.label}.insert_if_absent(${key}) -> true`)
    return true
  }

  remove(key: any): void {
    this.assertLive('remove')
    journalNote(this, key, 'remove')
    record(`${this.label}.remove(${key})`)
    this.data.delete(key)
  }

  // Iteration surface (docs/stdlib-2.0.md §Map). The checker promises
  // `size()`/`keys()` on a host `Map.new()` receiver too, and emit.py lowers
  // both as plain method calls on this object — so they must exist as methods,
  // not the bare `size` getter this class used to carry (which `store.size()`
  // would have tried to *call*). They mirror the value-Map builtins exactly:
  // `size()` is the entry count as a bigint (revl Int is a bigint on this
  // tier, as Pool.execute already returns), `keys()` yields the keys in
  // ascending canonical Str (code-point) order. Read-only — no host trace,
  // like the value-Map queries.
  size(): bigint {
    this.assertLive('size')
    return BigInt(this.data.size)
  }

  keys(): string[] {
    this.assertLive('keys')
    // Canonical order is code-point order; JS's default sort is UTF-16
    // code-unit order, which diverges past U+FFFF, so walk scalars with
    // Array.from (the same comparator emit.py emits as `revlStrCmp` for the
    // value-Map `keys`). The scalars are compared as NUMBERS: comparing the
    // one-scalar strings with `<` is the same code-unit comparison one level
    // down, and put U+10000 before U+FFFF (item 458).
    return ([...this.data.keys()] as string[]).sort((a, b) => {
      const A = Array.from(a), B = Array.from(b)
      const n = Math.min(A.length, B.length)
      for (let i = 0; i < n; i++) {
        const x = A[i].codePointAt(0) as number, y = B[i].codePointAt(0) as number
        if (x !== y) return x < y ? -1 : 1
      }
      return A.length - B.length
    })
  }

  drop(): void {
    this.assertLive('drop')
    // issue #2009: judge this map's write journal BEFORE it is cleared — the
    // last moment the values a bracketed write was supposed to restore are
    // still readable (py's `Map.drop` -> `_judge_journal`, 7473/7428).
    journalJudge(this)
    this.dropped = true
    this.data.clear()
    liveResources.delete(this.label)
    record(`${this.label}.drop`)
  }

  // -- state hand-off protocol (item 53, docs/state-handoff.md) --------------
  //
  // A Map *is* a provider's state: its entries. These are the ts peers of
  // `backends/python/runtime.py`'s `Map.__revl_state__`/`__revl_restore__`, so
  // the same declared `handoff` contract crosses a swap on both tiers: a swap
  // snapshots the live predecessor through this pair, then seats the snapshot
  // in the successor it just loaded. A resource carrying neither (a `Pool`,
  // whose checkouts are transient) migrates as a fresh equivalent, with only
  // its type pinned, exactly as on py.

  /** Snapshot this Map's state: its entries, in insertion order. A copy, so
   *  the snapshot outlives this Map's teardown. */
  __revl_state__(): [any, any][] {
    this.assertLive('__revl_state__')
    return [...this.data.entries()]
  }

  /** Seat a captured snapshot in this (fresh) Map, replacing whatever it
   *  acquired at activation. */
  __revl_restore__(state: [any, any][]): void {
    this.assertLive('__revl_restore__')
    this.data.clear()
    for (const [key, value] of state) this.data.set(key, value)
  }
}

// ---------------------------------------------------------------------------
// Witnessed effects + the two-phase teardown loop
// (items 243/247, docs/design/teardown-contract.md; item 243 Slice 2b)
//
// One LIFO disposer stack per activation, three entry kinds sharing it:
//
//   bracket        acquire's inverse. Replays on EVERY teardown, clean or
//                  aborted (unchanged from before this slice).
//   transactional  a `witnessed` extern's declared inverse (item 243).
//                  Replays ONLY on abort; a clean commit DISCHARGES it and
//                  drops the witness (GC) — the mutation is the deliverable.
//   compensation   an `emit ... compensate ...` best-effort offset (item
//                  247). Replays ONLY on abort, and only in PHASE 2, after
//                  every bracket/transactional inverse has finished — never
//                  on a clean commit (discharged, never run).
//
// `_component_body`/`emit.py` lowers one activation into a SINGLE
// `ctx.effect(function* () {...})`, exactly as before this slice (REPORT.md
// §1.1: only within one effect's own yields does cordis guarantee strict
// LIFO disposal). Every step's disposer is now yielded through one of this
// `Frame`'s registration methods instead of a raw arrow, so all three kinds
// share that one stack in registration order — no second list.
//
// Commit-vs-abort discriminator: "did the body reach its final yield"
// (mirrors backends/python/runtime.py `Frame.drain`, item 243 Slice 2a
// decision 1 — no new cordis signal needed). The emitted body yields two
// sentinels around the ordinary steps:
//
//   yield frame.begin   // FIRST yielded -> disposed LAST (cordis LIFO)
//   ...ordinary steps...
//   yield frame.drain   // LAST yielded  -> disposed FIRST, ONLY reached if
//                       // the body ran to completion (a clean unload)
//
// `drain`, disposed first on a clean unload, flips `committed` before any
// earlier-registered entry's own disposer runs — every bracket/transactional/
// compensation entry then discharges (or, for bracket, still runs) in
// whatever order cordis visits them; the commit path has no phase split
// (docs/design/teardown-contract.md, "The teardown algorithm").
//
// On ABORT, `drain` is never yielded (the throw happens before the body's
// final statement), so `committed` stays false. cordis' OWN disposal chain
// runs each already-yielded disposer strictly sequentially (each `.then()`-
// chained, REPORT.md §1.1) — this is the mechanism that gives Phase 1 (every
// bracket + transactional inverse) automatic LIFO-to-completion, PROVIDED
// each disposer catches its own failure so one throw cannot break the
// `.then()` chain and starve every earlier (later-disposed) entry — the
// contract's "continue-and-record" (both `bracket-fault` and
// `restore-residue`). A compensation entry, invoked at ITS stack position
// during this same chain, does NOT fire there — that would be the OLD
// single-phase a5 behavior the contract retires. It ENQUEUES itself instead
// and returns immediately; `begin`, yielded first and so disposed dead LAST,
// is the "post-unwind hook" the contract's mechanism note describes — by the
// time cordis reaches it every earlier disposer has already run, so Phase 1
// is complete and the compensation queue is fully populated, in exactly the
// LIFO order cordis visited them. `begin` then drains it as Phase 2,
// best-effort and budget-bounded.
//
// No in-call preemption on this tier (teardown-contract.md's per-tier table:
// "typescript: none — single-threaded event loop; nothing runs to observe a
// deadline during a synchronous host call"). The only bound this tier can
// honestly deliver is the NORMATIVE between-compensation deadline check.

/** One boundary crossing's identity, captured at registration — never
 * re-read at teardown (docs/design/teardown-contract.md, "No data hazard").
 * `key` is the capability/service key, `method` the crossing's own method,
 * `args` its captured (serializable) arguments, `site` a best-effort source
 * label. */
export interface Crossing {
  key: string
  method: string
  args: unknown[]
  site: string
}

/** The merged residue schema's `kind` discriminator
 * (docs/design/teardown-contract.md, "The merged residue schema").
 * `unreconstructible` is recovery-only (no durable WAL sink exists on this
 * tier yet — see `DischargeDescriptor` below) and so never appears here. */
export type ResidueKind = 'restore-residue' | 'bracket-fault' | 'compensation-residue'

export interface AttemptedMeta {
  /** The named inverse/compensation call, or `null` iff never attempted
   * (a Phase-2 entry skipped under the budget). */
  call: string | null
  args: unknown[]
  phase: 1 | 2
}

export interface ResidueRecord {
  kind: ResidueKind
  crossing: Crossing
  attempted: AttemptedMeta
  error: { type: string; message: string } | null
  attemptedFlag: boolean
  outcome: 'failed' | 'unknown' | 'not-attempted'
  referent: string
  hint: string
}

/** The envelope both the abort path (here) and `revl recover` (py-only,
 * src/revl/recovery.py) return (docs/design/teardown-contract.md, "The
 * merged residue schema"). */
export interface AbortReport {
  clean: boolean
  outstanding: ResidueRecord[]
  /** Referents still out in the world, derived from `outstanding` — this
   * tier has no `World` adapter of its own (that is py's offline-recovery
   * concern, src/revl/recovery.py), so this is the honest generic view: what
   * the residue records themselves say is still out. */
  worldRemaining: string[]
  proof: string
}

/** The WAL discharge-descriptor shape (docs/design/teardown-contract.md,
 * "WAL descriptor") — every `transactional` inverse and every `compensation`
 * builds one of these AT REGISTRATION, in memory. There is no durable WAL
 * sink wired to this tier yet (that plumbing lives on the py tier only,
 * `backends/python/replay.py` / `src/revl/recovery.py`, out of this slice's
 * scope — see the emitter's module docstring); `Frame.descriptors()` exposes
 * the in-memory shape so a future WAL sink (or a test) can consume it
 * without this Frame needing to know anything about persistence. */
export interface DischargeDescriptor {
  record: 'discharge-descriptor'
  seq: number
  entry: 'transactional' | 'compensation'
  call: { receiver: string; method: string; args: unknown[] }
  origin: Crossing
  witness: unknown | null
  idempotency: string | null
}

export interface DischargeRecord {
  record: 'discharge'
  discharged: number[]
}

const RESIDUE_HINTS: Record<ResidueKind, string> = {
  'restore-residue':
    'the witnessed inverse failed to restore on abort (anticipated — TOCTOU / ' +
    'disk-full are expected failure modes, 243 rule 6); verify the world state ' +
    'by hand and re-run the inverse if it is still safe to.',
  'bracket-fault':
    'a bracket inverse that claimed G5 infallibility raised on abort — this is ' +
    'a CONTRACT-GRADE fault; do not keep trusting this activation\'s ' +
    "'revertible' label without inspecting it by hand.",
  'compensation-residue':
    'the best-effort compensation was attempted (or owed) and did not land; ' +
    'check whether the offsetting action still needs to run by hand.',
}

/** Read a `REVL_*` budget env var (milliseconds). Unset/blank -> `fallback`;
 * `0` -> no bound (the between-compensation check still runs and records
 * nothing expired); a non-finite or negative value falls back too, rather
 * than silently producing a nonsensical deadline. Read once, at Frame
 * construction (activation time) — docs/design/teardown-contract.md, "read
 * once at activation". */
function _revlBudgetMs(name: string, fallback: number): number {
  const env = typeof process !== 'undefined' ? (process as any).env : undefined
  const raw = env ? env[name] : undefined
  if (raw === undefined || raw === '') return fallback
  const parsed = Number(raw)
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback
}

interface _PendingCompensation {
  seq: number
  crossing: Crossing
  methodName: string
  args: unknown[]
  run: () => unknown
}

/** A PROVIDE-METHOD-registered witnessed (transactional) entry (item 318) —
 * the per-tool-call H1 seam. Unlike an activation-body transactional entry
 * (whose disposer the body generator yields into cordis' LIFO stack), a method
 * body has no generator to yield into, and adopting it as a sibling
 * `ctx.effect` is UNSOUND on this cordis-style tier: cordis disposes an adopted
 * effect BEFORE the body effect's final `yield frame.drain`, so on a CLEAN
 * unload the disposer would observe `committed` still false and wrongly replay
 * (revert) the deliverable. So the entry is PARKED here and disposed by `drain`
 * itself, once `committed`/`aborting` are settled — see `transactionalMethod`
 * and `drain`. The observable flags mirror
 * backends/python/runtime.py's `_Transactional.discharged`/`replayed`, so a
 * test can assert the commit-vs-abort fate per entry. */
interface _DeferredTransactional {
  crossing: Crossing
  undoMethod: string
  undo: ((witness: unknown) => unknown) | null
  witness: unknown
  /** committed: inverse skipped, mutation persists, refs GC'd. */
  discharged: boolean
  /** aborted: inverse ran, mutation reverted, refs GC'd. */
  replayed: boolean
}

/** One provide-method call's registration scope (issue #1369, item 522 slice
 * 3): the ts analog of backends/python/runtime.py's `_CallScope`. It records
 * which computer-use crossings started, which one raised, and the witnessed
 * and compensation entries this call registered on its frame. `settles` is
 * true for a UI transaction unit (a method that crosses a computer-use verb),
 * whose failed call settles those entries itself (`Frame.uiTransaction`). */
export interface UiScope {
  frame: Frame
  name: string
  settles: boolean
  crossed: string[]
  failedStep: string | null
  transactional: _DeferredTransactional[]
  compensations: _PendingCompensation[]
  labels: Map<_PendingCompensation, string>
}

/** The run a failed UI transaction unit performed, as py's
 * `Frame.ui_transaction_runs` records it. */
export interface UiTransactionRun {
  unit: string
  failedStep: string | null
  crossed: string[]
  error: { type: string; message: string }
  ran: Array<{ step: string | null; compensation: string; failed: boolean }>
  replayed: string[]
  residue: ResidueRecord[]
  halted: boolean
}

/** The current call scope. Node's `AsyncLocalStorage` when the host has it,
 * so an awaited crossing in an async method stays in its own call's scope
 * while another call runs; otherwise a stack, which is exact for a sync call.
 * The storage is created on the first scope a call opens, never at module
 * load: an `AsyncLocalStorage` instance changes how the process propagates
 * async context, and a program with no computer-use verb must run exactly as
 * before (backends/typescript/test_lifecycle_async_isolation.py). */
type _Als = { getStore(): UiScope | undefined; run<T>(store: UiScope, fn: () => T): T }
let _uiAls: _Als | null | undefined
const _uiStack: UiScope[] = []

function _uiStorage(): _Als | null {
  if (_uiAls === undefined) {
    const getBuiltin = (globalThis as any).process?.getBuiltinModule
    const hooks = typeof getBuiltin === 'function' ? getBuiltin('node:async_hooks') : undefined
    _uiAls = hooks?.AsyncLocalStorage ? new hooks.AsyncLocalStorage() : null
  }
  return _uiAls ?? null
}

function _currentUiScope(): UiScope | undefined {
  // no scope was ever opened: nothing to read, and no storage to create
  if (_uiAls === undefined) return undefined
  return _uiAls !== null ? _uiAls.getStore() : _uiStack[_uiStack.length - 1]
}

function _inUiScope<T>(scope: UiScope, fn: () => T): T {
  const storage = _uiStorage()
  if (storage !== null) return storage.run(scope, fn)
  _uiStack.push(scope)
  try {
    return fn()
  } finally {
    _uiStack.pop()
  }
}

function _scopeFor(frame: Frame): UiScope | undefined {
  const scope = _currentUiScope()
  return scope !== undefined && scope.frame === frame ? scope : undefined
}

function _uiFailed(scope: UiScope, label: string): void {
  if (scope.failedStep === null) scope.failedStep = label
}

/** A computer-use extern (item 522), wrapped where it is defined so the call
 * scope sees the crossing wherever it is written (a statement, a `let`, a
 * `return`, an argument): the ts analog of py's `declared_crossing`. Outside
 * a call scope it is a pass-through, and the call site registers any declared
 * compensation as before. Inside a scope it notes the crossing, registers the
 * declared `compensate` after the host body returns, and on a throw marks this
 * crossing as the step the call failed at and STILL registers its
 * compensation: 538 §10's rule for the failing step, since a raise says the
 * substrate could not confirm the effect, not that it did not land. */
export function uiCrossing<T>(
  label: string,
  run: () => T,
  compensate: (() => unknown) | null,
  crossing: Crossing,
  method: string,
): T {
  const scope = _currentUiScope()
  if (scope === undefined) return run()
  scope.crossed.push(label)
  let value: T
  try {
    value = run()
  } catch (err) {
    _uiFailed(scope, label)
    if (compensate !== null) scope.frame.uiRegister(scope, label, crossing, method, compensate)
    throw err
  }
  if (compensate !== null) scope.frame.uiRegister(scope, label, crossing, method, compensate)
  return value
}

/** `uiCrossing` for an async extern: the same rules, awaited. */
export async function uiCrossingAsync<T>(
  label: string,
  run: () => Promise<T>,
  compensate: (() => unknown) | null,
  crossing: Crossing,
  method: string,
): Promise<T> {
  const scope = _currentUiScope()
  if (scope === undefined) return run()
  scope.crossed.push(label)
  let value: T
  try {
    value = await run()
  } catch (err) {
    _uiFailed(scope, label)
    if (compensate !== null) scope.frame.uiRegister(scope, label, crossing, method, compensate)
    throw err
  }
  if (compensate !== null) scope.frame.uiRegister(scope, label, crossing, method, compensate)
  return value
}

/** ctx -> the activation `Frame` on that context (item 318). Weak-keyed so a
 * torn-down instance's frame is collected with its context. Mirrors
 * backends/python/runtime.py's `_FRAME_BY_CTX`: the session-level abort seam
 * (`Frame.abort`) reaches a live activation's frame through the fiber ctx it
 * already holds. Populated in the `Frame` constructor; a component that never
 * builds a `Frame` (no witnessed/compensation entry) registers nothing. */
const _frameByCtx = new WeakMap<Context, Frame>()

/** The activation `Frame` on `ctx`, or `undefined`. The handle the item-245
 * commit/abort UX (and its tests) use to reach a live activation's frame and
 * call `abort()` before the clean unload that would otherwise implicitly
 * commit every per-tool-call mutation (item 318). */
export function frameForCtx(ctx: Context): Frame | undefined {
  return _frameByCtx.get(ctx)
}

/** One activation's teardown accumulator (item 243 Slice 2b) — the TS analog
 * of `backends/python/runtime.py`'s `Frame`, extended with the `compensation`
 * entry kind and the two-phase abort this tier had no precedent for (py's
 * own `Frame` implements bracket + transactional only; item 247's runtime
 * seam is new work here, built directly from
 * docs/design/teardown-contract.md's algorithm). */
export class Frame {
  readonly ctx: Context
  readonly name: string
  /** Flips true the instant `drain` is disposed — the commit-vs-abort
   * discriminator every registered entry reads at ITS OWN disposal time. */
  committed = false

  private seqCounter = 0
  private descriptorList: DischargeDescriptor[] = []
  private pending: _PendingCompensation[] = []
  private residue: ResidueRecord[] = []
  private readonly budgetMs: number
  private readonly perCallMs: number
  private dischargeRec: DischargeRecord | null = null
  /** item 318: PROVIDE-METHOD-registered witnessed entries (per-tool-call H1),
   * parked here rather than yielded into cordis' LIFO stack, and disposed by
   * `drain` once the commit-vs-abort bit is settled. */
  private deferredList: _DeferredTransactional[] = []
  /** item 247 (method-body compensate remainder): PROVIDE-METHOD-registered COMPENSATION entries (`emit ...
   * compensate ...` in a method body), the compensation analog of
   * `deferredList`. A method body has no generator to yield the compensation
   * disposer into, and adopting it as a sibling `ctx.effect` is unsound (cordis
   * disposes it BEFORE the body `drain`, so it fires the offset on a CLEAN
   * unload — destroying the deliverable, the item-247 bug left on the method-
   * body site). So it is parked here and disposed by `drain`: DISCHARGED on a
   * commit; ENQUEUED onto `pending` on an abort, so `begin`'s post-unwind
   * `runPhase2` fires it after every Phase-1 inverse. */
  private deferredCompensations: _PendingCompensation[] = []
  /** item 318: the reject signal for a component that already activated
   * cleanly. `committed` (flipped by `drain`) answers "did the ACTIVATION body
   * complete"; but a per-tool-call mutation runs AFTER activation, so on any
   * later clean unload `drain` runs and would always commit it. `abort()` sets
   * this BEFORE that unload; `drain` then leaves `committed` false, so every
   * transactional entry — activation-body and method-deferred alike — replays
   * and the mutations revert. */
  private aborting = false
  /** issue #2009: the `journalStack` depth this frame saved when it armed the
   *  host-map write journal, or `null` when it has none open — py's
   *  `Frame._open_journal` (backends/python/runtime.py:3620-3628). */
  private openJournal: number | null = null
  /** issue #3304: the keys the open bracket's forward write touched, set by
   *  `journalBegin` and consumed by `adopt` / `adoptBracket` (py's
   *  `Frame._bracket_slots`). */
  private bracketSlots: SlotSet | null = null
  /** issue #3304: the keys this frame holds a coalescible record for, with only
   *  such records registered since (py's `Frame._coalesce`). */
  private readonly coalesced = new SlotSet()
  /** issue #1369: the runs failed UI transaction units performed, newest
   * last, as py's `ui_transaction_runs`. */
  readonly uiTransactionRuns: UiTransactionRun[] = []
  /** item 53: the stateful host resources this activation acquired, in
   * acquisition order, the ts analog of py's `Frame._resources`. The carrier
   * of a declared `handoff` (docs/state-handoff.md): a swap snapshots this
   * vector from the live predecessor and seats it in the successor. Only a
   * component that declares a `handoff` has its resource acquisitions emitted
   * with `track()`, so this stays empty for every other program and the
   * pre-item-53 emission is byte-identical. */
  readonly resources: any[] = []
  /** issue #3968: the tasks this activation's provide methods started
   * (`let t = start …`), in start order. The cancel-all disposer is adopted
   * at the first start, so a task-free program registers nothing new. */
  // insertion-ordered; a settled task removes itself
  private tasks = new Set<RevlTask<any>>()
  private tasksAdopted = false
  // set once this activation is being torn down: nothing starts after
  private closed = false

  constructor(ctx: Context, name: string) {
    this.ctx = ctx
    this.name = name
    this.budgetMs = _revlBudgetMs('REVL_COMPENSATION_BUDGET_MS', 5000)
    this.perCallMs = _revlBudgetMs('REVL_COMPENSATION_PER_CALL_MS', 1000)
    // item 318: so the session-level abort seam can reach this live activation's
    // frame through the fiber ctx it holds. A no-op for every prior program
    // (nothing looks the frame up unless `abort()` is called).
    _frameByCtx.set(ctx, this)
  }

  /** `let t = start <call>` inside a provide-method body (issue #3968): run
   * `call()` as a task owned by this activation and return its handle. The
   * first start adopts one `ctx.effect` whose disposer cancels every task
   * still running, so a task cannot outlive its component: on unload, abort
   * or swap the running ones are cancelled and each cancellation is recorded.
   * A task that failed and was never read (`result()`, `await`) is recorded
   * then too and joins `taskResidue`, which `assertNoResidue` compares.
   * A method still running after its activation was torn down gets a handle
   * that is already cancelled, and `call` is never made.
   * Mirrors backends/python/runtime.py `Frame.start`. */
  start<T>(call: () => PromiseLike<T>, label: string): RevlTask<T> {
    if (this.closed) {
      const late = new RevlTask<T>(() => new Promise<T>(() => {}), label, () => {})
      late.cancel()
      record(`task ${label} cancelled on unload`)
      return late
    }
    if (!this.tasksAdopted) {
      const frame = this
      this.ctx.effect(() => () => frame.cancelTasks())
      this.tasksAdopted = true
    }
    const create = () => new RevlTask<T>(call, label, (done) => { this.tasks.delete(done) })
    // The call gets its own async context, a copy of the starter's: what it
    // sets in an AsyncLocalStorage, even before its first `await`, stays in
    // the task (python's asyncio task does the same with its contextvars).
    const hooks = (globalThis as any).process?.getBuiltinModule?.('node:async_hooks')
    const task: RevlTask<T> = hooks?.AsyncResource
      ? new hooks.AsyncResource('revl.task').runInAsyncScope(create)
      : create()
    // a call that threw at once settles a tick later, so this never re-adds
    this.tasks.add(task)
    return task
  }

  private cancelTasks(): void {
    this.closed = true
    for (const task of this.tasks) {
      if (task.state() === 'running') {
        task.cancel()
        record(`task ${task.label} cancelled on unload`)
      } else if (task.state() === 'failed' && !task.wasRead()) {
        record(`task ${task.label} failed unread: ${task.cause()}`)
        taskResidue.push(`${this.name}.${task.label}: ${task.cause()}`)
      }
    }
    this.tasks.clear()
  }

  /** The tasks the frame still holds: the running ones and the failures
   * nobody has read (introspection for tests). */
  trackedTasks(): RevlTask<any>[] {
    return [...this.tasks]
  }

  /** The started tasks still running (introspection for tests). */
  runningTasks(): RevlTask<any>[] {
    return this.trackedTasks().filter((task) => task.state() === 'running')
  }

  /** item 53: attribute a freshly-acquired stateful host resource to this
   * activation, so a declared `handoff` can carry it across a swap. Emitted
   * only inside a component that declares a `handoff`; returns the resource so
   * it can be written as `const m = $revl_frame.track(host.Map.new())` or as a
   * standalone line after the acquisition. */
  track<R>(resource: R): R {
    this.resources.push(resource)
    return resource
  }

  private nextSeq(): number {
    this.seqCounter += 1
    return this.seqCounter
  }

  /** Render a thrown value as the residue schema's `{type, message}`. A host
   *  may throw anything, including `Object.create(null)` (which has no
   *  `String()` conversion at all) or an object whose `toString` throws;
   *  recording a residue must never throw out of the unwind loop, so every step
   *  falls back (#3235). */
  private static errorOf(err: unknown): { type: string; message: string } {
    const fallback = { type: 'Error', message: '<unprintable>' }
    try {
      if (err instanceof Error) {
        try {
          return { type: err.constructor.name, message: err.message }
        } catch {
          return fallback
        }
      }
      try {
        return { type: 'Error', message: String(err) }
      } catch {
        return fallback
      }
    } catch {
      return fallback
    }
  }

  /** One argument of a residue referent as text. `Int` is a `bigint` on this
   *  tier and `JSON.stringify` THROWS on one, so a bigint renders as its
   *  decimal digits (no `n`, no quotes: the text the config echo and the other
   *  tiers write), at any depth. Anything the encoder still cannot render
   *  falls back to `String(...)`, so recording a residue never throws. */
  private static showArg(value: unknown, seen: Set<object> = new Set()): string {
    try {
      if (typeof value === 'bigint') return value.toString()
      if (value !== null && typeof value === 'object') {
        // a circular argument used to recurse until the stack overflowed: a
        // value already on the current path renders as a marker instead, and
        // the set is unwound after the branch so a shared (non-cyclic) value
        // still renders in full
        if (seen.has(value)) return '<circular>'
        seen.add(value)
        try {
          if (Array.isArray(value)) {
            return `[${value.map((v) => Frame.showArg(v, seen)).join(',')}]`
          }
          if (Object.getPrototypeOf(value) === Object.prototype) {
            const o = value as Record<string, unknown>
            return `{${Object.keys(o).map((k) => `${JSON.stringify(k)}:${Frame.showArg(o[k], seen)}`).join(',')}}`
          }
        } finally {
          seen.delete(value)
        }
      }
      return JSON.stringify(value) ?? String(value)
    } catch {
      try { return String(value) } catch { return '<unprintable>' }
    }
  }

  private static referentOf(crossing: Crossing): string {
    const args = crossing.args.map((a) => Frame.showArg(a)).join(', ')
    return `${crossing.key}.${crossing.method}(${args})`
  }

  private pushResidue(
    kind: ResidueKind,
    crossing: Crossing,
    attempted: AttemptedMeta,
    err: unknown,
    outcome: ResidueRecord['outcome'] = 'failed',
  ): void {
    this.residue.push({
      kind,
      crossing,
      attempted,
      error: err === undefined ? null : Frame.errorOf(err),
      attemptedFlag: attempted.call !== null,
      outcome,
      referent: Frame.referentOf(crossing),
      hint: RESIDUE_HINTS[kind],
    })
  }

  // -- host-map write journal (issue #1945 part 2 / #2009) -------------------

  /** py's `Frame._journal_begin` (backends/python/runtime.py:3620): open the
   *  write journal for the effect bracket about to run its forward write, so a
   *  host-map writer can remember what the key it overwrites held.
   *
   *  Called by emitted code immediately before the bracket's `acquire` — the
   *  analog of the `_revl_frame._journal_begin()` py emits at
   *  backends/python/emit.py:2066/:2096 (activation body) and :3103 (method
   *  body). Closing it is NOT the emitter's job on either tier: py closes it
   *  where the bracket yields its undo (`_guard` -> `_take_journal`), which on
   *  this tier is `bracket` / `guard` below.
   *
   *  A forward write that RAISED left the journal open; this discards that
   *  stale entry first, so a raising acquisition cannot leave the journal
   *  armed for the rest of the run. */
  journalBegin(): void {
    if (this.openJournal !== null) this.journalTake()
    this.openJournal = journalStack.length
    this.bracketSlots = new SlotSet()
    journalStack.push(this)
  }

  /** issue #3304: note a key the open bracket's forward write touched. */
  noteBracketSlot(store: MapHandle, key: unknown): void {
    if (this.openJournal !== null && this.bracketSlots !== null) this.bracketSlots.add(store, key)
  }

  /** issue #3304, py's `Frame.adopt`: a method-body bracket that is not an
   *  absolute table inverse may read or write any key when it replays, so no
   *  later record is coalesced across it, and no bracket's slots carry over to
   *  a later adopt. Returns the effect. */
  adopt<T>(effect: T): T {
    this.coalesced.clear()
    this.bracketSlots = null
    return effect
  }

  /** issue #3304, py's `Frame.adopt_bracket`: `adopt` for a method-body bracket
   *  the emitter proved an ABSOLUTE table inverse on a literal or named key
   *  (`insert -> remove`, or the #1980 `match prev` restore). Such an inverse
   *  writes only its own `(map, key)`, reads nothing the frame changes, and
   *  sets the key to one fixed value.
   *
   *  When the forward write journaled exactly one `(map, key)` and the frame
   *  already holds such a record for it, with only such records registered
   *  since, the new record is taken off the fiber WITHOUT RUNNING. Inverses
   *  replay LIFO: the new record would run first and the kept one after it,
   *  with only records on other keys between them, so the key ends at the kept
   *  record's value either way. The world, the `NotReversed` verdict and every
   *  other key are the same, and the frame holds one record per key instead of
   *  one per call. Returns the effect. */
  adoptBracket<T>(effect: T): T {
    const slots = this.bracketSlots
    this.bracketSlots = null
    if (slots === null || slots.size !== 1) return this.adopt(effect)
    const [store, key] = slots.only()
    if (this.coalesced.has(store, key) && this.releaseUnrun(effect)) return effect
    this.coalesced.add(store, key)
    return effect
  }

  /** Take a cordis effect off its fiber without running its disposers; whether
   *  it was one. Anything else is left alone and kept as before. The released
   *  wrapper is dropped by the caller (the emitter discards it), so nothing can
   *  call it and run its inverse. */
  private releaseUnrun(effect: unknown): boolean {
    const fiber = (this.ctx as any).fiber
    return typeof effect === 'function' && fiber?._disposables?.delete(effect) === true
  }

  /** py's `Frame._take_journal` (3630): close this frame's open write journal,
   *  if any; whether one was open. */
  journalTake(): boolean {
    const prev = this.openJournal
    this.openJournal = null
    if (prev === null) return false
    journalStack.length = prev
    return true
  }

  /** py's `Frame._guard` (3690), the journal half of it: wrap one disposer so
   *  it runs with the journal re-armed, because the UNDO of a bracketed write
   *  is part of what the bracket did — a key only the undo touches must be
   *  judged too. Closing the journal first is the other half, and the reason
   *  this is a Frame method rather than a free function: only the frame that
   *  opened the journal may close it.
   *
   *  An activation-body bracket routes through `bracket` below, which does the
   *  same two things inline. A method-body bracket is a bare `ctx.effect`
   *  disposer cordis calls directly — it never passes through `bracket` — so
   *  the emitter hands its inverse to this instead. */
  guard<T extends (...args: any[]) => any>(inverse: T): T {
    const journal = this.journalTake()
    const frame = this
    const guarded = (...args: any[]): any => {
      if (journal) journalStack.push(frame)
      try {
        return inverse(...args)
      } finally {
        if (journal) journalStack.pop()
      }
    }
    return guarded as unknown as T
  }

  // -- entry registration ---------------------------------------------------

  /** Register a bracket (acquire) inverse. Replays on every teardown —
   * unchanged in outward behavior — but now routed through the Frame so a
   * Phase-1 failure is caught and recorded (`bracket-fault`) instead of
   * throwing straight into cordis' disposer chain, where an uncaught raise
   * would break the `.then()` chain and skip every earlier (later-disposed)
   * entry — exactly the residue "continue-and-record" forbids. The
   * contract's commit-path pseudocode has no catch on this arm ("still
   * runs"): a failure there is not this loop's to swallow. */
  bracket(crossing: Crossing, undoMethod: string, inverse: () => unknown): () => unknown {
    // issue #2009: the bracket has just yielded its undo, so the write journal
    // closes HERE (py's `_guard` -> `_take_journal`, runtime.py:3690/3630) —
    // not at the write site. It is re-armed around the undo, so a key only the
    // undo writes is judged as well (py re-enters `_JOURNAL` around the
    // disposer for exactly this reason).
    const journal = this.journalTake()
    const frame = this
    return () => {
      if (journal) journalStack.push(frame)
      try {
        if (this.committed) return inverse()
        try {
          return inverse()
        } catch (err) {
          this.pushResidue('bracket-fault', crossing, { call: undoMethod, args: crossing.args, phase: 1 }, err)
        }
      } finally {
        if (journal) journalStack.pop()
      }
    }
  }

  /** Register a witnessed (transactional) inverse (item 243): abort-only
   * replay, commit-time discharge + witness GC. `witness` is the `Ok`
   * payload, captured once here at registration — never re-read at
   * teardown. Builds the WAL discharge-descriptor eagerly (in memory; see
   * `DischargeDescriptor`'s docstring for why there is no durable sink yet).
   *
   * `W` is the witness type (issue #198). It was `unknown` on both parameters,
   * which made the emitted call site — `(result) => undo(result)`, where `undo`
   * takes the tier's concrete witness interface — a type error in EVERY module
   * that registers a witnessed inverse: 20 of them across four emitted modules,
   * unseen because `tsconfig.json` never included `tests/generated/`. Tying the
   * two parameters together contextually types the emitted arrow's parameter as
   * the witness the call also passes, which is what it always was at runtime.
   */
  transactional<W>(
    crossing: Crossing,
    undoMethod: string,
    undo: (witness: W) => unknown,
    witness: W,
  ): () => unknown {
    const seq = this.nextSeq()
    this.descriptorList.push({
      record: 'discharge-descriptor',
      seq,
      entry: 'transactional',
      call: { receiver: this.name, method: undoMethod, args: [witness] },
      origin: crossing,
      witness,
      idempotency: null,
    })
    return () => {
      // discharge (below, in `drain`) already accounted for this seq the
      // instant `committed` flipped true — nothing left to do here.
      if (this.committed) return
      try {
        return undo(witness)
      } catch (err) {
        this.pushResidue('restore-residue', crossing, { call: undoMethod, args: [witness], phase: 1 }, err)
      }
    }
  }

  /** Register a PROVIDE-METHOD witnessed (transactional) inverse (item 318) —
   * the per-tool-call H1 seam. An agent's fs mutation fires from a
   * provide-method (per request), and its inverse must OUTLIVE the method call:
   * the method returns, but the rollback must survive until the
   * component/session commits or aborts. This component's activation frame is
   * that accumulator — component-long, and its `committed`/`aborting` bit
   * already drives every transactional entry's discharge-vs-replay.
   *
   * Unlike `transactional` (whose disposer the activation body yields into
   * cordis' LIFO stack), this does NOT return a disposer: a method body has no
   * generator to yield into, and adopting a sibling `ctx.effect` is unsound on
   * this cordis-style tier (disposed BEFORE the body's `drain`, so a clean
   * unload would see `committed` false and wrongly revert the deliverable — the
   * hazard item 318 found on py). So the entry is PARKED in `deferredList` and
   * disposed by `drain`, where `committed`/`aborting` is already settled. The
   * WAL discharge-descriptor is still built at registration, durably ahead of
   * the commit-vs-abort decision, so `descriptors()` enumerates every crossing
   * and `drain`'s discharge record names every committed one. Registration is
   * unconditional here; the emitted call site invokes it only on the `Ok`
   * branch, so a failed mutation that touched nothing schedules no rollback.
   *
   * `W` is the witness type — see `transactional` above (issue #198). */
  transactionalMethod<W>(
    crossing: Crossing,
    undoMethod: string,
    undo: (witness: W) => unknown,
    witness: W,
  ): _DeferredTransactional {
    const seq = this.nextSeq()
    this.descriptorList.push({
      record: 'discharge-descriptor',
      seq,
      entry: 'transactional',
      call: { receiver: this.name, method: undoMethod, args: [witness] },
      origin: crossing,
      witness,
      idempotency: null,
    })
    const entry: _DeferredTransactional = {
      crossing,
      undoMethod,
      // `deferredList` is heterogeneous — one frame accumulates witnesses of
      // many shapes — so the STORED inverse is erased to `unknown`. `W` exists
      // only to tie `undo`'s parameter to `witness` AT THE CALL SITE, which is
      // the whole point: the emitted `(result) => unstash(result)` is
      // contextually typed `Stash`, not `unknown`. Erasure here is sound
      // because `witness` is stored alongside and is the only value ever fed
      // to `undo` (see `drain`/`replay`).
      undo: undo as (witness: unknown) => unknown,
      witness,
      discharged: false,
      replayed: false,
    }
    this.deferredList.push(entry)
    _scopeFor(this)?.transactional.push(entry)   // settled by a UI unit on failure
    return entry
  }

  /** Mark this activation ABORTING (item 318). A component that activated
   * cleanly reaches its final `yield frame.drain`, so any later clean unload
   * runs `drain` and would implicitly COMMIT every accumulated transactional
   * entry. A session-level reject calls this first: `drain` then leaves
   * `committed` false, so the activation-body transactional entries AND the
   * per-tool-call deferred entries all replay their inverses and the mutations
   * revert, residue-free. Idempotent; a no-op on the commit path. */
  abort(): void {
    this.aborting = true
  }

  /** The parked per-tool-call transactional entries not yet disposed
   * (introspection for the H1 proof, mirroring
   * backends/python/runtime.py's `_deferred_transactional`). */
  deferredEntries(): _DeferredTransactional[] {
    return [...this.deferredList]
  }

  /** Register a compensation (item 247): audit-facing, best-effort,
   * ABORT-ONLY, Phase 2. `args` are captured here, at registration — never
   * re-read at teardown (the "no data hazard" reason for the phase split).
   * Never runs on a clean unload (discharged: the forward emission was
   * already the deliverable). On abort it does not fire when cordis visits
   * its stack position — see this section's module doc for the enqueue/
   * post-unwind-hook mechanism. */
  compensation(
    crossing: Crossing,
    method: string,
    args: unknown[],
    run: () => unknown,
  ): () => unknown {
    const seq = this.nextSeq()
    this.descriptorList.push({
      record: 'discharge-descriptor',
      seq,
      entry: 'compensation',
      call: { receiver: this.name, method, args },
      origin: crossing,
      witness: null,
      idempotency: null,
    })
    const entry: _PendingCompensation = { seq, crossing, methodName: method, args, run }
    return () => {
      // discharge (below, in `drain`) already accounted for this seq the
      // instant `committed` flipped true — nothing left to do here.
      if (this.committed) return
      this.pending.push(entry)
    }
  }

  /** Register a PROVIDE-METHOD `emit ... compensate ...` step's offset as a
   * COMPENSATION on THIS component's activation frame (item 247 (method-body compensate remainder)) — the
   * compensation analog of `transactionalMethod` (item 318), and the method-body
   * analog of `compensation` (item 247). A per-tool-call emission fires from a
   * provide-method; its offset must outlive the method call and is owed ONLY on
   * an abort, never on a clean commit (the emission was the deliverable).
   *
   * Unlike `compensation` (whose disposer the activation body's generator yields
   * into cordis' LIFO stack), a method body has no generator to yield into.
   * Adopting the disposer as a sibling `ctx.effect` is UNSOUND — cordis disposes
   * it BEFORE the body's `drain`, firing the offset on a clean unload (the
   * placeholder-lowering bug this closes). So the entry is PARKED in
   * `deferredCompensations` and disposed by `drain`: DISCHARGED on a commit
   * (never runs — its seq still joins the discharge record); ENQUEUED onto
   * `pending` on an abort, where `begin`'s post-unwind `runPhase2` fires it in
   * Phase 2 after every proof inverse. `args` are captured at registration (the
   * "no data hazard" reason for the phase split), exactly as `compensation`. */
  compensationMethod(
    crossing: Crossing,
    method: string,
    args: unknown[],
    run: () => unknown,
  ): void {
    const seq = this.nextSeq()
    this.descriptorList.push({
      record: 'discharge-descriptor',
      seq,
      entry: 'compensation',
      call: { receiver: this.name, method, args },
      origin: crossing,
      witness: null,
      idempotency: null,
    })
    const entry: _PendingCompensation = { seq, crossing, methodName: method, args, run }
    this.deferredCompensations.push(entry)
    _scopeFor(this)?.compensations.push(entry)   // settled by a UI unit on failure
  }

  /** Register a computer-use crossing's DECLARED compensation in its call
   * scope (`uiCrossing`), through `compensationMethod`, and label the entry
   * with the crossing it offsets. */
  uiRegister(scope: UiScope, label: string, crossing: Crossing, method: string,
             run: () => unknown): void {
    this.compensationMethod(crossing, method, [], run)
    const entry = scope.compensations[scope.compensations.length - 1]
    if (entry !== undefined) scope.labels.set(entry, label)
  }

  /** The registration scope for one provide-method call that can reach a
   * computer-use extern but does not cross one itself: it never settles; a
   * failed call's entries stay parked for the activation's verdict. */
  callScope<T>(name: string, body: () => T): T {
    return _inUiScope(this.newScope(name, false), body)
  }

  /** `callScope` for an async provide method. */
  async callScopeAsync<T>(name: string, body: () => Promise<T>): Promise<T> {
    return _inUiScope(this.newScope(name, false), body)
  }

  /** The UI transaction unit for one provide-method call (item 522 slice 3,
   * issue #1369): the ts analog of py's `Frame.ui_transaction`. The emitter
   * wraps a provide method that crosses a computer-use verb in it. If the call
   * throws, the unit settles the entries this call registered and the error
   * propagates unchanged (`unwindUiUnit`). */
  uiTransaction<T>(name: string, body: () => T): T {
    const scope = this.newScope(name, true)
    return _inUiScope(scope, () => {
      try {
        return body()
      } catch (err) {
        this.unwindUiUnit(scope, err)
        throw err
      }
    })
  }

  /** `uiTransaction` for an async provide method. */
  async uiTransactionAsync<T>(name: string, body: () => Promise<T>): Promise<T> {
    const scope = this.newScope(name, true)
    return _inUiScope(scope, async () => {
      try {
        return await body()
      } catch (err) {
        this.unwindUiUnit(scope, err)
        throw err
      }
    })
  }

  private newScope(name: string, settles: boolean): UiScope {
    return { frame: this, name, settles, crossed: [], failedStep: null,
             transactional: [], compensations: [], labels: new Map() }
  }

  /** Settle the entries a FAILED unit registered, and record the run: the
   * teardown contract's abort, scoped to this call. Phase 1 replays the call's
   * witnessed inverses newest first, Phase 2 runs its compensations newest
   * first, each continue-and-record. The entries leave the deferred lists
   * first, so neither a later commit (which would discharge them) nor a later
   * abort (which would run them again) reaches them. Mirrors py's
   * `Frame._unwind_ui_unit`. */
  private unwindUiUnit(unit: UiScope, error: unknown): void {
    const transactional = unit.transactional.filter((e) => this.deferredList.includes(e))
    const compensations = unit.compensations.filter((e) => this.deferredCompensations.includes(e))
    this.deferredList = this.deferredList.filter((e) => !transactional.includes(e))
    this.deferredCompensations = this.deferredCompensations.filter((e) => !compensations.includes(e))
    const residueBefore = this.residue.length
    const replayed: string[] = []
    for (const entry of [...transactional].reverse()) {
      entry.replayed = true
      const undo = entry.undo
      const witness = entry.witness
      entry.undo = null
      entry.witness = null
      if (undo !== null) {
        try {
          undo(witness)
        } catch (err) {
          this.pushResidue('restore-residue', entry.crossing,
            { call: entry.undoMethod, args: [witness], phase: 1 }, err)
        }
      }
      replayed.push(entry.undoMethod)
    }
    const ran: UiTransactionRun['ran'] = []
    for (const entry of [...compensations].reverse()) {
      let failed = false
      try {
        entry.run()
      } catch (err) {
        failed = true
        this.pushResidue('compensation-residue', entry.crossing,
          { call: entry.methodName, args: entry.args, phase: 2 }, err)
      }
      ran.push({ step: unit.labels.get(entry) ?? null, compensation: entry.methodName, failed })
    }
    this.uiTransactionRuns.push({
      unit: unit.name,
      failedStep: unit.failedStep,
      crossed: [...unit.crossed],
      error: Frame.errorOf(error),
      ran,
      replayed,
      residue: this.residue.slice(residueBefore),
      halted: false,
    })
  }

  /** A provide method crossed an extern that DECLARES its own compensation
   * (`extern emission fn put(..) compensate undo()`, issue #1511). The emitter
   * renders every such call, in any position, as `frame.declared(<call>, ..)`:
   * the call has already returned when this runs, so the offset is owed, and
   * it parks through `compensationMethod`, the entry a site-spelled method-body
   * compensation makes. A call that threw never reaches here and registers
   * nothing. Returns the call's value, so the call stays an expression. */
  declared<T>(value: T, crossing: Crossing, method: string, run: () => unknown): T {
    this.compensationMethod(crossing, method, [], run)
    return value
  }

  // -- prologue / epilogue sentinels ----------------------------------------

  /** Yielded FIRST -> disposed LAST. No-op on commit (nothing left to do —
   * the commit path has no phase split). On abort this is the "post-unwind
   * hook": every earlier-registered entry has already been disposed by the
   * time cordis reaches this one, so Phase 1 is complete and the
   * compensation queue is fully populated — drain it as Phase 2. */
  begin = (): void => {
    if (this.committed) return
    this.runPhase2()
  }

  /** Yielded LAST -> disposed FIRST. Reaching disposal here IS the proof the
   * body ran to completion: a clean, committing unload (mirrors
   * backends/python/runtime.py `Frame.drain`'s "did drain run"
   * discriminator). Flips `committed` before any earlier-registered entry's
   * own disposer runs, later in this same `.then()` chain. */
  drain = (): void => {
    this.closed = true   // issue #3968: no task starts from here on
    // item 318: `aborting` is the reject signal for an already-activated
    // component (a session-level abort of per-tool-call work). When set,
    // `drain` runs but does NOT commit: `committed` stays false, so every
    // transactional entry — the activation body's cordis-yielded ones AND the
    // method-registered deferred ones below — replays its inverse and the
    // mutations revert. A plain unload never sets it, so this stays
    // byte-identical to the previous unconditional commit for every existing
    // activation-body-only program.
    if (!this.aborting) this.committed = true
    this.coalesced.clear()   // issue #3304: the frame's records are being disposed
    // Every registered transactional/compensation entry WILL discharge — the
    // flag just flipped true, and every entry's own disposer reads it — so
    // the discharge record can be built from the full registry right now,
    // rather than waiting for each one to actually be disposed (which, for
    // `begin`, yielded first and so disposed LAST, would still be pending at
    // this point). Mirrors backends/python/runtime.py `Frame.drain`, which
    // reads `self._transactional` the same way, eagerly, at this same point.
    // The discharge record is the COMMIT proof; it must NOT be written for an
    // aborting teardown, where the inverses are being replayed, not committed.
    if (this.committed && this.descriptorList.length) {
      this.dischargeRec = {
        record: 'discharge',
        discharged: this.descriptorList.map((d) => d.seq),
      }
    }
    // item 318: dispose the method-registered (deferred) transactional entries
    // HERE, now that the commit-vs-abort bit is settled. They are not cordis
    // disposers, so this is their SOLE disposal — no double-free with the
    // fiber's own unwind. On a commit each discharges (mutation persists,
    // witness GC'd); on an abort each replays (reverts, residue-free). A
    // Phase-1 restore failure is caught and recorded (`restore-residue`),
    // never thrown into the disposer chain — same continue-and-record rule as
    // the activation-body transactional inverse.
    //
    // item 369: replay in reverse INVOCATION order (LIFO), NOT registration
    // order. `deferredList` is pushed newest-last as each provide-method fires
    // (`transactionalMethod`), so it must be drained newest-FIRST — exactly
    // like the activation-body path, where cordis unwinds its disposer stack
    // LIFO. On a COMMIT order is immaterial (every entry no-op discharges);
    // on an ABORT two inverses whose
    // paths OVERLAP must undo newest-first or a FIFO replay leaves residue or
    // DESTROYS pre-session data — every stdlib/fs.rvl inverse is idempotent-
    // and-total, so the oldest inverse runs first, no-ops, and the newer one
    // undoes into the hole (G7, 243 §2). Mirrors backends/python/runtime.py.
    const deferred = [...this.deferredList].reverse()
    this.deferredList = []
    for (const entry of deferred) {
      if (this.committed) {
        entry.discharged = true
        entry.undo = null
        entry.witness = null
        continue
      }
      entry.replayed = true
      const undo = entry.undo
      const witness = entry.witness
      entry.undo = null
      entry.witness = null
      if (undo === null) continue
      try {
        undo(witness)
      } catch (err) {
        this.pushResidue(
          'restore-residue',
          entry.crossing,
          { call: entry.undoMethod, args: [witness], phase: 1 },
          err,
        )
      }
    }
    // item 247 (method-body compensate remainder): dispose the method-registered COMPENSATION entries now that the
    // commit-vs-abort bit is settled — the compensation analog of the deferred
    // transactional loop above, and the method-body analog of the activation-
    // body `compensation` (item 247). On a COMMIT each DISCHARGES (never runs —
    // the emission was the deliverable; its seq already joined the discharge
    // record above). On an ABORT each is ENQUEUED onto `pending`, never fired
    // inline here, so `begin`'s post-unwind `runPhase2` fires it in Phase 2
    // strictly AFTER every Phase-1 inverse (the deferred transactional above AND
    // the activation-body disposers cordis unwinds between `drain` and `begin`).
    // Enqueued newest-first so Phase 2 runs the newest compensation first (LIFO),
    // matching the activation-body path.
    if (!this.committed) {
      const deferredComp = [...this.deferredCompensations].reverse()
      for (const entry of deferredComp) this.pending.push(entry)
    }
    this.deferredCompensations = []
  }

  private runPhase2(): void {
    const total = this.budgetMs
    const deadline = total === 0 ? Number.POSITIVE_INFINITY : Date.now() + total
    // LIFO within Phase 2: `pending` is already in exactly that order — each
    // compensation pushed itself in the order cordis called its disposer,
    // which is cordis' own LIFO position order (its disposal chain visits
    // yields newest-first) — no extra reverse needed.
    for (const entry of this.pending) {
      if (Date.now() >= deadline) {
        this.pushResidue(
          'compensation-residue', entry.crossing,
          { call: null, args: entry.args, phase: 2 }, 'deadline-expired', 'not-attempted',
        )
        continue
      }
      // `perCallMs` is read (env parity across tiers) but cannot cut off an
      // in-flight synchronous call on this tier — see the module doc above.
      void this.perCallMs
      try {
        entry.run()
      } catch (err) {
        this.pushResidue(
          'compensation-residue', entry.crossing,
          { call: entry.methodName, args: entry.args, phase: 2 }, err,
        )
      }
    }
    this.pending = []
  }

  // -- introspection ---------------------------------------------------------

  /** The WAL discharge-descriptors built at registration, in registration
   * (`seq`) order — see `DischargeDescriptor`'s docstring. */
  descriptors(): DischargeDescriptor[] {
    return [...this.descriptorList]
  }

  /** The discharge record written when `drain` ran (a clean commit), or
   * `null` before that or when nothing needed discharging. */
  dischargeRecord(): DischargeRecord | null {
    return this.dischargeRec
  }

  /** The merged residue envelope (docs/design/teardown-contract.md, "The
   * merged residue schema"). Only meaningful once this frame's `ctx.effect`
   * has finished disposing after an ABORT — nothing in the commit-path
   * pseudocode can add a residue record, so `outstanding` is always empty
   * after a clean unload. */
  report(): AbortReport {
    const outstanding = [...this.residue]
    const worldRemaining = [...new Set(outstanding.map((r) => r.referent))]
    return { clean: outstanding.length === 0, outstanding, worldRemaining, proof: this.proof(outstanding) }
  }

  private proof(outstanding: ResidueRecord[]): string {
    if (outstanding.length === 0) {
      return `${this.name}: every Phase-1 inverse and Phase-2 compensation completed; no residue.`
    }
    const counts: Record<string, number> = {}
    for (const r of outstanding) counts[r.kind] = (counts[r.kind] ?? 0) + 1
    const parts = Object.entries(counts).map(([k, n]) => `${n} ${k}`).join(', ')
    return `${this.name}: ${outstanding.length} residue record(s) (${parts}) — never claiming a ` +
      "dead closure ran; see 'outstanding' for what to check by hand."
  }
}

// ---------------------------------------------------------------------------
// Verified provider state hand-off on hot-swap (item 53, docs/state-handoff.md)
//
// The ts peer of the py tier's `Session._capture_provider_state` /
// `_restore_provider_state` + `_abort_swap`. A swap replaces one live
// provider's fiber with a successor's, carrying the declared `handoff` state
// across so the successor starts WARM instead of cold:
//
//   1. capture, while the predecessor is still live and its world still
//      exists, the ts analog of py's `frame._resources`, the vector
//      `Frame.track` accumulated in acquisition order;
//   2. check the whole vector, then apply, one incompatible resource
//      rejects with nothing half-written;
//   3. on any failure past the teardown, roll the whole swap back: dispose the
//      half-loaded successor, reload the predecessor and re-seat its captured
//      state, so the composition is exactly as if the swap had never been
//      attempted.
//
// Admission (`compile_source` with the running manifest) proves the DECLARED
// shapes §5-compatible (`admission._handoff_compatible`) before a candidate
// module exists. This tier has no MCP session engine and no trusted-proposal
// path, so the caller contract is the same one every emit has: the successor
// was admitted against the running manifest. The runtime check here is
// stricter and narrower than py's: it cannot re-run the §5 relation, so
// `swapProvider` requires the two declared hand-off types to be IDENTICAL and
// refuses any difference before teardown (a widened acceptor that admission
// would allow is refused at runtime too). Below the declared type it checks
// the vector structurally, length and each resource's host class, the same
// defence in depth py's session performs. A host that loads a successor it
// did not admit is outside this check. See docs/state-handoff.md.

export interface HandoffDecl {
  /** The provided key whose state crosses. */
  key: string
  /** The declared state shape as rendered in the IR (e.g. `Map[Str, Str]`).
   *  Carried for the report and diagnostics; the accept-vs-export §5 relation
   *  is admission's, computed in the compiler, not on this tier. */
  type?: string
}

/** An emitted component that may declare a `handoff` (the emitter writes the
 *  declaration onto the component object when the IR carries one). */
export interface HandoffComponent extends RealmComponent {
  handoff?: HandoffDecl
}

/** One resource's captured state: the vector's type pin plus the snapshot the
 *  resource's `__revl_state__` answered, or `null` when it carries none (a
 *  `Pool`, whose checkouts are transient). */
export interface CapturedResource {
  type: string
  state: any
}

/** What the swap reports per provided key (the `handoff` block py's
 *  `Session.swap` returns). */
export interface HandoffEntry {
  component: string
  migrated: boolean
  /** The resources whose state actually crossed (not merely type-pinned). */
  resources: number
  /** Why a declared hand-off started cold (`migrated: false`): `realm` when
   *  the hand-off key was placed in another realm, `placement` when another
   *  key of the component's placement differs. The same words py reports. */
  reason?: 'realm' | 'placement'
  /** A plain-language note for a cold entry. */
  note?: string
}

/** A swap the ts tier refused: either the successor could not load or its
 *  state vector does not match the predecessor's. By the time this is thrown
 *  the swap has been rolled back and the predecessor is serving again. */
export class SwapRejected extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'SwapRejected'
  }
}

/** A swap that failed AND whose rollback failed too: the predecessor is not
 *  serving. Any half-restored predecessor fiber was disposed, so nothing serves
 *  the key until the caller loads a provider. */
export class SwapRollbackFailed extends SwapRejected {
  constructor(message: string) {
    super(message)
    this.name = 'SwapRollbackFailed'
  }
}

/** A captured state vector that cannot migrate onto the successor, the
 *  runtime-shape half of the hand-off gate. Admission has already checked the
 *  DECLARED shapes; this is defence in depth. */
export class StateIncompatible extends SwapRejected {
  constructor(message: string) {
    super(message)
    this.name = 'StateIncompatible'
  }
}

function resourceType(resource: any): string {
  const ctor = resource?.constructor
  return typeof ctor === 'function' && ctor.name ? ctor.name : typeof resource
}

/** Snapshot a live provider's state vector, keyed by acquisition order (the
 *  order the successor reproduces deterministically, that is what makes the
 *  positional restore sound). Empty for a component that declares no
 *  `handoff`, whose acquisitions are not tracked. */
export function captureProviderState(fiber: Fiber): CapturedResource[] {
  const frame = frameForCtx(fiber.ctx)
  if (frame === undefined) return []
  return frame.resources.map((resource) => ({
    type: resourceType(resource),
    state: typeof resource?.__revl_state__ === 'function'
      ? resource.__revl_state__()
      : null,
  }))
}

/** Check a captured vector against the successor's, without mutating
 *  anything: same length, same type at each position, and a state-carrying
 *  resource must have a restore entry point. Kept separate from the apply so
 *  a whole cohort can be checked before any of it is written. */
function checkProviderState(
  key: string,
  resources: any[],
  captured: CapturedResource[],
): void {
  if (resources.length !== captured.length) {
    throw new StateIncompatible(
      `provider of ${JSON.stringify(key)} held ${captured.length} stateful ` +
      `resource(s); the successor acquires ${resources.length}, state ` +
      `cannot migrate without dropping or inventing a resource`)
  }
  for (let pos = 0; pos < resources.length; pos++) {
    const now = resourceType(resources[pos])
    if (now !== captured[pos].type) {
      throw new StateIncompatible(
        `provider of ${JSON.stringify(key)}: resource #${pos} was ` +
        `${captured[pos].type}, the successor acquires ${now}, retyped ` +
        `state cannot migrate`)
    }
    if (captured[pos].state != null
        && typeof resources[pos]?.__revl_restore__ !== 'function') {
      throw new StateIncompatible(
        `provider of ${JSON.stringify(key)}: resource #${pos} ` +
        `(${captured[pos].type}) captured state but has no ` +
        `__revl_restore__; state cannot migrate`)
    }
  }
}

/** Seat an already-checked captured vector in the successor. Returns how many
 *  resources actually carried state across (the honest count py reports). */
function applyProviderState(
  resources: any[],
  captured: CapturedResource[],
): number {
  let migrated = 0
  for (let pos = 0; pos < resources.length; pos++) {
    const state = captured[pos].state
    if (state == null) continue
    resources[pos].__revl_restore__(state)
    migrated += 1
  }
  return migrated
}

export interface ProviderSwap {
  /** The component the live fiber was loaded from: its `handoff` declaration
   *  says which key can cross, and the rollback reloads it. */
  from: HandoffComponent
  /** The live predecessor fiber being replaced. */
  fiber: Fiber
  /** The predecessor's config, replayed if the swap must roll back. */
  fromConfig?: any
  /** The successor to load in its place. */
  to: HandoffComponent
  /** The successor's config. */
  toConfig?: any
}

export interface ProviderSwapResult {
  /** The loaded successor fiber (also a thenable while activating). */
  fiber: Fiber & PromiseLike<Fiber>
  /** The hand-off block, keyed by provided key. Absent when no hand-off is in
   *  play (a successor that declares none, or another key). Present with
   *  `migrated: true` when state crossed (`resources: 0` when only type-pinned
   *  resources did), and with `migrated: false` and a `reason` when both sides
   *  declared the key but the successor sits in another placement and so
   *  starts cold. */
  handoff?: Record<string, HandoffEntry>
}

/** Replace a live provider with a successor, carrying a compatible declared
 *  `handoff` state across and rolling the whole swap back if the successor
 *  cannot hold it. Returns the loaded successor fiber and the hand-off
 *  report. */
export async function swapProvider(
  ctx: Context,
  swap: ProviderSwap,
): Promise<ProviderSwapResult> {
  const accepts = swap.to.handoff
  const exported = swap.from.handoff
  const name = JSON.stringify(swap.to.name ?? '?')
  // State crosses only when both sides declare a hand-off on the SAME provided
  // key. A successor that declares none opts out of inheriting it (cold, no
  // refusal: the author's explicit choice) and a key the predecessor never
  // exported has nothing to carry.
  const sameKey = accepts !== undefined && exported !== undefined
    && exported.key === accepts.key
  // A successor placed in another realm is a different provider there, so its
  // store starts cold rather than inheriting another realm's entries. The
  // report names why, in py's words.
  const placed = sameKey && samePlacement(swap.from.isolate, swap.to.isolate)
  const key = placed ? accepts!.key : null

  // Everything below up to the teardown refuses with nothing torn down and the
  // predecessor still serving.
  if (key !== null && exported!.type !== accepts!.type) {
    // The compiler's admission relates the declared shapes (`compatible`); the
    // ts runtime cannot re-run that relation, so it holds the strict line: the
    // declared types must be identical. A successor that admission accepted as
    // a widened acceptor is refused here until a host admits it as a cold swap.
    throw new StateIncompatible(
      `swap of ${name}: the successor accepts \`${accepts!.type}\` but the ` +
      `running provider exports \`${exported!.type}\`; the declared hand-off ` +
      `types differ, so the state cannot migrate. Nothing was torn down and ` +
      `the predecessor is still serving`)
  }

  // Capture BEFORE teardown, while the predecessor's world still exists. A
  // resource that cannot answer its state protocol refuses the swap here.
  let captured: CapturedResource[]
  try {
    captured = captureProviderState(swap.fiber)
  } catch (error) {
    throw new SwapRejected(
      `swap of ${name}: the predecessor's state could not be captured ` +
      `(${describeError(error)}); nothing was torn down and it is still serving`)
  }
  if (key !== null && captured.length === 0) {
    // A declared hand-off over a vector with no tracked resource cannot carry
    // anything: the state lives where the emitter did not record it, and a
    // swap would drop it while reporting a migration. Refuse it instead.
    throw new StateIncompatible(
      `swap of ${name}: the running provider declares a hand-off on ` +
      `${JSON.stringify(key)} but holds no tracked Map or Pool, so there is ` +
      `no state to carry across and a swap would drop whatever it keeps ` +
      `elsewhere. Nothing was torn down and the predecessor is still serving`)
  }

  let successor: (Fiber & PromiseLike<Fiber>) | null = null
  let migrated = 0
  try {
    await swap.fiber.dispose()
    // `plug`, not `ctx.plugin`: a successor with realm placements must be
    // isolated before its fiber exists, exactly as at boot.
    successor = plug(ctx, swap.to, swap.toConfig)
    await successor
    // Post-activation health gate: `await fiber` resolves for a candidate left
    // PENDING on an unmet inject (cordis keeps no error for it), which would
    // otherwise install a successor that provides nothing over a torn-down
    // predecessor. A non-ACTIVE successor is rolled back like a failed load.
    if (fiberStateName(successor.state) !== 'ACTIVE') {
      throw new SwapRejected(
        `the successor of ${name} did not activate ` +
        `(fiber state ${fiberStateName(successor.state)})`)
    }
    if (key !== null) {
      // Check the whole vector first, then apply: a successor that invents or
      // drops a resource, or retypes one, rejects with nothing half-written.
      const resources = frameForCtx(successor.ctx)?.resources ?? []
      checkProviderState(key, resources, captured)
      migrated = applyProviderState(resources, captured)
    }
  } catch (error) {
    try {
      await rollBackProviderSwap(ctx, swap, successor, captured)
    } catch (rollbackError) {
      throw new SwapRollbackFailed(
        `swap of ${name} failed (${describeError(error)}) and the rollback to ` +
        `the predecessor failed too (${describeError(rollbackError)}); any ` +
        `half-restored predecessor was disposed, so nothing serves the key now`)
    }
    if (error instanceof SwapRejected) throw error
    throw new SwapRejected(
      `swap of ${name} failed after the predecessor was torn down; it was ` +
      `rolled back and the composition is unchanged: ${describeError(error)}`)
  }
  let handoff: Record<string, HandoffEntry> | undefined
  if (key !== null) {
    // Reported even when only type-pinned resources crossed (`resources: 0`,
    // as py reports a Pool-only vector).
    handoff = { [key]: { component: swap.to.name ?? '', migrated: true, resources: migrated } }
  } else if (sameKey) {
    const sameRealm = swap.from.isolate?.[accepts!.key] === swap.to.isolate?.[accepts!.key]
    handoff = {
      [accepts!.key]: {
        component: swap.to.name ?? '',
        migrated: false,
        resources: 0,
        reason: sameRealm ? 'placement' : 'realm',
        note: sameRealm
          ? 'another key of the component is placed differently, so the ' +
            'successor starts cold'
          : 'the hand-off key is placed in another realm, so the successor ' +
            'starts cold',
      },
    }
  }
  return { fiber: successor, handoff }
}

function describeError(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

/** True when two components are placed in the same realms: the same keys are
 *  isolated, in the same named realm. Both are loaded on the same context, so
 *  inherited placement is equal by construction; only the component's own
 *  `isolate` map can differ. */
function samePlacement(
  left: Record<string, string> | undefined,
  right: Record<string, string> | undefined,
): boolean {
  const a = left ?? {}
  const b = right ?? {}
  const keys = new Set([...Object.keys(a), ...Object.keys(b)])
  for (const key of keys) if (a[key] !== b[key]) return false
  return true
}

/** The rollback py's `_abort_swap` performs for a provider: drop the
 *  half-loaded successor (if it got that far), reload the predecessor on its
 *  own code and re-seat the captured state, so nothing is dropped and nothing
 *  is left half-migrated. A reload that is not ACTIVE, or whose state cannot be
 *  re-seated, is disposed again so no half-restored fiber is left plugged. */
async function rollBackProviderSwap(
  ctx: Context,
  swap: ProviderSwap,
  successor: (Fiber & PromiseLike<Fiber>) | null,
  captured: CapturedResource[],
): Promise<void> {
  // A teardown of the predecessor that threw part way may have left the first
  // fiber still providing the key. Dispose it again (cordis disposal is
  // idempotent, so this is a no-op when the teardown completed) before the
  // reload plugs a second provider next to it.
  try {
    await swap.fiber.dispose()
  } catch {
    // Nothing more can be done for a fiber that will not tear down; the reload
    // below reports loudly if the key is still taken.
  }
  if (successor !== null) {
    try {
      await successor.dispose()
    } catch {
      // A failed teardown of the rejected successor must not stop the
      // predecessor from coming back; the reload below is what restores
      // service.
    }
  }
  const reloaded = plug(ctx, swap.from, swap.fromConfig)
  try {
    await reloaded
    if (fiberStateName(reloaded.state) !== 'ACTIVE') {
      throw new Error(
        `the reloaded predecessor did not activate ` +
        `(fiber state ${fiberStateName(reloaded.state)})`)
    }
    const frameKey = swap.from.handoff?.key ?? '?'
    const resources = frameForCtx(reloaded.ctx)?.resources ?? []
    // The predecessor is the code that captured the vector, so this cannot
    // reject in practice; it is checked so a reload that came up with a
    // different shape is a loud rollback failure rather than a silent loss.
    checkProviderState(frameKey, resources, captured)
    if (captured.length > 0) applyProviderState(resources, captured)
  } catch (error) {
    try {
      await reloaded.dispose()
    } catch {
      // nothing more can be done for a fiber that will not tear down
    }
    throw error
  }
}

// ---------------------------------------------------------------------------
// Adapter glue

export interface ConfigFieldSpec {
  required?: boolean
  default?: unknown
  /** The author declared this field `Secret[T]` (item 256 Slice 3 / 421 F6).
   *  The component still receives the real value — it was granted it; the
   *  `<Component>.config` trace line does not. */
  secret?: boolean
}

/** component name -> the configuration it last actually ran with, after
 * defaults.  The trace event `<Component>.config {...}` carries the same
 * information; this is the queryable form. */
export const resolvedConfig = new globalThis.Map<string, Record<string, unknown>>()

function applyConfigDefaults(
  component: string,
  raw: object | undefined,
  spec: Record<string, ConfigFieldSpec>,
): Record<string, unknown> {
  const config: Record<string, unknown> = {}
  const defaulted: string[] = []
  for (const [field, fieldSpec] of Object.entries(spec)) {
    const value = (raw as Record<string, unknown> | undefined)?.[field]
    if (value !== undefined) {
      config[field] = value
    } else if (fieldSpec.required) {
      throw new TypeError(`${component}: missing required config field "${field}"`)
    } else {
      config[field] = fieldSpec.default
      defaulted.push(field)
    }
  }
  resolvedConfig.set(component, config)
  // item 256 Slice 3 / 421 F6: a field the author declared `Secret[T]` is a
  // credential the component was granted and the trace was not. Remember the
  // value (so it is scrubbed wherever else it surfaces) and render the field as
  // the placeholder — still named, still in position, so the line keeps saying
  // which fields resolved and which defaulted.
  const secretFields = new Set(
    Object.entries(spec).filter(([, f]) => f.secret).map(([field]) => field))
  for (const field of secretFields) rememberSecret(config[field])
  // `JSON.stringify` THROWS on a BigInt, and an `Int` config field is a bigint
  // on this tier — so the trace line has to render one itself. Digits with no
  // `n` suffix and no quotes: the same text python/rust/java/go write for the
  // same value, which is what keeps the cross-tier trace comparison honest.
  const show = (value: unknown) =>
    typeof value === 'bigint' ? value.toString() : JSON.stringify(value)
  const body = Object.keys(config)
    .sort()
    .map((key) => `${key}=`
      + (secretFields.has(key) ? JSON.stringify(REDACTED_SECRET) : show(config[key])))
    .join(', ')
  const tail = defaulted.length ? ` [defaults: ${defaulted.sort().join(', ')}]` : ''
  record(`${component}.config {${body}}${tail}`)
  return config
}

// ---------------------------------------------------------------------------
// Stream[T] — the reactive tier (item 130, docs/design/130-stream-reactive-types.md)
//
// The ts tier lowers the SAME `async function*` shape the py reference runs
// (design §4.6): a subscription's `next()` awaits an item raced against a
// cancel token, and `close()` trips that token synchronously, so the bracket
// inverse stays reachable off the teardown path even while a `next` is parked
// (the cancellation-first fix, §9 Part A). This is a faithful mirror of
// backends/python/runtime.py's `StreamSource`/`StreamStage`/`Subscription`/
// `Stream`; the same states, policies, drain clock and combinator chain, spelt
// for node's single-threaded event loop with a wake-Promise where the py tier
// uses an asyncio.Event. The typed-event contract (`on … as`, `EventContract`
// below) now lowers here too (item 130 Slice 5); only the durable `replay`
// (§4.5) remains the py reference tier's — a frontend refusal that never reaches
// the emitter.

export class StreamFaulted extends Error {
  readonly reason: string
  constructor(reason: string) {
    super(reason)
    this.name = 'StreamFaulted'
    this.reason = reason
  }
}

/** The terminal value `next` returns on an orderly close — the `Closed` event
 *  (design §4.3). A singleton so a consumer can identity-test it. */
export const STREAM_CLOSED: unique symbol = Symbol('stream Closed')

const STREAM_DEFAULT_CAPACITY = 8

type StreamTerminal = readonly ['closed', null] | readonly ['faulted', string | null]

interface StreamDownstream {
  _deliver(item: unknown): boolean
  _terminate(kind: string, reason: string | null): void
}

/** The provider side of a `Stream[T]` (design §1), and — for a `merge(a, b)` —
 *  the derived fan-in that composes two providers into one. */
export class StreamSource implements StreamDownstream {
  _subs: StreamDownstream[] = []
  _down: StreamSource[] = []
  private _up: StreamSource[]
  private _pending: number
  private _stateName: 'open' | 'closed' | 'faulted' = 'open'
  private _reason: string | null = null
  readonly _kind: string
  /** item 130 §4.5: how many items this provider DECLARED it holds
   *  (`replay(<n>)`), 0 for the default of no backlog. The durable
   *  `replay(from: …)` cursor is the py reference tier's and never reaches
   *  this runtime: the emitter refuses it by name. */
  readonly _replayCount: number
  /** The last `_replayCount` emitted items, oldest first. BOUNDED by the
   *  declaration, like every other stream buffer (§4.4). */
  _backlog: unknown[] = []

  constructor(kind = 'source', up: StreamSource[] = [], replayCount = 0) {
    this._kind = kind
    this._up = [...up]
    this._pending = this._up.length
    this._replayCount = replayCount
    Stream._sources.push(this)
    record(`stream.${kind} open`)
  }

  get state(): string {
    return this._stateName
  }

  /** Whether this stream is OWNED by the subscription below it (a `merge`
   *  fan-in) rather than by a bracket of its own (a `Stream.source()`). */
  get _derived(): boolean {
    return this._kind !== 'source'
  }

  /** Deliver one item to the single consumer; a no-op once terminal. Returns
   *  whether the item was ACCEPTED, so a refusal (a `block` pause, an `error`
   *  overflow, a spent `take`) is backpressure the provider sees, never a
   *  silent loss (§4.4). */
  emit(item: unknown): boolean {
    if (this._stateName !== 'open') return false
    // §4.5: the declared backlog is recorded BEFORE delivery and whether or not
    // anyone is listening, since a consumer that subscribes LATER is the case
    // replay exists for. A no-op on a provider that declared none.
    this._hold(item)
    const accepted = this._forward(item)
    record(accepted ? `stream.emit ${item}` : `stream.emit ${item} refused`)
    return accepted
  }

  /** Record one emitted item in the declared last-n backlog (item 130 §4.5),
   *  trimming it to the declaration. Mirrors the py reference's
   *  `StreamSource._hold`. */
  _hold(item: unknown): void {
    if (this._replayCount <= 0) return
    this._backlog.push(item)
    while (this._backlog.length > this._replayCount) this._backlog.shift()
  }

  _forward(item: unknown): boolean {
    if (this._stateName !== 'open') return false
    let accepted = true
    for (const sub of [...this._subs]) {
      if (!sub._deliver(item)) accepted = false
    }
    for (const down of [...this._down]) {
      if (!down._forward(item)) accepted = false
    }
    return accepted
  }

  /** Orderly teardown: deliver `Closed` to every subscription and (for a merge)
   *  detach from both upstreams. The terminal rule 3.6 requires (§9 Part B). */
  close(): boolean {
    const first = this._stateName === 'open'
    if (first) {
      this._stateName = 'closed'
      for (const sub of [...this._subs]) sub._terminate('closed', null)
      for (const down of [...this._down]) down._upstreamTerminal('closed', null)
    }
    const ups = this._up
    this._up = []
    for (const up of ups) {
      up._detachDown(this)
      if (up._derived) up.close()
    }
    if (first) record(`stream.${this._kind} close`)
    return first
  }

  /** Provider abort: deliver `Faulted(reason)` to every outstanding `next`. */
  fault(reason = 'provider fault'): boolean {
    if (this._stateName !== 'open') return false
    this._stateName = 'faulted'
    this._reason = reason
    record(`stream.${this._kind} fault ${reason}`)
    for (const sub of [...this._subs]) sub._terminate('faulted', reason)
    for (const down of [...this._down]) down._upstreamTerminal('faulted', reason)
    return true
  }

  _deliver(item: unknown): boolean {
    return this._forward(item)
  }

  _terminate(kind: string, reason: string | null): void {
    this._upstreamTerminal(kind, reason)
  }

  _detach(sub: StreamDownstream): void {
    const i = this._subs.indexOf(sub)
    if (i >= 0) this._subs.splice(i, 1)
  }

  _attachDown(merged: StreamSource): void {
    if (this._stateName !== 'open') {
      merged._upstreamTerminal(this._stateName, this._reason)
      return
    }
    this._down.push(merged)
  }

  _detachDown(merged: StreamSource): void {
    const i = this._down.indexOf(merged)
    if (i >= 0) this._down.splice(i, 1)
  }

  /** How a merged stream learns one source is done (§Slice 3): a FAULT
   *  propagates at once; an orderly CLOSE only counts down, so the fan-in stays
   *  live while any source is and delivers its own `Closed` when the last one
   *  closes — a parked `next` is terminated, never stranded on a dead fan-in. */
  _upstreamTerminal(kind: string, reason: string | null): void {
    if (this._stateName !== 'open') return
    if (kind === 'faulted') {
      this._stateName = 'faulted'
      this._reason = reason
    } else {
      this._pending -= 1
      if (this._pending > 0) return
      this._stateName = 'closed'
      kind = 'closed'
    }
    for (const sub of [...this._subs]) sub._terminate(kind, reason)
    for (const down of [...this._down]) down._upstreamTerminal(kind, reason)
  }
}

/** One link of a derived-stream combinator chain — `map(f)`, `filter(p)` or
 *  `take(n)` (Slice 2). Both a subscriber of its upstream and an upstream of
 *  the next link, so a chain is `StreamSource -> stage -> … -> Subscription`
 *  and teardown stays one LIFO stack. The transforms are G6-pure (rule 3.5). */
export class StreamStage implements StreamDownstream {
  _subs: StreamDownstream[] = []
  private _upstream: StreamSource | StreamStage
  private _kind: 'map' | 'filter' | 'take'
  private _arg: unknown
  private _stateName: 'open' | 'closed' = 'open'
  private _remaining: number | null
  readonly _derived = true

  constructor(upstream: StreamSource | StreamStage, kind: string, arg: unknown) {
    if (kind !== 'map' && kind !== 'filter' && kind !== 'take') {
      throw new Error(`unknown stream combinator ${kind}`)
    }
    this._upstream = upstream
    this._kind = kind
    this._arg = arg
    this._remaining = kind === 'take' ? Number(arg) : null
    upstream._subs.push(this)
    Stream._stages.push(this)
    record(`stream.stage ${kind}`)
  }

  get state(): string {
    return this._stateName
  }

  _deliver(item: unknown): boolean {
    if (this._stateName !== 'open') return false
    if (this._kind === 'map') {
      item = (this._arg as (v: unknown) => unknown)(item)
    } else if (this._kind === 'filter') {
      // a predicate rejection is not backpressure: the provider's emit
      // succeeded, this derived stream simply has nothing to forward.
      if (!(this._arg as (v: unknown) => unknown)(item)) return true
    } else {
      if ((this._remaining as number) <= 0) return false
    }
    let accepted = true
    for (const sub of [...this._subs]) {
      if (!sub._deliver(item)) accepted = false
    }
    if (this._kind === 'take' && accepted) {
      this._remaining = (this._remaining as number) - 1
      if (this._remaining === 0) {
        // `take(n)` exhausted: push a `Closed` TERMINAL downstream (never
        // silence, §4.3) and detach from the upstream so it stops feeding.
        record('stream.take exhausted')
        this._upstream._detach(this)
        for (const sub of [...this._subs]) sub._terminate('closed', null)
      }
    }
    return accepted
  }

  _terminate(kind: string, reason: string | null): void {
    for (const sub of [...this._subs]) sub._terminate(kind, reason)
  }

  _detach(sub: StreamDownstream): void {
    const i = this._subs.indexOf(sub)
    if (i >= 0) this._subs.splice(i, 1)
  }

  /** The chained inverse: release this link and its derived upstream chain.
   *  Idempotent and infallible (G5) — teardown never suspends. */
  close(): boolean {
    if (this._stateName !== 'open') return false
    this._stateName = 'closed'
    this._upstream._detach(this)
    record(`stream.stage close ${this._kind}`)
    if (this._upstream._derived) this._upstream.close()
    return true
  }
}

/** True once the owning activation is no longer live (its fiber left
 *  ACTIVE/LOADING). The cancellation-first signal §9 Part A needs on the
 *  event-loop tier: cordis disposal awaits the body's in-flight `await` before
 *  running the collected inverses, so a `next` parked forever would deadlock
 *  teardown. The fiber flips to UNLOADING synchronously when withdrawal begins,
 *  and a `next` that observes it resolves as `Closed`. Duck-typed. */
function _fiberWithdrawn(ctx: any): boolean {
  if (ctx === null || ctx === undefined) return false
  try {
    const state = ctx.fiber?.state
    if (state === undefined) return false
    const name = typeof state === 'number'
      ? fiberStateName(state)
      : String((state as any).name ?? state)
    return name !== 'ACTIVE' && name !== 'LOADING'
  } catch {
    return false
  }
}

// The parked-`next` withdrawal sweep (item 416b): one shared poll for every
// parked owner-bearing consumer, mirroring py's `_stream_withdrawal_sweep`.
const _streamParked: Subscription[] = []
let _streamSweeper: Promise<void> | null = null

function _streamParkRegister(sub: Subscription): void {
  _streamParked.push(sub)
  if (_streamSweeper === null) _streamSweeper = _streamWithdrawalSweep()
}

function _streamParkUnregister(sub: Subscription): void {
  const i = _streamParked.indexOf(sub)
  if (i >= 0) _streamParked.splice(i, 1)
}

async function _streamWithdrawalSweep(): Promise<void> {
  try {
    while (_streamParked.length) {
      const seen = new globalThis.Map<unknown, boolean>()
      for (const sub of [..._streamParked]) {
        const ctx = sub._ctx
        let withdrawn = seen.get(ctx)
        if (withdrawn === undefined) {
          withdrawn = _fiberWithdrawn(ctx)
          seen.set(ctx, withdrawn)
        }
        if (withdrawn) sub._signal()
      }
      await new Promise<void>((resolve) => setTimeout(resolve, 0))
    }
  } finally {
    _streamSweeper = null
  }
}

/** A single-consumer subscription (design §1, §4.6). `next()` awaits the next
 *  item raced against the cancel token; `close()` trips it synchronously. */
export class Subscription {
  static readonly POLICIES = ['error', 'drop_newest', 'drop_oldest', 'block'] as const

  private _source: StreamSource | StreamStage
  private _policy: string
  private _capacity: number
  _ctx: any
  private _buffer: unknown[] = []
  private _terminal: StreamTerminal | null = null
  private _closed = false
  private _paused = false
  private _drainMs: number | null
  private _drain: TimerHandle | null = null
  private _wake: (() => void) | null = null

  constructor(
    source: StreamSource | StreamStage,
    policy = 'error',
    ctx: any = null,
    capacity: number = STREAM_DEFAULT_CAPACITY,
    drainMs: number | null = null,
  ) {
    if (!Subscription.POLICIES.includes(policy as any)) {
      throw new Error(`unknown backpressure policy ${policy}`)
    }
    this._source = source
    this._policy = policy
    this._capacity = capacity
    this._ctx = ctx
    this._drainMs = drainMs
    source._subs.push(this)
    Stream._subs.push(this)
    record('stream.subscribe')
  }

  get state(): string {
    if (this._closed) return 'closed'
    if (this._paused) return 'paused'
    return 'active'
  }

  _deliver(item: unknown): boolean {
    if (this._closed || this._terminal !== null) return false
    if (this._paused) return false
    if (this._buffer.length < this._capacity) {
      this._buffer.push(item)
      this._signal()
      return true
    }
    if (this._policy === 'drop_newest') {
      record(`stream.drop_newest ${item}`)
      return true
    }
    if (this._policy === 'drop_oldest') {
      const evicted = this._buffer.shift()
      this._buffer.push(item)
      this._signal()
      record(`stream.drop_oldest ${evicted}`)
      return true
    }
    if (this._policy === 'block') {
      this._pause()
      return false
    }
    // backpressure `error` (default, §4.4): a full buffer is a terminal
    // `Faulted(overflow)` — deterministic, no silent loss.
    this._terminal = ['faulted', 'overflow']
    this._signal()
    record('stream.overflow')
    return false
  }

  private _pause(): void {
    if (this._paused || this._closed) return
    this._paused = true
    record('stream.paused')
    if (this._drainMs !== null) this._armDrain()
  }

  private _armDrain(): void {
    if (this._drain === null) {
      this._drain = scheduleAfter(this._drainMs as number, () => this._drainFire())
    }
  }

  private _drainFire(): void {
    this._drain = null
    if (this._closed || !this._paused) return
    if (this._buffer.length < this._capacity) this._resume()
    else this._armDrain()
  }

  private _cancelDrain(): void {
    if (this._drain !== null) {
      this._drain.cancel()
      this._drain = null
    }
  }

  private _resume(): void {
    this._paused = false
    this._cancelDrain()
    record('stream.resume')
  }

  private _maybeResume(): void {
    if (!this._paused || this._closed) return
    if (this._buffer.length >= this._capacity) return
    if (this._drainMs === null) this._resume()
  }

  _terminate(kind: string, reason: string | null): void {
    if (this._closed || this._terminal !== null) return
    this._terminal = kind === 'faulted' ? ['faulted', reason] : ['closed', null]
    this._signal()
  }

  _signal(): void {
    const wake = this._wake
    if (wake !== null) {
      this._wake = null
      wake()
    }
  }

  private async _park(): Promise<void> {
    if (this._ctx === null || this._ctx === undefined) {
      await new Promise<void>((resolve) => { this._wake = resolve })
      return
    }
    _streamParkRegister(this)
    try {
      await new Promise<void>((resolve) => { this._wake = resolve })
    } finally {
      _streamParkUnregister(this)
    }
  }

  /** Await the next item or a terminal event — a suspension point raced against
   *  the cancel token. Returns the item, returns `STREAM_CLOSED` on a `Closed`
   *  terminal (orderly close or owner withdrawal), or throws `StreamFaulted` on
   *  a `Faulted` terminal (provider abort / overflow). */
  async next(): Promise<unknown> {
    for (;;) {
      // cancellation-first (§9 Part A): the tripped token — or a withdrawn
      // owner — wins over a buffered item.
      if (this._closed || _fiberWithdrawn(this._ctx)) return STREAM_CLOSED
      if (this._buffer.length) {
        const item = this._buffer.shift()
        this._maybeResume()
        return item
      }
      if (this._terminal !== null) {
        const [kind, reason] = this._terminal
        if (kind === 'faulted') throw new StreamFaulted(reason ?? 'faulted')
        return STREAM_CLOSED
      }
      await this._park()
    }
  }

  /** The bracket inverse: trip the cancel token synchronously, resolve any
   *  parked `next` as `Closed`, and cascade the close through every DERIVED
   *  upstream. The PROVIDERS are untouched — each is closed by its own bracket,
   *  keeping the LIFO close order the core guarantee is pinned on. */
  close(): boolean {
    if (this._closed) return false
    this._closed = true
    this._signal()
    this._cancelDrain()
    this._source._detach(this)
    record('stream.close')
    if (this._source._derived) this._source.close()
    return true
  }
}

/** Does `value` satisfy the JSON-Schema primitive `type`? A faithful mirror of
 *  backends/python/runtime.py `_json_type_ok`: `integer` is a JS number with no
 *  fractional part (never a boolean), `number` is any non-boolean number, and a
 *  JS object is neither `null` nor an array. */
function _jsonTypeOk(value: unknown, jsonType: string): boolean {
  switch (jsonType) {
    case 'object':
      return typeof value === 'object' && value !== null && !Array.isArray(value)
    case 'array':
      return Array.isArray(value)
    case 'string':
      return typeof value === 'string'
    case 'integer':
      return typeof value === 'number' && Number.isInteger(value)
    case 'number':
      return typeof value === 'number' && !Number.isNaN(value)
    case 'boolean':
      return typeof value === 'boolean'
    case 'null':
      return value === null
    default:
      return true
  }
}

/** Validate `value` against the derived JSON-Schema subset the revl mapping
 *  emits (item 257, §3) — the same subset an event's derived schema uses.
 *  Returns an error string for the FIRST violation, or `null` when the value
 *  conforms. A faithful mirror of backends/python/runtime.py
 *  `_json_schema_error`: primitive `type`, `const`, `enum`, `nullable`,
 *  `properties`/`required`/`additionalProperties` (bool or schema), `items`, and
 *  a discriminated `oneOf`. No `$ref` (cyclic types are refused), so the walk is
 *  finite.
 *
 *  Every membership test is an OWN-key test (`Object.hasOwn`), matching the
 *  python mirror's dict membership. `in` walks the prototype chain, so an item
 *  key named like an `Object.prototype` member (`constructor`, `__proto__`,
 *  `toString`, ...) would be found in a schema's `properties` though the schema
 *  never declared it, slip past `additionalProperties: false`, and a `required`
 *  property with such a name would be satisfied by inheritance. */
function _jsonSchemaError(value: unknown, schema: unknown, path = '$'): string | null {
  if (typeof schema !== 'object' || schema === null) return null
  const s = schema as Record<string, unknown>

  if (Object.hasOwn(s, 'const')) {
    return value === s.const ? null
      : `${path}: expected const ${JSON.stringify(s.const)}, got ${JSON.stringify(value)}`
  }

  if (Object.hasOwn(s, 'enum')) {
    const arms = (s.enum as unknown[]) ?? []
    return arms.some((a) => a === value) ? null
      : `${path}: ${JSON.stringify(value)} is not one of ${JSON.stringify(arms)}`
  }

  if (Object.hasOwn(s, 'oneOf')) {
    const arms = (s.oneOf as unknown[]) ?? []
    const matches = arms.filter((arm) => _jsonSchemaError(value, arm, path) === null)
    if (matches.length === 1) return null
    if (matches.length === 0) {
      return `${path}: value matches no arm of the union `
        + `(a well-formed value names exactly one constructor)`
    }
    return `${path}: value is ambiguous, matching ${matches.length} union arms`
  }

  if (s.nullable && value === null) return null

  const jsonType = s.type as string | undefined
  if (jsonType !== undefined && !_jsonTypeOk(value, jsonType)) {
    return `${path}: expected type ${JSON.stringify(jsonType)}, got ${_jsTypeName(value)}`
  }

  if (jsonType === 'object' || (typeof value === 'object' && value !== null && !Array.isArray(value))) {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return null
    const obj = value as Record<string, unknown>
    const props = (s.properties as Record<string, unknown>) ?? {}
    for (const name of (s.required as string[]) ?? []) {
      if (!Object.hasOwn(obj, name)) return `${path}: missing required property ${JSON.stringify(name)}`
    }
    const extra = Object.hasOwn(s, 'additionalProperties') ? s.additionalProperties : true
    for (const key of Object.keys(obj)) {
      if (Object.hasOwn(props, key)) {
        const err = _jsonSchemaError(obj[key], props[key], `${path}.${key}`)
        if (err !== null) return err
      } else if (extra === false) {
        return `${path}: unexpected property ${JSON.stringify(key)}`
      } else if (typeof extra === 'object' && extra !== null) {
        const err = _jsonSchemaError(obj[key], extra, `${path}.${key}`)
        if (err !== null) return err
      }
    }
  }

  if (jsonType === 'array' && Array.isArray(value)) {
    const items = s.items
    if (typeof items === 'object' && items !== null) {
      for (let i = 0; i < value.length; i++) {
        const err = _jsonSchemaError(value[i], items, `${path}[${i}]`)
        if (err !== null) return err
      }
    }
  }

  return null
}

function _jsTypeName(value: unknown): string {
  if (value === null) return 'null'
  if (Array.isArray(value)) return 'array'
  return typeof value
}

/** The contract half of a typed event (item 130 Slice 5,
 *  docs/design/130-stream-reactive-types.md §6). A faithful mirror of
 *  backends/python/runtime.py `EventContract`.
 *
 *  An event is a `Stream[T]` element with a contract, so this object holds
 *  exactly the two things events add on top of the stream protocol and nothing
 *  else: the SCHEMA every delivered item is checked against before the handler
 *  body runs, and the bounded window of recently admitted KEYS that collapses a
 *  redelivery. Everything else about an `on … as` handler — the subscription
 *  bracket, the cancellation-first `next`, the terminal handling, the LIFO
 *  teardown — is the Slice 1/4 machinery, untouched.
 *
 *  A schema violation throws `StreamFaulted`: the SAME terminal a provider abort
 *  delivers, so it takes the same uncaught path the iteration form already
 *  defines — out of the loop, the activation fails, the accumulated prefix
 *  reverts LIFO, and the subscription bracket on it CLOSES the subscription.
 *  That is §6's "a failed handler does not leave a subscription active", reached
 *  with no line of new teardown.
 *
 *  The dedup memory is a fixed-size LRU of key values, CONSTANT per handler, so
 *  it is not the per-item accumulation §4.7 refuses. Being bounded also bounds
 *  what it claims: a redelivery further apart than the window runs the handler
 *  again — a collapse, not a durable exactly-once claim (§4.5). Every decision
 *  is traced (`event.<name> admit` / `event.<name> duplicate`). */
export class EventContract {
  readonly name: string
  private readonly schema: unknown
  private readonly key: string
  private readonly window: number
  private readonly _seen: Map<unknown, true> = new Map()

  constructor(name: string, schema: unknown, key: string, window: number) {
    this.name = name
    this.schema = schema
    this.key = key
    this.window = Math.max(1, Math.trunc(window))
  }

  /** Check one delivered item against the contract; `true` to run the body.
   *  Validation comes FIRST: the key read below is only sound because the schema
   *  already proved the item is an object carrying that field, so no malformed
   *  item reaches the dedup table (or the body) at all. */
  admit(item: unknown, where = ''): boolean {
    const err = _jsonSchemaError(item, this.schema, '$')
    if (err !== null) {
      throw new StreamFaulted(
        where
          ? `${where}: event ${this.name} item failed its schema: ${err}`
          : `event ${this.name} item failed its schema: ${err}`,
      )
    }
    const key = (item as Record<string, unknown>)[this.key]
    if (this._seen.has(key)) {
      this._seen.delete(key)
      this._seen.set(key, true)   // move-to-end: most-recently seen
      record(`event.${this.name} duplicate`)
      return false
    }
    this._seen.set(key, true)
    while (this._seen.size > this.window) {
      this._seen.delete(this._seen.keys().next().value)
    }
    record(`event.${this.name} admit`)
    return true
  }
}

/** Host builtin (item 130): `Stream.source()` opens a provider; a `subscribe`
 *  lowers to `host.Stream.subscribe(source, policy, ctx, opts)`. `pending()` is
 *  the residue probe — open sources + un-closed subscriptions + live links. */
export const Stream = {
  _sources: [] as StreamSource[],
  _subs: [] as Subscription[],
  _stages: [] as StreamStage[],

  /** Open a provider. `opts.replay` is its §4.5 `replay(<n>)` declaration,
   *  passed only when DECLARED, so a replay-free source still emits the exact
   *  zero-argument call. */
  source(opts: { replay?: number } = {}): StreamSource {
    return new StreamSource('source', [], opts.replay ?? 0)
  },

  /** True for the `Closed` terminal a `next` returned (Slice 4). `Faulted` is
   *  deliberately NOT a value here — it THROWS out of `next`. */
  isClosed(value: unknown): boolean {
    return value === STREAM_CLOSED
  },

  /** The per-handler contract an `on <Event> as … in <sub>` opens (item 130
   *  Slice 5). One per handler, built ONCE before the loop — never per delivered
   *  item, which is what keeps the dedup memory constant in the length of the
   *  stream. Mirrors backends/python/runtime.py `Stream.contract`. */
  contract(name: string, schema: unknown, key: string, window: number): EventContract {
    return new EventContract(name, schema, key, window)
  },

  /** The fan-in behind `subscribe merge(a, b)` — one derived stream from two
   *  (Slice 3). Owned by the subscription opened on it, so multi-source
   *  teardown rides the one bracket the `subscribe` registers. */
  merge(a: StreamSource, b: StreamSource): StreamSource {
    const merged = new StreamSource('merge', [a, b])
    a._attachDown(merged)
    b._attachDown(merged)
    return merged
  },

  /** Open a single-consumer subscription, optionally through a derived
   *  combinator chain (Slice 2). `stages` is the emitted `[[kind, arg], …]`
   *  list applied left to right, so the LAST link is the immediate upstream. */
  subscribe(
    source: StreamSource,
    policy = 'error',
    ctx: any = null,
    opts: {
      stages?: Array<[string, unknown]>
      capacity?: number
      drainMs?: number | null
      replay?: number
    } = {},
  ): Subscription {
    let upstream: StreamSource | StreamStage = source
    for (const [kind, arg] of opts.stages ?? []) {
      upstream = new StreamStage(upstream, kind, arg)
    }
    const sub = new Subscription(
      upstream, policy, ctx,
      opts.capacity ?? STREAM_DEFAULT_CAPACITY,
      opts.drainMs ?? null,
    )
    // §4.5: the last-n backlog this consumer asked for and the provider
    // declared, delivered through the PROVIDER's own forward path before any
    // live item. So a replayed item takes the chain, the declared buffer and
    // the overflow policy exactly as a live one does, and a backlog larger than
    // the buffer is ordinary backpressure rather than a special case. Mirrors
    // the py reference's `Stream.subscribe` statement for statement.
    const want = opts.replay ?? 0
    if (want > 0) {
      for (const item of source._backlog.slice(-want)) {
        record(`stream.replay ${item}`)
        source._forward(item)
      }
    }
    return sub
  },

  pending(): number {
    return (
      this._sources.filter((s) => s.state === 'open').length
      + this._subs.filter((s) => s.state !== 'closed').length
      + this._stages.filter((s) => s.state === 'open').length
    )
  },

  sources(): StreamSource[] {
    return [...this._sources]
  },

  lastSource(): StreamSource | undefined {
    return this._sources[this._sources.length - 1]
  },

  stages(): StreamStage[] {
    return [...this._stages]
  },

  reset(): void {
    this._sources.length = 0
    this._subs.length = 0
    this._stages.length = 0
    _streamParked.length = 0
  },
}

/** The namespace emitted code resolves `host.<fn>` calls against. */
export const host = {
  Stream,
  Pool: {
    open(url: any, size: any): PoolHandle {
      if (String(url).startsWith('boom://')) {
        // deliberate test hook: a refusing acquisition (IR v1/A8, L-Raise)
        record(`pool.open refused ${url}`)
        throw new Error(`refused to open ${url}`)
      }
      const capacity = Number(size)
      if (!Number.isInteger(capacity) || capacity < 1) {
        throw new Error(`pool size must be an integer >= 1 (got ${size})`)
      }
      return new PoolHandle(String(url), capacity)
    },
  },
  Map: {
    new(): MapHandle {
      return new MapHandle()
    },
  },
  Job: {
    // async host builtin (IR v1/A1): a cancellable handle that resolves on
    // later ticks, so `await` steps have a real in-flight window — and real
    // async state — for the divert tests
    run(name: any): JobHandle {
      return new JobHandle(String(name))
    },
    pending: pendingJobs,
    TICKS: JOB_TICKS,
  },
  // time as a coeffect (item 57): a timer body compiles to `host.scheduleEvery`
  // / `host.scheduleAfter`, whose handle's `cancel()` is the schedule's inverse.
  scheduleEvery,
  scheduleAfter,
  // item 102: an `advance` lifecycle statement compiles to `host.clockAdvance`,
  // the only in-language way to move the clock coeffect and so exercise a
  // timer's firing; `host.clockReset` isolates one lifecycle test's timeline.
  clockAdvance: (ms: number): number => Clock.advance(ms),
  clockReset: (): void => Clock.reset(),
  applyConfigDefaults,
  // item 421 F6: the two ends of a declared `Secret[T]` marking, called by
  // emitted code — `markSecret` at the head of a provide method that declares a
  // `Secret[T]` parameter (the receiver), `secretResult` around the return of an
  // extern whose declared return was `Secret[T]` (the origin).
  markSecret,
  secretResult,
}

// ---------------------------------------------------------------------------
// Fiber state names (issue #223)
//
// cordis' JS ships `FiberState` as an ordinary reverse-mapped enum object, so
// `FiberState[fiber.state]` WORKS at runtime — which is why several tests wrote
// it and nothing complained. Its `.d.ts` declares `const enum`, though, and a
// const enum may only be indexed by a string literal (TS2476): under a
// typecheck the reverse lookup is an error, seven times over. The typings
// understate the shipped object; we do not get to edit them, so the tier names
// the states itself. `demo.ts` and `placement_runner.ts` each already carried a
// private copy of this table for exactly that reason — this is the one they
// share.
// The table is written as LITERAL ordinals, and `FiberState` is imported as a
// TYPE only, on purpose. A value import of cordis is not erased by node's
// type-stripping, and `runtime.ts` is loaded by tests that run in CI's
// `frontend` job, which deliberately installs no `node_modules` — so importing
// the enum as a value here fails those tests with ERR_MODULE_NOT_FOUND even
// though the typings are satisfied. The ordinals are pinned against the enum
// below, so a cordis renumbering is a typecheck error rather than a silently
// mislabelled trace.
const FIBER_STATE_NAMES: readonly string[] = [
  'PENDING', 'LOADING', 'ACTIVE', 'FAILED', 'DISPOSED', 'UNLOADING',
]

type _Assert<T extends true> = T
type _FiberStateOrdinalsArePinned = _Assert<
  [FiberState.PENDING, FiberState.LOADING, FiberState.ACTIVE,
   FiberState.FAILED, FiberState.DISPOSED, FiberState.UNLOADING] extends
    [0, 1, 2, 3, 4, 5] ? true : false
>

/** The name of a `FiberState` value, for traces and assertion messages. An
 * unknown numeric state renders as its own digits rather than `undefined`, so a
 * cordis release that adds a state degrades a message instead of hiding one. */
export function fiberStateName(state: number): string {
  return FIBER_STATE_NAMES[state] ?? String(state)
}

// ---------------------------------------------------------------------------
// Runtime introspection (R4 — no-residue assertions)

export interface RuntimeSnapshot {
  /** Number of plugin runtimes registered. */
  registrySize: number
  /** Names of service impls currently in the reflect store. */
  serviceImpls: string[]
  /** Number of effects held by the root fiber. */
  rootEffects: number
  /** Event hooks with at least one listener, by event name. */
  hookCounts: Record<string, number>
  /** Open host resources (pools, maps). */
  liveHostResources: string[]
  /** issue #2009: bracketed host-map writes whose `undo` did not reverse them
   *  (see `journalMisses`). Empty ⇔ every bracketed write was reversed. */
  journalMisses: string[]
  /** issue #3968: started tasks that failed unread (see `taskResidue`). */
  taskResidue: string[]
}

export function snapshotRuntime(ctx: Context): RuntimeSnapshot {
  const store = ctx.reflect.store as Record<PropertyKey, { name: string }>
  const hooks = (ctx.events as any)._hooks as Record<string, unknown[]>
  return {
    registrySize: ctx.registry.size,
    serviceImpls: Reflect.ownKeys(store)
      .map((key) => store[key].name)
      .sort(),
    rootEffects: ctx.fiber.getEffects().length,
    hookCounts: Object.fromEntries(
      Object.entries(hooks)
        .filter(([, list]) => list.length > 0)
        .map(([name, list]) => [name, list.length]),
    ),
    liveHostResources: [...liveResources].sort(),
    journalMisses: [...journalMisses],
    taskResidue: [...taskResidue],
  }
}

/** Throws unless the runtime looks exactly like `baseline` (R4). */
export function assertNoResidue(ctx: Context, baseline: RuntimeSnapshot): void {
  const now = snapshotRuntime(ctx)
  const before = JSON.stringify(baseline, null, 2)
  const after = JSON.stringify(now, null, 2)
  if (before !== after) {
    throw new Error(`residue detected (R4):\nbaseline ${before}\nafter ${after}`)
  }
}

// ---------------------------------------------------------------------------
// issue #3611: `decode T from v` and `encode v`
//
// The codec between a parsed JSON value and a declared type, the same walk as
// the py tier's `decode_value`/`encode_value`: it reads the shape
// `type_schema.json_schema_for(T, validated=True)` describes (records closed,
// every member required, an `Opt` member present and nullable, a variant as
// `{"tag": ..., "value": ...}`, a `Map[Str, V]` as an object, `Bytes` as
// base64) and builds the revl value this tier carries: a record as a plain
// object, a variant as `{ kind, value }`, a `Map` as a JS `Map`, `Int` as a
// bigint, `None` as `undefined`. `types` is the record/variant table `T`
// reaches, written by the emitter at the call site. A `DecodeError` names the
// path, the declared type and the KIND of JSON value found, never the value;
// a map key or an unexpected member name in the path goes through the secret
// scrub (`redactText`).

export type CodecSpec =
  | { kind: 'record'; fields: Record<string, string> }
  | { kind: 'variant'; cases: { name: string; payload: string | null }[] }

type DecodeErrorValue = { path: string; expected: string; found: string }

const CODEC_MISSING: unique symbol = Symbol('codec missing')
const CODEC_INT_MIN = -(2n ** 63n)
const CODEC_INT_MAX = 2n ** 63n - 1n
const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'

class DecodeRefusal {
  readonly path: string
  readonly expected: string
  readonly found: string
  constructor(path: string, expected: string, found: string) {
    this.path = path
    this.expected = expected
    this.found = found
  }
}

function codecType(name: string): [string, string[]] {
  if (!name.includes('[') || !name.endsWith(']')) return [name, []]
  const open = name.indexOf('[')
  const head = name.slice(0, open)
  const inner = name.slice(open + 1, -1)
  const args: string[] = []
  let depth = 0
  let start = 0
  for (let i = 0; i < inner.length; i++) {
    const ch = inner[i]
    if (ch === '[') depth++
    else if (ch === ']') depth--
    else if (ch === ',' && depth === 0) {
      args.push(inner.slice(start, i).trim())
      start = i + 1
    }
  }
  args.push(inner.slice(start).trim())
  return [head, args]
}

function jsonKind(value: unknown): string {
  if (value === null || value === undefined) return 'null'
  if (typeof value === 'boolean') return 'boolean'
  if (typeof value === 'bigint') return 'integer'
  if (typeof value === 'number') return 'number'
  if (typeof value === 'string') return 'string'
  if (Array.isArray(value)) return 'array'
  if (typeof value === 'object') return 'object'
  return 'non-JSON value'
}

function isJsonObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    && !(value instanceof globalThis.Map) && !(value instanceof Uint8Array)
}

function pathKey(key: string): string {
  return redactText(key)
}

function base64Decode(text: string): Uint8Array | undefined {
  if (text.length % 4 !== 0) return undefined
  const out: number[] = []
  for (let i = 0; i < text.length; i += 4) {
    const quad = text.slice(i, i + 4)
    const vals: number[] = []
    for (let j = 0; j < 4; j++) {
      const ch = quad[j]
      if (ch === '=') {
        if (i + 4 !== text.length || j < 2) return undefined
        vals.push(-1)
      } else {
        const v = B64.indexOf(ch)
        if (v < 0 || (vals.length > 0 && vals[vals.length - 1] === -1)) return undefined
        vals.push(v)
      }
    }
    const n = (vals[0] << 18) | (vals[1] << 12) | ((vals[2] < 0 ? 0 : vals[2]) << 6) | (vals[3] < 0 ? 0 : vals[3])
    out.push((n >> 16) & 255)
    if (vals[2] >= 0) out.push((n >> 8) & 255)
    if (vals[3] >= 0) out.push(n & 255)
  }
  return new Uint8Array(out)
}

function base64Encode(bytes: Uint8Array): string {
  let out = ''
  for (let i = 0; i < bytes.length; i += 3) {
    const a = bytes[i]
    const b = i + 1 < bytes.length ? bytes[i + 1] : -1
    const c = i + 2 < bytes.length ? bytes[i + 2] : -1
    const n = (a << 16) | ((b < 0 ? 0 : b) << 8) | (c < 0 ? 0 : c)
    out += B64[(n >> 18) & 63] + B64[(n >> 12) & 63]
    out += b < 0 ? '=' : B64[(n >> 6) & 63]
    out += c < 0 ? '=' : B64[n & 63]
  }
  return out
}

// The keys of a JSON object in code-point order, the order Python's `sorted`
// gives, so a decode reports the same FIRST error on every tier (a JS object
// lists integer-like keys first, whatever the document's order).
function sortedKeys(obj: Record<string, unknown>): string[] {
  return Object.keys(obj).sort((a, b) => {
    const x = Array.from(a)
    const y = Array.from(b)
    for (let i = 0; i < Math.min(x.length, y.length); i++) {
      const d = (x[i].codePointAt(0) as number) - (y[i].codePointAt(0) as number)
      if (d !== 0) return d
    }
    return x.length - y.length
  })
}

function decodeAt(value: unknown, typeName: string, types: Record<string, CodecSpec>, path: string): unknown {
  const [head, args] = codecType(typeName)
  const missing = value === CODEC_MISSING
  switch (typeName) {
    case 'Str':
      if (typeof value === 'string') return value
      break
    case 'Int':
      if (typeof value === 'bigint') {
        if (value >= CODEC_INT_MIN && value <= CODEC_INT_MAX) return value
        throw new DecodeRefusal(path, 'Int', 'integer out of range')
      }
      break
    case 'Float':
      if (typeof value === 'bigint') return Number(value)
      if (typeof value === 'number') return value
      break
    case 'Bool':
      if (typeof value === 'boolean') return value
      break
    case 'Unit':
      if (value === null) return undefined
      break
    case 'Bytes': {
      if (typeof value === 'string') {
        const bytes = base64Decode(value)
        if (bytes !== undefined) return bytes
        throw new DecodeRefusal(path, 'Bytes (base64)', 'string')
      }
      throw new DecodeRefusal(path, 'Bytes (base64)', missing ? 'missing' : jsonKind(value))
    }
    default: {
      if (head === 'Opt' && args.length === 1) {
        if (value === null) return undefined
        if (missing) throw new DecodeRefusal(path, `${typeName} (null for None)`, 'missing')
        try {
          return decodeAt(value, args[0], types, path)
        } catch (e) {
          if (e instanceof DecodeRefusal && e.path === path) {
            throw new DecodeRefusal(path, `${typeName} (null for None)`, e.found)
          }
          throw e
        }
      }
      if (head === 'List' && args.length === 1) {
        if (Array.isArray(value)) return value.map((item, i) => decodeAt(item, args[0], types, `${path}[${i}]`))
        break
      }
      if (head === 'Map' && args.length === 2) {
        if (isJsonObject(value)) {
          const decoded = new globalThis.Map<string, unknown>()
          for (const key of sortedKeys(value)) {
            decoded.set(key, decodeAt(value[key], args[1], types, `${path}.${pathKey(key)}`))
          }
          const out = new globalThis.Map<string, unknown>()
          for (const key of Object.keys(value)) out.set(key, decoded.get(key))
          return out
        }
        break
      }
      const spec = types[typeName]
      if (spec !== undefined && spec.kind === 'record') {
        if (!isJsonObject(value)) break
        const fields = spec.fields
        for (const key of sortedKeys(value)) {
          if (!Object.prototype.hasOwnProperty.call(fields, key)) {
            throw new DecodeRefusal(`${path}.${pathKey(key)}`, `no such member (${typeName} is closed)`, jsonKind(value[key]))
          }
        }
        const out: Record<string, unknown> = {}
        for (const field of Object.keys(fields)) {
          const has = Object.prototype.hasOwnProperty.call(value, field)
          if (!has && codecType(fields[field])[0] !== 'Opt') {
            throw new DecodeRefusal(`${path}.${field}`, fields[field], 'missing')
          }
          Object.defineProperty(out, field, {
            value: decodeAt(has ? value[field] : CODEC_MISSING, fields[field], types, `${path}.${field}`),
            writable: true, enumerable: true, configurable: true,
          })
        }
        return out
      }
      if (spec !== undefined && spec.kind === 'variant') {
        const expected = `${typeName} (${spec.cases.map((c) => c.name).join(' | ')})`
        if (!isJsonObject(value)) throw new DecodeRefusal(path, expected, missing ? 'missing' : jsonKind(value))
        if (!Object.prototype.hasOwnProperty.call(value, 'tag')) throw new DecodeRefusal(`${path}.tag`, expected, 'missing')
        const tag = value.tag
        const kase = spec.cases.find((c) => c.name === tag)
        if (kase === undefined) {
          throw new DecodeRefusal(`${path}.tag`, expected, typeof tag === 'string' ? 'unknown case' : jsonKind(tag))
        }
        for (const key of sortedKeys(value)) {
          if (key === 'tag' || (key === 'value' && kase.payload)) continue
          throw new DecodeRefusal(`${path}.${pathKey(key)}`, `no such member (${typeName}.${kase.name} is closed)`, jsonKind(value[key]))
        }
        if (kase.payload) {
          if (!Object.prototype.hasOwnProperty.call(value, 'value')) throw new DecodeRefusal(`${path}.value`, kase.payload, 'missing')
          return { kind: kase.name, value: decodeAt(value.value, kase.payload, types, `${path}.value`) }
        }
        return { kind: kase.name }
      }
    }
  }
  throw new DecodeRefusal(path, typeName, missing ? 'missing' : jsonKind(value))
}

/** `decode T from v`: `Ok(<the revl value>)`, or `Err(<DecodeError>)` with the
 *  first path that does not fit `typeName`. */
export function revlDecode(value: unknown, typeName: string, types: Record<string, CodecSpec>): { kind: 'Ok'; value: unknown } | { kind: 'Err'; value: DecodeErrorValue } {
  try {
    return { kind: 'Ok', value: decodeAt(value, typeName, types, '$') }
  } catch (e) {
    if (e instanceof DecodeRefusal) {
      return { kind: 'Err', value: { path: e.path, expected: e.expected, found: e.found } }
    }
    if (e instanceof RangeError) {
      return { kind: 'Err', value: { path: '$', expected: typeName, found: 'value nested too deeply' } }
    }
    throw e
  }
}

function encodeAt(value: unknown, typeName: string, types: Record<string, CodecSpec>): unknown {
  const [head, args] = codecType(typeName)
  switch (typeName) {
    case 'Str': case 'Int': case 'Bool': return value
    case 'Float': return value
    case 'Unit': return null
    case 'Bytes': return base64Encode(value as Uint8Array)
  }
  if (head === 'Opt' && args.length === 1) return value === undefined || value === null ? null : encodeAt(value, args[0], types)
  if (head === 'List' && args.length === 1) return (value as unknown[]).map((item) => encodeAt(item, args[0], types))
  if (head === 'Map' && args.length === 2) {
    const out: Record<string, unknown> = {}
    for (const [key, item] of (value as globalThis.Map<string, unknown>).entries()) {
      Object.defineProperty(out, key, { value: encodeAt(item, args[1], types), writable: true, enumerable: true, configurable: true })
    }
    return out
  }
  const spec = types[typeName]
  if (spec !== undefined && spec.kind === 'record') {
    const out: Record<string, unknown> = {}
    const rec = value as Record<string, unknown>
    for (const field of Object.keys(spec.fields)) {
      Object.defineProperty(out, field, { value: encodeAt(rec[field], spec.fields[field], types), writable: true, enumerable: true, configurable: true })
    }
    return out
  }
  if (spec !== undefined && spec.kind === 'variant') {
    const v = value as { kind: string; value?: unknown }
    const kase = spec.cases.find((c) => c.name === v.kind)
    if (kase === undefined) throw new TypeError(`encode: a value that is no case of ${typeName}`)
    return kase.payload ? { tag: kase.name, value: encodeAt(v.value, kase.payload, types) } : { tag: kase.name }
  }
  throw new TypeError(`encode: no JSON shape for ${typeName}`)
}

/** `encode v`: the plain JSON value `decode` of `typeName` accepts, with every
 *  record member present (`None` as `null`) in declaration order. */
export function revlEncode(value: unknown, typeName: string, types: Record<string, CodecSpec>): unknown {
  return encodeAt(value, typeName, types)
}
