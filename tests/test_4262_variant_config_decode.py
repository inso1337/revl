"""Issue #4262: a variant config value in the wire form `{"$kind": "<case>"}`
reaches the component as the case its code matches, at any depth, on every
py-tier route.

On main the wire tag was honoured only at the top level of a field and only on
some routes:

- `revl run --config` crashed with `ModuleNotFoundError: No module named
  'bridge'`: the driver decodes the table at load, after `run` has removed the
  backend loader path from `sys.path` (on purpose, so user code cannot import
  from it), and the decode's `import bridge` ran after that removal.
- A tag nested inside a record or a list was never decoded anywhere: the
  gate looked only at the top level of each field, so the raw wire dict
  reached the component and every `match` on it failed non-exhaustive.
- A py placement handed the placement file's `[config.<component>]` table to
  the component undecoded, so no spelling of the tag matched a case.

The decode now runs inside `recursion_headroom`'s sibling discipline — the
bridge is preloaded while the loader path exists, the gate walks the whole
value, the placement child decodes at plug, and the session's plug sites
decode like the driver's load does. An unknown case was already refused
before the component starts on every route; those refusals are pinned here as
guards.

The CLI routes are driven as subprocesses through the real CLI; the session
route through the MCP `handle`, the way tests/test_3595_variant_config_wire.py
does. The extern `@py` bodies print what they received, which is the
observable for the CLI routes (a single run has no probe); the session route
uses pure-revl programs, because the untrusted-author profile refuses new
host blocks.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

needs_runtime = pytest.mark.skipif(
    __import__("importlib").util.find_spec("cordis") is None,
    reason="the py-tier routes need the cordis-py runtime — run this file "
           "under `backends/python/.venv/bin/pytest`",
)

# ---------------------------------------------------------------- programs

# Top level, nullary case. The extern prints what it received and raises on a
# raw wire dict, so the CLI routes observe the decode directly.
P1 = """\
type Colour = Red | Green
service S { fn get() -> Str }

extern pure fn case_name(c: Colour) -> Str = @py {
    print("CASE:" + type(c).__name__)
    if isinstance(c, dict):
        raise ValueError("wire tag reached the extern undecoded")
    return type(c).__name__
}

component C provides s: S {
  config { f: Colour }
  let seen = effect case_name(config.f) undo case_name(config.f)
  provide s { fn get() = seen }
}
"""

# Payload case: the case instance carries `.value`.
P2 = """\
type Shape = Point(Int) | Empty
service S { fn get() -> Int }

extern pure fn payload_of(s: Shape) -> Int = @py {
    print("PAYLOAD:" + type(s).__name__ + ":" + str(getattr(s, "value", None)))
    if isinstance(s, dict):
        raise ValueError("wire tag reached the extern undecoded")
    return s.value
}

component C provides s: S {
  config { f: Shape }
  let seen = effect payload_of(config.f) undo payload_of(config.f)
  provide s { fn get() = seen }
}
"""

# Nested: a tag inside a record field and inside a list element.
P3 = """\
type Colour = Red | Green
type Box = { colour: Colour, label: Str }
service S { fn get() -> Str }

extern pure fn nested_case(b: Box, cs: List[Colour]) -> Str = @py {
    c = b["colour"] if isinstance(b, dict) else b.colour
    e = cs[0]
    print("NESTED:" + type(c).__name__ + "," + type(e).__name__)
    if isinstance(c, dict) or isinstance(e, dict):
        raise ValueError("nested wire tag reached the extern undecoded")
    return type(c).__name__
}

