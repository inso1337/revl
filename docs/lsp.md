# Editor support

revl ships two language servers that speak the same protocol and give the same
answers:

- `python -P -m revl.lsp`, the reference server (`src/revl/lsp/`). The `-P` is
  PYTHONSAFEPATH, which keeps a file in the opened workspace from shadowing a
  module the server imports (issue #317).
- `revl-lsp`, the single-binary server (`crates/revl-lsp/`). It owns the
  protocol in rust and asks the reference front end for every analysis answer
  except the navigation it can give natively. Its replies are byte-identical
  to the reference server's over the agreement corpus
  (`crates/revl-lsp/tests/reference_agreement.rs`).

Both read the document over stdio with full-document sync and never write to
the disk.

## Capabilities

| request | answer |
|---|---|
| `textDocument/publishDiagnostics` (pushed on open and edit) | every refusal the compiler reports, with its code (`G1`, `REVL`, ...) and its hint |
| `textDocument/hover` | the guarantee and fix behind a diagnostic under the cursor, else the signature or type of the symbol |
| `textDocument/definition` | the declaration of the symbol under the cursor, in the same document |
| `textDocument/codeAction` | quick fixes for the diagnostics that have a verified mechanical rewrite |
| `textDocument/documentSymbol` | the outline, in source order: `fn` and `extern` as Function, `type` as Struct, `service` as Interface, `component` as Class with its `config` fields and `requires` bindings as Property children |
| `textDocument/references` | every use of the symbol under the cursor in the same document; `context.includeDeclaration` decides whether the declaration site is listed |
| `textDocument/completion` | the names in force at the cursor (the enclosing `fn` or component's parameters and locals already bound there, then the module declarations), each with its hover detail, then the language's keywords; the editor filters by what was typed |

Rename is not offered yet (issue #2701 slice 3).

## How a name is resolved

Hover, definition and references share one rule. A name used on a line refers
to the innermost enclosing `fn` or component binding of that name that is
already bound on that line, and otherwise to the module declaration. A
parameter, a `config` field, a `requires` binding, a `for (x of xs)` binder,
a match arm's `Some(v)` binder and an arrow's `(a, b) =>` parameters are bound
from their own name onward; a `let` is bound from the line after it, so its right-hand side
still sees the outer name (`let total = total(1)` calls the module `total`).
So in

```revl reject
fn pick(rows: List[Str], fallback: Str) -> Str {
  return fallback
}

fn label() -> Str {
  let first = pick(["a"], "b")   // the module `pick`
  let pick = first
  return pick                    // the local `pick`
}
```

the call on the first line of `label` is a reference to the module `pick`, and
the last line's `pick` is the local. (The compiler refuses this program, since
the backends disagree on which `pick` such a call names; the editor still
answers every position while the author renames one side.)

References come from the lexer's tokens, so text in comments, strings and
templates never counts, and a name after `.` or `?.` is a member, not a use.
Positions are line-granular inside a declaration: a scope runs from its
declaration to the next top-level declaration, and the first binding of a name
in a scope is the one every later use of that name resolves to, so a `for`
binder named like a module function still shadows it after the loop.

Completion reads the same table, so a document that does not parse (a call
whose parenthesis is not closed yet, say) offers the keywords alone until it
parses again.

## Setup

Any editor with a generic LSP client can run either server over stdio for
`*.rvl` files. With the reference server, point the client at the interpreter
that has `revl` installed:

```sh
python -P -m revl.lsp
```

With the binary, build it with `cargo build --release` in `crates/revl-lsp/`
and point the client at `target/release/revl-lsp`. `crates/revl-lsp/README.md`
describes how the binary finds the reference front end and what it answers
natively.

### VS Code

`editors/vscode/` contains a lightweight extension built on the official
`vscode-languageclient` npm package. Run `npm ci && npm test` in that directory
to install its pinned dependencies, compile it, and run its unit tests.

The extension launches `python3 -P -m revl.lsp` by default. Set
`revl.lsp.pythonPath` to use another interpreter with `revl` installed, or set
`revl.lsp.serverPath` to the absolute path of a native `revl-lsp` binary. Both
settings are machine-scoped and take effect after reloading the window. See
`editors/vscode/README.md` for setup and development details.
