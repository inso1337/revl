# Backend IR contract: v0 errata & decisions

Arbitration of the two backend REPORTs (backends/python/REPORT.md,
backends/typescript/REPORT.md) against the frozen v0 contract
(docs/backend-ir.md). The contract file stays frozen; changes land as IR v1
alongside the frontend. Both backends accepted the reference IR verbatim and
independently validated the contract's central bet: provision withdrawal is
runtime-derived (R5) with zero hand-rolled teardown on either runtime.

## Decision: ship order

**cordis-py ships first; TypeScript second.** Unanimous across both reports:
the hardened cordis-py runtime (pin: `inso1337/cordis-py@harden-fiber-lifecycle`
until geohotstan/cordis-py#1 merges) matches the metatheory's hypotheses;
upstream cordis 4.0.0-rc still carries a residue bug (below), and py keeps the
v0 toolchain single-language. The TS backend stays green in CI as the
portability proof.

## Decision: lowering strategy is normative

Both backends independently discovered that **fiber-level disposal is
concurrent on both runtimes; LIFO is only contracted within one effect's
yielded disposers**. A naive one-effect-per-step lowering silently violates
R1/R3. Therefore, *normative for all backends*: a component body lowers to
**one** effect generator; provisions yield their wrappers into it;
method-time effects join it (py: `Frame.adopt` + final drain; ts: same shape).
This goes in the compiler spec, not the runtimes.

## IR v1 amendments (accepted)

| # | Finding | Source | Amendment |
|---|---|---|---|
| A1 | No `await`/iteration-boundary step; divert-at-boundary (DESIGN §3.4) untestable from IR | both | add `{"step": "await", "expr"}` in v1 |
| A2 | `provide` step position is load-bearing but unconstrained: an acquisition *after* a provide would be reverted while dependents can still call the service | py | linker rule: within a body, no `let-effect`/`effect` step may follow a `provide` step (checker error, not runtime surprise) |
| A3 | No identifier lexicon: IR names colliding with host keywords / reserved names (`ctx`, `config`, `frame`) are rejected, not renamed | py | v1 defines a renaming scheme; frontend guarantees emitted-name safety |
| A4 | `format` lacks escaping for literal `$N` and coercion rules | both | v1: `$$` escapes; coercion = host string conversion, documented |
| A5 | `emit` has no `compensate` slot despite DESIGN §3.5 | ts | v1 adds optional `compensate` expression on `emit` steps |
| A6 | Service methods untyped (`any` in TS output); provide-method params duplicate the service declaration | ts | v1 carries param/return types; emitters derive signatures from the service, methods stop restating params |
| A7 | `emission` flags are advisory to backends (unenforceable there) | py | working as intended; enforcement is the *checker's* job (G4), noted so nobody expects backend enforcement |
| A8 | Mid-body acquire-failure semantics inherited from runtime, not contracted | py | v1 contracts the paper's L-Raise reading: accumulated effects revert, component lands FAILED, siblings unaffected |
| A9 | A `provide` block keyed outside the `provides` clause was rejected with a bare, uncoded `RevlError` carrying no guarantee and no fix hint (item 153, site-playground finding) | py | sibling of A6 (A6 bounds a declared key's *methods*; A9 bounds the *key* against the clause). Dedicated code A9, since A1–A8 are all occupied above (A4 = `format` `$$`-escaping, A7 = advisory emission flags), so A9 is the next amendment slot. Hint names both fixes: rename the provide block to a declared key, or add the key (with its service) to the `provides` clause. `diagnostics.GUARANTEES`/`FIXES` + `lower.py` raise; `examples/rejections/a9_provide_key_not_declared.rvl` |

## Upstream issues surfaced (to file / track)

- **cordis (TS) residue bug** (RESOLVED: fixed in the pinned fork,
  `inso1337/cordis@harden-assert-active` commit `c8b94b2`, PR draft at
  `docs/upstream/cordis-ts-assertActive.md`; do NOT open the upstream PR
  without the coordinator's confirmation): `assertActive` checked `uid !==
  null`, not lifecycle state, so an undo could register an effect during
  deactivation that landed after the unload snapshot and was never disposed.
  That is permanent residue, the G5 gap, on the tier the README calls the
  portability proof. The fork's `assertActive` now also refuses
  `FiberState.UNLOADING` (`effect()`, `ctx.on()`, `ctx.plugin()`, `restart()`
  and `update()` all inherit the guard), and the repo's TS tooling pins the
  fork revision in
  `backends/typescript/package.json` (codeload tarball at the fork commit)
  until the fix merges upstream (feeds cordiverse/cordis#39 review). The
  repro at `backends/typescript/tests/upstream.test.ts` ("finding 2") was a
  red-on-fix characterization test; it now pins the fixed behavior (the exact
  playbook that closed cordis-py's A8 async gap).
- **cordis-py dict-plugin `Config`** (RESOLVED: one-line fix in the pinned
  fork, `inso1337/cordis-py@harden-fiber-lifecycle` commit `1c5e6f1`, now
  pinned by `backends/python/setup.sh` per roadmap item 76(c); follow-up
  candidate to geohotstan/cordis-py#1): `registry.plugin()` read `inject`
  via `dict.get` but `Config` via `getattr`, so dict plugins couldn't carry
  a schema and emitted code validated config inside `apply` as a workaround.
  The fork now reads `Config` with the same `isinstance(dict)` branch as
  `inject`; the emitter ships the schema as `'Config'` on the plugin dict and
  drops the in-`apply` resolution (`ConfigSchema.validate` speaks cordis-py's
  `{issues, value}` protocol; the Frame still attributes the `<name>.config`
  trace and R4 `resolved_config` state; the replay harness calls emitted
  `apply` directly and applies the same resolution itself).
- **cordis-py ordering provenance** (documented, not a bug): the fiber's
  unload empirically starts disposals newest-first, but this is disclaimed by
  its docs; the py adapter's drain derives R1 from the *documented* contract
  and covers async undos. Do not remove the drain on the strength of the
  empirical ordering.
- **cordis-py A8 async-body gap** (RESOLVED: fixed in the pinned runtime,
  `inso1337/cordis-py@harden-fiber-lifecycle` commit `1316174`, folded into
  geohotstan/cordis-py#1): a component body containing an `await` compiled to
  an *async* generator, and cordis-py routed an async effect-setup failure to
  `_make_effect_guard` (auto-dispose) rather than the fiber's error slot. The
  accumulated inverses ran LIFO with no residue (A8 containment held) but the
  fiber landed `ACTIVE` instead of `FAILED`, dropping A8's "the component lands
  FAILED with the error recorded" for async bodies. The runtime now routes an
  async setup failure to the fiber's error slot, matching the sync path: the
  fiber lands `FAILED` with the error recorded while the inverses still run
  LIFO (containment unchanged). Sync bodies were always unaffected. The
  fault-test lock `test_an_await_body_lands_failed_like_a_sync_body` now pins
  the fixed behavior (it was a red-on-fix characterization test); the replay
  neutrality test was unaffected throughout. See docs/fault-tests.md §8.
- **cordis-rs A1 divergence** (documented, runtime-verified): cordis-rs 0.3.0
  drives `plugin_async` activation to completion with `block_on` *under the
  fiber transition lock* (fiber.rs), so a divert during a component `await`
  **defers until activation finishes**: post-boundary steps (including
  emissions) run, then everything reverts LIFO. cordis-py diverts *at* the
  boundary and skips the remainder; the wasm tier physically rolls back
  mid-activation. The invariant that holds on every tier is torn-state
  freedom: after disposal, every completed effect has run its inverse, in LIFO
  order. It is asserted under a concurrent-divert race loop in
  `backends/rust/scenarios/scenarios.rs`. Authors relying on "emission after
  boundary never happens once diverted" get that guarantee on py/wasm, not on
  rs.

  **Decision (2026-08-24): A1's contracted invariant is promoted to torn-state
  freedom.** The weaker invariant that holds on *every* tier becomes the
  wording of the A1 contract; the per-tier difference is spec, not surprise.
  "Emission after boundary never happens once diverted" is a py/wasm tier
  property, not the contract: on cordis-rs a divert during a component `await`
  defers (post-boundary steps run, then everything reverts LIFO), and that is
  compliant. No upstream fix (fork+PR: don't hold the fiber transition lock
  across the await boundary) at this time. cordis-rs stays pinned at 0.3.0,
  and the race-loop assertion pins the promoted invariant so it cannot drift.
  Revisit the stronger guarantee only if a consumer's correctness actually
  depends on divert-at-boundary on the rs tier.
- **cordis4j global-realm divergence** (documented, runtime-verified): revl's
  contract (docs/design-v2-realms.md) is that realms are keyed by label and
  **equal realm-label strings denote the same realm**: two components that
  both `isolate kv in realm("t")` share one realm, so a second provider of `kv`
  in realm `"t"` is a G2 conflict and a consumer in realm `"t"` resolves the
  provider in realm `"t"`. That holds at runtime on cordis-py, cordis (TS), and
  cordis-rs. It is **false on cordis4j (Java)** at the level revl's emitter
  targets: equal strings do **not** share, they separate.

  *Observable difference (runtime-verified on the real cordis4j jar with revl's
  own emitted code: `examples/tenants.rvl` → `emit.emit`, driven by
  `backends/java/scenarios/RunRealmDivergence.java`):*
  - Two `TenantAStorePlugin` instances, both emitting `ctx.isolate(Kv.class,
    "tenant_a")` and both providing `kv`, loaded onto one root → **BOTH LOAD**.
    The contract requires a G2 `SupplyConflictException` (one label = one
    realm). `root.find(kv)` is even `<absent>`, because each provision hides in
    its own isolate child.
  - `TenantAApp` (`isolate kv in realm("tenant_a")`, requires `kv`) loaded after
    `TenantAStore` (same realm) → **`NoSuchServiceException`** ("looked up
    through the context chain: #9 → #7 (root)"): the consumer's isolate child is
    a *different* context from the provider's, so it never resolves the
    provider. The reference tiers resolve it. (Distinct realm strings,
    `tenant_a` versus `tenant_b`, separate correctly on every tier, including Java;
    only the equal-string *sharing* direction diverges.)

  *Root cause (verified against the real cordis4j sources,
  github.com/1na-ko/cordis4j, cordis4j-core):* revl's Java emitter emits
  `ctx = ctx.isolate(<Svc>.class, "<label>")` **inside each component's
  `apply()`** (`backends/java/emit.py:2127-2129`). Core `Context` exposes
  exactly one isolate overload, `<T> Context isolate(Class<T>, String)`
  (`core/Context.java:124`), and it **always mints a fresh child**:
  `new ContextImpl(this)` + `child.registry.overrideRealm(type, realm)`
  (`core/internal/ContextImpl.java:160-168`). Each `ContextImpl` owns its own
  `ServiceRegistry.store` (`core/internal/ServiceRegistry.java:41`); the realm
  label is folded into the store key only within that context
  (`provide` at `:87-92`, `get` / parent-chain walk at `:148-155`,
  `effectiveRealm` at `:57-68`). There is **no** get-or-create-by-label form on
  `Context`, so two `isolate(_, "t")` calls are two disjoint stores. The global
  "equal strings = one realm" interning exists exactly one layer up, in
  `Loader`: a `Map<String, IsolatedDomain> domains` (`core/Loader.java:67`)
  keyed by the full isolate-chain **path** and get-or-created per label
  (`core/Loader.java:341-359`, key at `:346`, reuse-or-create at `:347-351`),
  with refcounted disposal of the derived context once the realm drains
  (`:275-296`). revl's emitter never reaches `Loader`: it composes with direct
  `ctx.plugin(...)` / `ctx.inject(...)` (see
  `backends/java/scenarios/RunRealScenarios.java`,
  `backends/java/placement/RealPlacementRunner.java`), so the interning layer is
  bypassed. Net: on Java, **local** realms (per-instance, distinct) come for
  free from a bare `isolate`/`fork`, but **global** (label-shared) realms are
  effectively unimplemented in the emitted code. This is the exact inverse of
  the other hosted tiers, whose shims/emitters intern the label string directly.

  *Why revl's emitted code cannot currently close it:* label-keyed sharing on
  cordis4j lives only in `Loader.reconcileTree(List<ComponentSpec>)` over a
  `ComponentSpec.Isolate(type, realm, children)` tree (`Loader.of(Context)` at
  `core/Loader.java:81-82`, `reconcileTree` at `:123`, `ComponentSpec.Isolate`
  in `core/ComponentSpec.java`). revl does not emit that: it emits self-contained
  `Plugin`s that isolate themselves inside `apply()` and are composed by the host
  with plain `plugin`/`inject` calls. Two independent `apply()` invocations have
  nothing to intern a string against. Closing the gap would require one of:
  (i) re-architecting the Java backend to drive composition through `Loader` +
  a `ComponentSpec.Isolate` tree, which replaces the `plugin`/`inject`
  composition that G7 LIFO teardown, A8 self-revert, and Theorem-63 withdrawal
  ordering are all built and runtime-verified against, and makes Java's
  composition model diverge from the other four tiers; or (ii) hand-rolling
  interning in emitted glue (a static `Map` keyed by root identity + type +
  realm that get-or-creates
  the isolate child), which reimplements, worse, what `Loader` already does
  (no path-keyed nesting, no refcounted disposal at `:275-296`, and it leaks
  contexts and would reuse a disposed context on reload) and injects global
  mutable state into every emitted program. Both are out of proportion, so this
  divergence is documented rather than force-fixed.

  *Recommended path:* route Java realm placement through `Loader`. Lift the
  `isolate` out of `apply()` and emit a `Loader.of(root).reconcileTree(...)`
  composition whose `ComponentSpec.Isolate` nodes carry the realm labels, so
  cordis4j's own `domains` interning (`core/Loader.java:341-359`) makes equal
  strings share and handles refcounted derived-context disposal. That is a
  composition-model change spanning the whole Java backend (emitter + the
  scenario/placement harnesses) and is a coordinator-level decision, not a
  contained emitter tweak. Until it lands, the Java tier honors local realms and
  the *distinct-string* separation, but not global label sharing; the cross-tier
  gate (`tests/test_realm_conformance.py`) marks Java `xfail(strict=True)` with
  this entry as the tracked reason, and
  `backends/java/test_emit_java.py::test_global_realm_divergence_characterized`
  pins the current behavior so it cannot regress silently.

## Semantic divergences (closed, recorded so they cannot regress)

- **`==` was not structural on every tier**, though syntax-2.0 §3.4 says revl
  has one equality and that it is structural, and says in as many words that
  because the parser canonicalizes `===`→`==` in the IR, "no backend can
  diverge". Two tiers did.

  - **typescript** lowered `==` to JS `===`, which is *identity* for objects
    and arrays. `{a: 1} == {a: 1}` and `[1, 2] == [1, 2]` were `true` on
    python and `false` here: a silent wrong answer, not a refusal, on a tier
    the README calls the portability proof. Now lowered through a `revlEq`
    helper emitted with the module (key order irrelevant, arrays and objects
    never equal, `NaN`/`-0` falling through to `===` so they behave as they do
    on the reference tier).
  - **rust** derived only `Clone` on v3 records and variants, so `==` on a
    record did not compile at all (rustc E0369). Legal revl, refused by one
    tier. `PartialEq` is now derived alongside `Clone` and `Debug`.
  - **java** *(this bullet used to read "was already correct, the precedent
    the other two now follow". That was wrong, and it was wrong about the
    load-bearing part.)* `java.util.Objects.equals` is structural only for a
    class that DEFINES `equals`, and the emitted classes did not.
    `backends/java/emit.py::_emit_v3_types` emitted a v3 record as a class
    with public final fields and a ctor and no `equals`/`hashCode`, and each
    sealed-variant case class the same, so both inherited `Object.equals`,
    which is reference identity. `{ id: 1, name: "a" } == { id: 1, name: "a" }` lowered
    to `revlEq(new Row(1L, "a"), new Row(1L, "a"))` and answered **`false`**,
    alone against python, TypeScript, rust and go. The `revlEq` helper could
    not have fixed this from outside: its fallback *is* that inherited method.
    Each record class and each case class now carries a generated
    `equals`/`hashCode`: primitive components compared with `==` (so a
    `Float` keeps the IEEE rule recorded below), references routed through
    `revlEq` (so a nested record recurses into its own generated `equals`, and
    a `Float` inside a `List`/`Map`/`Opt` keeps the same rule), and a
    `revlHash` that agrees with `revlEq` in the places `Objects.hashCode` does
    not. **wasm** is unaffected: its values are i32 and compound equality is a
    documented tier limit.

    One consequence is worth stating rather than leaving to be discovered.
    revl's `==` on `Float` is IEEE, so `NaN != NaN`, so a value carrying a
    `NaN` is not equal to *itself* and does not satisfy `Object.equals`'s
    reflexivity requirement. That is deliberate: matching every other tier is
    the requirement, and IEEE equality is not an equivalence relation. It does
    mean such a value is not a well-behaved hash key on this tier. Measured on
    openjdk 26.0.2, not reasoned about:

    | expression | result |
    |---|---|
    | `wt(nan).equals(wt(nan))`, distinct objects | `false` |
    | `x.equals(x)` where `x = wt(nan)`, SAME reference | `false` (reflexivity gone) |
    | `map.get(x)` after `map.put(x, v)`, same reference | `v` (HashMap short-circuits on `key == k`) |
    | `map.get(wt(nan))`, a structurally identical key | `null` |
    | `set.add(x)` twice, then `set.add(wt(nan))` | size 2, two "equal" NaN values held at once |
    | `list.contains(x)` where `list` holds `x` itself | **`false`** |
    | `wt(-0.0).equals(wt(0.0))` and their hashes | `true`, `true` |
    | `bag(-0.0).equals(bag(0.0))` (Float inside a `List`) and their hashes | `true`, `true` |
    | `map.get(seg(p, q))` for a distinct but equal nested record | found |

    The `ArrayList` row is the sharp one: `contains`/`indexOf`/`remove` call
    `equals` with no identity short-circuit, so a NaN-carrying value is not
    found in a list it is literally in. Every non-NaN value, `-0.0` and nested
    records included, round-trips through `HashMap` correctly.

    The generated `equals` also has no `if (this == o) return true` fast path,
    for the same reason: it would make the answer depend on aliasing, and the
    reflexivity row above would then read `true` for an aliased value and
    `false` for a copy. rust, the tier fixed just above, derives `PartialEq`,
    which is a plain field-by-field `==` with no such shortcut, and java now
    matches it.

  How it survived: `tests/test_cross_tier.py` checks that every emitter
  *accepts* a construct, which catches a tier that refuses and cannot catch a
  tier that accepts and then means something else. This is the project's own
  recurring lesson one level up: "the emitter did not raise" never implied
  "the code is right", and "every emitter agreed on a shape" never implied
  "every tier agrees on a value". `tests/test_cross_tier_execution.py` closes
  the class by *running* the probe on each tier.

  How the java half survived a second time, in that same file: the executed
  probes for rust and java sit behind `REVL_CROSS_TIER_SLOW`, and that
  variable is set NOWHERE in this repository (not in `.github/workflows/`,
  not in the Makefile, not in `ci/`), so every `*_slow` test there has run in
  no CI job at all, and the runner adds a second gate on top, where "no
  working JDK" is recorded as a skip and reads as a pass. `PROBES["structural
  equality"]` asserted the record defect the whole time and never once
  executed. This is roadmap item 430's shape exactly: a test that exists, runs
  nowhere, and whose skip looks like green.

  Both halves of that gate are now confirmed by running it. With
  `REVL_CROSS_TIER_SLOW=1` and a JDK on PATH, the pre-fix emitter FAILS
  `PROBES["structural equality"]` on a real JVM with
  `java.lang.AssertionError` at `testRecordsCompareByValue`, and passes after
  the fix. So this defect was always one environment variable away from being
  a red build, and the environment variable is the thing nothing sets.

  A caution that cost this repository real time: on macOS, `java` and `javac`
  exist on PATH as `/usr/bin/*` stubs that error with "Unable to locate a
  Java Runtime", so `shutil.which("java")` succeeds while the JDK check
  fails, and a keg-only Homebrew install (`/opt/homebrew/opt/openjdk/bin`) is
  invisible to both. Roadmap item 433's header records "NO JDK ON THE AUDIT
  MACHINE" on the strength of exactly that stub, and it was wrong. Check
  `/opt/homebrew/opt/openjdk` and `/usr/libexec/java_home -V` before
  concluding a machine cannot run java.

  A THIRD gate stacks under both of those and is not an environment
  variable at all: `RUNNERS["ts"]` needs
  `backends/typescript/node_modules/.bin/vitest`, and no job that runs
  `tests/` executes `npm ci`, so the TypeScript column skipped in CI
  exactly as hard as java did while being described as running "by
  default". Roadmap item 445 turns all three on together, in the
  `conformance` job, which is the one place every toolchain exists at once.

  The STATIC guards still hold the line wherever a toolchain is absent:
  they need none, run in the `frontend` job, and there is now one per
  lowering per tier, four of them for this defect specifically.

- **`Float -> Str` rendering diverged on every tier** (`${aFloat}` in a
  template), the interpolation-path sibling of the equality divergence above.
  A `Float` has no canonical `Str` spelling, so each tier rendered its host
  default and a template that logs or hashes a `Float` was a silent
  cross-tier difference. Measured before the fix:

  | expression | py | ts | go | rust | java | wasm |
  |---|---|---|---|---|---|---|
  | `${1.0e21}` | `1e+21` | `1e+21` | `1e+21` | `1000000000000000000000` | `1.0E21` | refused |
  | `${0.0/0.0}` (NaN) | `nan` | `NaN` | `NaN` | `NaN` | `NaN` | refused |
  | `${0.0}` (whole) | `0.0` | `0` | `0` | `0` | `0.0` | refused |
  | `${(0.0-1.0)*0.0}` (-0.0) | `-0.0` | `0` | `0` | `-0` | `-0.0` | refused |

  Decision (docs/strings.md §"The float-rendering sub-decision"): one canonical
  `Float -> Str`, the **ECMAScript `Number::toString` shortest-round-trip
  form** — the same JS-prior tiebreak that settled `==` (above) and `Int / Int`
  (below). A whole-number float renders `0`/`3` with no trailing `.0`, the
  exponent form is `1e+21`, non-finites are `NaN`/`Infinity`/`-Infinity`, and
  **negative zero renders `0`**: the sign is dropped in text even though the
  value stays IEEE-distinct, which is why this entry and the `wt(-0.0).equals(
  wt(0.0))` row above (both `true`) are about different surfaces of the same
  value — one pins how `-0.0` *compares*, this one pins how it *reads*.

  Each tier now spells that one renderer in host syntax: python `_revl_ftoa`,
  go `revlFtoa`, rust `revl_ftoa`, java `revlFtoa`, emitted with the module and
  only where a `Float` is actually interpolated (byte-identical modules
  otherwise). typescript needs none: its `${x}` template *is* ECMAScript
  `Number::toString`, so reimplementing it would only invite drift. wasm
  renders the subset it can do byte-exactly through a hand-written
  `$f64_to_str` — NaN, `+/-Infinity`, and every integer-valued finite with
  `|x| < 2^63` (whole-number and `-0.0` both to `0`) — and **traps** on the
  exponent form (`|x| >= 2^63`) and non-integers rather than emit a
  non-canonical string, the one narrowed piece of remaining WAT work
  (docs/strings.md §"Remaining wasm WAT work"). There is no second `Float -> Str`
  surface to converge: `to_str` is typed on `Int` only
  (`typecheck.py`, `"to_str": ("Int", [], "Str")`), so `Float.to_str()` does
  not exist and cannot render `3.0` behind the interpolation path's back.

  Pinned the way the equality defect taught: the executed probes
  (`tests/test_cross_tier_execution.py::test_float_interpolation_is_canonical`,
  its `_slow` rust/java variant, and the wasm subset/fenced pair) run the
  render on each real toolchain, and — because those probes run in no
  toolchain-free job, exactly the `REVL_CROSS_TIER_SLOW`/`vitest` blind spot
  recorded above — a matching set of STATIC guards
  (`test_float_interpolation_routes_through_canonical_renderer`, plus the
  native-template guard for ts) asserts in the `frontend` job that each
  emitter routes the render through the shared canonical renderer and never
  back to its host default. One per lowering per tier, the same line of
  defence, for the sibling divergence.

- **Emitter-injected host-call hijack across tiers (#553 cluster C).** The
  other half of #553: every emitter injects host calls (a builtin, a
  predeclared identifier, a context property) into the code it emits for a user
  program, and a user name landing on the same host name can shadow the call
  the emitter relies on — the reference tier then answers differently from the
  others for a program the checker accepts. The "plausible unconfirmed (C)"
  cases were confirmed empirically and locked in
  `tests/test_cluster_c_emitter_hijack_553.py`:
  - **py — CLOSED.** A top-level `fn` named a Python builtin the emitter emits
    by bare name (`abs`/`len`/`sorted`/`str`/`ord`/`repr`/`float`/`isinstance`/
    `getattr`/`globals`/`hash`/`list`/`range`/`reversed`) landed in module scope
    and SILENTLY hijacked the operation — `Int.mod` (`a % abs(b)`) with a user
    `fn abs` returned the wrong remainder; a `test`'s failure message
    (`repr(...)`) with a user `fn repr` crashed. Fixed by folding the injected
    set (`backends/python/emit.py::_EMITTED_BUILTINS`) into the injective
    `_mangle` A3 ladder, so the user's `abs` emits and runs as `abs_` while the
    emitter's `abs(...)` still resolves to the builtin. The escape is applied at
    LEGB positions only (module `fn`/`type`/variant-case names, locals,
    parameters, variable uses) and not at method/field/key positions, which are
    attributes never resolved through the LEGB chain — that scope is also what
    keeps the change byte-identical to the self-hosted `selfhost/emit_py.rvl`
    (keyword-escape only) for the whole corpus, so no digest-input change is
    needed. Two emitted builtins are the exception, left out because they are
    legitimate corpus identifiers the self-host does not escape (`divmod`, a
    corpus `fn`; `next`, a corpus parameter); closing those fully needs the
    self-host mirror + a gate-crate regen and is tracked here.
  - **go — CLOSED.** The same class, loud instead of silent: a top-level
    `fn`/`type` named a Go PREDECLARED identifier (`len`, `error`, `make`,
    `append`, `string`, `int`, …) shadowed the universe-block name a runtime
    helper used, so `go build` failed. Fixed by carrying the predeclared set in
    `backends/go/emit.py::_GO_RESERVED` (folded into `_v3_ident`'s ladder).
  - **ts — CLOSED (loud rejection).** A require/provide key becomes a
    `ctx.<key>` PROPERTY on cordis's Context; a key colliding with a JS
    Object/Function member (`then`, `prototype`, `constructor`, `toString`,
    `valueOf`, `hasOwnProperty`, `__proto__`, …) or cordis's reserved
    `_`-prefixed namespace resolved to `undefined` on the CONSUMER side while
    py/go read the same key from a string store — a silent consumer-side hijack
    (`then` additionally makes the host thenable). A key is the provide/require
    wire string and cannot be renamed, so `backends/typescript/emit.py::
    _reject_service_key` refuses it at emit with a clean "rename the key"
    message (the require side was previously unguarded; the provide side had
    only the narrower `CONTEXT_MEMBERS` check). A loud portability error in
    place of a silent wrong resolution — the same posture as the existing
    `CONTEXT_MEMBERS` and java `_EMITTER_RESERVED` rejections.
  - **ts locals: CLOSED (issue #3179).** A function-local `let`, parameter,
    match/loop binder, lambda parameter or provide-method parameter spelled
    like a name the emitted code calls bare inside that function (an emitted
    helper `revlI64`/`revlIndex`/..., an import such as `host`/`record`, or a
    JS global in `JS_GLOBAL_RESERVED` such as `undefined`) replaced it there:
    checked Int arithmetic and index bounds stopped trapping and an `Opt` test
    compared against the user's value. `backends/typescript/emit.py::
    _mangle_local` renames such a local by the A3 ladder (`revlI64` ->
    `revlI64_`) at its declaration and every read. The family is every
    emitted helper (`TS_HELPER_NAMES`, read off the helper sources), any
    `revl`+upper-case / `REVL_` / `_revl` name, the imports and
    `JS_GLOBAL_RESERVED`; `test_local_helper_shadow_ts.py` checks every
    module-scope binding of the emitted corpus against it. A local spelled
    exactly like one of the document's own module-level names takes the
    spelling a read of that module name takes, and an escaped local gains one
    more `_` than any module spelling ends with, so it never lands on one. A
    module-level `fn`/`extern`/`component` name is issue #3127. An `extern`
    parameter keeps its spelling because the verbatim `@ts` body refers to it.
    The self-hosted emitter ports the rule in
    `selfhost/emit_ts_core.rvl::local_ident` (issue #3431, pinned by
    `tests/test_selfhost_emit_ts.py::
    test_a_local_named_like_a_global_or_helper_is_renamed_like_the_reference`).
  - **temporal target: CLOSED (issue #3187).** The emitted workflow module binds
    its own scaffolding at module scope (`proxyActivities`,
    `ApplicationFailure`, `setHandler`, `defineQuery`, the retry policies, the
    `recordResidue` sink, the residue types and redaction helpers,
    `RevlActivities`, and each component's workflow function and residue query).
    Nothing reserved those names for `--target temporal`: an emission extern
    named `recordResidue` was destructured over the abort sink and became the
    residue sink itself, and one named `ApplicationFailure` or `proxyActivities`
    shadowed the SDK import (a hijacked `create` call or a temporal-dead-zone
    load error). A component binding named `saga` or `input` shadowed the
    generated compensation stack or config object in the same block.
    `backends/typescript/emit_temporal.py` now refuses, before rendering (lists
    beside the template, `TEMPORAL_MODULE_RESERVED` and
    `TEMPORAL_BODY_RESERVED`), any extern, derived activity name or
    component-derived `{name}Residue` that would collide with that module scope
    or with the activation body's own names (`saga`/`residue`/`input`/`step`;
    an activity is destructured at module scope but called inside the workflow
    function, where the generated `const saga`, `const residue` and `input`
    parameter shadow it), any component that would collide with the module
    scope, and any binding spelled one of the body names. Only value names are
    reserved: the module's type-only names (`SagaStep`, `Residue`, `SagaReport`,
    the `RevlActivities` interface, and the TS lib `Record`) live in the type
    namespace, which a value binding never shadows, so an activity or component
    may take them. The module scope also covers the host globals the scaffolding
    reads as values (`Date.now()` in the abort path,
    `String`/`Set`/`Array`/`Object` in the redaction helpers, `undefined`, and
    `Promise`, which the async functions read once compiled below ES2017):
    exactly those are reserved there too (`TEMPORAL_GLOBALS_READ`), since an
    extern destructured as `Date` made the abort path throw before any
    compensation ran. The check depends on how the module uses the name. A name
    it binds (an emission extern, destructured as an activity, and a component)
    is checked against that module scope, so `fetch` or `process` stays a legal
    activity or component name. A name it reads free (a pure, acquire, witnessed
    or local extern, called through `_mangle` of its name, so the name itself
    unless it is a JS keyword such as `class`, which becomes `class__`, and
    never declared) is also checked against the globals listed in
    `JS_GLOBAL_RESERVED`, since `undo fetch(h)` would otherwise call the host's
    `fetch`. The check covers every extern in the program, used by a component
    or not, which fails safe. Known limit: that list is not every host global,
    so a free-read extern named, for example, `setImmediate`, `Headers` or
    `navigator` still reaches the host's own value, because the module binds no
    non-emission extern. A config field stays allowed: it is only a property key
    (`input.<field>`), never a bare identifier, so it cannot shadow the
    scaffolding.
  - **java — SAFE.** The frame/undo scaffolding names (`config`/`fx`/`frame`/
    `undos`/`ctx`/`root`) are already refused by `_EMITTER_RESERVED`; the
    flagged `bind`/`require` (and rust's `borrow`/`type_id`) are not scaffolding
    names and execute correctly (verified live on the go tier, which runs the
    composition, and by emit inspection on java).
  - **rust — OPEN, pinned.** A unit-service method named a smart-pointer/prelude
    method (`to_owned`, `as_ref`, `as_mut`) IS hijacked wherever the receiver is
    the `Arc<Box<dyn Svc>>` a `call`/require yields (`backends/rust/emit.py`, the
    lifecycle `call` at the `root.require::<Box<dyn Svc>>(..).expect(..).<m>()`
    site and the in-body require path): `w.to_owned()` binds `Arc::clone`,
    `w.as_ref()` binds `Arc::as_ref` — the wrong method, caught as a type error
    against the `i64` the service method returns. `borrow`/`type_id` need traits
    not in the prelude (`Borrow`, `Any`), so they resolve to the service method
    and are safe. The fix is depth-aware fully-qualified dispatch
    (`Svc::m(&**recv)`, the receiver coerced to exactly `&dyn Svc`) at every
    service-call site — a rust-backend change (`emit.py` is a digest input, so
    it also regenerates the gate crates), out of proportion to a contained
    emitter tweak and left to a dedicated follow-up. Pinned by the
    strict-`xfail` `test_rust_smart_pointer_named_methods_hijack` (flip to a
    plain assert once fixed).
  - **wasm — by-design.** The per-MODULE (not per-component) host-import subset
    check the issue lists is item 289's extern-trust posture, not a divergence.
- ✅ **Emitter-injected TYPE names, the other half of the same class — CLOSED
  (2026-09-12, `fix/prelude-type-name-reservation`).** The list above reserved the
  injected *callables*; the emitters also inject *type declarations* into the
  module they emit, and that half was never reserved. A user type declared
  under one of those names lands in the same scope as the prelude's, so the
  emitted module carries the declaration twice — the checker accepts a program
  whose output does not compile. Measured: on **java** a user
  `type RevlResult` (against a program that uses `Result`) and a user
  `type RevlSecretShape` (in a secret-mode program) each emit the nested type
  twice inside `Components`; on **go** a user `type RevlResult`/`RevlOpt`
  (against a program that uses `Result`/`Opt`) emits it twice at package scope;
  on **python** a user `type Ok`/`type Err` silently REPLACES the runtime's own
  result constructor, so an accepted program fails at run time rather than at
  build time (the only instance here not confined to the build); and on
  **rust** 25 emitter-written scaffolding types collide the same way.
  Two further java names, `Pool` and `Map`, duplicate the same way against the
  host-runtime classes of the same name when the program also *uses* that host.
  - **java — CLOSED.** `RevlSecretShape`/`RevlResult`/
    `RevlActivation` join `_EMITTER_RESERVED`, so `_ident` refuses them with the
    same message the neighbouring `Components` case already produced.
    `RevlFrame`/`RevlSpawnHandle` (the frame + spawn-handle scaffolding types,
    nested in `Components`) were found open by the corrected sweep below and
    join them. `RevlSecretShape` is the one whose failure is not a plain
    redeclaration: the user's own class is emitted `implements
    RevlSecretShape` and that name now resolves to the class itself, and the
    redaction interface the `instanceof RevlSecretShape` at the
    `revlRememberSecret` call site names is the user's class rather than the
    prelude's. It is still a compile failure of the emitted program — there is
    no runtime impact and no value escapes redaction — but the source no longer
    says what it means, which is why it is worth a clean emitter refusal rather
    than a note.
    `Pool`/`Map`/`Job` are **escaped at the type-name position only**, not
    refused: they are also live host-root and service identifiers
    (`effect Pool.open(...)`, `Job.run(...)`), so a role-agnostic refusal
    rejects valid programs — measured on
    `backends/java/scenarios/runtime_values.rvl`,
    `tests/fixtures/emit_py_corpus/hostroots.rvl` and
    `tests/fixtures/emit_rust_corpus/effect_undo.rvl`. A new
    `_JAVA_TYPE_RESERVED = {"Map", "Pool", "Job"}`, consulted only when `_ident`
    is naming a TYPE, leaves the bare-token call sites untouched and moves the
    user's declaration off the runtime class (`class Map` emits as `class Map_`).
    This is deliberately narrower than go's `_HOST_RUNTIME_RENAMES`, which
    renames the host side; the observable fix is the same and the change stays
    inside the emitter.
  - **go — CLOSED (escaped).** `RevlResult`, `RevlOk`, `RevlErr`, `RevlOpt`,
    `RevlFrame`, `RevlTimer`, `RevlTeardownRecord`, `Stream`, `Subscription` and
    `EventContract` join `_GO_RESERVED`, so the existing injective `_v3_ident`
    ladder escapes a user declaration off the runtime name (`type RevlResult`
    emits as `RevlResult_`). `RevlOpt` was not recorded anywhere before this.
    `RevlSpawnHandle` also joins it; the earlier sweep missed it because it is
    declared on the **live (`stc-go`) path only** — `_emit` routes a document
    with top-level declarations but no `lifecycle test` onto the pure
    typed-core path, which drops the components and never reaches the
    declaration, so a component-only fixture reports no collision. Measured on
    `backends/go/scenarios/accessor.rvl` plus a `lifecycle test`: two bare
    `type RevlSpawnHandle struct` declarations (Go's `redeclared in this
    block`).
  - **rust — CLOSED (escaped).** 25 emitter-written scaffolding types were never
    reserved: `Map`, `Pool`/`PoolState`, the `Job`/`JobToken`/`JobHandle` family,
    the `Stream` family (`Stream`, `StreamNext`, `StreamState`, `StreamInner`,
    `StreamRegistry`), the `Subscription` family, `EventContract`, the `Revl*`
    operation structs (`RevlStrOps`, `RevlStrListOps`, `RevlListOps`,
    `RevlListSearchOps`, `RevlTimer`, `RevlClock`, `RevlSpawnHandle`,
    `RevlTeardown`, `RevlPendingCompensation`) and `RevlWal` (only in a
    `record=True` emission). All join `_RUST_TYPE_RESERVED`, applied at the
    type-name position, so `pub type Map` emits as `pub struct Map_` and rustc
    sees one declaration. `Map`/`Pool`/`Job` are escaped rather than refused for
    the same reason as java: they are live host roots spelled as bare tokens at
    call sites.
  - **python — CLOSED, and the one case with a RUNTIME effect.**
    `_emit_builtin_result` injected `class Ok:` / `class Err:` at module scope,
    guarded only by `user_cases` — a set of user VARIANT CASE names, which a
    user *type* name does not enter. Python class redefinition is silent and the
    later class wins, so a user `type Ok` replaced the runtime's own `Ok`
    constructor and the emitted program died with
    `TypeError: Ok() takes no arguments` — an accepted program that passes on
    every other tier failing on the reference tier at RUN time, not build time.
    `_RevlNoLiveWorker` / `_RevlRouter` (module-scope classes in the router
    scaffolding) were reachable the same way, having slipped the scaffolding
    guard because it is case-sensitive on the lowercase `_revl*` spelling. A new
    `_TYPE_RESERVED` folds all four into the `_mangle` ladder at the type-name
    position, so the user's `Ok` emits and runs as `Ok_` and the runtime's `Ok`
    survives. This is the only instance in this cluster whose impact is not
    confined to the build. Since issue #1932 the module no longer DEFINES the
    cases at all: `_builtin_result_imports` routes `Ok`/`Err` into the same
    module-level `from runtime import …` seam every emitted module already
    carries, so the hijack this errata records is now an import shadow, and
    `_TYPE_RESERVED` is the ladder that keeps a user `type Ok` off the imported
    name.
  - **Corrected sweep — why the earlier list was short.** The first pass
    filtered candidate names against fixtures that merely *mention* the name,
    which hid every case whose collision needs the name DECLARED in the same
    document; a declaration-aware base filter exposed 36 further collisions, all
    now fixed. Two mechanical traps are worth recording: `Map` is a revl builtin
    GENERIC, so `pub type Map = { a: Int }` is legal but `use(v: Map)` is
    refused before emission (a shadow fixture for it must be
    declaration-only); and on go the top-level-`type`-without-lifecycle routing
    above.
  - **Already covered, dropped as leads.** `Row`, `Map` and `Pool` on go are
    renamed on the *host* side by `_HOST_RUNTIME_RENAMES`, so a user declaration
    of those names never collided there; java's `Components` was already in
    `_EMITTER_RESERVED`.
  - **Corpus-neutral.** Verified byte-identical emission over all 997 `.rvl`
    files in the tree (690 accepted by the frontend; per-tier module counts
    unchanged) before and after, and pinned by
    `test_go_escapes_injected_type_names` /
    `test_java_reserves_injected_type_names` plus the per-tier cases appended to
    the same file — every one of which fails when its reservation is removed
    (verified as a negative control: 35 tests, 35 failures). The bug was latent
    — no program in the tree declares one of these names.
  - **OPEN — the DERIVED half of the same class, pinned.** The names above are
    literals the emitter writes; the emitters also DERIVE type names from the
    user's own names, and that set is not static: `export interface
    <Comp>Config` (ts, `emit.py:2251`), `<Comp>Config` / `<Svc>Proxy`
    (rust, `_emit_config_struct` / the service proxy), and a large
    tier-specific family (`<Comp><Provision>`, `<Comp><Sink>Intercept<N>`,
    `<Comp>Plugin`, `<Comp>ProviderPlugin`, `<Comp>ProviderReset`, `<Comp>Runner`,
    `<Comp>Vault`, `<Comp>Background`, `<Comp>Edge`, `<Comp>Equality`,
    `<Comp>Evolve`, `<Comp>Mailbox`, `<Comp>Store`, `<Comp>Writer`,
    `<Comp>Reader`, python's `_<Provision>`, …). A user type spelled after the
    component or service it derives from is a duplicate declaration
    (measured: a `component Worker` plus `pub type WorkerConfig` emits
    `export interface WorkerConfig` twice in one ts module). This cannot be
    closed by adding to a reserved set — the colliding spelling depends on the
    document — so it needs a derivation-aware reservation (reserve the derived
    name at the point it is derived, or give user type names a reserved suffix)
    and is left open rather than half-fixed. Pinned by the strict-`xfail`
    `test_derived_component_config_type_name_is_reserved`.
  - **Not mirrored into the self-host java port, which is pre-existing.**
    `selfhost/emit_java.rvl::emitter_reserved` carries the three scaffolding
    names only, so it does not carry the predeclared set: it is a partial port
    whose covered subset is enumerated in `tests/test_selfhost_emit_java.py`,
    and the reservation lives in the reference emitter. The byte oracle compares
    the java corpus, which declares none of these names, so the divergence is
    invisible to it in both directions. The go port is closed: since issue #106
    `selfhost/emit_go.rvl::is_go_reserved` carries the reference's whole
    `_GO_RESERVED` set, predeclared and runtime type names included, and
    `tests/fixtures/emit_go_corpus/stdlib_surface.rvl` declares several of them.

## Arithmetic divergences (open, pinned, one root cause)

Found by executing the same source on every tier
(`tests/test_cross_tier_execution.py`), which is also where each is pinned so
it cannot drift silently. **These are not fixed.**

- ✅ **`Int / Int` is not `Int`**. *Closed, and closed the other way round
  from how it first looked.* The checker typed it `Int` while python and
  TypeScript produced `3.5`, so the declared type and the runtime value
  disagreed. The fix was not to make those two truncate: §0 says `/` is
  spelled as TypeScript spells it and therefore means what TypeScript means,
  and `7 / 2` is `3.5`. They were faithful; the checker was wrong, and rust
  was the tier out of step with the syntax. `Int / Int` now types as `Float`,
  integer division has named operations (`div_trunc` / `div_floor` /
  `div_euclid`), and `mod` gives the Euclidean remainder. See
  docs/arithmetic.md.
- ✅ **`%` disagreed on negatives**. *Closed.* python floored (`-7 % 3 == 2`)
  where rust, java and JS truncate (`== -1`). `%` is now the truncated
  remainder everywhere, which §0 requires (it is TypeScript's spelling) and
  which the pairing law confirms: `%` partners `div_trunc`, `mod` partners
  `div_euclid`, and both identities are asserted by execution over sixteen
  sign combinations. python builds the truncated form; every other tier had
  it natively.
- **`Int` lost precision past 2^53 on TypeScript** (closed). JS numbers are
  f64, so `9007199254740993 - 9007199254740992` was `0`. python is
  arbitrary-precision and rust is `i64`. Unlike the other two this needed
  `BigInt`, not a type annotation: `Int` now maps to `bigint` on that tier,
  which imposes the 64-bit bound and traps on overflow the way python does.
  docs/arithmetic.md records the Int/Float boundary rules the port settled.
- **Unary minus on `Int.MIN`** (closed). Negating `Int.MIN` overflows (it is
  `0 - Int.MIN`), and the tiers used to split three ways. Every tier now
  faults: python via `_revl_i64`, wasm via checked `0 - x`, and rust's native
  `-` panic. The three that used to wrap or grow fault too: go via
  `revlSub(0, x)`, java via `Math.negateExact`, TypeScript via `revlI64(-x)`.
  Asserted by execution across py/ts/go/java and by per-tier emit checks
  (tests/test_cross_tier_execution.py::test_negation_of_int_min_traps).
- **`Int.MIN / -1`** (closed). Integer division overflows at exactly this
  input (quotient 2^63; mod is fine, `Int.MIN % -1 == 0`). Every tier now
  handles it: rust panics, wasm's `i64.div_s` traps, TypeScript re-imposes the
  bound via `revlI64`. The three that used to wrap or grow handle it now too:
  python bounds the faulting quotient through `_revl_i64`, go through
  `revlDivTrunc` / `revlDivFloor` (panic), java through `Math.divideExact` /
  `Math.negateExact`.
  The checked forms (`checked_div_*`) return `Err("revl: Int overflow")` rather
  than a wrapped value, totalising the range as well as the zero divisor.
  Asserted by execution (tests/test_cross_tier_execution.py::
  test_div_int_min_traps / test_checked_div_int_min_is_err).

**The root cause is closed.** An IR `bin` node used to carry `op`, `left` and
`right` and *no type*, so no backend could distinguish `Int / Int` from
`Float / Float`. A runtime dispatch works on python, where `int` and `float`
are distinct, and cannot work on TypeScript, where both are `number`. `/` and
`%` now carry an `operands` field (`"Int"` / `"Float"`) when the checker can
determine it, and so does unary minus on an `Int`. That is the one unary
operator whose operand type a backend must know, since negating `Int.MIN`
overflows (see the entry above). The annotation is additive and v1 documents are
untouched, so the frozen-reference invariant holds.

`%` and the `Int` width are both settled now (docs/arithmetic.md): `%` is
the truncated remainder, and `Int` is 64-bit two's complement with trapping
overflow on every tier. That includes wasm, whose `Int` was widened to `i64`
with checked `$int_*` helpers. The one residual split is the *message*: a
wasm trap carries no payload, so it faults with `unreachable` where the
hosted tiers raise a labelled overflow error (see docs/arithmetic.md).

**Decision (2026-08-24): the bare-`unreachable` trap is accepted as a
documented tier limit.** A wasm trap carries no payload by design: the fault
channel is the trap itself, not a value the module can hand back. So a
designated fault-reason export before the trap would buy a labelled message
at the cost of a second, concurrent error channel (an export the module must
write *and* the host must read) for information the trap already conveys.
The labelled-error difference is diagnostic depth, not semantics: every tier
faults, and no tier continues past the fault. Revisit only if a tool wants
to distinguish overflow from a programmatic `unreachable` on the wasm tier;
until then the tier documents "faults with `unreachable`, no payload".

## stdlib cross-tier divergences (issue #549)

A private review (issue #549) caught a cluster of stdlib operations whose
emitters disagreed with the reference. Each is now closed. The ones with a
value-or-fault verdict (`split("")`, `"+7".to_int()`, `div_trunc(Int.MIN, -1)`,
a negative slice bound) are asserted to AGREE on every tier in
`tests/test_cross_tier_execution.py` (`AGREED_549`); `Str + Int` and, since
issue #938, a statically-bounded list index are closed by uniform frontend
rejection (below).

- **`split("")` counted UTF-16 units on TypeScript and Java** (closed). An
  empty separator splits by code point (docs/stdlib-2.0.md §split), so an
  astral scalar such as U+1F600 is ONE piece. Both tiers walked UTF-16 code
  units instead, so the surrogate pair came out as two. TypeScript now routes
  the empty-separator case through `Array.from` and Java through
  `String.codePoints()`, matching the python `list(s)`, go
  `utf8.DecodeRuneInString` and wasm helpers that already agreed.
- **`charAt`/`charCodeAt`/`codepoint_at` outside `0 <= i < length()` read
  four different ways** (closed, uniform fault). The stdlib surface stated the
  bound as an ASSUMPTION — "the index is assumed in bounds" — and nothing
  enforced it, so with `s = "a😀b"` (3 code points): ts and java answered
  `""` for `s.charAt(3)`, `s.charAt(9)` and `"".charAt(0)`, because both
  `revlCharAt` bodies said so in as many words; python answered `"b"` / `98`
  for a NEGATIVE index, because its `s[i]` is end-relative; and wasm read a
  byte PAST the string's own bytes for `charCodeAt` at or after the end (its
  `$str_cp_offset` answers the byte length there, which is what `slice` wants
  and what a character read must not get), and the FIRST code point for a
  negative index. go and rust faulted on all of it. This is the `xs[-1]` entry
  below, one type over, and it takes the same close: an index outside the range
  FAULTS on every tier. python guards the read through `_revl_str_at` the way
  `_revl_index` already guards a List subscript, ts and java throw
  `revl: Str index out of range`, wasm traps through a strict
  `$str_cp_offset_strict` (the clamping form stays, because `slice` must still
  clamp and never fault), and go and rust are unchanged. `slice`-then-guard
  remains the total form for a position that may be past the end. Asserted in
  `tests/test_str_index_bounds_cross_tier.py` on all six tiers, with the wasm
  past-the-end read reproduced against a known neighbouring allocation.
- **`repeat(-1)` faulted on TypeScript and answered `""` everywhere else**
  (closed, uniform value). `x * n` on the reference tier is `""` for a
  negative `n`, and go, rust and java agreed; JS `String.repeat` throws
  (`RangeError: Invalid count value: -1`), so ts was the one tier of the five
  that lower `repeat` to disagree, and it disagreed by faulting where the
  reference answered. ts now clamps the count. A count is not an index — there
  is no position that has to exist — so this takes `slice`'s out-of-domain
  reading rather than the character reads' above. wasm lowers no `repeat` and
  refuses it by name, unchanged. Asserted in
  `tests/test_str_index_bounds_cross_tier.py`.
- **`"+7".to_int()` was `Some(7)` on rust** (closed). The parse takes an
  optional leading `-` and no `+` (docs/stdlib-2.0.md §Str.to_int), so `"+7"`
  is `None`. Rust's `str::parse::<i64>` accepts a leading `+`; the emitter now
  guards `starts_with('+')` before the parse. Every other spelling rust
  already rejected (empty, partial, out of range) still matches.
- **`div_trunc(Int.MIN, -1)` wrapped on java** (closed). The true quotient is
  2^63, one past `Int.MAX`, so it overflows and must TRAP like every other Int
  overflow (docs/arithmetic.md); py/go/rust/wasm all fault. Java's plain `/`
  wrapped back to `Int.MIN`. The named `div_trunc` now uses
  `Math.divideExact`, which throws on that one overflow and on a zero divisor,
  the same `Math.*Exact` family the `Int.MIN / -1` entry above already used for
  `+`/`-`/`*` and unary minus.

- **A negative slice bound diverged: py/ts sliced, go/rust/java faulted**
  (closed, end-relative). `xs.slice(-2, -1)` is one element on python and
  TypeScript (a python/JS end-relative slice), while go, rust and java clamped
  the negative bound to `0` and returned the wrong (empty) slice. The PO
  decision for #549 is that a negative slice bound is END-RELATIVE on every
  tier: py and ts already spell it that way and stratum-1 mirrors those priors.
  The go `revlListSlice`/`revlStrSlice`, rust `revl_slice` and java `revlSlice`
  helpers now add the length to a negative bound before clamping, so every tier
  yields the same one element. Asserted in `AGREED_549`
  ("negative slice bounds are end-relative everywhere", verdict `pass`).
- **A negative list index diverged: py read the wrapped last element, ts read
  `undefined`, go/rust/java faulted** (closed, uniform fault — and, since issue
  #938, refused at the frontend whenever the index is statically bounded).
  `xs[-1]` has no agreed reading — JS bracket indexing is not end-relative
  (`xs[-1]` is `undefined`, not the last element), so the only close that makes
  every tier agree without pervasive runtime surgery is the FAULT the original
  reference names and that go/rust/java already take. End-relative indexing was
  rejected as disproportionate: it would need a bounds-checked indexer on the
  hottest read path of ts AND go/rust/java, and rust's index read is woven
  through its borrow/clone machinery. Instead a List subscript routes through
  `_revl_index` (python) / `revlIndex` (TypeScript), each throwing on a
  negative index the way go/rust/java panic. **That fault is now the answer
  only for the index the checker cannot bound**: issue #938 added a frontend
  refusal for an index the checker CAN bound, so `xs[-1]` and `["a"][5]` are a
  coded `T1` compile error on every tier (see "Static list-index bounds" below),
  while `xs[i]` still faults at runtime. Asserted in
  `tests/test_list_index_bounds_938.py` (the bound case) and recorded as the
  residual divergence in `tests/test_cross_tier_execution.py` (the unbounded
  one).
- **`Str + Int` scattered across every tier** (closed by rejection). The
  frontend accepted a mixed `Str + <non-Str>` and left the operand to the
  tiers, which disagreed: python raised a `TypeError`, go REFUSED to compile
  (`mismatched types`), while rust, ts and java coerced the int and rendered
  `"n=3"`. String `+` is Str-only concatenation (docs/stdlib-2.0.md), so the
  checker now refuses a known non-`Str` operand (numeric included) in
  `_binop_type` with `operand of string `+` expects `Str``. That makes it a
  compile error on every tier — the same uniform-rejection close used for
  `List[Int].join` — rather than a runtime divergence; convert with `.to_str()`
  first. Asserted in `tests/test_typesafety.py::test_str_plus_int_rejected`. An
  UNKNOWN operand (the gradual frontier) is unaffected.

With the value-or-fault divergences agreeing on every tier (`AGREED_549`) and
`Str + Int` refused uniformly at the frontend, every #549 divergence is now
closed — none remains pinned in `DIVERGENCES`.

### Static list-index bounds (issue #938, roadmap item 486)

The `Str` arm of the checker already refused a literal index on a known
receiver (`"ab"[9]` is `Str has no index operator`, a coded `T1`), while the
`List` arm accepted every index and left the outcome to the tiers — which
disagreed exactly as the negative-index case did: py/go/rust/java fault, ts
reads `undefined`, wasm reads `0`. So `["a"][5]` was silent at the frontend and
non-uniform at the back, which is what made the silence read as a gap rather
than a decision.

The close is the *same* one `Str` already takes, applied where the length is
knowable: an index that is a foldable integer literal — `5`, `0 - 1`, `2 * 3`
— against a `List` whose length the checker can see (a list literal, or an
**immutable** `let`-bound name) is refused at the frontend:

```
index 5 is out of range for a 1-element `List` — the only valid indexes are 0 .. 0
```

The refusal is coded `T1` / `type-mismatch`, carries a line and a hint, and
runs over a fn / test / prop-test body and a component activation body *before*
it is lowered, so a refused program never reaches an emitter
(`check_list_index_bounds` in `src/revl/lower.py`).

This is deliberately **not** a bounds analysis. An index the checker cannot
fold — `xs[i]`, `xs[f()]` — is untouched and still faults at runtime, which is
what `tests/test_cross_tier_execution.py` records as the residual per-tier
divergence needing "a static emitted-code guard per tier".

Two soundness rules keep the pass from refusing a program that runs. **Only an
immutable `let` binding is tracked.** A `var` is excluded outright, because a
nested block can grow it (`var inner = []` … `inner = inner.push(v)` inside a
`while`) and the walk gives each nested block its own scope copy, so the
enclosing scope would keep a stale length and refuse a live read — which is
exactly how the pass first refused the self-host compiler's own
`selfhost/parser.rvl`. A `let` binds once and cannot be reassigned, so its
literal length holds for the whole scope. **And any AST shape the walk does not
recognize is skipped rather than guessed at**, so an uncovered position is a
gap rather than a wrong refusal.

The emitter-side guards (`_revl_index` in `backends/python/emit.py`, `revlIndex`
in `backends/typescript/emit.py`) stay exactly as they are: they are the whole
answer for the unbounded index, and the frontend refusal is strictly upstream
of them.

Asserted in `tests/test_list_index_bounds_938.py`.

Not everything diverges: `<` on `Str` is lexicographic by code point on every
tier, including across the case boundary, and is asserted alongside the pins
so this section is not read as "arithmetic is broken generally".

## Conversion and parsing divergences (issue #721)

A sweep of every conversion revl exposes — the FR-9 `Str.to_int()` parse, the
`Int32.to_int()` widen, the checked `Int.to_int32()` narrow, `Int.to_str()`,
`Float.to_str()`, `charCodeAt`/`codepoint_at`, the implicit Int->Float widen and
the `${…}` rendering of each — over 909 probe programs on all six tiers, plus
239 optional-chaining probes. Four things disagreed; all are closed and
asserted in `tests/test_458_conversion_dispatch.py`.

- **A magnitude past `Int.MAX` parsed to a VALUE on go** (closed).
  `"18446744073709551616".to_int()` was `Some(0)`, `"18446744073709551617"`
  was `Some(1)` and `"92233720368547758080"` was `Some(0)`, where every other
  tier answers `None` (docs/stdlib-2.0.md §Str.to_int: an out-of-i64-range
  magnitude is `None` like any non-digit). `revlParseInt` accumulates
  `n = n*10 + d` in a `uint64` and tested the bound AFTER the step; uint64
  arithmetic wraps, and at `n == 2**63` the next `n*10` is exactly `5*2**64`,
  which comes back 0. 152 of 313 parse inputs hit it. The helper pre-checks
  `n > (lim-d)/10` now, which is what the wasm helper already did and admits
  `n*10+d` exactly when that value is at most `lim`.
- **A `let`/`var` binding of a `Float` emitted an invalid module on wasm**
  (closed, named refusal). Every local on that tier is an `i32` except an
  `Int`, and a Float value is an `f64`, so `let x: Float = 0.5` produced a
  module wasmtime rejects at load with `type mismatch: expected i32, found
  f64` — on a program that never even read the binding. A Float parameter,
  return, comparison, equality, list element, variant payload and `.to_str()`
  were each already refused BY NAME; the binding was the one Float position
  that emitted instead. It takes the same refusal
  (docs/wasm-capabilities.md). An interpolated Float expression that is never
  bound still lowers inside the documented `$f64_to_str` fence.
- **A conversion reached through `?.` did not go through the builtin table**
  (closed, three tiers). `?.m(..)` is an `optcall` node, which carries no
  receiver type, and three emitters read the method name off it without
  reaching the table a plain `.m(..)` uses.
  * **ts** emitted `payload?.m(..)` verbatim. Fourteen of the twenty-nine
    builtin forms are not JS methods, so the emitted module ran and threw:
    `o?.to_int is not a function`, and the same for `to_str`, `to_int32`,
    `length`, `codepoint_at`, the four named divisions, the two `checked_*`
    forms and the four ASCII classifiers. 59 of 99 probes failed. It renders
    through `_ts_builtin` now, with the payload bound by an arrow IIFE;
    `to_int` splits its two receiver families on the payload at run time
    (`revlOptToInt`).
  * **py**, the reference tier, answered `'3.0'` for an `Opt[Float]`
    `?.to_str()` where every other route to that conversion answers `'3'`, and
    raised `NameError: _REVL_I64_MIN` for `?.div_trunc()`/`?.div_floor()`/
    `?.div_euclid()` and `_revl_i32` for `?.to_int32()` in any document whose
    only bounded-Int use was through `?.`: the preamble gate read only
    `to_int` off an optcall node.
  * **go** handed its builtin renderer a synthetic receiver with no type, so
    the six rows that dispatch on the receiver family (`length`, `concat`,
    `slice`, `indexOf` and both `to_str` rows) all took their List/Int branch
    and the emitted package did not build (`type string of _x does not match
    []T`).
  rust, java and wasm refuse `?.` by name and are unchanged.

Not everything diverges, and the negative result is executed rather than
asserted: `Str.to_int` agrees on all six tiers for the empty string, `"-"`,
`"+7"`, leading and trailing whitespace, `"12a"`, `"1_0"`, `"0x10"`, `"1e3"`,
non-ASCII decimal digits, `"007"`, both `Int.MIN` spellings and every magnitude
around 2^63; `Float.to_str` agrees at every ECMAScript rendering threshold
probed and byte-for-byte with `${…}`; `Int.to_str` agrees at `Int.MIN` and
`Int.MAX`; `.to_int32()` faults on all six tiers out of range; and both round
trips hold everywhere.

## Arbitrary-precision `Integer` (fenced, designed, not built)

`Int32` landed complete across all six tiers (docs/arithmetic.md, "Sized
integers"): type, IR widen marker, codegen and trapping overflow, proven by
cross-tier execution. Its sibling on the roadmap, arbitrary-precision
**`Integer`**, is **not built**, and is fenced here so it never reads as clean.

**Trigger.** A program that names the type `Integer`: `fn f(x: Integer)`,
`let x: Integer = ...`. There is no `.to_integer()` conversion and no
arbitrary-precision arithmetic; the design is docs/integer-proposal.md.

**Blast radius.** `Integer` is *not* refused at a single, clear site today: it
is an unknown capitalized type name, so the checker treats it like any
undeclared nominal type. A binding whose value type is known (`let x: Integer =
5`) is rejected with a type mismatch, but a bare `fn f(x: Integer) -> Integer`
signature is **accepted**: the parameter and return infer to an unknown and
flow untyped, exactly the gradual-frontier behaviour, and no tier can lower it.
So the gap is a silent-accept at the signature boundary, contained to programs
that opt into the unbuilt type. Until it is built, do not spell `Integer`.

**Why it is not cheap-everywhere.** The cost is real and uneven, which is why
it is fenced rather than half-shipped on the two easy tiers:

- **cheap / native**: python `int` and TypeScript `bigint` are already
  arbitrary precision, so `+ - *` are the host operators with the i64 bound
  *removed* rather than imposed.
- **native but not `+`**: java `BigInteger` and go `math/big.Int` carry
  arbitrary precision but only through method calls (`.add`, `(&big.Int).Add`)
  and reference/pooling semantics, which is a different emission shape from
  every scalar op the emitters render today.
- **new dependency**: rust needs a bignum crate (`ibig`/`malachite`); the go
  and rust tiers are otherwise dependency-light, so this is a policy choice as
  much as a code one.
- **concentrated in wasm**: wasm has no bignum. It would need a bignum-in-WAT:
  tag a pointer and keep the digits inside linear memory so confinement holds
  (docs/integer-proposal.md). That is a linear-memory arithmetic library, not
  an instruction. This is the tier the whole feature's cost concentrates in,
  and the reason `Integer` is a separate pass from `Int32`.

Shipping `Integer` on python+TypeScript alone would be a 2-of-6 feature that
reads as clean on two tiers and is absent on four. That is the exact failure
this section exists to prevent. It stays one fence until it can land whole (or land
with its own per-tier pins), tracked as roadmap item 12's second half.

## Typing gaps (fenced, not closed)

The checker is sound where types are known and silent where they are not (the
gradual frontier of the sound-typing milestone). The gaps below are known
soundness holes rather than mere unknowns, so each is loud here with its
trigger and blast radius, the way the cordis-rs A1 divergence is. Everything
else the checker does not type infers to an unknown and is left alone by
design.

**Closed since the last revision** (roadmap "Typing follow-ups"; rejection
files `t8`–`t17`). One of these, generic instantiation, was fenced here; the
rest were *not*, which is the failure mode this section exists to prevent: a
review found six programs the checker accepted and the strict tiers refuse,
none of them named by any fence. Each closure is verified against `javac
--release 21` and the emitted Rust.

- a declared return not produced on every path, in a `fn` and in a `provide`
  method alike (rust E0308, java "missing return statement"; python silently
  returned `None`, and python is the reference backend);
- a call with the wrong arity (rust E0061, java "cannot be applied to given
  types"), in `fn`, component and `test` bodies;
- any access *through* an `Opt` (`.field`, `[i]`, a stdlib method), plus `?.`
  on a non-optional and `?.` typed as the inner rather than `Opt[inner]` (rust
  E0609, java "cannot find symbol"). This one contradicted the README's
  headline claim outright: `return o` was refused while `o.name` escaped to an
  unknown and then flowed anywhere;
- `Str` indexing (rust E0277, java "cannot find symbol", since the emitter renders
  `.get(i)` on a `String`); the specified surface is `charAt` / `charCodeAt` /
  `slice`;
- a `match` arm naming something that is not a case of the scrutinee's ADT
  (java "cannot find symbol", rust `EmitError`);
- generic instantiation at the call site (below);
- **`type X = Y` silently meaning something other than an alias.** It parsed as
  a one-case variant whose single case was named `Y`, so `type Sku = Str` made
  the author's own alias unusable (`f("abc")` was refused for a `Sku`
  parameter) while `fn g() -> Sku { return Str }` was accepted, `Str` having
  resolved as that variant's nullary case constructor. This was the governing
  principle's own failure case: `type X = Y` is TypeScript's alias spelling
  and revl gave it a different meaning with no diagnostic. It was also a live
  trap for importers, since a WIT `type sku = string` transcribed naively was
  quietly wrong. Now a transparent alias; see below for where the line falls.

Arrow bodies are now checked against their enclosing scope, which is where the
first four used to hide. Do not re-fence any of these; each has an executable
rejection.

- **Host-object results are untyped** (by design, host provenance; *closed as
  of roadmap 75(b)*):
  the method *names, arities, and argument types* on a constructor-tracked
  receiver are now checked: `Map.new()` infers the family, and a method call on
  it is validated against the stub surface spelled in `_HOST_ARG_SIG`
  (docs/stdlib-2.0.md). `m.putt(k)`, the typo'd method that used to emit a
  dynamic dispatch and crash at host runtime, is now a compile error
  (`HOST-METHOD`). What stays opaque is the *result*: no table entry claims to
  know what a stub returns, so a value flowing out of `store.get(k)` carries no
  type and is unchecked wherever it goes. **But it can no longer call a method
  on the way out.** Receivers whose provenance no constructor pins (an extern's
  return, a host-object result, a type parameter) type unknown; every method
  call on them is now refused, stdlib-named or not (`t24_opaque_receiver_builtin.rvl`;
  the stdlib-named-method sliver, `pool.remove("k")` lowering as the Map
  `remove` builtin, is closed with the same HOST-METHOD diagnostic), so a
  value cannot lower *through* the builtin table into a misdispatch. Only a
  receiver the checker can *prove* is a Str/List/Int/Int32/Bytes/Map value
  takes the table; an annotation (`let v: Str = store.get(k)`) is how a host
  result becomes provable. The fence is now exactly "host-object **results**
  are on the audit surface": the G8 line as designed, with no accidental hole
  through the builtin table. Tooling half of the same closure: the stdlib
  method table and the host-verb surface are checked disjoint at *table-edit*
  time. A module-load assertion in `typecheck.py`/`lower.py` fails with the
  colliding name if either table is extended with a name from the other
  (`remove` is the one sanctioned overlap, safe because dispatch is by
  receiver kind; dogfood/findings-mapiter.md §2). Still the deliberate G8
  trust boundary: host objects are on the audit surface, not the checked
  surface. Stratum-1 stdlib methods on `Str` / `List` / `Bytes` are
  typed and their misuse is refused, in `fn` bodies and (as of the setup op
  sweep) in component effect blocks alike.

- **Arrow *values* have no type**. **CLOSED as of roadmap 75(a) slice 1.**
  Arrow values have a type; its unknown components are `Any`, the documented
  gradual frontier the rest of the checker already lives with. Every arrow
  types as a function type, so its arity, which is syntactic and never in
  doubt, is checked at every call through it (`examples/rejections/t33`), and
  where the author annotates (`(v: Int): Int => …`, parameters or return) or
  the body cannot depend on an un-annotated parameter, the result is known and
  is checked wherever it flows (`examples/rejections/t32`, the entry's own
  trigger). A written `Async[...]` return is refused: colour is positional and
  an arrow may not self-declare it (`t34`, docs/function-types.md rule C1).

  Two residuals, both named rather than latent: (1) stratum 3, where
  `infer_ir` (the checker over component and `provide`-method bodies) still
  types no arrow and no call through one (75(a) slice 3); (2) a result that
  *does* depend on an un-annotated parameter stays unknown, deliberately.
  Inferring it from a body typed under unknown parameters yields half-solved
  types (`[x]` infers
  `List[Never]`, `{ a: x }` infers `{a: Any}`), and widening the rule needs a
  dependency analysis rather than the syntactic free-occurrence test.

- **Type parameters cannot be bounded, and the implicit spelling still
  applies** (frontier, narrowed): instantiation is closed. A type parameter is
  a wildcard only inside its own fn's body and is unified against the actual
  arguments at every call site (`collect_tparams` / `unify`, `typecheck.py`),
  so `fn id(x: T) -> T` then `id("hello")` no longer satisfies an `Int`
  position. The **declaration form is closed too** as of `4dc6869`:
  `fn id[T](x: T) -> T` and the `extern` counterpart declare parameters by
  name, a strict superset of the implicit single-uppercase heuristic
  (docs/generics.md). What remains open:

  (a) ~~the implicit rule is still positional-by-spelling and still on~~.
  **CLOSED as of roadmap 75(c)**: a signature that carries an explicit `[T]`
  list turns the implicit heuristic OFF for that signature. Declared means
  declared, and a stray one-letter name is an ordinary undeclared (opaque
  nominal) type that errors where it is used instead of silently quantifying
  (`t25_explicit_tparam_heuristic_off.rvl`; the interaction is pinned in
  docs/generics.md). (b) Parameters cannot be bounded, or shared across
  signatures. **Bounds (`[T: Ord]`) stay deferred**: no consumer demands them
  yet, and the decision (not the machinery) is pinned in docs/generics.md.
  (c) Only `fn` and `extern` quantify. Service `provide`-methods
  are checked through a separate path and are not in the shared signature
  table, so they take no list, and a one-letter name in a record field or an
  ADT payload is an ordinary opaque nominal type, like any other undeclared
  name (undeclared multi-letter names such as the `Row` in `-> List[Row]` are
  deliberately opaque, since service returns are host-shaped).

- **Type aliases are transparent, and the alias/variant line is drawn where
  TypeScript's own is** (closed, recorded because the rule is subtle): `type X
  = Y` is an alias exactly when `Y` names an existing type: a builtin, a
  declared record/variant/alias, a type application (`List[Row]`), or the `T?`
  sugar. It is then substituted at every declaration site and its declaration
  erased, so no alias name reaches the type table, the IR or a backend. When
  `Y` is *undeclared*, the one-case-variant reading stands: `type Status =
  Pending` is still how an opaque nominal is spelled, and a payload always
  makes a newtype (`type W = Wrap(Int)`), never an alias.

  The split is not arbitrary. It is TypeScript's, verified against `tsc
  --strict`: `type Sku = string` compiles and is transparent in both
  directions, while `type Sku = Ident` and `type K = Ident | Keyword` with
  undeclared names are hard errors (TS2304). So revl now agrees with
  TypeScript everywhere TypeScript compiles, and is free to mean its own thing
  only where TypeScript refuses, which is exactly what the governing
  principle asks for. Transparent rather than nominal for the same reason: a
  nominal alias would need construction syntax revl does not have, and would
  re-commit the sin by giving TypeScript's spelling a different meaning.

  Consequences worth knowing: an alias cannot carry type parameters (there is
  nothing to instantiate), an alias cycle is refused rather than looped on, and
  `List[Row] | Str` is refused with "revl has no union types", since `|`
  separates variant *cases*, which are constructor names rather than types. The
  interaction with implicit type parameters resolves in the alias's favour and
  does so before
  the signature table is built: `type S = Str` makes `S` mean `Str`, while an
  undeclared one-letter name in a signature is still that fn's type parameter.

- **A `match` over an untypable scrutinee stays best-effort** (frontier,
  unchanged): case-name and exhaustiveness checks need the scrutinee's ADT.
  When it is not recoverable (a host-valued local, an arrow result) both
  checks are skipped and the Python emitter adds a runtime fallback. Trigger:
  `match store.lookup(k) { ... }` on a host object. Blast radius: a missing or
  misspelled case in that one `match` reaches the tiers. Narrowed: a bare
  nullary constructor now types as its ADT, so `match FirstTime { ... }` is
  checked; only genuinely unknown scrutinees are silent.
- **The self-host compiler has no taint FLOW analysis** (open, fenced — issue
  #4488): the reference pass (`src/revl/taint.py`, ~4,890 lines) propagates
  origins through expressions, call sites and boundaries and refuses on them
  (the origin lattice, the `confidential` / `secret` origins, the G9 refusals,
  `endorse`, the declassifiers). The self-host ports only the declaration-side
  marking — `taint_strip` in `selfhost/lower.rvl`, the `Secret[...]` qualifier
  surgery plus the IR stamps a backend redacts from — which that file's own
  comment states is "NOT ported here". Trigger: any program whose refusal
  depends on flow rather than on a declared type, a secret reaching a sink
  through locals, calls or returns. Blast radius: the self-host `compile_to`
  path accepts what `revl compile` refuses; the declaration marking still
  lands, so emitted bytes carry the stamps with no flow verdict behind them.
  Porting the analysis or declaring it out of scope stays with the parity
  umbrella (#106); recorded here so the gap is loud, per this section's rule.

## G8 audit-surface gaps

The G8 boundary surface (`revl audit`, and the `host:`/`emit:` crossing tokens
`revl audit --diff` gates on) is meant to be the *enumerable* set of host
reaches: "everything that reaches the host must appear on the audit surface"
(docs/rejections.md, G8). One enumeration gap was known and fenced here; it is
now **RESOLVED** (item 24), and the record is kept for provenance.

- **G8 enumeration for first-class host reaches: RESOLVED (item 24)** (found by
  the gate threat-model program, docs/threat-model.md; the pin
  `tests/test_adversarial_gate.py::test_first_class_laundered_host_reach_is_enumerated_on_the_g8_surface`
  is now a plain passing assertion, no longer `xfail`). *The gap that was:* a
  host `extern` reached **only** through a first-class function value
  (`indirect(ship, a)` rather than `ship(a)`) did **not** appear in `revl
  audit`'s per-component `externs` list, so it produced no
  `host:<component>:<extern>` crossing token; `revl audit --diff` (the
  authority-drift gate) could not detect a widening that added such a reach.
  Throughout, the load-bearing G4 defence held: the operation was still
  correctly flagged `readOnlyHint: false` / `destructiveHint: true`, and the
  same launder in a *plain* (read-only) operation was *refused* at compile
  time. So it was an *enumeration* incompleteness, never a read-only lie.
  *How it was closed:* `_boundary` (`src/revl/__main__.py`) now folds the
  first-class reach the G4 fixed point already computes onto the audit surface.
  For each component body it collects first-class *value* references the same
  way the emission analysis does, reusing `emission_analysis._calls_in`'s
  value channel (read-only; no change to `emission_analysis.py`), and joins
  each referenced callable's capabilities from `_emitting_capabilities` into the
  per-component host set. A laundered host extern now surfaces the identical
  `host:<component>:<extern>` crossing as a direct call, so `revl audit --diff`
  flags a regeneration that adds a first-class-laundered reach instead of
  silently accepting it. The `*` first-class-dispatch marker still appears when
  the dispatched value is genuinely unnameable.

## Contract rejection coverage (the executable spec)

`examples/rejections/` plus the REJECTIONS table in `tests/test_frontend.py` is
the checker's executable definition of sound: every guarantee the checker can
refuse has a program it must refuse, with a diagnostic that names the guarantee.
The guarantees below have no rejection file because a program cannot violate
them at compile time; they are listed so the coverage claim is complete, not
sampled.

- **G1, G2, G3, G4, G6, G8** and **A1, A2, A6, A8** are compile-time; each has
  at least one wired rejection. `g6_impure_statement.rvl` (confinement, "plain
  expressions have no effect to record (G6)") was added alongside the component
  setup op sweep.
- **G5** (teardown cannot register effects) holds by construction: `undo`
  bodies are pure expressions, so there is no syntactic slot for an effect
  during teardown. There is nothing to refuse; the residue it guards against is
  the library-side runtime concern noted above (cordis TS `assertActive`).
- **G7** (LIFO-complete derived teardown) is a runtime property of the lowering,
  verified by the runtime scenarios in `backends/rust/scenarios/` and
  `backends/java/scenarios/`, not by the checker.
- **A3, A4, A5** are lowering transforms (host-name renaming, `$$` escaping, the
  `compensate` slot), not refusals; each has a positive test in
  `tests/test_frontend.py` (`test_a3_host_colliding_names_are_renamed`,
  `test_a4_literal_dollars_are_escaped`, `test_a5_compensate_lowering`).
- **A7** is advisory; its enforcement is G4 itself (`g4_unmarked_emission.rvl`).
- **T1–T20** are the type-soundness refusals. `t8`–`t19` were added with the
  typing follow-ups above and `t20_int_literal_range.rvl` alongside the Int
  literal-range diagnostic; they are deliberately paired: each rejection file
  states the tier error it prevents, and `tests/test_typesafety.py` asserts
  both the refusal *and* the legal spellings it must not touch (a `fn`
  returning nothing needs no `return`; `if`/`else` where both arms return is
  fine; `o?.name`, `o?.name ?? d` and a `match` unwrap all stay accepted;
  `xs[0]`, `s.charAt(0)` and a `_` arm stay accepted). A soundness check with
  no false-positive test is a check nobody can safely tighten later.

## Record updates on receivers with no named type (RESOLVED, item 71)

✅ **Closed by structural record types (roadmap item 71).** `{ r | f = e }` was
field-checked only when `r`'s type was *known*: a declared record parameter, a
named binding, or a value read from a typed position. A receiver whose type the
checker could not recover, in practice a `let`-bound **anonymous record
literal** (`let a = { h: "x" }`), had no name to look up, so the update's field
names and value types were **not checked**, and neither were later reads through
the binding. The trigger below compiled, an Int flowing into a Str-shaped
record:

```rvl,reject
type C = { h: Str }
fn main() -> Int {
  let a = { h: "x" }
  let b = { a | h = 5 }   // now refused: update of field `h` expects `Str`, got `Int`
  assert b.h == 5
  return 0
}
```

The fix was the design the roadmap called for, not a patch. An anonymous record
literal now infers a **structural record type**, spelled `{field: Type, ...}`
in canonical (sorted) order, in the checker only (`typecheck.py`
`structural_fields` / `format_structural`). An update `{ a | f = e }` on it is
field-checked against that shape: an undeclared field, or a replacement of the
wrong type, is refused naming the guarantee (fixtures
`t26_anon_record_update_wrong_type.rvl`, `t27_anon_record_update_undeclared_field.rvl`);
reads through the binding are checked too.

At every *declared* boundary the structural type **unifies field-wise with the
nominal record it meets**: the field set must match and each field type must be
compatible, with the `List[Never]` bottom rule falling out of the elementwise
`compatible` recursion (`Never` flows out of a bottom position into any other,
and nothing flows in). This is the same shape
as item 11's `?T` widening marker: a checker-level annotation that **never
reaches the IR**. The `record` / `record_update` IR nodes carry no type, an
inferred `let` type is not emitted, and the emitted `types` table stays
nominal, so the v1/v2/v3 goldens are byte-identical and no emitter changed. See
docs/records.md ("Structural vs nominal at declared boundaries").

## TCK A5 respec: two-phase teardown (amendment, 2026-08-26)

`a5_compensate_lifo` (tck/spec.py) asserts the v0 placeholder behavior: a
compensation joins the single teardown accumulator and reverts interleaved
LIFO with the activation inverses, on every teardown. The DELETE fires before
the earlier bracket unlock, success and abort alike. The unified teardown
contract (docs/design/teardown-contract.md, from 243/247) changes this on two
axes at once, ordering AND firing condition, so A5 is respecced as two
clauses:

- **a5a, discharge on clean unload.** A clean successful unload DISCHARGES
  the compensation: it never runs, and the forward emission it would have
  offset (the insert) survives as the deliverable. Observable: no
  `migration_log` DELETE in the trace, the row is present, sibling provider
  unaffected.
- **a5b, two-phase abort.** An abort runs Phase-1 proof replay (every
  `bracket` and `transactional` inverse, LIFO, to completion) and only THEN
  Phase-2 compensations (LIFO within the class, best-effort, bounded).
  Observable: every proof inverse in the trace precedes the first
  compensation; the compensation DELETE now fires AFTER the earlier bracket
  unlock, the exact inversion of the old a5 ordering assertion.

Sequencing, because `pytest tests/` does not run the per-backend goldens
(a green root suite proves nothing about this respec): the a5a/a5b spec
change lands together with the py tier's runtime flip and an explicit sweep
of `backends/*/golden`, the TCK adapters, and the executed per-tier scenario
suites where old-a5 behavior actually lives and runs: the go scenarios under
`go test` (backends/go/scenarios), the typescript suite under `npm test`
(backends/typescript), and the java scenario runner
(backends/java/scenarios). The adapter directory holds exactly one adapter,
`tck/adapters/py_adapter.py`; the other tiers exercise the spec through the
scenario harnesses just named, so "sweep the adapters" means that one file
plus those harnesses. a5b also needs a NEW adapter fixture: the current a5
case only disposes a cleanly activated component, so there is no
abort-after-the-compensated-emit path against which a5b's ordering
observable could be asserted. Each remaining tier flips against the new
clauses, carried as a pinned `Divergence` in tck/spec.py until it does. No
backend is ever built or asserted against the old single-interleaved-LIFO
a5 once the spec change is in. The pre-flip corpus sweep for programs
relying on clean-unload compensation firing (247 open question 2) gates the
first flip.
