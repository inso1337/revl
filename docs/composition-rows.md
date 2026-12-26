# Composition rows

A composition is a set of ROWS. A row is one component placed into one
composition, and it carries a name of its own.

Before this, a composition was a flat list of file paths handed to
`compile_files`, swapped whole. That list has no identity: there is no object to
address, so nothing can be said about "the database row" except by naming the
file it happens to live in or the component it happens to contain, and both of
those are things upstream may change without changing what the row MEANS. A row
gives the thing a name that survives both.

This is roadmap item 426, slice S1. The design note is
[design/426-composition-layers.md](design/426-composition-layers.md); it decides
more than this slice builds, and the last section here says what is still to
come and what waits on what.

## The document

```revl
composition Demo {
  use "services.rvl"

  row @db from "db.rvl" provides db
    config { url: "postgres://primary:5432/app", pool_size: 8 }
  row @cache from "cache.rvl" provides cache
  row @routes from "routes.rvl" provides nothing
}
```

Resolve it:

```bash
revl composition base.rvl            # the ROWS and WIRING panels
revl composition base.rvl --json     # the row table
revl composition base.rvl --admit    # also compile the rows it names
```

Resolution is HEADER-ONLY. Every row's source is parsed and its `component`
declaration's header read; no component body is lowered. So every id resolves,
the whole wiring renders, and every check below fires without compiling
anything. `--admit` is what runs the compile, and that is where `_link` runs G2
and G3 as it always has.

## What a row carries, and which part is its identity

| field | role |
|---|---|
| `label` | IDENTITY. Declared, stable, scoped to the declaring document's origin. |
| `claims` | the CONTRACT: the `(key, realm)` pairs the row provides. Checked against the component header. |
| `component` | PROVENANCE. Never identity. |
| `only` | LOAD FILTER. Names the one component to load from the file; siblings stay out. |
| `config` | data, checked against the component's declared `config` types. |
| `requires` | what the row consumes, read from the header. |
| `granted` | the reach allowlist a confined row may compose against. |

The label is the identity, and the choice matters in both directions:

**A component renamed upstream is a non-event.** The row keeps its label, the
wiring projection is byte-identical, and nothing that addressed the row breaks.

**A provision ADDED upstream keeps the label too, and is reported.** A minor
version that grows a component's surface would silently rename a row whose
identity was its claim set, and everything written against the old id would fail
closed. Under a label it does not: the row is the same row, and the addition
prints as a claim the document did not assert.

**A provision REMOVED upstream is a refusal.** The document asserted `provides
db`; the component no longer provides it. The refusal names the row, the lost
key and the source that dropped it, instead of surfacing later as an unmet
requirement naming a component the operator never wrote.

```text
row `@db` asserts `provides db`, but component `PgDatabase` in `db.rvl`
provides `store`
```

## Origins: `<origin>::@<label>`

A label is scoped to the origin of the document that declares it. An origin is
either the project itself, spelled `.`, or a truc key from `truc.toml`'s
`[trucs]` table, which is also the vendor directory name and the lock row key.

So `.::@db` and `acme_pg::@db` are two different rows with the same bare label
and there is nothing to arbitrate. There is no registry of labels and no
squatting policy to write, because the namespace is the one the operator already
owns: they choose the `[trucs]` keys, and `.` is theirs and unmintable by anyone
else. The origin is read off where the document lives, so a document cannot
declare its own origin.

Two labels with the same spelling in ONE origin is a refusal, and it fires in
the parser.

## The claim assertion

`provides ...` on a row is an assertion, checked against the component's header.
A row that claims nothing writes `provides nothing`, which under a label scheme
is the ordinary case rather than a special one: a sink row has a label like
every other row.

Because the assertion is required and checked, the document cannot lie about the
wiring. This is the bug class it closes: the revl-harness composition is a
`List[Str]` file list plus a JSON config string, and nothing checks that the
component names in the config correspond to any component in the file list. Two
measured instances are on record, a composition listing 31 components while a
transitively used one was missing, and a console panel printing nine names while
the live boot served thirty-one keys. Both are compile errors here.

The assertion may be a strict subset of what the component provides. That is the
"added upstream" case, and it is reported rather than refused.

## Realms

The claim set is `(key, realm)`, not `key`. Two rows may claim the same key in
different realms, which is the sanctioned multi-provider shape: a per-tenant
store providing `kv` in `realm("tenant_a")` and another in `realm("tenant_b")`
resolve side by side. The realm is read from the `isolate` statement in the
component's source, which resolution reads out of the parse tree without
lowering the body.

Two rows claiming the same `(key, realm)` pair is a refusal naming both ROWS:

```text
key("db") is claimed by both row `.::@db` (component `PgDatabase`) and row
`.::@db2` (component `OtherDatabase`) in composition Demo
```

