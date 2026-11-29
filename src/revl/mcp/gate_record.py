"""Admission rejections on a live session's trace (issue #2730 slice 3).

`server.handle` calls `observe` once per finished `tools/call`. When the verb
is one that would have changed the running composition had its gate admitted
the candidate (`revl_swap`, `revl_load`, `revl_update_apply`) and the answer is
a gate refusal, one ``admission`` event is appended to the driver's causal
trace, if the session records one.

A gate refusal is an answer with `ok: false` that names one of the
admission decisions below, and only those; anything else (a usage error, a
path outside the `--root` jail, a file that does not exist, a parse error, the
server's own faults) is a refusal of the call, not of the candidate:

- the first error diagnostic carries a gate code: any guarantee code in
  `diagnostics.GUARANTEES` (the G, A and T rules and the named guarantees
  such as G-SECRET-FLOW, whatever category the compiler gives them: a
  provision conflict is `linking`), the admission profile's R2 or the
  termination checks L1 and L4. Recorded under that code.
- the first error diagnostic is a `REVL` refusal by the swap gate's own
  blast radius (`blast-radius`), a capability lease (`lease`) or a required
  quarantine (`quarantine`). Recorded as `REVL:<category>`, so `by_code`
  still names the cause.
- the answer's own `code` is the served-surface change (#3430). Recorded
  under that code.

An operator denial carries a refusal code and no diagnostic code, so it is not
counted.

Questions are never counted: `revl_check` and `revl_admit` change nothing, and
counting them would let any caller add rejections to the running
composition's trace by sending junk candidates. Recording changes nothing in
the answer.
"""

from __future__ import annotations

from ..diagnostics import GUARANTEES

# the state-changing verbs and the door each one records
DOORS = {
    "revl_swap": "swap",
    "revl_load": "load",
    "revl_update_apply": "update",
}

# the gate codes, recorded as themselves: every guarantee the compiler
# checks (derived, so a new guarantee is counted without an edit here), the
# admission profile's routing rule and the termination checks
GATE_CODES = frozenset(GUARANTEES) | {"R2", "L1", "L4"}

# a `REVL` diagnostic in one of these categories is an admission decision
_GATE_CATEGORIES = frozenset({"blast-radius", "lease", "quarantine"})

# an answer-level code that is the swap gate refusing the candidate
_GATE_ANSWER_CODES = frozenset({"SERVED_SURFACE_CHANGED"})


def _first_error(payload: dict) -> dict | None:
    for diagnostic in payload.get("diagnostics") or []:
        # a diagnostic without a severity is an error: the server's refusal
        # builders write one and nothing else, and a warning always says so
        if isinstance(diagnostic, dict) and \
                diagnostic.get("severity", "error") == "error":
            return diagnostic
    return None


def admission_of(verb: str, payload) -> tuple[str, str | None, str] | None:
    """`(code, category, door)` when `payload` is a gate's refusal of the
    candidate `verb` offered, else ``None``."""
    door = DOORS.get(verb)
    if door is None or not isinstance(payload, dict):
        return None
    if payload.get("ok") is not False:
        return None
    if payload.get("code") in _GATE_ANSWER_CODES:
        diagnostic = _first_error(payload) or {}
        return str(payload["code"]), diagnostic.get("category"), door
    diagnostic = _first_error(payload)
    if diagnostic is None:
        return None
    code = str(diagnostic.get("code") or "")
    category = diagnostic.get("category")
    if code in GATE_CODES:
        return code, category, door
    if code == "REVL" and category in _GATE_CATEGORIES:
        return f"REVL:{category}", category, door
    return None


def observe(session, verb: str, payload) -> None:
    """Append one ``admission`` event to the session's trace when `payload`
    is a gate refusal of a state-changing verb and the live driver records a
    trace. A session with no live driver, or one not tracing, records
    nothing."""
    found = admission_of(verb, payload)
    if found is None:
        return
    driver = getattr(session, "_driver", None)
    if driver is None or not getattr(driver, "tracing", False):
        return
    code, category, door = found
    driver.record_admission(code, category, door)
