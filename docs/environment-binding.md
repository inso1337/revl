# The environment contract: what the host must inject

Some of what a composition needs is known before the composition exists. The
port it listens on, the auth token that gates it, the directory it keeps its
data in, which model provider it boots against: the host has to know all four
to stand the composition up, and it reads them from CLI flags, environment
variables and credential stores, outside revl, by construction. That floor is
real and it is not going away; `composition-bootstrap.md` explains why.

What was missing was a place to *write it down*.

Before item 350 those values arrived through `revl run --config`, an
undeclared, host-authored map keyed by component name. It could set any field
of any component. Nothing in the source said which values were environment,
nothing in the IR distinguished them from author-written configuration, and
nothing in `revl audit` showed them at all. The boundary existed; it was just
invisible.

A **`boot` component** is where you write it down.

```revl
service Env {
  fn data_root() -> Str
  fn port() -> Int
}

boot component HarnessBoot provides env: Env {
  config {
    data_dir: Str under "./.harness-data",
    port: Int = 8099,
    model: Str in ["mock", "real", "engine"] = "mock",
    auth_token: Secret[Str],
  }

  provide env {
    fn data_root() = config.data_dir
    fn port()      = config.port
  }
}
```

That `config {}` block is the **environment contract**: the exhaustive, typed
list of what the host must inject before anything can load. The host supplies
it with `revl run --env FILE`, a flat `name = value` table:

```toml
data_dir = "./.harness-data/live"
model    = "real"
port     = 9000
```

`boot` is a contextual keyword. It heads a declaration only immediately before
`component`, so a program that already uses `boot` as an ordinary name is
unaffected, and the lexer's keyword table (and with it the generated
`revl-gate` crate's frontier table) is untouched.

## Five rules make the contract closed

All five are enforced at admission, before any runtime is imported. That is the
same discipline the required-config preflight follows, so the diagnostic works on an
interpreter with no cordis installed at all.

1. **One door.** With a boot component declared, a `--config` table naming it is
   refused. Its values arrive only through `--env`. A reviewer reading the host
   invocation can see which values claimed to be environment.
2. **No silent arrival.** An `--env` key the contract does not declare is
   refused, not carried through and not quietly dropped. A typo in the host's
   env file fails the boot instead of leaving a field at its default.
3. **No missing value.** A required (non-defaulted) contract field with no
   injected value refuses the boot, naming the field and the `--env` door.
4. **Bounds.** A value outside a field's declared bound is refused, naming the
   field and the bound, never the value.
5. **Declared sources.** A field may name the process environment variable it
   is read from (`from env "NAME"`, see below). Only the declared names are
   read; the field keeps its type, bound and default, and arrives through that
   door alone.

## Declared sources

A service started by a process supervisor usually gets its settings as
environment variables. A field can say so, after its type, bound and default:

```revl
service Env { fn port() -> Int }

boot component CloudBoot provides env: Env {
  config {
    smtp_port: Int in [1..65535] = 587 from env "CLOUD_SMTP_PORT",
    data_dir:  Str under "/var/lib/revl-sp" from env "CLOUD_DATA_DIR",
    audience:  Str not under "revl-sp-admin" from env "CLOUD_AUDIENCE",
    signing:   Secret[Str] from env "CLOUD_SIGNING_KEY",
    mode:      Str in ["mock", "real"] = "mock",
  }
  provide env { fn port() = config.smtp_port }
}
```

`revl run` and `revl serve` read each declared variable before any runtime is
imported, as text. A `Str` field takes the text as it is; `Int`, `Float` and
`Bool` fields parse it (`"587"`, `"1.5"`, `"true"`). A field of any other type
cannot be read from a variable and is refused. Then:

- an unset variable leaves the field at its default; unset with no default
  refuses the boot, naming the field and the variable (rule 3);
- text that does not parse as the field's type is refused, naming the field and
  the variable, never the text;
- the value read is held to the field's bound exactly as a file value is;
- a `Secret[T]` field read this way is marked secret exactly as from the file.

**One door per field.** A field declared `from env` may not also appear in the
`--env` file: the refusal names both doors. `REVL_SECRET_<NAME>` is not a door
into a config field: it seats only a `secret NAME for cap` binding, so a
`Secret` field and a declared secret of the same name are filled independently.
A precedence ("the file for defaults, variables for overrides") was
considered and not taken: a reviewer reading the host invocation should see
exactly one source per field.

`from env` is legal only in a `boot` component, for the reason a bound is. So
is `from arg "--flag"`, a program flag (below). A `Secret[T]` field may never
be `from arg`: a command line is visible to every process of the account, so
that spelling is refused when the file is compiled.

