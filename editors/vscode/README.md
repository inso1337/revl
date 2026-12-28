# Revl for VS Code

A lightweight VS Code extension that connects Revl files to the language servers already shipped in this repository. It uses the official `vscode-languageclient` npm package and supports the server's diagnostics, hover, definition, code actions, document symbols, references, and completion.

## Server setup

By default, the extension runs:

```sh
python3 -P -m revl.lsp
```

Install Python 3.11 or newer and install `revl` from this source tree into that interpreter. Set `revl.lsp.pythonPath` in your user settings if the interpreter is not `python3` on your PATH.

To use the native server instead, build `crates/revl-lsp/` and set `revl.lsp.serverPath` in your user settings to the absolute path of the `revl-lsp` binary. A non-empty server path takes precedence over the Python setting.

Both executable settings are machine-scoped, so workspace configuration cannot select a program for the extension to execute. Changes to these settings take effect after reloading the VS Code window.

The extension uses the first open workspace folder as the server working directory. It does not bundle a language server or provide a TextMate grammar.

## Development

```sh
npm ci
npm test
npm run typecheck
```

The tests cover server command selection and the extension manifest. TypeScript checks the actual VS Code and `vscode-languageclient` APIs.
