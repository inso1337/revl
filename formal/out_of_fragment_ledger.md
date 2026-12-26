# Out-of-fragment ledger

`formal/out_of_fragment_ledger/` holds one record per corpus file the checker
refuses under G5, G6, the G4 host release rule or a witnessed extern with a
site `undo`, and about which the formal model has NO fact. It is empty today:
every file it has ever held has since left it, and the list below records each
departure. Its four buckets are the `out-of-fragment-G5`, `out-of-fragment-G6`,
`out-of-fragment-inverse` and `out-of-fragment-witnessed` checker-alignment
buckets in `formal/harness/diff_corpus.py`.

Some rules have left this ledger:

- The G4 deferred-position rule left it in issue #1742. The model states it as
  `RevL.G4Deferred`, decided as the `DF` row.
- The G4 approval floor left it in issue #1455: `RevL.G4Approval`, decided as
  the `AP` row.
- The G5 bucket emptied in issue #1792, when the exporter began resolving an
  inverse's indirections.
- The G6 bucket emptied in issue #1812, when binding uniqueness became
  `RevL.G6Binding` (the `BU` row).
- The `out-of-fragment-witnessed` bucket emptied in issue #2098, when the
  witnessed-extern site-`undo` rule became `RevL.G4Witnessed` (the `SW` row).
  That bucket also stays, at zero.
- The `out-of-fragment-inverse` bucket emptied in issue #2097, when the G4
  host release rule became `RevL.G4Inverse` (the `INV` row). That bucket also
  stays, at zero.

All four bucket names stay registered, so a new unresolvable `undo` or a new
G6 purity refusal still reds the gate.

`out-of-fragment-witnessed` (issue #1963) held the files the checker refuses
for a witnessed extern called with a site `undo`. It emptied in issue #2098:
the facts the rule reads were already in the export — the `EX` row's
classification column (is the acquisition head a `witnessed` extern?) and the
`I` row's inverse column (does the site spell an `undo`?) — so `RevL.G4Witnessed`
states the rule as the `SW` row, and the two files it held now agree with the
checker. The bucket itself stays registered at zero, so a witnessed site `undo`
the export cannot see still reds the gate rather than passing silently. One
did: a bracket under an `if` arm of a provide method (issue #3339) had no `I`
row of its own, so the refusal of `g4_witnessed_site_undo_in_arm.rvl` was a
`missed-G4`. It was modelled, not filed here: the exporter now gives each
bracket under an `if`/`else` arm its own row, and the same `SW` rule decides it.

## Why it is a ratchet

Each bucket records an absence, so none of them can disagree with anything, and
none could fail the gate on its own (issue #1169). This ledger is what makes
them fire: MEMBERSHIP is checkable even when the contents are not.

- A file that joins a bucket without a record here is a gate failure.
- A record whose file is no longer in its bucket is also a gate failure, and
  the record must be DELETED.

So the ledger only shrinks, and it is empty today: no name is left, so no hole
is outstanding. A name that joins it again is a hole someone owes the model a
row for.

## Format (issue #1768)

One file per record: `formal/out_of_fragment_ledger/<bucket>/<file>.json`,
holding `["bucket", "file"]` and a newline. The shipped ledger is empty today,
so there is no live record to point at: the worked example below is the
format's definition rather than a path to go and read. A file
`examples/rejections/g4_undo_not_release.rvl` in `out-of-fragment-inverse`
would be filed at

```
formal/out_of_fragment_ledger/out-of-fragment-inverse/examples/rejections/g4_undo_not_release.rvl.json
```

The path mirrors the name. A name with a character outside `[A-Za-z0-9_.+-]` in
a segment, an empty, `.` or `..` segment, or a first segment of `_escaped` is
filed at `<bucket>/_escaped/<name>.json` instead, with every byte outside
`[A-Za-z0-9_.-]` (including `/`) written as uppercase `%XX`. This is the census
cases' rule (`docs/census-artifact/cases/README.md`).

The ratchet refuses a malformed record, a bucket it does not hold, a record
filed at another record's path, a record whose bytes are not the canonical ones,
and any other file in the directory. No directory is the empty ledger; deleting
it while a bucket has members fails the gate.

It records NAMES only, never counts, totals or line numbers, so it is identical
under CI's python 3.11 and a 3.14 developer venv.

It used to be one JSON object of lists, then one record per line. In both, two
pull requests that each added a name in the same gap, or next to names the
other removed, conflicted. A file per record merges: two pull requests conflict
here only if both change the same name.

## Reading it

```
python3 formal/harness/diff_corpus.py --show-ledger
```

prints `bucket file` per record, sorted, or `the out-of-fragment ledger is
empty` when there are none. It reads the directory and runs nothing.
`formal/STATUS.md` points here rather than listing the names.

## Regenerating

```
python3 formal/harness/diff_corpus.py --write-ledger
```

Read the diff afterwards: a new file is a new hole, not a formality.
`--write-status` deliberately does not touch the ledger.

After merging main into a branch that predates this layout, take main's side of
the old `formal/out_of_fragment_ledger.json` (`python3 tools/regen_generated.py`
does), and if the formal check then names entries this branch owes, run
`--write-ledger`.
