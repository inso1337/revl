# A WIT resource whose destructor is the revl undo

This example takes one WIT resource, `render-context`, and shows the bracket
revl builds from it: the constructor is an `extern acquire`, and the WIT
destructor is its `undo`. A component that holds a render context therefore
releases it on unload or abort without writing any teardown, and revl derives
the order: last acquired, first released.

## Files

| file | what it is |
|---|---|
| `render-context.wit` | the WIT: one resource with a constructor, an emission `draw` and a `@revl:pure` query `size`. No other markers. |
| `render_context.rvl` | the output of `revl import wit --backend py`, byte for byte. Nothing is appended. |
| `render_context_app.rvl` | `Painter` and `Viewer`, each acquiring its own render context with `undo render_context_drop(ctx)`. `Viewer` requires `Painter`. |
| `rust/` | a dependency-free crate: a `RenderContext` with `new`, `draw`, `size` and a `Drop` that records to an event log, plus `tests/order.rs`. |

The importer classifies the destructor as
`extern acquire fn render_context_drop(self: RenderContext) -> Unit undo render_context_settled()`.
That is the stdlib's spelling for a release (`socket_shut`, `channel_shut`): a
completed drop releases nothing further, so its own undo is the terminal
`render_context_settled()`. It also means the destructor can run only as the
acquiring binding's `undo`. A plain `fn` that calls it is refused.

## Run it

From the repository root:

```sh
revl import wit examples/wit/render-context.wit --backend py -o /tmp/fresh.rvl
diff /tmp/fresh.rvl examples/wit/render_context.rvl      # the committed import is current
revl compile examples/wit/render_context.rvl examples/wit/render_context_app.rvl -o /tmp/rc.json
revl export wit examples/wit/render_context.rvl --service Render   # the WIT revl reconstructs
pytest tests/test_wit_render_context_2707.py -q
cargo test --manifest-path examples/wit/rust/Cargo.toml
```

The test file checks:

- the committed import equals a fresh import;
- the app compiles with it;
- import, export and re-import give the same service shape and resource set;
- the derived load order puts `Painter` before `Viewer`, so teardown releases `Viewer` first;
- removing the `undo`, or replacing it with anything but `render_context_drop(ctx)`, is refused;
- a plain `fn` that calls `render_context_drop` is refused;
- on the py runtime (needs cordis-py, `sh backends/python/setup.sh`), a copy of the import with recording
  bodies in place of the two stubs runs `load Painter`, `load Viewer`, `abort` and logs
  `new 640, new 320, drop 320, drop 640` with no residue;
- the Rust crate's own order test passes (when cargo is installed).

## What it does not show

- The two sides are not linked. The revl files and the Rust crate share the WIT
  file and are checked separately; calling the Rust implementation from revl
  across a component boundary is not part of this example.
- The destructor is trusted, not verified. revl proves it is called once, at the
  right point in LIFO order, and nothing else. A destructor that fails is a fault
  on the host side that revl cannot see.
- An asynchronously dropped resource is outside the mapping: a bracket inverse
  runs synchronously.
- The import's extern bodies are stubs (host comments). Fill them in before the
  composition does real work.