That is G2, provision disjointness, seen one level up. `_link` still runs G2
unchanged over the compiled result; this check exists only to name rows rather
than components, which is what an operator can act on. The resolver is not on
the trusted path, so a bug in it can only refuse something admissible, never
admit something the linker would refuse.

## `only`: load one component from a file, not its siblings

A row's `from` file loads EVERY component it declares by default. `only
ComponentName` opts out of that: the named component loads and its siblings
stay out of the composition entirely.

```revl
composition Demo {
  use "services.rvl"
  row @http from "notes.rvl" provides notes_api only NotesHttp
  row @db  from "sqlite.rvl" provides store
}
```

This is the shape that lets one file name a single component from another
without pulling in the components that sit beside it (issue #2703 follow-up).
`notes.rvl` holds both `MemoryStore` (provides `store`) and `NotesHttp`
(requires `store`); without `only`, composing it with a sqlite driver collides
on `store` (G2). With `only NotesHttp`, the memory provider stays out and the
sqlite driver provides `store` alone.

`only` also disambiguates: it names the component the row places, the way
`component <Name>` does. Writing both is refused unless they agree. A row
without `only` loads every component in its file, exactly as before — the
clause is opt-in.

A filtered file's own tests stay with the file. A `lifecycle test` or `fault
test` that names a component the `only` clause leaves out does not ride into
the composition — it belongs to the file's own `revl test <file>` run, exactly
as an imported module's component-naming tests do (issue #1904). A test that
names only the kept components (or components another row's file declares)
still rides. This is what lets `notes.rvl` compose through `only NotesHttp`
although its lifecycle tests `load MemoryStore`.

## Config

`config { field: value }` on a row supplies constants for the component's own
typed `config { field: T = default }` block, and it is checked:

- a field the component does not declare is a refusal listing the ones it does;
- a value that does not fit the declared type is a refusal naming the field and
  the type;
- a field with no default that the composition does not supply is a refusal.

A value is a literal, or a list of literals for a `List[T]` field
(`origins: ["https://a.example", "https://b.example"]`). Each element is
checked against `T`, so `["https://a.example", 443]` on a `List[Str]` field is
refused naming the field. A list holds scalar literals only: no nested lists, no
records, no expressions. A layer's `configure @row with { ... }` takes the same
values and is re-checked the same way.

A config typo is the most common way a layered composition breaks in practice.
Here it is a refusal before anything is compiled, not a runtime surprise.

## `granted`

`granted { ... }` names the services a CONFINED row may compose against. It is
the argument `AdmissionProfile.untrusted_author(granted)` takes, and something
has to produce it.

```revl
composition Observed {
  row @otel from "trucs/otel_kit/component.rvl" provides metrics
    granted { clock, metrics_sink }
}
```

Three rules:

- it defaults to EMPTY, never to "everything the row requires", so a row cannot
  grant itself authority by needing it;
- a row whose `requires` is not a subset of its `granted` is refused at
  resolution, naming the ungranted key;
- it is writable only by the composition's owner and the operator, never by a
  third-party layer, for the same reason no layer may raise its own trust class
  ([composition layers](composition-layers.md#granted-is-never-in-a-stack-layer)).

Whether a row is CONFINED is decided by its trust class, not by the clause: a
row the base composition or the site layer declares is first-party and admits
unconfined, and a row a stack layer contributes is non-first-party and, under
`admit_composition(confine=True)` (`truc apply`), admits under the
untrusted-author profile with its granted set as its reach. The clause and the
key-subset check apply wherever it is written.

The keys in `granted` are `requires` KEYS. The profile's allowlist compares
SERVICE names, so a confined row is admitted with the service each of its
granted keys is typed as, and only for the row's own component under that key
(`AdmissionProfile.granted_requires`, issue #1926). The profile is per source
file, and a file can hold more than one component, so a service-name grant
alone would also cover every other component in the file that requires the
same service.

A stack-layer row cannot carry the clause itself, so its owner or the operator
grants it with a `grant` statement that names the row without re-declaring it,
and the row stays non-first-party:

```revl sketch
grant records_kit::@records with { approvals, writer }
```

See [composition layers](composition-layers.md#grant-the-owner-or-the-operator-grants-a-confined-row-its-reach).

## `place`: which process a row runs on

`place` says which process (and optionally which backend) a row's provider runs
on — the data `placement.py` reads today from a `[processes]`/`[tiers]` TOML
table, written as a checked statement about a row instead. It names an existing
row rather than declaring one, so it sits beside the rows:

```revl
composition Demo {
  use "services.rvl"
  row @db from "db.rvl" provides db
    config { url: "postgres://primary:5432/app" }
  place @db on process "provider" backend rust
}
```

`backend` is optional and defaults to the composition's own. An address that
resolves to no row is a refusal, never a no-op (the same rule every address
follows), and an unknown backend is a refusal naming the value — placement is
structure and fails closed.

**Authority: only the base composition and the operator's site layer may
`place`.** A stack layer that writes `place` is refused at parse, and the
invocation overlay may not set a `process` or `backend` at all. The reason is
item 337's, not an ergonomic one: moving a row across a process or backend
boundary moves it into a different admission domain, so a third party that could
`place` would choose which tier judges its own row — 337's admission-theater one
tier up, where a sender controlling both gate inputs picks the question
([composition layers](composition-layers.md), item 424 residual R3). The site
layer's placement lands over any base placement, the operator's final say.

Placement is recorded on the row as an ADMISSION fact (`place` in the IR and the
manifest), beside the wiring and not read by the wiring projection, exactly as
`remote` and `seam` are. Wiring the recorded fact to `placement.py`'s runtime is
a separate, larger concern the row table is now the seam for.

## `remote`: a row whose provider is synthesized

A `remote` row places a provider that runs somewhere else. It names no file,
because its provider does not exist as source until the resolver synthesizes it
from the service declaration and the peer address.

```revl
composition Shop {
  use "services.rvl"

  row @checkout from "consumer.rvl" provides checkout
  remote @billing provides billing: Billing
    at host("billing.internal:8443")
}
```

The address is the address: the synthesized crossing refuses a redirect rather
than following one off it (see [`redirect`](#redirect) below).

This is roadmap item 424 gap (c), slice C2; the design note is
[design/424-dsh-language-gaps.md](design/424-dsh-language-gaps.md) §3.2.

**The wiring is local, and that is the whole point.** `CheckoutSvc` still says
`requires billing: Billing` and does not change by one character between a local
provider and a remote one. G2, G3 and G4 are unchanged. Remoteness is an
ADMISSION fact — a reach, a capability, a failure mode — and never a wiring fact,
so bringing the provider back in-process is a one-line edit to the composition
rather than an edit to every consumer. That is the rule
[interop-bridge.md](interop-bridge.md) §3 already states for a placement seam
("manifest data, not source text"), applied to a callee that is in no manifest
at all. The `revl composition` WIRING panel prints the same line for both, and
the diff between the two compositions is empty there.

### What the row can promise, and what it refuses to

A remote provider is outside the composition's trust boundary by construction,
so the surface is written to refuse rather than to pretend.

**No inverse is synthesized, and a remote effect survives unwind.** revl's
teardown stack has three entry kinds. `bracket` needs an INFALLIBLE inverse
(G5), and an inverse that travels over a network is fallible by construction:
the peer may be unreachable, restarted or gone by teardown time.
`transactional` (item 243) needs a HOST-LOCAL inverse and a witness captured on
the `Ok` branch, and the peer's own claim that it undid something is not a
witness — it is one more assertion from the same peer. So every synthesized
operation is `emission` with no `undo` and no `compensate`: G4's other branch,
DECLARED IRREVERSIBLE.

This leaves **G7 intact rather than strained**. G7 is LIFO-complete over
REGISTERED entries, and a synthesized remote operation registers none, so there
is nothing for G7 to walk and nothing it can fail to walk. A `compensation`
(item 247, audit-grade, best-effort) is the only kind such a call could ever
carry, and it stays the composing engineer's to write by hand: only they know
which remote operation undoes which. The synthesizer will not guess.

**Withdrawal costs nothing, precisely because there is nothing to undo.**
Item 426 §5.3 files activation of `replace`/`remove` as blocked, and the reason
is teardown: withdrawing a wired row means disposing a fiber and replaying its
teardown in the correct LIFO position. A `remote` row does have a local fiber —
its synthesized provider is an ordinary component, plugged like one — but that
fiber holds no acquired resource and registers no teardown entry, so disposing
it is a pure unwiring: the provision is withdrawn, consumers re-resolve and
deactivate reactively, and the LIFO replay that blocks the general case is
vacuous. The expensive half of that residual is exactly the half a remote row
does not have.

**It re-admits nothing.** A remote row does not admit, verify or re-admit the
callee, and there is no "verified remote" badge to be had: item 337 requires the
RECEIVER to re-compile from its own independently held source, and a client is
the sender. What is bounded is local and only local — the reach, the capability
and the failure mode. A `pinned` clause narrows the address to one TLS key; it is
still not an admission of what the peer runs. If both sides are revl and both
want a mutual guarantee, that is `revl contract export` / `revl contract check`,
or 337's seam.

The generated source carries all of this in its header, so the statement travels
with the artifact rather than living only here.

### Remotable means "declares an emission bound"

Every method of a remotable service must declare an emission bound. A plain `fn`
service is not remotable and the refusal names the method:

```text
service `Metrics` is not remotable: method `tick` is a plain `fn`
(remote row `@m`)
```

This is not a new rule. It is G4 read at the client: a network call IS a
boundary crossing, and a provider may be purer than it declares but never less
pure.

### `on_failure`

| clause | meaning |
|---|---|
| `on_failure(withdraw)` | the default. A transport failure is a FAULT. |
| `on_failure(result)` | the failure comes back in band as `Err`. Admitted only if every method returns `Result[T, Str]`. |

There is no third option: silently swallowing a transport failure has no
spelling. `withdraw` is the default because revl already has a settled answer
for a remote peer that goes away — peer death is provider withdrawal, the
consumer deactivates reactively, and a breached deadline withdraws too, because
a wedged remote provider is indistinguishable from a dead one
([network-path.md](network-path.md)). A second failure channel would put two
answers to one question in the language.

`on_failure(result)` has a real cost, which is why it is the opt-in and not the
default: the provider is not withdrawn, so a wedged peer stays wired and every
call keeps paying for the round trip.

**What this slice lands, and what it does not.** `on_failure` is parsed, checked
against the service's return types, carried into the IR and the manifest, and
the generated body raises a fault rather than returning a quietly-empty result.
The RUNTIME half — turning that fault into a provider withdrawal that cascades
through the reactive path — is armed today by the placement bridge's monitor
connection (`backends/python/bridge.py`, `watch(on_lost)` fired on monitor EOF),
which is a seam-client mechanism a synthesized row does not join. Wiring it is
the next step, and `tests/test_424_remote_row.py` pins the declaration so the
day it lands, something says so.

### `redirect`

| clause | meaning |
|---|---|
| `redirect(refuse)` | the default. A 3xx from the peer is a FAULT naming the rule. |
| `redirect(same_origin)` | a 307 or 308 that stays on the declared origin is followed, method and body intact, at most five hops. |

The peer address on the row is what a reader of the composition is entitled to
believe the crossing reaches, and the reach bound `net.<host>` is folded out of
it. `urllib` follows a redirect by default and re-issues a 301/302/303 `POST` as
a `GET` with the body dropped, so a peer that answers `302` could move the
crossing to another host, turn the declared emission into a read, and take every
header on the request — a credential, a `Secret[T]` — along with it. The row
would then be false about all three. So a redirect is a REFUSAL CONDITION, not a
transport detail.

`redirect(same_origin)` is the declared opt-in and is still bounded on both
axes. A 301, 302 or 303 is refused whatever the clause says, because it changes
the method; a cross-origin hop is refused because the address on the row is the
bound. The refusal stays a FAULT even under `on_failure(result)`: `on_failure`
says what happens when the DECLARED crossing fails, and a redirect is the peer
declining to be the declared endpoint at all.

The same policy, and the per-tier defaults behind it, are in
`src/revl/crossing_redirect.py`; `revl import a2a` carries it too, under
`--follow-redirects`.

### `pinned`

| clause | meaning |
|---|---|
| `pinned "<sha256-hex>"` | the FULL SHA-256 hex of the peer's TLS leaf SubjectPublicKeyInfo. The crossing refuses a peer presenting any other key. |

A remote row names an address, and an address does not by itself say who is
expected to answer there. `pinned` binds the row to the key the TLS wire already
presents:

```revl
composition Shop {
  use "services.rvl"

  remote @billing provides billing: Billing
    at host("billing.internal:8443")
    pinned "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"
}
```

The ordinary chain and hostname check runs first, unchanged; only after it
succeeds does the synthesized body hash the leaf certificate's
SubjectPublicKeyInfo (SPKI) and compare it with the pin. The pin is an ADDITIONAL
constraint on a verified connection, never a replacement for the CA or the name.

The value is the full digest: 64 hex characters (upper case is accepted and
normalised). A short digest is refused at admission rather than padded, and the
admitted value is recorded in the row's admission facts as `remote.pin`, so
`revl audit` and the manifest show what the crossing enforces.

On a mismatch the transport raises a fault naming BOTH fingerprints, expected and
presented, and the row's `on_failure` settles it: the default
`on_failure(withdraw)` makes it a `TransportFault` that withdraws the provider;
`on_failure(result)` returns the same diagnostic in band as `Err`. A rotated or
revoked key is exactly such a mismatch, so it follows the row's failure mode
rather than a second channel. No signature is added to the canonical envelope and
the envelope is unchanged:

```text
remote: TLS leaf public key does not match the pinned identity: expected
sha256:<expected>, presented sha256:<presented>
```

Compute the pin from the peer's certificate:

```sh
openssl x509 -in peer.crt -pubkey -noout \
  | openssl pkey -pubin -outform DER \
  | openssl dgst -sha256
