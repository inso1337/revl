"""Issue #4229: a service method parameter named `p` broke the go build — the
generated bridge proxy named its receiver `p`, so `fn f(p: Acc) -> Int` emitted
`func (p *SProxy) F(p Acc) int64` and Go rejected the package ("p redeclared in
this block"), for a go process that consumes the service and for one that
serves it (both emit the bridge).

The proxy receiver is now `_METHOD_RECEIVER` (`revlSelf`), the same constant
the provide-impl methods have used since roadmap item 147 fixed the identical
collision on that side (a param named `s` vs the bare `s` receiver). The name
is `revl`-prefixed and `_safe_local` escapes any user binding of that shape
(one `_` rung up), so no parameter can ever collide with the receiver — a param
named `revlSelf` emits as `revlSelf_`.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402

_spec = importlib.util.spec_from_file_location("revl_go_emit_4229", HERE / "emit.py")
emit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(emit)

# The issue's program, verbatim.
PROGRAM = """\
type Acc = Pro(Int) | Sta
service S { fn f(p: Acc) -> Int }
component PP provides s: S { provide s { fn f(p) { return 1 } } }
service Ops { fn go(k: Int) -> Int }
component CC requires s: S provides ops: Ops { provide ops { fn go(k) { return s.f(Pro(k)) } } }
"""

PLACEMENT_PROVIDER_GO = """\
[processes.prov]
backend = "go"
components = ["PP"]
[processes.cons]
backend = "py"
components = ["CC"]
probe = ["ops.go(3)"]
"""

PLACEMENT_CONSUMER_GO = """\
[processes.prov]
backend = "py"
components = ["PP"]
[processes.cons]
backend = "go"
components = ["CC"]
probe = ["ops.go(3)"]
"""


def _placement_split(program: str) -> tuple[str, str]:
    """emit_placement -> (gen.go, bridge_gen.go) via the form-feed sentinel."""
    src = emit.emit_placement(compile_source(program), package="emitted")
    assert "\f" in src, "emit_placement must separate gen from bridge"
    return tuple(src.split("\f", 1))


def test_proxy_receiver_cannot_collide_with_a_param_named_p():
    """The issue's program: the proxy method keeps the param `p` and the
    receiver is `revlSelf`, so the signature no longer redeclares `p`."""
    _gen, bridge = _placement_split(PROGRAM)
    assert "func (revlSelf *SProxy) F(p Acc) int64 {" in bridge
    assert 'revlSelf.client.Call(revlSelf.key, "f", []any{_revlEncodeAcc(p)})' in bridge
    # no bare-`p` receiver survives anywhere in the bridge
    assert "func (p *" not in bridge
    assert "p.client.Call" not in bridge


def test_a_param_named_revlSelf_is_escaped_not_colliding():
    """The receiver name is in the reserved namespace `_safe_local` escapes,
    so a user param of that very name shifts one `_` rung up and still cannot
    collide with the receiver (the injectivity rule of item 165)."""
    program = PROGRAM.replace("fn f(p: Acc) -> Int", "fn f(revlSelf: Int, p: Int) -> Int") \
        .replace("fn f(p) { return 1 }", "fn f(revlSelf, p) { return revlSelf + p }") \
        .replace("s.f(Pro(k))", "s.f(k, k)") \
        .replace("type Acc = Pro(Int) | Sta\n", "")
    _gen, bridge = _placement_split(program)
    assert "func (revlSelf *SProxy) F(revlSelf_ int, p int) int {" in bridge
    assert "[]any{revlSelf_, p}" in bridge


needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go is not installed")


@pytest.mark.parametrize("placement", [PLACEMENT_PROVIDER_GO, PLACEMENT_CONSUMER_GO],
                         ids=["go-provider", "go-consumer"])
@needs_go
def test_placement_probe_answers_with_a_param_named_p(tmp_path, placement):
    """Definition of done, both directions the issue names: the issue's
    program places on go (provider and consumer alike), builds, and the probe
    answers `1` — on main the go build failed with "p redeclared in this
    block"."""
    (tmp_path / "app.rvl").write_text(PROGRAM, encoding="utf-8")
    (tmp_path / "app.toml").write_text(placement, encoding="utf-8")
    ran = subprocess.run(
        [sys.executable, "-m", "revl", "run", str(tmp_path / "app.rvl"),
         "--placement", str(tmp_path / "app.toml"), "--once"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1800,
        cwd=ROOT, env=dict(os.environ))
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, out
    probes = [line for line in out.splitlines() if "] probe" in line]
    assert len(probes) == 1, out
    assert probes[0].rstrip().endswith("| => 1"), out
    assert "redeclared" not in out
