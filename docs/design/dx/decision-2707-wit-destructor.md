# Decision: how `revl import wit` classifies a resource destructor (#2707 slice 0)

Verified against this worktree at bb5be78cf with a read-only extract of
`src/`, `stdlib/` and `tests/fixtures/wit/`; every "compiles" and "refused"
below was run, not inferred. Runs used `--backend py` unless stated; the
importer's default is `wasm` (`src/revl/import_wit.py:1043`).

## The question

`revl import wit` turns a WIT `resource` into `extern acquire fn r_new(...) -> R
undo r_drop(result)` plus a declared `r_drop` (`src/revl/import_wit.py:885-916`).
The destructor is emitted as `extern emission fn r_drop(self: R)` (`:914`),
following the importer's rule that every imported operation is `emission`
unless a human asserts otherwise (`:17-34`). A component that acquires the
resource, `let ctx = effect r_new(...) undo r_drop(ctx)`, is then refused by
G5: a bracket inverse may not be an emission
(`src/revl/lower.py:4060`, `_check_site_inverse_emission`; reproduced on
`tests/fixtures/wit/resource.wit`). So no imported resource can be acquired
today. Should the destructor default to `pure`, stay `emission` behind an
assertion, or be something else?

## What each class promises, and what the destructor is

A WIT destructor frees foreign state: the handle is dead afterwards, a second
call is a double free, and the body runs in the other component. Against the
five classes (`docs/syntax-2.0.md:620-624`):

- `pure`: no observable effect, trusted and audited. False here: the release is
  observable and not idempotent. Concretely, with the destructor `pure`, a plain
  `fn leak(d: Descriptor) -> Unit = descriptor_drop(d)` compiles beside the
  acquiring component (the O1 double-close check, `src/revl/lower.py:13854`, covers
  activation and provide bodies, not plain `fn` bodies). A plain function can
  then drop a live resource with no effect position and no gate. This is
  exactly the hazard `stdlib/fs.rvl:241-262` names when it refuses `pure` for
  its own inverses.
- `emission`: an irreversible crossing on the G8 fold. A release is the
  inverse of an acquisition, not a crossing, and G5 forbids it in the slot. An
  `acquire` whose only inverse can never be used is not an honest default; it
  is dead output.
- `local`: a durable write to local state, callable from a plain `fn`
  (`docs/syntax-2.0.md:777-830`). It compiles as the undo, and the same `leak`
  fn also compiles. It misnames the effect and fences nothing.