```

Directory-backed revocation (a live identity directory consulted while a session
runs) is deferred to a design note. So is any reading of the pin as an admission
of what the peer runs: D-424c.8 is unchanged, and the pin says only which TLS key
answers at this address.

### Two peers of one service are two realms

```revl
composition Tenants {
  use "services.rvl"

  remote @billing_a provides billing: Billing
    in realm("tenant_a") at host("a.billing.internal:8443")
  remote @billing_b provides billing: Billing
    in realm("tenant_b") at host("b.billing.internal:8443")
}
```

Two rows, two `(key, realm)` addresses, no collision and no new rule — the same
mechanism a per-tenant local store already uses. Two peers in the SAME realm
collide with the ordinary row-level G2 refusal naming both rows.

### The peer address

`at host("...")` takes a bare authority: `host` or `host:port`. A URL is
refused, and an address carrying userinfo is refused outright:

```text
the peer address of remote row `@a` carries userinfo
```

The reach token (`net.billing_internal`) is folded from the HOST alone, never
the port and never userinfo, so two credentials against two hosts cannot
collapse onto one token and a credential can never become part of a capability
spelling. Refusing the address is the fail-closed reading: accepting it and
quietly dropping the credential would leave a live secret written in a
composition document, which is a worse place for it than a URL.

An address is a static string literal. It is exactly the class of value roadmap
item 350 binds through a `boot` component, and when 350 lands a peer address
should arrive that way rather than through a second mechanism.

### What it projects, and what it refuses

The wire is the canonical one, not a second encoding: the request envelope is
`{"key", "method", "args"}` and the reply `{"ok", "value" | "error"}`, which is
the placement bridge's own envelope carried over HTTPS.

Two limits, both refusals rather than approximations:

- **The JSON-transparent subset only.** Scalars, and `Opt`/`List` of them. A
  record or an ADT needs the tagged half of the canonical encoding
  (`{"$kind", "$value"}`), which lives in the bridge and is not reachable from a
  generated host body. `revl export client` (slice C1, buildable today over the
  same encoding) builds that projection, and a remote row will use it rather
  than grow a second copy. A method it cannot project is refused naming the
  method and the type.
- **The `py` tier only.** An `emission` method emits a SYNCHRONOUS function on
  the TypeScript tier, and a network round trip is not synchronous, so a
  `fetch`-based body would be `await` inside a non-`async` function. The ts
  projection waits on the async crossing rather than shipping a body that does
  not typecheck.

### The transport (`through`)

`through <wire>` names the transport a row crosses (D-424c.1's sketch writes
`through billing_wire`). The synthesizer speaks the canonical envelope above
(selected by OMITTING `through`) and one NAMED wire, `through a2a` (roadmap item
439). Any OTHER named transport is refused naming the transport and the row:

```text
remote row `@billing` names transport `grpc` with `through`, but the
synthesizer binds no transport by that name
```

This is the same honesty the version, redirect and modality checks keep, on the
transport axis: a named wire the generated body would not actually speak must
not ship as the default one wearing its label. `through a2a` is honoured because
the body genuinely speaks it; `through grpc`, say, is refused because gRPC is a
binary HTTP/2 transport, not the JSON POST this synthesizer emits.

#### `through a2a`: A2A 1.0.0's `message/send`

`through a2a` MAPS the canonical seam envelope onto A2A 1.0.0's `message/send`
at the boundary (`docs/design/439-a2a-transport-binding.md`): the one `Str`
argument becomes the message's single text `Part`, the method name rides as the
`revl.skill` metadata reference, and the reply text is read from a TERMINAL
`Task`/`Message`. It binds the text-in / text-out subset — a method of shape
`emission fn op(message: Str) -> Str` (or `-> Result[Str, Str]` under
`on_failure(result)`) — and only the crossing where the task reaches a terminal
state in one round trip. A non-terminal reply faults; item 439's load-bearing
question (does an A2A Task map to one emission, to a stream (item 130), or to a
session (item 250)?) is left open, neither answered nor pre-empted. The peer is
a CLAIM, not a checked composition: every A2A provider is item 329's
untrusted-author case by construction, and the version is claimed exactly as
"A2A 1.0.0", never bare "A2A". This is the same subset `revl import a2a` binds,
from the other entry point onto the protocol.

##### What the boundary does with a reply

Because the peer is a claim, a reply is not a verdict until it is established to
be an answer to THIS crossing. Every crossing carries one correlation identity, a
fresh value that is both the JSON-RPC 2.0 envelope `id` and the
`revl.correlation` member of the A2A message metadata, so the identity the peer
logs is the identity the reply is checked against. The generated body reads
nothing out of a reply until three gates pass: the reply is a JSON object, it
claims JSON-RPC `2.0`, and its `id` is exactly the one that was sent. A reply
that fails any of them is the crossing's ordinary failure, which means a
withdrawal by default and an `Err` under `on_failure(result)`. None of this asks
anything of a compliant peer: JSON-RPC 2.0 already requires the response `id` to
equal the request's, and the metadata member is additive.

`through a2a_rest` carries the identity one-way, for the peer's log and yours: a
REST reply is the bare `Task`/`Message` and echoes no envelope, so there is
nothing for a client to check and none is pretended. The shape gate stays.

Under `long_running`, `_poll`, `_reply` and `_cancel` name a task they already
hold, so a reply that describes a DIFFERENT task is refused as well. A
`tasks/cancel` acknowledgement that names no task at all is still honoured,
because that op is best-effort (item 247).

Peer-authored text that the boundary DOES render into your own failure text (a
JSON-RPC `error.code`, a task `state`, a reply `kind`) is scrubbed of this call's
own argument values first, by exact match, the way a placement seam's failure
channel scrubs them (item 421 F5). A peer that reflects what you sent does not
get to put it back on your error channel or on the operator console. The
sentence and the shape of the failure survive; only your bytes are gone.

### Values are not tainted yet

Item 424 D-424c.9 requires every value a remote provider returns to be
`Untrusted[T]`, and that is slice C3, not this one. Until it lands, a value that
crossed this boundary is indistinguishable at a call site from a local one —
which is exactly the hole D-424c.9 exists to close. The generated header says so
in the artifact itself.

### The one thing `remote` costs the lexer: nothing

`remote`, `at`, `host`, `pinned`, `through`, `on_failure` and `redirect` are
CONTEXTUAL keywords,
recognised only in this one position inside a `composition` block. The lexer's
`KEYWORDS` set is untouched, so the self-host lexer needs no sync and a program
using any of those words as a provision key, a require alias or a config field
keeps working. `in` and `realm` are reused verbatim from `isolate`. Promoting
`remote` to a real keyword would break those programs, force a matching edit in
the self-host lexer, and put a second copy of the reserved-word set on every
backend that re-derives it — for no gain, since the parse position is
unambiguous.

## `slo`: the rollout contract

`slo { ... }` declares the service-level objectives the rollout has to hold, and
what a live breach of each one does. It is roadmap item 473's contract; the
design notes are [design/473-slo-rollout-gate.md](design/473-slo-rollout-gate.md)
(the compile-time gate) and
[design/473-slo-contracts.md](design/473-slo-contracts.md) (the contract end to
end).

```revl
composition Shop {
  use "services.rvl"

  slo {
    p95_latency: 250ms over 5m min 200 on breach pause,
    success_rate: 99.5 over 1h min 100 of activations
  }

  row @checkout from "consumer.rvl" provides checkout
}
```

`over`, `min` and `of` are optional and per datum, and they are what makes a
verdict falsifiable: a target with no window is breached by one slow call in a
year and held by none. `over` is the window the verdict is taken over, `min` the
smallest sample that may produce one (below it the verdict is `insufficient`,
never `holding`), and `of` names the population a rate is a rate of. Only a rate
takes `of`, because a percentile's population is fixed by the measurement that
produces it. The denominator registry is closed: `activations` is measured (the
lifecycles the trace closed, and the transition each withdraw settled into), and
`crossings` is counted without an outcome to divide by it, so a rate over it
reads `unmeasurable` naming the missing numerator rather than silently using the
population that does have one.

The window ends at the last observation in the population, not at a wall clock:
`ts` is a monotonic reading and is meaningful only as a difference between
records of the same run. A population whose records carry no timestamp cannot be
windowed at all, and a declared window over one reads `insufficient` naming the
record that would have to be stamped. The run's own `model-decision` WAL records
are exactly that population today.

`on breach <response>` is optional and per datum. The response registry is
closed, like the datum registry, because a response nothing implements is a
promise the runtime cannot keep: `divert "<source>.rvl"` swaps the breaching
component's provider for the named fallback and re-admits it through the
ordinary gate, `pause` stops dispatching new crossings and leaves everything
registered still owed, and `halt` is the item-443 E-Stop with its stranding.
The escalation order is by residue cost. A datum that declares no response is
answered by `pause`, the bounded-residue floor — a breach that changed nothing
would not be a contract, and the vocabulary has no "ignore" to ask for one.

The observed half runs in two places. A LIVE session measures its own
generation: it binds the contract off this document at load, records the causal
trace because a contract was declared, and at every generation boundary (a swap,
an apply, the teardown) it measures, takes the declared response and files a
signed `revl.slo-receipt` on that generation's own history entry, which
`history_document()` exports. A breach that pauses genuinely stops the session:
a new call is refused, distinctly from an E-Stop, because the instance is alive
and nothing is stranded. `revl slo` is the same contract run over a RECORDED
trace after the fact, and it also verifies a receipt and gates the next rollout
on it. See [commands-reference.md](commands-reference.md#revl-slo).

The percentile is over the run's own completions when it wrote a WAL: item 250's
`model-decision` record is written at the crossing, one per model completion, so
it is a per-call population rather than the crossings a step-back walk visited.
Which population a verdict was over is named on the verdict and inside the signed
receipt, because the two are different claims.

The datum set is closed, and each datum fixes its own unit:

| datum | unit | gated against |
|---|---|---|
| `p95_latency` | duration | every declared `emission[..(time=..)]` ceiling in the composition |
| `success_rate` | percent, may be fractional | nothing yet |
| `recovery_time` | duration | nothing yet |
| `approval_wait` | duration | nothing yet |
| `max_pending_tasks` | count | every declared `emission[..(calls=..)]` ceiling in the composition |

`max_pending_tasks: 100` is a count and `p95_latency: 250ms` is a duration: a
duration datum given a count unit is refused rather than guessed at. A bare
number is seconds, like every other duration in the language.

**A rollout that cannot meet its own contract is refused at compile time.** For
each gated datum EVERY declared ceiling of that kind is the promise a provider
already made, so an SLO STRICTER than any one of them is a `G4` refusal naming
the datum, the target, the ceiling and the line. The comparison is `target >=
every ceiling`, so the ceiling that BINDS is the LARGEST one: that is the value
the target has to reach, and that is the one the message names (with the count
of ceilings compared, and the tightest named too, when the composition declares
more than one). With `emission[net(time="2s")]` and `emission[db(time="30s")]`
both declared, a `p95_latency: 2s` target is refused against `time=30000`, not
against `2000`: 30s is the value the target must reach. An SLO exactly AT the
binding ceiling resolves: the provider already agreed to that bound.

The scope is deliberately WIDER than the routes this composition crosses. A
ceiling is read from every file the composition names, including a `use`d file
whose components no row ever names and a route no row ever crosses, because a
declared `emission[...]` ceiling is a promise about that backing parameter
wherever it is written, and this is a rollout gate: the cost of the wide scope
is an over-refusal whose message explains itself, while the cost of the narrow
one is admitting a rollout that breaches a declared ceiling. Narrowing the
scope to the crossed set would make this gate admit compositions it refuses
today, so it is deliberately not done; the design note records the same
decision under "The conservative scope".

```text
shop.rvl:4: composition Shop promises `p95_latency: 250` but its own `net` declaration caps `time=2000`
  `services.rvl` declares an emission ceiling of 2000 on the `net` route, so the
  composition has already predicted a crossing that breaches this objective: a
  rollout carrying it would be refused on arrival (item 473). Raise the
  `p95_latency` target to at least 2000, or lower the declared `time` ceiling
