"""PERF-39: resolved_keys() is computed once per poll pass (issue #4388).

`_LivenessMonitor.poll()` called `_requirements_met(name)` once per enrolled
component, and `_requirements_met` called `driver.resolved_keys()` — a walk
over every component × every provided key — on every call. The resolved set
cannot change within a single poll pass. It is now computed once before the
loop and passed to `_requirements_met`.

These tests count `resolved_keys()` calls during a single `poll()` pass with
multiple enrolled components: without the hoist every component triggers a
fresh walk; with it only the first does.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import run as run_module  # noqa: E402


def _make_monitor(num_components: int, monkeypatch):
    """A _LivenessMonitor with `num_components` enrolled, each with requires."""
    driver = MagicMock()
    driver.ir = {
        "components": [
            {"name": f"comp{i}", "requires": {f"key{i}": "SomeService"}}
            for i in range(num_components)
        ]
    }
    driver.fibers = {f"comp{i}": MagicMock() for i in range(num_components)}
    driver.resolved_keys.return_value = {f"key{i}" for i in range(num_components)}

    monitor = run_module._LivenessMonitor.__new__(run_module._LivenessMonitor)
    monitor._driver = driver
    monitor._clock = lambda: 0.0
    monitor._interval = 0.25
    monitor._by_name = {c["name"]: c for c in driver.ir["components"]}
    monitor._ceilings = {f"comp{i}": 1000 for i in range(num_components)}
    monitor._progress = {f"comp{i}": 0.0 for i in range(num_components)}
    monitor._firing = set()
    monitor.refused = []
    monitor._task = None
    return monitor, driver


def test_resolved_keys_called_once_per_poll(monkeypatch):
    """With multiple enrolled components, resolved_keys() is called once per
    poll pass, not once per component."""
    monitor, driver = _make_monitor(5, monkeypatch)

    call_count = 0
    real_resolved = driver.resolved_keys

    def counting_resolved():
        nonlocal call_count
        call_count += 1
        return real_resolved()

    driver.resolved_keys = counting_resolved

    # Make all components silent past their ceiling so _requirements_met is called
    monitor._clock = lambda: 10.0  # 10 seconds > 1000ms ceiling
    monitor._progress = {f"comp{i}": 0.0 for i in range(5)}

    # Mock the state check to return ACTIVE (not DISPOSED/FAILED)
    monkeypatch.setattr(monitor, "_state", lambda fiber: "ACTIVE")
    # Mock liveness_expired to return True
    monkeypatch.setattr(run_module.why_runtime, "liveness_expired", lambda c, s: True)
    # Mock the expiry producer
    async def fake_expiry(name, silent_ms):
        return {"name": name}
    driver._perform_liveness_expiry = fake_expiry

    asyncio.run(monitor.poll())

    assert call_count == 1, (
        f"resolved_keys() called {call_count} times during one poll() with 5 "
        f"enrolled components; hoisting should limit it to 1")


def test_requirements_met_without_resolved_computes_internally():
    """_requirements_met without a pre-computed resolved set still works."""
    monitor, driver = _make_monitor(1, None)
    driver.resolved_keys.return_value = {"key0"}

    # With matching requires
    assert monitor._requirements_met("comp0") is True

    # With non-matching requires
    monitor._by_name["comp0"]["requires"] = {"nonexistent": "SomeService"}
    assert monitor._requirements_met("comp0") is False

    # With no requires
    monitor._by_name["comp0"]["requires"] = {}
    assert monitor._requirements_met("comp0") is True


def test_requirements_met_with_precomputed_resolved():
    """_requirements_met with a pre-computed resolved set does not call
    driver.resolved_keys()."""
    monitor, driver = _make_monitor(1, None)

    call_count = 0
    real_resolved = driver.resolved_keys

    def counting_resolved():
        nonlocal call_count
        call_count += 1
        return real_resolved()

    driver.resolved_keys = counting_resolved

    result = monitor._requirements_met("comp0", {"key0"})
    assert result is True
    assert call_count == 0, (
        f"resolved_keys() called {call_count} times with pre-computed resolved; "
        f"expected 0")


def test_poll_resolved_keys_exception_fails_safe(monkeypatch):
    """When resolved_keys() raises, poll() fails safe (no expiries)."""
    monitor, driver = _make_monitor(3, monkeypatch)
    driver.resolved_keys.side_effect = RuntimeError("no runtime view")

    monitor._clock = lambda: 10.0
    monitor._progress = {f"comp{i}": 0.0 for i in range(3)}
    monkeypatch.setattr(monitor, "_state", lambda fiber: "ACTIVE")
    monkeypatch.setattr(run_module.why_runtime, "liveness_expired", lambda c, s: True)

    expired = asyncio.run(monitor.poll())
    assert expired == [], "no components should expire when resolved_keys fails"
