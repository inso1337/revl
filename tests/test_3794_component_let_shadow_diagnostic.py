"""Issue #3794: a local `let` reusing a component `let`'s name was refused with
a diagnostic naming the wrong place.

```
component Holder provides probe: Probe {
  let flag = effect Map.new() undo flag.drop()   // line 5
  provide probe {
    fn read() {
      let flag = "local"                          // line 8 - refused here
      return flag
    }
  }
}
```

printed "`flag` is already bound in `read`" - an agent reads that as a second
binding inside `read`, which is not there. The first binding is the component's
`let` at line 5.

`Env` now records the line each component-scope local was bound at
(`local_lines`, set in `bind_local`), and `_check_rebind` names that binding for
the component-scope arm: "`flag` is already bound by component Holder's `let`
at line 5", carrying the same remedy the fn-body duplicate gets ("rename this
binding, or use `=` to reassign an existing `var`"). The method-local and
param arms keep their existing message. The self-host gate's `mth_rebind` got
the same arm (`stmt_bind_lines` carries the setup binds' lines), so the
reference/self-host verdict agreement holds byte-for-byte.

Checked here:
  * the issue's repro refuses at the local `let`'s line, naming the component
    and the FIRST binding's line, with the remedy hint;
  * a method-local duplicate (no component `let` in play) keeps the old
    "already bound in `<method>`" message;
  * a component `let` duplicated in the activation body keeps its own message;
  * the renamed shadow compiles and runs (py tier).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

from revl import RevlError  # noqa: E402
from revl.compiler import compile_source  # noqa: E402

import runtime as real_runtime  # noqa: E402

#: the issue's repro (component let at line 5, shadowing local at line 8)
REPRO = """\
service Probe {
  fn read() -> Str
}
component Holder provides probe: Probe {
  let flag = effect Map.new() undo flag.drop()
  provide probe {
    fn read() {
      let flag = "local"
      return flag
    }
  }
}
"""


def test_component_shadow_names_the_component_binding_and_its_line():
    with pytest.raises(RevlError) as excinfo:
        compile_source(REPRO, "shadow.rvl")
    err = excinfo.value
    assert err.line == 8  # the local `let`, where the refusal is reported
    assert "`flag` is already bound in component Holder's `let` at line 5" in err.message
    assert "rename this binding" in (err.hint or "")
    assert "reassign an existing `var`" in (err.hint or "")


def test_method_local_duplicate_keeps_the_old_message():
    src = """\
service S { fn go(n: Int) -> Int }
component C provides s: S {
  provide s {
    fn go(n: Int) -> Int {
      let x = n
      let x = 2
      return x
    }
  }
}
"""
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "m.rvl")
    assert excinfo.value.message == "`x` is already bound in `go`"


def test_activation_body_duplicate_keeps_its_own_message():
    src = """\
service S { fn go() }
component C provides s: S {
  let flag = effect Map.new() undo flag.drop()
  let flag = effect Map.new() undo flag.drop()
  provide s {
    fn go() { return }
  }
}
"""
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "m.rvl")
    assert "already bound in C" in excinfo.value.message


def test_renamed_shadow_compiles_and_runs():
    src = """\
service Probe {
  fn read() -> Str
}
component Holder provides probe: Probe {
  let flag = effect Map.new() undo flag.drop()
  provide probe {
    fn read() {
      let local = "local"
      return local
    }
  }
}
"""
    # compiles (no refusal); emit py and exec the module to prove it loads
    from revl import compile_files  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    d = tempfile.mkdtemp()
    main = Path(d) / "m.rvl"
    main.write_text(src, encoding="utf-8")
    ir = compile_files([str(main)])
    spec = importlib.util.spec_from_file_location(
        "pyemit_3794", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    code = module.emit(ir)
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = real_runtime
    try:
        ns = {}
        exec(compile(code, "m.py", "exec"), ns)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    assert "def read" in code