```

The gate runs on the base composition and on a `fold`, so a layer cannot widen
an SLO past the ceilings underneath it. It is inert unless a composition
declares `slo`, so a program that writes none is unchanged in behaviour and in
its IR. The three datums with no source in the tree are parsed, carried and
printed, and not gated: nothing declares a value to compare them against, and
the observed half of the item (a live breach diverting to a fallback provider,
pausing or latching an e-stop) is a runtime design of its own.

## What lands in the IR

`revl composition --admit` (and `revl.composition.compile_composition`) put the
row table on the IR document as `rows`, and on the manifest as `manifest.rows`.
Every path in it is relative to the project root and no absolute path appears, so
two machines resolving the same composition produce a byte-identical table.

```json
{
  "composition": "Demo",
  "origin": ".",
  "source": "base.rvl",
  "rows": [
    {
      "label": "db",
      "origin": ".",
      "qualified": ".::@db",
      "source": "db.rvl",
      "component": "PgDatabase",
      "claims": [{"key": "db"}],
      "requires": [],
      "config": {"url": "postgres://primary:5432/app", "pool_size": 8}
    }
  ]
}
```

A `remote` row carries the admission facts the wiring deliberately does not:

```json
{
  "label": "billing",
  "qualified": ".::@billing",
  "source": ".revl/synthesized/_project/billing.remote.rvl",
  "component": "RemoteBillingProvider",
  "claims": [{"key": "billing"}],
  "requires": [],
  "remote": {
    "peer": "billing.internal:8443",
    "service": "Billing",
    "serviceSource": "services.rvl",
    "capability": "net.billing_internal",
    "onFailure": "withdraw",
    "pin": "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90",
    "redirect": "refuse",
    "inverse": null
  }
}
```

`source` names no file on disk. The synthesized provider is handed to the
compiler through the in-memory source map `compile_files` already takes, so
`_link` runs G2, G3 and G4 over it exactly as over a file row — which is why
the synthesizer is no more on the trusted path than the resolver is. The path
is derived from the origin and the label alone, so two machines resolving the
same composition still produce byte-identical rows.

A declared composition is compiled and READ: its rows are already in the IR. The
bootstrap that today compiles a manifest document, emits it to Python, execs it,
calls it, and parses the JSON string it returns becomes "compile, read the
manifest" ([composition-bootstrap.md](composition-bootstrap.md)).

## Interposition: standing in front of a provision edge

A third party that wants to OBSERVE every call across a provision edge (an audit
log, a rate limiter, a tracer) has no declared surface of its own yet. That is
roadmap item 424(b), and its full answer is a `seam` row placed by the
composition, which is not built. Until it lands, one pattern is sanctioned and
one is a trap.

The SANCTIONED pattern is the distinct-key wrapper. A wrapping component requires
the inner provider under a re-keyed name and provides the consumer's key, so
every call runs the wrapper body first:

```revl
service Db { fn execute(q: Str) -> Str }

