# The host-line ratchet

The compiler is being rewritten in revl. Host-language code (Python,
TypeScript, JavaScript, Go, Rust, Java, shell) that stays is the floor: the
tier runtime libraries emitted programs import at run time, the engines behind
stdlib extern bodies, and the bootstrap. Everything else is debt, and debt
only goes down.

Run the check from the repository root:

    revl test tools/host_ratchet.rvl

It compares HEAD with its merge base against `origin/main`
(`REVL_RATCHET_BASE` names another base, `REVL_RATCHET_HEAD` another head)
and prints one block per class and per changed file: host lines removed and
added, the extern-body delta, and `.rvl` lines. No total is committed
anywhere, so two parallel changes never conflict over a number.

## Classes

`tools/host_floor.json` holds globs only. A host file takes the first class
that matches, in this order:

| Class | What | Rule |
|---|---|---|
| generated | seeds, goldens, emitted scenarios | not counted |
| vendored | `forks/`, `node_modules/` | not counted |
| floor-test | tests of floor code | lines do not rise |
| floor | runtime libraries, extern-body engines, bootstrap | lines plus extern-body lines do not rise, net of debt removed |
| oracle | differential oracles and their tools | may grow; deleted with the reference |
| reference | the Python pipeline with a revl twin | grows only when the same change edits its twin (`twins`) |
| debt | everything else | lines do not rise; no new file |

A new host file is refused unless it lands in floor, oracle or generated. A
rename that keeps a file's class is not a new file.

## Extern bodies count

Host code inside a `.rvl` extern body (`= @py { ... }`, `@ts`, `@rs`, `@go`,
`@java`, `@wasm`) is host code. The check lexes each changed `.rvl` file at
both commits with the self-host lexer and adds the change in body lines to the
floor side, so moving a module into one extern body does not read as a
reduction. Bodies in compiler test inputs (the `test_inputs` globs:
fixtures, scenarios, testdata) are inputs to the compiler and are not counted.
The measure is the non-blank lines between a body's braces.

The change that adds `tools/host_floor.json` has no floor at its merge base: its
verdict is printed and not gated. Every later change is gated.

## When the check fails

- Debt rose: write the new behaviour in revl, or remove as many debt lines in
  the same change.
- New host file: write it in revl. If it truly is floor (emitted programs
  import it at run time, or it runs before revl exists), add its glob to
  `floor` and say why in the PR body; that edit is reviewed as a design change.
- Floor or extern bodies grew: pay for it with debt removed in the same change.

When the check passes with lines going down, put the printed block's
"host removed" and ".rvl added" figures in the PR description.
