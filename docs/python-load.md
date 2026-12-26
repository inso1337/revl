# Loading a composition from Python: `revl.host.load`

A host program written in Python (a CLI command, a console route, a test
driver) that wants a composition's functions as Python objects calls one
function:

```python
from revl.host import load

mod = load("src/manifest.rvl")   # compile, emit for py, exec
mod.mf_files()                   # each top-level `fn` is callable
```

`load(path, tier="py", *, name=None, cache_dir=None) -> module`, in the
public module `revl.host`. It is a module of its own rather than an attribute of
`revl` because it executes emitted code, which imports the runtime; `import
revl` stays the compile path only.

- `path`: one `.rvl` file, or a list of files compiled together as one
  composition (the same list `revl.compile_files` takes). As with
  `compile_files`, the suffix is not checked: a file with another suffix is
  compiled as revl source.
- `tier`: `"py"`, the only tier that yields a module object inside a Python
  process. Any other tier (`"ts"`, `"rust"`, `"go"`, ...) raises `ValueError`
  saying so; those tiers run in their own toolchain through
  `revl run --backend <tier>`.
- `name`: the module name. The module is registered in `sys.modules` under
  it, as the other in-process runners of the py tier do. By default it is
  `revl_loaded_<stem>_<hash>`, the hash taken over the absolute paths, so
  loading the same files again replaces the module. A load replaces only a
  module an earlier load made: a name `sys.modules` holds for any other
  module (`"sys"`, `"json"`, your own) raises `ValueError` and nothing is
  replaced.
- `cache_dir`: opts in to the compiler's per-file unit cache (the one
  `revl.compile_files(..., cache_dir=...)` keeps). A file is parsed again only
  when its text, its path or the compiler version changed, and the compiled
  document is the one a cold compile gives. The rest of the compile, the emit
  and the exec run on every call. Without it, nothing is written to disk.

The module holds what the py emitter writes, the same module `revl run` and
`revl test` execute for the py tier: each top-level `fn` is a Python function
of the same name, and values cross in the py tier's representation (a record
value is a `dict`).

## Errors

A composition that does not compile raises `revl.RevlError` (a multi-refusal
compile raises its subclass `revl.errors.RevlErrors`) carrying the compiler's own
message, file and line, the same text `revl check` prints. A document the py
emitter refuses also raises `revl.RevlError`, with the emitter's message.

```python
import revl

try:
    mod = load("src/manifest.rvl")
except revl.RevlError as error:
    print(f"error: {error}")
```

## What it replaces

Before this call, loaders compiled with `revl.compile_files`, emitted with the
private `revl.test._emitter("python")`, and executed the source into a
`types.ModuleType` by hand. That private helper stays private and may change;
`revl.host.load` is the supported entry point.
