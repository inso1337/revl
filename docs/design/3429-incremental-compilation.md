# Incremental compilation: what can be kept per file (issue #3429)

Status: design, with slice 1 (parse units) built. The slices after it
are not built; section 5 names the change they need first.

## 1. The question

`compile_files` reads, parses, checks, lowers and links the whole
composition on every call. The owner asked whether revl can, like C with
`.o` files, rebuild only what changed. This note classifies every phase
by what its result depends on, gives the key under which a kept result
may be reused, and argues why a stale entry cannot be used.

Measured shares on the revl-harness composition (41 roots, 584 loads, 91
parses, revl at cf33394e83d2, under a profiler): loading and parsing
18 %, `check_and_lower` 68 %, link, ownership annotation and the other
whole-program steps 14 %.

## 2. Phases by dependency

### 2.1 A function of one file's text

- Lexing and parsing (`Parser(text, path).parse()`). Its result depends
  on the text, the absolute path it is parsed as, the path relative to the
  invocation directory (provenance), and the compiler. Nothing else.

`record_provenance` is not in this class: `decl_files` is keyed by
`id(decl)`, an identity only the process holding the objects can record.
It is re-run on every decoded unit.

### 2.2 Needs the interfaces of the files a file imports, or the disk

- `use` resolution: the importer's directory, `REVL_IMPORT_PATH`, the
  stdlib location and the files present on disk (`stdlib_shadow`).
- Body-file, `ref` and `asset` resolution: the text of other files.
- The loader's per-module tables (`services`, `public_fns`,
  `named_aliases`, `pure_dependencies`): the module's own parse plus the
  modules its `use`s resolve to.
- Realm placeholder binding: the root's admission profile.

### 2.3 Whole program

- `_canonicalize_identical_module_copies` and the merge into one
  `Program`.
- `_module_private_spellings` and `_apply_module_privacy`: a name that
  clashes is renamed `<name>__m<idx>`, where `idx` is the module's
  position in the `included` list. A module's rewritten form therefore
  depends on which other modules are included and in what order, not
  only on what it imports.
- `fn_scopes` / `fn_alias_scopes`: identity-keyed, built over the merged
  set.
- `check_declared_type_arity` and `check_and_lower`, which take the one
  merged `Program`. Inside it, the parts that make it whole-program:
  alias resolution and the signature and case tables over every
  declaration; the emission fixed point (`_emitting_capabilities`) and the
  async colouring fixed point (`_async_callables`), both transitive over
  the call graph across modules; colour-polymorphic monomorphization,
  whose `sync_monomorphs` and `extern_colour_instances` registries are
  filled by call sites in any module and read after the component loop;
  the spawn registry shared by every component; the taint model, model
  roles, routes and councils; `_refuse_callable_shadowing`.
- Per-root admission enforcement, the link (G2/G3), `annotate_ir`.

## 3. Slice 1: parse units (built)

`compile_files(..., cache_dir=d)` keeps each file's parse in `d`
(`src/revl/unit_cache.py`). Key: entry format, a digest of every `.py`
file of the revl package plus the revl and Python versions, the absolute
path, the provenance path, and the sha256 of the text. The entry name is
the digest of the key and the entry repeats the key, which must compare
equal on read.

Why a stale entry cannot be used: the parse reads nothing but the four
key inputs, so an entry found under an equal key holds the parse this
compiler would build. A changed compiler changes the package digest. A
bytecode-only install (no sources to digest) reads and writes nothing.

The format is JSON naming parser dataclasses from a fixed table. Loading
imports, evaluates and unpickles nothing. An entry that is unreadable,
truncated, too large, a symlink, under another key or naming another
class is a miss and the unit is rebuilt. Everything after the parse runs
on the decoded program as it does on a fresh one, so the document and
every refusal are the cold ones; `tests/test_compiled_units_3429.py`
holds this over the examples, the stdlib and the fixtures.

An edit rebuilds that file's parse unit only: a parse reads no
interface, so there are no interface readers to invalidate at this
layer.

Ceiling: this slice saves at most the parse share, about a fifth of a
compile.

## 4. A kept checked-and-lowered unit: its key

For a module M, a lowered unit would be keyed on: the compiler digest;
M's text digest and paths; the profile M compiles under (digest of its
fields); for each `use` of M, the resolved real path and the digest of
the interface read through it; and M's stable module identity used for
renames.

The interface of a module N is everything another module's checking
reads from N: its `pub` fn and extern signatures, `pub` types (with the
types they reach), services, capability, retention and model
declarations, and N's exported summaries of the fixed points (which of
its `pub` fns emit which capabilities, which are async, which are
colour-polymorphic). An edit to N's private bodies that leaves that
digest unchanged leaves M's unit valid; an edit that changes it
invalidates M and, through M's own interface digest, only the readers
whose input changed.

Staleness argument: the unit is a function of its key provided lowering
of M reads nothing from other modules except through the interface
digest. Section 5 is why that does not hold today.

## 5. Why the next slice is not a local change

Today M's lowered form is not a function of M plus its imports' interfaces:

1. The privacy rename index `__m<idx>` depends on the whole included set.
   It would have to be derived from a stable module identity, which
   changes emitted names in documents compiled today.
2. The emission and async fixed points, colour monomorphization and the
   spawn registry are computed once over the merged program. They would
   have to become per-module summaries exported as interface, with
   `check_and_lower` composing kept summaries instead of walking every
   body.
3. `check_and_lower` and the merge in `compile_files` would have to
   accept per-module units, with taint, admission, link and `annotate_ir`
   either rerun over the kept units or shown to read only interfaces.

