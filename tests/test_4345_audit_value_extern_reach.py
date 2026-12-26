"""Issue #4345 (part 1): a `pure` (or `acquire`) extern handed to a
dispatcher as a first-class value was invisible to the G8 audit surface.

`_boundary`'s first-class value fold maps each escaping callable through
`fn_caps_map` — but that map is seeded only from the `emission`/`witnessed`
classes (`emission_analysis._emitting_extern_names`), so a `pure` extern
passed as a value looked up empty and its reach was dropped silently: the
audit surface (and every consumer keying on it — audit --diff, the policy
gate, the MCP sandbox, the erase report) reported the component as
reaching no host code while the runtime ran the host body.

The fold now enumerates a value ref that is a declared extern but missing
from the caps map by name, exactly as a direct call enumerates it; the
class/backends/inverse facts read off `extern_class` either way. Refs that
are not declared externs (plain revl fns passed as values) are unchanged,
and refs the caps map already covers (the item-24 emission/witnessed
cases) keep their existing fold.

Checked here:

* the issue's repro — `indirect(host_read, a)` with `host_read` a `pure`
  extern — enumerates `host_read` with its declared class (the base
  reported an empty externs list);
* the laundered reach is byte-identical to the direct-call control's;
* the direct-call control is enumerated unchanged;
* a plain revl fn passed as a value is still not enumerated as a host
  extern (it is not host code), before and after.

(Issue #4345's part 2 — the G4 acquire-position walk in lower.py, which
carries a selfhost mirror this sandbox cannot rebuild — remains open under
the same issue.)
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.audit_diff import audit_report  # noqa: E402
from revl.compiler import compile_files  # noqa: E402

#: The issue's repro: a pure extern reached ONLY as a value handed to a
#: dispatcher.
LAUNDER = '''\
extern pure fn host_read(x: Str) -> Str = @py { return x }
fn indirect(f: (Str) -> Str, x: Str) -> Str { return f(x) }
service S { fn read(a: Str) -> Str }
component C provides s: S {
  provide s { fn read(a) = indirect(host_read, a) }
}
'''

#: The direct-call control for the same extern.
DIRECT = '''\
extern pure fn host_read(x: Str) -> Str = @py { return x }
service S { fn read(a: Str) -> Str }
component C provides s: S {
  provide s { fn read(a) = host_read(a) }
}
'''

#: A plain revl fn (not an extern) passed as a value — not host code, so
#: it must not be enumerated as a host extern.
FN_VALUE = '''\
fn passthru(x: Str) -> Str { return x }
fn indirect(f: (Str) -> Str, x: Str) -> Str { return f(x) }
service S { fn read(a: Str) -> Str }
component C provides s: S {
  provide s { fn read(a) = indirect(passthru, a) }
}
'''


def _externs(tmp_path, source: str, component: str = "C") -> list:
    src = tmp_path / "m.rvl"
    src.write_text(source, encoding="utf-8")
    ir = compile_files([str(src)])
    report = audit_report(ir)
    boundary = (report.get("boundary") or {}).get(component) or {}
    return boundary.get("externs") or []


def test_pure_extern_passed_as_value_is_enumerated(tmp_path):
    externs = _externs(tmp_path, LAUNDER)
    names = [e["name"] for e in externs]
    assert "host_read" in names
    entry = next(e for e in externs if e["name"] == "host_read")
    assert entry["class"] == "pure"


def test_laundered_reach_matches_the_direct_call(tmp_path):
    assert _externs(tmp_path, LAUNDER) == _externs(tmp_path, DIRECT)


def test_direct_call_control_is_enumerated_unchanged(tmp_path):
    externs = _externs(tmp_path, DIRECT)
    assert [e["name"] for e in externs] == ["host_read"]
    assert externs[0]["class"] == "pure"


def test_plain_fn_passed_as_value_is_not_enumerated(tmp_path):
    assert _externs(tmp_path, FN_VALUE) == []