### Program flags

A field declared `from arg "--flag"` takes its value from the program's own
command line: everything after `--` on `revl run` and `revl serve`.

```revl
service Env { fn profile() -> Str }

boot component Launch provides env: Env {
  config {
    profile: Str in ["dev", "prod"] = "dev" from arg "--profile",
    verbose: Bool = false from arg "--verbose",
  }
  provide env { fn profile() = config.profile }
}
```

```
revl run app.rvl -- --profile prod --verbose
revl serve --http app.rvl -- --profile=prod
revl run app.rvl -- --help
```

`--name value` and `--name=value` are accepted, and a bare `--name` for a
`Bool` field means `true` (`--name=false` gives `false`). The text is typed and
bounded exactly as a variable's is, and a flag that is not given leaves its
field at the default; with no default, the boot is refused naming the flag.
Before anything loads, these are refused with code `CONFIG_SOURCE`, naming
flags and positions but never a value:

- a flag the contract does not declare; the sentence names the declared flags;
- a flag given twice, a flag with no value, or a word that is not a flag.

A declared flag name a command line cannot carry (it is `--` then letters,
digits, `_` and `-`, and never `--help` or `-h`), or one flag declared by two
fields, is refused when the file is compiled, at the field's line.

`-- --help` (or `-h`) lists the declared flags with their types, bounds and
defaults, and boots nothing; after a flag that takes a value it is that
value instead (`-- --note -h`). The first `--` after a source file starts the
program's words, so `revl run --plan -- app.rvl` still ends revl's options. A program flag given before `--` (`revl run app.rvl
--profile prod`) is not one of revl's options, so it is refused with a pointer
to `--`. The composition's file list stays the host's: choosing a different
file from a flag is done in the program, by reading the field.

Only the declared names are read: program code has no way to read the process
environment. Host bodies are trusted code and can still read it themselves.

## Negated bounds and ranges

`not` before a bound admits the values the bound would refuse:

- `not under "<prefix>"` refuses a value that starts with the prefix as text, or
  that sits inside it as a path, and admits every other string;
- `not in [lit, ...]` refuses the listed values and admits every other one.

Inside `in [...]` an item may be a closed `Int` range, `lo..hi`, mixed freely
with literals: `in [1..65535]` admits 587 and refuses 70000.

## Rule 4 is the authority rule

Rules 1 to 3 buy visibility. Rule 4 is why the declaration is more than
paperwork.

An environment value is data. Data adds no capability, so injecting one cannot
change the `emission[...]` set a component declares or the capabilities `revl
audit` reports. But where an injected value lands in a *resource-scoped*
position, it is the thing that **spells** the scope:

- a data dir becomes the filesystem path a component actually writes to;
- a provider identity becomes the network destination an emission actually
  posts to.

Both widen what the component really reaches while the declared capability set
stays exactly the same, so nothing in the audit moves. That is the silent
widening, and it is the reason a bare typed declaration would have been a
fail-open surface: writing `data_dir: Str` down and letting the host inject
anything is precisely as wide as the map it replaced.

A bound puts that widening back under admission:

- `under "<prefix>"`: a `Str` path confined to a prefix. A `..` segment is
  refused outright rather than normalized away; an absolute value under a
  relative prefix (or the reverse) is unrelatable and refused; and the
  normalized value must sit at or inside the normalized prefix, so a sibling
  that merely shares the prefix as a *string* (`./.harness-data-evil`) does not
  pass.
- `in [lit, ...]`: an enumerated admissible set, for the "which provider"
  class of value.

A bound is legal only inside a `boot` component's config block. On an ordinary
component it would be grammar nothing enforces, which is the shape this item
exists to remove, so it is refused there with that reason.

Diagnostics name fields, types and bounds freely, since those are author-written
source. They never echo an injected value: a contract field may be a
credential, and a preflight diagnostic is the one place a check like this could
leak one.

## What the audit shows

`revl audit` prints the contract ahead of the components, because it is what
the host must inject before any of them can load:

```
environment contract (boot component HarnessBoot):
  data_dir: Str  (required, under "./.harness-data")
  port: Int  (optional, unbounded)
  model: Str  (optional, in ['mock', 'real', 'engine'])
```