component C provides s: S {
  config { b: Box, cs: List[Colour] }
  let seen = effect nested_case(config.b, config.cs) undo nested_case(config.b, config.cs)
  provide s { fn get() = seen }
}
"""

# Pure-revl programs for the session route (no host blocks: the
# untrusted-author profile refuses them).
COLOUR = """\
type Colour = Red | Green
service S { fn get() -> Str }
component C provides s: S {
  config { f: Colour }
  provide s {
    fn get() { return match config.f { Red => "red", Green => "green" } }
  }
}
"""

SHAPE = """\
type Shape = Point(Int) | Empty
service S { fn area() -> Int }
component C provides s: S {
  config { f: Shape }
  provide s {
    fn area() { return match config.f { Point(n) => n, Empty => 0 } }
  }
}
"""

NESTED = """\
type Colour = Red | Green
type Box = { colour: Colour, label: Str }
service S { fn get() -> Str fn first() -> Str }
component C provides s: S {
  config { b: Box, cs: List[Colour] }
  provide s {
    fn get() {
      return match config.b.colour { Red => "red", Green => config.b.label }
    }
    fn first() {
      return match config.cs[0] { Red => "first-red", Green => "first-green" }
    }
  }
}
"""

GREEN = {"C": {"f": {"$kind": "Green"}}}
PAYLOAD = {"C": {"f": {"$kind": "Point", "$value": 7}}}
NESTED_CFG = {"C": {"b": {"colour": {"$kind": "Green"}, "label": "nested-ok"},
                    "cs": [{"$kind": "Red"}]}}
UNKNOWN = {"C": {"f": {"$kind": "Blue"}}}


def _write(tmp_path: Path, program: str, config: dict,
           placement: bool = False) -> tuple[str, str, str]:
    app = tmp_path / "app.rvl"
    app.write_text(program, encoding="utf-8")
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps(config), encoding="utf-8")
    place = tmp_path / "p.json"
    place.write_text(json.dumps({
        "processes": {"a": {"backend": "py", "components": ["C"],
                            "probe": ["s.get()"]}},
        "config": config,
    }), encoding="utf-8")
    return str(app), str(cfg), str(place)


def _cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", *args],
        capture_output=True, text=True, timeout=180, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


def _call(tool: str, arguments: dict) -> dict:
    from revl.mcp.server import handle
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


@pytest.fixture(autouse=True)
def _fresh_session():
    yield
    from revl.mcp import server as server_mod
    if server_mod.SESSION.loaded:
        server_mod.SESSION.unload()


# ------------------------------------------------------- `run --config` route

@needs_runtime
def test_config_route_top_level_case_reaches_the_component(tmp_path):
    app, cfg, _ = _write(tmp_path, P1, GREEN)
    done = _cli(tmp_path, app, "--config", cfg, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "Traceback" not in out, out
    assert "CASE:Green" in out, out
    assert "ERROR" not in out, out


@needs_runtime
def test_config_route_payload_case_carries_its_value(tmp_path):
    app, cfg, _ = _write(tmp_path, P2, PAYLOAD)
    done = _cli(tmp_path, app, "--config", cfg, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "PAYLOAD:Point:7" in out, out
    assert "ERROR" not in out, out


@needs_runtime
def test_config_route_nested_tags_decode_inside_record_and_list(tmp_path):
    app, cfg, _ = _write(tmp_path, P3, NESTED_CFG)
    done = _cli(tmp_path, app, "--config", cfg, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "Traceback" not in out, out
    assert "NESTED:Green,Red" in out, out
    assert "ERROR" not in out, out


@needs_runtime
def test_config_route_unknown_case_is_refused_before_the_component_starts(tmp_path):
    app, cfg, _ = _write(tmp_path, P1, UNKNOWN)
    done = _cli(tmp_path, app, "--config", cfg, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert "variant wire tag of no declared case" in out, out
    assert "CASE:" not in out, out


# ------------------------------------------------------------ placement route

@needs_runtime
def test_placement_route_top_level_case_reaches_the_component(tmp_path):
    app, _, place = _write(tmp_path, P1, GREEN, placement=True)
    done = _cli(tmp_path, app, "--placement", place, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "CASE:Green" in out, out
    assert "probe | s.get()" in out and "=> 'Green'" in out, out
    assert "ERROR" not in out, out


@needs_runtime
def test_placement_route_payload_case_carries_its_value(tmp_path):
    app, _, place = _write(tmp_path, P2, PAYLOAD, placement=True)
    done = _cli(tmp_path, app, "--placement", place, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "PAYLOAD:Point:7" in out, out
    assert "=> 7" in out, out
    assert "ERROR" not in out, out


@needs_runtime
def test_placement_route_nested_tags_decode_inside_record_and_list(tmp_path):
    app, _, place = _write(tmp_path, P3, NESTED_CFG, placement=True)
    done = _cli(tmp_path, app, "--placement", place, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "NESTED:Green,Red" in out, out
    assert "=> 'Green'" in out, out
    assert "ERROR" not in out, out


@needs_runtime
def test_placement_route_unknown_case_is_refused_before_any_process(tmp_path):
    app, _, place = _write(tmp_path, P1, UNKNOWN, placement=True)
    done = _cli(tmp_path, app, "--placement", place, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert "variant wire tag of no declared case" in out, out
    assert "] UP" not in out, out


# -------------------------------------------------------------- session route

@needs_runtime
def test_session_load_top_level_case_matches():
    loaded = _call("revl_load", {"source": COLOUR, "config": GREEN})
    assert loaded["ok"] is True, loaded
    assert _call("revl_call", {"key": "s", "method": "get"})["result"] == "green"


@needs_runtime
def test_session_load_payload_case_carries_its_value():
    loaded = _call("revl_load", {"source": SHAPE, "config": PAYLOAD})
    assert loaded["ok"] is True, loaded
    assert _call("revl_call", {"key": "s", "method": "area"})["result"] == 7


@needs_runtime
def test_session_load_nested_tags_decode_inside_record_and_list():
    loaded = _call("revl_load", {"source": NESTED, "config": NESTED_CFG})
    assert loaded["ok"] is True, loaded
    got = _call("revl_call", {"key": "s", "method": "get"})
    assert got.get("result") == "nested-ok", got
    first = _call("revl_call", {"key": "s", "method": "first"})
    assert first.get("result") == "first-red", first


@needs_runtime
def test_session_load_unknown_case_is_refused():
    loaded = _call("revl_load", {"source": COLOUR, "config": UNKNOWN})
    assert loaded["ok"] is False, loaded
    assert "declared `Colour`" in str(loaded), loaded
