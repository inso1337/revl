# The host-line ratchet

The compiler is being rewritten in revl. Host-language code that stays is the
floor: the tier runtime libraries emitted programs import at run time and the
engines behind stdlib extern bodies. Everything else is debt, and debt only
goes down. The explicit editor-tooling exception below is reported separately
and does not move debt or floor totals.

VS Code loads JavaScript or TypeScript in its extension host, and the official
`vscode-languageclient` package is distributed through npm. The handwritten
extension seam under `editors/vscode/` therefore cannot be written in revl.
Each of its host files must be listed by exact path under `editor` in
`tools/host_floor.json`; the directory itself is not an allowance for future
files. This class may grow without offsetting debt removal, and every addition
remains a reviewed policy exception.

Run the check from the repository root (`tools/pre_merge.sh` runs it too):

    revl test tools/host_ratchet.rvl

It compares HEAD with its merge base against `origin/main`
(`REVL_RATCHET_BASE` names another base, `REVL_RATCHET_HEAD` another head)
and prints one block per class and per changed file: host lines removed and
added, the extern-body delta (with its lines and bytes), and `.rvl` lines. No
total is committed anywhere, so two parallel changes never conflict over a
number and there is nothing to update when lines go down. Put "Host lines
removed" and ".rvl lines added" from that block in the PR description.

## What is a host file

A tracked file with one of the `host_suffixes` in `tools/host_floor.json`
(Python, TypeScript and JavaScript in all their module flavours, Go, Rust,
Java, shell and a few more), or any file whose first line is a `#!`,
whatever its extension. A host path may not be a symbolic link.

## Classes

`tools/host_floor.json` holds globs only. A host file takes the first class
that matches, in this order:

| Class | What | Rule |
|---|---|---|
| generated | goldens, emitted scenarios, the gate crate's generated module | not counted |
| vendored | `forks/`, `node_modules/` | not counted |
| editor | exact-path VS Code extension host files | reported; lines may grow under the exception above |
| floor-test | tests of floor code | lines do not rise |
| floor | runtime libraries and extern-body engines | lines plus extern-body lines do not rise, net of debt removed |
| oracle | differential oracles and their tools | may grow; deleted with the reference |
| reference | the Python pipeline with a revl twin | grows only when the same change edits its twin (`twins`) |
| debt | everything else | lines do not rise |

New files and moves:

- A new host file is refused unless it is a generated, editor, floor or oracle
  file listed in `tools/host_floor.json` by its exact path. A glob classes
  files that already exist; it does not admit new ones.
- A rename that keeps a file's class is not a new file. A rename that moves a
  debt file into any other class is refused: debt leaves by being ported.
- A file renamed across classes, or between `.rvl` and a host language, is
  counted as removed from the old side and added in full on the new side.
- Each tier's floor glob names that tier's suffix, so a Python file under the
  go placement runner is debt.
- A rename from a host path to a non-host path (a `.py` to a `.txt`) is
  refused; deleting the file earns the credit instead.
- A binary change to a host file (git cannot count its lines) is refused.
- A new generated host file (a golden, an emitted scenario) must be listed by
  exact path under `generated`, like a new floor or oracle file.
- `hand_written` lists, by exact path, files inside a generated directory that
  are written by hand; they take their real class.

## Extern bodies count

Host code inside a `.rvl` extern body (`= @py { ... }`, `@ts`, `@rs`, `@go`,
`@java`, `@wasm`) is host code. The check lexes each changed `.rvl` file at
both commits with the self-host lexer and adds the change to the floor side,
so moving a module into one extern body does not read as a reduction. A body
weighs max(non-blank lines, bytes / 80): a one-line `exec` of a whole module
counts as what it holds.

Bodies in compiler test inputs (`test_inputs`: `tests/fixtures/`,
`testdata/`, `backends/<tier>/scenarios/`) are inputs to the compiler and are
not counted. A file moved out of one counts its bodies in full. Bodies
anywhere else under `tests/` count.

The change that adds `tools/host_floor.json` is printed and not gated, as long
as the base ref itself has no floor file. Every later change is gated.

## When the check fails

- Debt rose: write the new behaviour in revl, or remove as many debt lines in
  the same change.
- New host file: write it in revl. If it truly is floor (emitted programs
  import it at run time), list its exact path under `floor` and say why in the
  PR body. A VS Code extension host file may instead use the exact-path
  `editor` exception above. Either edit is reviewed as a design change.
- Floor or extern bodies grew: pay for it with debt removed in the same change.