component Inner provides inner_db: Db {          // re-keyed in its OWN source
  provide inner_db { fn execute(q) = "row" }
}

component Seam requires inner_db: Db provides db: Db {
  provide db {
    fn execute(q) {
      let r = inner_db.execute(q)
      // observe here
      return r
    }
  }
}
```

Its cost is exact, and it is the whole of 424(b)'s complaint that a third party
has no place to stand: `Inner` had to be re-keyed from `db` to `inner_db` IN ITS
OWN SOURCE for the seam to sit in front of it. Inserting the wrapper is a source
edit to a component the seam author does not own, which is a fork by another
name. The seam is otherwise an ordinary row: G2 keeps it the sole provider of
`db`, so every consumer resolves it with no enumeration.

The TRAP is the same-key shape that avoids the re-key. Interposing through a
one-element route (the inner provider writes `isolate db in realm("inner")` and
the seam writes `isolate db in realms("inner")`, requiring `db` in the inner
realm and providing `db` in the parent realm) compiles, admits and passes G4.
Its provide body, which is the whole interception, is then silently discarded by
the reference driver. A component carrying a `routes` entry is realized as a
router rather than plugged as a fiber, so its body never runs; see
[the router note](router.md). `tests/test_424_b1_interposition.py` pins both
halves: the distinct-key wrapper observes each call, and the same-key wrapper's
body does not run.

## What is not here yet

The row table is the object everything else in item 426 needs, and it is
deliberately the whole of this slice.

The FOLD is built and is documented separately in
[composition layers](composition-layers.md): a composition names its `stack` and
`site` layers, and the four operations (`add`, `remove`, `replace`, `configure`)
patch the rows this document defines.

| next | what it adds | what it waits on |
|---|---|---|
| incremental admission | admitting a resolved delta through `admit_into` with a `replacing` withdrawal set, so the cost is one compile of the patched rows | the fold |
| confinement | non-first-party rows compiled under the untrusted-author profile, and the per-root profile split in `compile_files` that makes a mixed-trust delta expressible in one call | roadmap 425 F1's decision |
| the authority panel | crossing tokens re-keyed by row label, a `config:` token carrying a value digest, a fail-closed headline, and a printed blind-spots block | confinement, and roadmap 428 F3 |
| the SLO runtime, in flight | landed: a live `Session` measures its own generation, takes the declared response and files a signed receipt on its own history entry. What is left is the pause as a member of item 460's FIBER state set (a cordis-runtime change), `success_rate` (needs a declared denominator), and `recovery_time` / `approval_wait` (need timestamps on WAL records) | the `over` / `min` / `of` surface, and a durable-format decision |
| distribution | a layer is a truc, the `[trucs]` origin namespace becomes real, the pin becomes mandatory | roadmap 428 F3 |

`open` (which fields a third-party layer may `configure`, §8.6) and `reach` (the
composition-level authority bound, §8.3) are now grammar, landed with the
authority panel (S5). Both name CONFIG FIELDS and are checked against the
component's declared config at resolution — a clause naming a field the
component does not declare is a refusal there, not a silent no-op.

    row @db from "trucs/pg/component.rvl" provides db
      config { url: "postgres://primary:5432/app", pool: 8 }
      open   { url, pool }
      reach  { url: host("primary:5432") }

A `configure` that moves a `reach`-bounded field to a value whose host is
outside the bound is a refusal at resolution ("widen the bound in your site
layer, or refuse the layer"). The host is read with a URL parser
(`urllib.parse.urlsplit`), so an `@` or `:` in a path, query or fragment does
not count as the authority. A value whose host cannot be read (a backslash,
whitespace, an empty host, a port that does not parse, a non-string value) is
refused on a bounded field too: it fails closed rather than passing unchecked. One recorded deviation from §8.3's sketch: the
`reach` clause is keyed by CONFIG FIELD, not by extern name. Resolution is
header-only and cannot trace a value from a field to the extern it feeds
without lowering the body; the operator-facing bound is naturally written on the
field the operator configures. This is the same kind of surface deviation S2
already recorded (`configure … with { … }`, `layer NAME for …`).

`place` is now grammar — a statement about a row, documented under
[`place`](#place-which-process-a-row-runs-on) above. `variant` is still not
grammar, and writing one is a parse error rather than a silently ignored clause
— a clause that parses and does nothing is worse than one that refuses. It
arrives with the slice that gives it meaning.

Activation is unchanged and stays whole-generation for anything but a pure
addition. That is a property of G7, not of effort: a withdrawn component's fiber
must be disposed with its teardown in the correct LIFO position and every
consumer re-resolved, which the partial-link path deliberately refuses.