That is a change of the contract between `compile_files` and
`lower.check_and_lower` and of the privacy pass, coordinated across the
compiler, the lowerer and the self-host ports that mirror them. It needs
an owner's decision before it is started.

## 6. Figures

Measured 2026-12-26 on this repository's own composition
`selfhost/checker.rvl` plus its import closure (6 units), CPython 3.14.7,
`time.process_time` CPU seconds, single runs on a shared machine (wall
times inflated; CPU is the metric, as in audit #4357). The revl-harness
composition the issue names is not in this repository, so these are a
labeled proxy, not the issue's own figures. Today's baseline is one cold
no-cache compile (1.393 s): a no-cache compile does the same work whatever
changed, so that number is today's cost for every case. Single-run noise
is about 0.1 s. "Leaf" and "most-named" are counted as name mentions
within this closure's texts.

| case | today (no cache) | with `cache_dir` | units rebuilt |
|---|---|---|---|
| nothing changed (warm) | 1.393 s | 1.289 s | 0 of 6, all reused |
| one leaf file edited (`parser.rvl`) | 1.393 s | 1.459 s | 1 of 6 |
| most-named file edited (`checker.rvl`) | 1.393 s | 1.388 s | 1 of 6 |

The compiled document is byte-identical cold, building and warm
(`json.dumps` equality checked on all three). The warm compile saves only
the parse share of this small closure (about 7 %); both edited cases save
nothing, because everything after the parse re-runs over the whole merged
program. At the parse layer an edit invalidates only the edited file's
unit - there are no interface readers to invalidate yet, which is exactly
the gap PERF-26 names. From the measured shares the bound for slice 1 is
the same in all three cases: at most the parse share (about 18 % on the
harness composition) of today's compile is saved, less the parse of the
edited file.

Separately verified here: `parse_text` of `selfhost/lower.rvl` (42,469
lines) alone costs 1.545 s CPU; audit #4357 measured 1.782 s for the same
parse. That parse is the only artifact the opt-in cache stores.

## 7. Audit addendum (2026-12-26) and the decision it needs

Audit finding PERF-26 (high) in #4356, dynamically confirmed in #4357,
is tracked on this issue: the disk unit cache stores only the parse, so a
one-component change re-runs every whole-program analysis over the whole
composition. #4357's profile of one `compile_files` of
`selfhost/lower.rvl`: `check_and_lower` 73 % of the compile, `_calls_in`
3.3 M calls / 12.8 s cumulative and `_emitting_capabilities` 4 calls /
7.6 s (PERF-24, tracked in #4276), `parse_text` 18 % including roots
parsed 6x in one compile (PERF-08).

The audit's proposed remedy - per-module check/lower results keyed by
content + dependency hashes - holds only if each module's kept result is
a function of its own content plus the interfaces it reads. Sections 2
and 5 show it is not today, so the remedy requires the restructure named
there: per-module units exporting interface summaries (signatures,
emitting capabilities, async colour) that `check_and_lower` composes,
mirrored in the self-host ports. Two keyings were weighed:

- Conservative key (whole-program table digests inside every unit's
  key): keeps today's architecture and byte-identical output, but any
  interface edit anywhere invalidates every module, failing this issue's
  acceptance criterion that an edit invalidates only the file and its
  interface readers.
- Precise key (own content + the exported summaries of the import
  closure + the privacy-rename facts, namely the module's index in the
  included set and the clashing-name sets): meets the acceptance
  criterion and can keep output byte-identical - the position-based
  `__m<idx>` suffix stays and the key carries what determines it - but
  needs the restructure.

Related open work deliberately not taken on here: #4209 (deeply nested
units are never reused on Python 3.11, the entry being encoded and
decoded outside `recursion_headroom`) and #4276 (the call graph is
re-extracted and re-solved 6-9x per compile). Both are separate issues
with their own scope.

The owner was asked to decide before the restructure starts: approve the
precise-key restructure of `check_and_lower` into per-module units as the
next slice of #3429, or keep the cache at the parse layer. Section 8 records
the answer that came back and why the restructure has not been started.

## 8. Answer recorded 2026-12-26, and why the restructure is not started

The console question of section 7 was answered "Approve the precise-key
restructure". The answer text states it was produced automatically by the
profile's answer setting, which chose the worker's recommended option; no
human deliberation is recorded with it.

The restructure has not been started, for two reasons. First, an answer
generated by choosing the worker's own recommendation cannot authorize the
work that recommendation proposes; the decision needs a human who has weighed
the tradeoffs. Second, regardless of approval, the restructure is a
coordinated redesign across `src/revl/compiler.py`, `src/revl/lower.py` and
the self-host ports (for example `selfhost/unit_cache.rvl`) that changes
module responsibilities - the merge in `compile_files`, the contract of
`check_and_lower`, and the privacy-pass rename scheme all move together. That
is beyond what this ticket (a design, a first opt-in slice, figures) can
carry as one focused change, so it needs its own scoped effort: an issue, a
named first slice and an owner.

The follow-up question - how the redesign is carried, or whether this ticket
closes with the parse-layer cache and this note - was answered "Scope the
redesign as its own effort". That answer also states it was produced
automatically by the profile's answer setting, which chose the worker's
recommended option. Acting on it starts no code: the redesign stays out of
this ticket, and this ticket's record is this note together with the
parse-layer cache already on main (`src/revl/unit_cache.py`,
`tests/test_compiled_units_3429.py`). What remains is a human action this
worker cannot perform - its GitHub writes go through the harness only: open
the redesign's own tracking issue with a named owner and a named first
slice; sections 4 and 5 above are the starting point.
