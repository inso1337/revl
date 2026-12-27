"""Placement probes refuse private and dunder method names (issue #4486, P7-03).

WHAT WAS WRONG. `_process_runner._eval_probe` parsed `key.method(args)` with
`ast.parse` and dispatched via `getattr(namespace[key], method, None)` with no
validation of `method`. A probe like `db.__class__('x')` reached the dunder
`__class__` attribute ; and with it `__init__`, `__globals__`, `__subclasses__`
and every other dunder the held object carries. `placement._parse_probe` had
the same gap on the rust/go path: its `_PROBE_RE` regex `(\\w+)` matches
`__class__` and the name was sent to the runner unchecked.

WHAT IT DOES NOW. Both entry points refuse any method name that starts with
`_`, before any attribute lookup or dispatch happens. The refusal names the
method and the reason, never the held object.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import _process_runner  # noqa: E402
from revl.placement import _parse_probe  # noqa: E402


class _FakeService:
    def query(self, sql):
        return [{"id": 1}]

    def get(self, key):
        return f"value:{key}"


_DUNDER_PROBES = [
    "db.__class__('x')",
    "db.__init__('x')",
    "db.__globals__()",
    "db.__subclasses__()",
    "db.__builtins__()",
    "db.__import__('os')",
    "db._private_method('x')",
    "db._query('x')",
]


@pytest.mark.parametrize("expr", _DUNDER_PROBES)
def test_eval_probe_refuses_private_and_dunder_methods(expr):
    with pytest.raises(ValueError, match="private and dunder"):
        _process_runner._eval_probe(expr, {"db": _FakeService()})


@pytest.mark.parametrize("expr", _DUNDER_PROBES)
def test_parse_probe_refuses_private_and_dunder_methods(expr):
    with pytest.raises(RuntimeError, match="private and dunder"):
        _parse_probe(expr)


def test_eval_probe_still_dispatches_public_methods():
    svc = _FakeService()
    assert _process_runner._eval_probe("db.query('SELECT 1')", {"db": svc}) == [{"id": 1}]
    assert _process_runner._eval_probe("db.get('alice')", {"db": svc}) == "value:alice"


def test_parse_probe_still_parses_public_methods():
    assert _parse_probe("ops.run(41)") == {"key": "ops", "method": "run", "args": [41]}
    assert _parse_probe("s.put('a', 7)")["method"] == "put"


def test_eval_probe_dunder_refused_before_key_check():
    """The dunder refusal fires even when the key is not held; the method
    name is refused on its own, not as a side effect of the key lookup."""
    with pytest.raises(ValueError, match="private and dunder") as caught:
        _process_runner._eval_probe("unknown.__class__()", {"db": _FakeService()})
    assert "unknown" not in str(caught.value)


def test_parse_probe_dunder_refused_before_arg_parsing():
    """The dunder refusal fires before argument tokens are parsed, so a
    probe whose arguments would fail literal parsing still names the dunder
    as the reason."""
    with pytest.raises(RuntimeError, match="private and dunder") as caught:
        _parse_probe("db.__class__(not_a_literal)")
    message = str(caught.value)
    assert "__class__" in message
    assert "db" not in message
    assert "not_a_literal" not in message