`revl audit --json` carries the same table under `env`, and the drift gate
gains an `env:<name>:<bound>` crossing per field. A field with a declared
source also carries it, in the text table (`from env "CLOUD_SMTP_PORT"`), as a
`source` key in the JSON row, and as a fourth part of its token
(`env:smtp_port:in=1..65535:env=CLOUD_SMTP_PORT`), so the set of variables a
composition reads is part of the published contract and adding or moving a
source moves a token. A field with no source keeps the three-part token. A
negated bound's token starts with `not-` (`not-under=revl-sp-admin`). Three distinct authority
changes therefore all land as a token *addition*, which the gate flags as a
widening:

- a new contract field appears;
- a field's bound is removed (`env:data_dir:under=./.harness-data` becomes
  `env:data_dir:*`);
- a bound is loosened, so its fingerprint changes.

Removing a field, or tightening a bound, drops the old token: a narrowing,
always safe. `*` in a token means **unbounded**: the host may inject any value
of the declared type. The audit says so explicitly rather than leaving it
unsaid, so an unbounded field is a visible choice rather than an omission.

The table carries name, type, requiredness, the `Secret[T]` marking, the
author-written bound and the declared source. It never carries a value: values arrive at `revl run
--env` time, after the audit, and never enter the IR.

## The MCP load seam

`revl_load` over the MCP surface has a single config channel, so there is no
`--env`/`--config` split to enforce there: a boot component's entry in the
supplied config map IS the environment injection. Everything that is a property
of the *value* rather than of the channel still holds, checked before any
runtime is touched: an undeclared key, a value of the wrong declared type, and a
value outside its declared bound (negated bounds and ranges included) are each
refused. A declared `from env` source is not read there: there is no process
environment to read at `revl_load`, so the caller supplies every value. Without that, the MCP surface
would be a way to inject past the bounds the CLI enforces, which is the silent
widening this contract exists to remove. The refusal travels back over the wire,
so like the CLI's it names the field and the bound and never the value.

## Rules the shape implies

- **At most one boot component per composition.** Two contracts cannot both be
  the exhaustive list of what the host must inject, and an admission check
  against "the" contract would silently check only one of them. Refused at
  link, which sees ambient components too, so a swap that would introduce a
  second one is caught before the generation is admitted.
- **A boot component cannot be spawned.** A spawn's config comes from an
  author-written `with { … }` that no admission check bounds, so spawned
  instances would carry the contract's fields without its bounds. Move the
  spawnable work into an ordinary component.
- **Everything is conditional.** A composition that declares no boot component
  is byte-identical through parse, IR, manifest, audit and every emitted tier.
  `--env` against such a composition is refused rather than ignored.
- **A `Secret[T]` contract field is an inbound channel only.** The marking
  mints the `confidential` origin (item 256 §7a), so the field reads normally
  inside the component and is refused where it would leave: a log, an ordinary
  serialization, a model prompt, and the return of a `provide` method. That
  last one is why the contract above declares `auth_token` and never hands it
  back through `env`. A provide-method return is marshalled by value across the
  service / MCP bridge and the placement seam, to a caller that declared `->
  Str` and so never declared a `Secret[T]` receiver. Hand the credential to the
  component's own host binding instead, or downgrade it at a declared
  `endorse[confidential](…, reason = "…")` slot.

## What this does not close

Stated plainly, because a security surface with an unstated edge is worse than
one with a documented edge.

**The host can still bypass the contract.** Nothing stops a host from taking an
environment-read value and injecting it through a *non-boot* component's
`--config` table. revl cannot close that from the inside: the host compiles the
composition and plugs it, so it is trusted that far by construction. That is the
same floor `composition-bootstrap.md` documents for the manifest bootstrap. What
the boot component removes is the *silence*. The declared arrival point is in
source, typed, bounded, audited and diffed, and a host that routes around it is
doing something a reviewer can see it doing.

**`under` is lexical, not resolved.** The preflight runs before any runtime and
does not consult the filesystem, so it normalizes the spelling rather than
resolving it. A symlink *inside* the prefix still points wherever it points.
Confining that needs an enforcer holding the filesystem at run time, which is
roadmap item 411's sandbox lane (its container runtime is a trusted enforcer for
exactly this reason), not a check in the frontend.

**An unbounded field is unbounded.** Rule 4 is opt-in per field. A contract
that declares no bounds is exactly as wide as the host-written map it replaced;
it is just visible now, and the drift gate will flag the moment a bound goes
away.

## See also

- [composition-bootstrap.md](composition-bootstrap.md): why the first compile of
  any session is unavoidably host code, the floor this sits on
- [syntax-2.0.md](syntax-2.0.md) §6.2: the grammar
- [audit-diff.md](audit-diff.md): the `env:` crossing token
- [capabilities.md](capabilities.md): what a component declares it can reach,
  which an environment value never changes and always spells