- `acquire ... undo settled()`: a host-local effect that is effect-position
  bound. It compiles as the site undo, appears in `revl audit` as
  `descriptor_drop (acquire, wasm)` (`(acquire, py)` under `--backend py`), and
  the `leak` fn is refused with "`acquire` extern `descriptor_drop` cannot be
  called in the body of fn `leak`; its declared `undo` teardown would be
  dropped (G4)". In the activation body two rules close the hand call: a bare
  `effect descriptor_drop(ctx)` is refused by the no-site-undo rule ("effect
  has no site `undo`", `missing_undo_refusal`, `src/revl/parser.py:10287`, G4),
  and `effect descriptor_drop(ctx) undo descriptor_settled()` is refused by O1
  as a double-close (`src/revl/lower.py:13854`). The only place the destructor can run
  is as the acquiring binding's own undo, which is the WIT contract for a
  destructor.

## The options

**A. Keep `emission`, extend the `--pure` marker to the destructor**
(`docs/design/dx/5-examples-and-bench.md`, "Option A"). Sound in the sense that
the importer claims nothing. But the claim the user is asked to make is the
wrong one: `pure` is the class the stdlib rejects for a release, and it opens
the plain-`fn` drop above. It also makes every imported resource unusable
until the author either edits WIT they may not own or remembers a per-resource
flag on every re-import, and the drift test proposed for the example compares
against a fresh import, so the flag becomes part of the example's contract.

**B. Default `pure`** (one word at `:914`). Unblocks everything and matches
the older documentation convention (`docs/syntax-2.0.md:603` `extern pure fn
close(sock)`, `:721` `log_close`, `examples/model_store_sqlite.rvl:116`
`sq_close`, `examples/durable_log.rvl:31`). The review's objection stands
(`5-examples-and-bench.review.md:10-30`): the importer would state "no
observable effect" about code it has not read, and the statement is false for
any real destructor. The plain-`fn` drop compiles.

**C. Default `acquire` with a terminal no-op undo.** The importer emits, with
both bodies following `self.backend` as every other stub does
(`_host_comment`, `src/revl/import_wit.py:805`; markers at `:699`), so by default:

```revl
extern acquire fn descriptor_drop(self: Descriptor) -> Unit undo descriptor_settled()
  = @wasm { ;; drop the WIT resource descriptor here }
extern pure fn descriptor_settled() -> Unit
  = @wasm { ;; nothing to release after a drop }
```

and `= @py { # ... }` under `--backend py`. Both forms compile with an
acquiring component. This is the stdlib's spelling for a release that mutates host state:
`stdlib/socket.rvl:118-123` (`socket_shut`, the declared and the site undo of
`socket_listen`, `:146`), `stdlib/channel.rvl:100-104` (`channel_shut`, `:121`),
and the four `fs.rvl` restores (`:263-333`), with the reasoning written at
`stdlib/fs.rvl:241-262`: `acquire` states the effect honestly, is effect-position
bound so a bare call is refused, and names `settled` because a completed
release discharges nothing further.

## Recommendation: C

Soundness first. The importer's `emission` rule is about *operations*, which a
consumer calls at will. The destructor is not an operation; it is one half of
the bracket the importer already builds without any assertion. The constructor
is emitted `acquire` by default (`:907`), which is already a semantic claim
about foreign code (it acquires, it does not emit). WIT does positively assert
the one thing the bracket needs: dropping an owned handle runs the destructor
exactly once, and that is the resource's release. Classifying the release as
`acquire` claims no more than the constructor's classification already claims,
and strictly less than `pure` would. The emission fold cannot see any usable
inverse (G5), so A does not protect the fold either; it only decides whether
imported resources work. What C adds over B is fencing: the destructor stays
in `revl audit` as host code with an effect and cannot be called anywhere but
the acquiring binding's own undo. The destructor's body remains trusted, not
verified, which is the issue's own constraint and what `docs/wit-bridge.md:164-168`
already says.

What an author meets: the import works without a WIT edit or a flag. A hand
call is refused with a G4 or O1 message that names the fix. The exported WIT
is byte-identical under `pure` and `acquire` (`src/revl/export_wit.py:195` keys the
resource block off the acquire's undo name; diffed, identical).

## What changes if taken

Design, `5-examples-and-bench.md` #2707 section: replace A and B with C as the
decision; drop the `@revl:pure-drop` marker and the `_is_pure` extension; keep
the "alternatives considered" paragraph and add the plain-`fn` drop result as
the reason `pure` and `local` lose. The example WIT carries no marker.

Code, `src/revl/import_wit.py:914`: emit the two externs above; `_settled` takes the
resource's snake name so two imported files compiled together do not collide
(`compile_files` merges top-level names). A resource *method* named `settled`
does not collide: it becomes the service operation `descriptor_settled` and the
extern `wit_filesystem_descriptor_settled`, and a top-level `extern pure fn
descriptor_settled()` compiles beside both with an acquiring component
(verified). The collision class that does exist is the one `{snake}_new` and
`{snake}_drop` already share: a resource `wit-foo` in interface `foo` plus a
free function `settled` (or `new`, `drop`) yields two top-level
`wit_foo_settled`. One duplicate check over the generated top-level extern
names covers all three; it is a pre-existing gap, not new to C. Header note:
"destructor classified `acquire` by the resource mapping, terminal undo
`r_settled`". No change to `_is_pure` or the unused-assertion check at `:972`. `docs/wit-bridge.md:134`
and `docs/import-wit.md:131`: spell the new output. CHANGELOG: every committed
import with a resource sees a two-line diff.

## A test that pins it

`tests/test_import_wit.py:149` currently asserts the `emission` spelling.
Replace it and add:

```python
def test_resource_destructor_is_acquire_with_terminal_undo(tmp_path):
    source = import_wit_file(str(FIXTURES / "resource.wit"))
    assert ("extern acquire fn descriptor_drop(self: Descriptor) -> Unit"
            " undo descriptor_settled()") in source
    assert "extern pure fn descriptor_settled() -> Unit" in source
    app = 'component Painter {\n  let ctx = effect descriptor_new("p") undo descriptor_drop(ctx)\n}\n'
    _compile(source + app, tmp_path)                      # acquirable: G5 passes
    leak = "fn leak(d: Descriptor) -> Unit = descriptor_drop(d)\n"
    with pytest.raises(RevlError, match="cannot be called in the body of fn `leak`"):
        _compile(source + leak + app, tmp_path)           # the fence pure lacks


def test_resource_method_named_settled_does_not_collide(tmp_path):
    wit = ("package example:files@0.1.0;\ninterface filesystem {\n"
           "  resource descriptor { constructor(path: string); settled: func() -> u64; }\n}\n")
    source = import_wit(wit, backend="py")
    assert "extern pure fn descriptor_settled() -> Unit" in source
    assert "extern emission fn wit_filesystem_descriptor_settled(self: Descriptor)" in source
    _compile(source + 'component P {\n  let c = effect descriptor_new("p") undo descriptor_drop(c)\n}\n', tmp_path)
```

The first fails today on its first assertion and on the G5 refusal of `app`.
Add one assertion in `tests/test_export_wit.py` that the exported resource
block is unchanged.

## What would change my mind

- A WIT in the wild whose destructor is an irreversible crossing by design (a
  transaction resource that commits on drop). Then no class fits a bracket and
  the right answer is an explicit opt-out that leaves the resource unacquirable
  with a named reason, not `emission` by default for everyone.
- A decision that `acquire ... undo settled()` is a workaround to retire rather
  than a convention (syntax-2.0.md §6.1.1 describes it as the shape that
  motivated `local` for writes). If a `release` class lands, C migrates to it
  by one word; A and B do not.
- O1 being extended to plain `fn` bodies, which would remove the fencing gap
  that separates C from B. Even then `pure` would still misstate the effect.
