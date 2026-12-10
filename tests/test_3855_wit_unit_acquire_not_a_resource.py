"""Issue #3855: `export wit` counted a Unit-returning acquire as a resource type.

`export_wit.py` built its resource set from every `extern acquire` return type,
so a release written the stdlib way (`extern acquire fn shut(h) -> Unit undo
settled()`) put `Unit` in the set, and a service method taking `self: Unit`
(named `unit_*`) exported a bogus `resource unit { ... }` block grouping those
methods under it. Latent on main whenever `socket_shut` (stdlib/socket.rvl) or
the fs.rvl `restore` externs are in the IR.

The exporter now filters with `resources.acquire_return_is_nominal_handle`: only
a nominal opaque handle counts as a resource. `Unit` (and primitives, generic
applications, structural records) no longer do.

Checked here:
  * an IR with a Unit-returning acquire plus a `unit_*` method taking
    `self: Unit` exports NO `resource unit` block, and the method stays in the
    interface as a plain func (verified the bug was present before: the block
    was emitted);
  * a nominal-handle acquire still exports its `resource <handle>` block
    (the resource.wit round trip).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.export_wit import export_wit  # noqa: E402
from revl.import_wit import import_wit_file  # noqa: E402
from revl.compiler import compile_source  # noqa: E402

PROGRAM = """\
type Handle = Opaque
extern acquire fn open() -> Handle undo shut(result) = @py { return None }
extern acquire fn shut(h: Handle) -> Unit undo settled() = @py { return None }
extern pure fn settled() -> Unit = @py { return None }

service S {
  fn unit_ping(self: Unit) -> Unit
}

component C provides s: S {
  provide s {
    fn unit_ping(self) -> Unit { return settled() }
  }
}
"""


def test_unit_returning_acquire_exports_no_resource_unit_block(tmp_path):
    main = tmp_path / "m.rvl"
    main.write_text(PROGRAM, encoding="utf-8")
    ir = compile_files([str(main)])
    acquires = [(e["name"], e.get("returns")) for e in ir.get("externs") or []
                if e.get("class") == "acquire"]
    assert ("shut", "Unit") in acquires  # the release shape is in the IR
    wit = export_wit(ir, service="S")
    assert "resource unit" not in wit
    # the method itself is kept, as a plain interface func
    assert "unit-ping: func(self: unit);" in wit


def test_nominal_handle_acquire_still_exports_its_resource_block(tmp_path):
    src = import_wit_file(str(ROOT / "tests" / "fixtures" / "wit" / "resource.wit"))
    ir = compile_source(src, "x.rvl")
    wit = export_wit(ir, service="Filesystem")
    assert "resource descriptor {" in wit
    assert "constructor(path: string);" in wit
