"""Issue #3595: the host config encoding for a variant config value.

A field declared as a variant (`type Colour = Red | Green`) takes the wire tag
`{"$kind": "Green"}` (`"$value"` added for a payload case). The load-time check
(`composition._row_value_type` via `_variant_wire_type`) accepts exactly the
declared cases and refuses any other shape naming the field and the declared
type; at load the driver (`run._decode_wire_config`) rebuilds the case instance
from the emitted module, so `config.c == Green` compares like with like. The
config trace line carries the wire form (`runtime._flush_config_trace`). The
check's own cases are in tests/rvl/host_config_check.rvl.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the session tools need the cordis-py runtime — run this file under "
           "`backends/python/.venv/bin/pytest`",
)

COLOUR = """\
type Colour = Red | Green
service S { fn green() -> Bool }
component C provides s: S {
  config { c: Colour }
  provide s { fn green() = config.c == Green }
}
"""

SHAPE = """\
type Shape = Point(Int) | Empty
service S { fn area() -> Int }
component C provides s: S {
  config { s: Shape }
  provide s {
    fn area() = match config.s {
      Point(n) => n
      Empty => 0
    }
  }
}
"""


def _call(tool: str, arguments: dict) -> dict:
    from revl.mcp.server import handle
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


@pytest.fixture(autouse=True)
def _fresh_session():
    from revl.mcp import server as server_mod
    yield
    if server_mod.SESSION.loaded:
        server_mod.SESSION.unload()


# ------------------------------------------------------------- runtime (live)


@needs_runtime
def test_a_variant_config_value_loads_and_matches():
    loaded = _call("revl_load", {"source": COLOUR,
                                 "config": {"C": {"c": {"$kind": "Green"}}}})
    assert loaded["ok"] is True, loaded
    assert _call("revl_call", {"key": "s", "method": "green"})["result"] is True


@needs_runtime
def test_the_other_case_matches_false():
    loaded = _call("revl_load", {"source": COLOUR,
                                 "config": {"C": {"c": {"$kind": "Red"}}}})
    assert loaded["ok"] is True, loaded
    assert _call("revl_call", {"key": "s", "method": "green"})["result"] is False


@needs_runtime
def test_a_payload_case_decodes_its_value():
    loaded = _call("revl_load", {"source": SHAPE,
                                 "config": {"C": {"s": {"$kind": "Point",
                                                        "$value": 7}}}})
    assert loaded["ok"] is True, loaded
    assert _call("revl_call", {"key": "s", "method": "area"})["result"] == 7


@needs_runtime
def test_a_wrongly_typed_variant_config_is_refused_at_load():
    loaded = _call("revl_load", {"source": COLOUR,
                                 "config": {"C": {"c": {"$kind": "Blue"}}}})
    assert loaded["ok"] is False
    assert "declared `Colour`" in str(loaded)
