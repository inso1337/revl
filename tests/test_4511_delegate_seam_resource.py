"""Issue #4511 F1: a `Delegate[S]` parameter or return is invisible to the
seam resource-crossing analysis, so a service carrying one reads
`transport-safe` and a cross-process split is admitted at plan time.

`distribute._resource_taint` built the seam's resource set from
`resources.resource_taint` alone — the acquire-handle closure, which
deliberately excludes the `Delegate` head. The frontend already confines a
Delegate exactly as a borrowed handle (`lower._resource_ctx` unions
DELEGATE_HEAD into the same set, lower.py:14431); the seam analysis drifted
from it. Every consumer keying on the structured `resources` list —
`resource_crossing_refusal` (the plan-time gate and the `revl swap` gate)
and the audit diff — therefore admitted a split the runtime later refuses
mid-activation with SeamMarshalError, violating "decided before anything is
booted".

The fix unions DELEGATE_HEAD into the seam's resource set, mirroring the
frontend. Checked here:

* a service whose async method takes a `Delegate[Fs]` param is
  address-space-bound with a structured resource hit (it read
  transport-safe with empty resources before);
* a cross-process seam over that service is refused at plan time, naming
  the service, method and Delegate type (it returned None before);
* the same key served locally in-process is NOT refused — only
  cross-process crossings are gated;
* the acquire-handle control is flagged identically before and after;
* a plain value-typed async service stays transport-safe.

(Issue #4511's F2/F3 live in lower.py's ownership walks, which carry a
selfhost mirror this sandbox cannot rebuild; F4 is a latent parallel.py
defense-in-depth gap. Those remain open under the same issue.)
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_files  # noqa: E402
from revl.distribute import distributability  # noqa: E402
from revl.placement import resource_crossing_refusal  # noqa: E402

_FS = "service Fs { emission fn write(p: Str) }\n"

#: The F1 repro: an async method taking a Delegate[Fs] param.
DELEGATE_SERVICE = _FS + "service Sink { async fn run(d: Delegate[Fs]) -> Int }\n"

#: The acquire-handle control, flagged before and after.
HANDLE_SERVICE = '''\
type Socket = { fd: Int }
extern pure fn close_sock(handle: Int) = @py { return None }
extern acquire fn open_sock(port: Int) -> Socket undo close_sock(0)
  = @py { return {"fd": port} }
service Sink { async fn run(s: Socket) -> Int }
'''

#: A plain value-typed async service — must stay transport-safe.
PLAIN_SERVICE = "service Cache { async fn get(k: Str) -> Opt[Str] }\n"


def _ir(tmp_path, source: str) -> dict:
    src = tmp_path / "svc.rvl"
    src.write_text(source, encoding="utf-8")
    return compile_files([str(src)])


def _seams_for(service: str, host_backend: str = "py", consumer_backend: str = "py"):
    """A one-key cross-process seam: `w` provides `k: <service>`, `c`
    requires it and provides an unrelated `ctl: Ctl`."""
    requires = {"c": {"k": service}}
    provides = {"c": {"ctl": "Ctl"}, "w": {"k": service}}
    owner = {"k": "w", "ctl": "c"}
    backends = {"c": consumer_backend, "w": host_backend}
    return requires, provides, owner, backends


def test_delegate_param_makes_the_service_address_space_bound(tmp_path):
    verdicts = distributability(_ir(tmp_path, DELEGATE_SERVICE))
    sink = verdicts["Sink"]
    assert sink["verdict"] == "address-space-bound"
    assert sink["resources"] == [{"method": "run", "type": "Delegate"}]
    assert any("Delegate" in reason for reason in sink["reasons"])


def test_delegate_param_cross_process_seam_is_refused_at_plan_time(tmp_path):
    ir = _ir(tmp_path, DELEGATE_SERVICE)
    requires, provides, owner, backends = _seams_for("Sink")
    problem = resource_crossing_refusal(ir, requires, provides, owner, backends)
    assert problem is not None
    assert "Sink" in problem and "Delegate" in problem and "run" in problem


def test_delegate_param_served_locally_is_not_refused(tmp_path):
    # The same key provided by the consumer itself is served in-process;
    # only cross-process crossings are gated.
    ir = _ir(tmp_path, DELEGATE_SERVICE)
    requires = {"c": {"k": "Sink"}}
    provides = {"c": {"k": "Sink", "ctl": "Ctl"}}
    owner = {"k": "c", "ctl": "c"}
    backends = {"c": "py"}
    assert resource_crossing_refusal(ir, requires, provides, owner, backends) is None


def test_acquire_handle_control_is_flagged_unchanged(tmp_path):
    verdicts = distributability(_ir(tmp_path, HANDLE_SERVICE))
    sink = verdicts["Sink"]
    assert sink["verdict"] == "address-space-bound"
    assert sink["resources"] == [{"method": "run", "type": "Socket"}]


def test_plain_value_typed_service_stays_transport_safe(tmp_path):
    verdicts = distributability(_ir(tmp_path, PLAIN_SERVICE))
    assert verdicts["Cache"]["verdict"] == "transport-safe"
    assert verdicts["Cache"]["resources"] == []
