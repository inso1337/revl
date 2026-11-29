"""Admission rejections on a live session's trace (issue #2730 slice 3).

`server.handle` calls `observe` once per finished `tools/call`. When the verb
is one that would have changed the running composition had its gate admitted
the candidate (`revl_swap`, `revl_load`, `revl_update_apply`) and the answer is
a gate refusal, one ``admission`` event is appended to the driver's causal
trace, if the session records one.

A gate refusal is an answer with `ok: false` whose first error diagnostic
carries a code, excluding the server's own refusal families (categories
`usage`, `session`, `internal`). An operator denial carries a refusal code and
no diagnostic code, so it is not counted either. The filter is on the presence
of a code rather than on one category because a swap refused for a provision
conflict (G2) or a cycle is a rejection of the candidate whatever category the
compiler gives it.

Questions are never counted: `revl_check` and `revl_admit` change nothing, and
counting them would let any caller add rejections to the running
composition's trace by sending junk candidates. Recording changes nothing in
the answer.
"""

from __future__ import annotations

# the state-changing verbs and the door each one records
DOORS = {
    "revl_swap": "swap",
    "revl_load": "load",
    "revl_update_apply": "update",
}

# the server's own refusal families: not a verdict about the candidate
_NOT_GATE = frozenset({"usage", "session", "internal"})


def admission_of(verb: str, payload) -> tuple[str, str | None, str] | None:
    """`(code, category, door)` when `payload` is a gate's refusal of the
    candidate `verb` offered, else ``None``."""
    door = DOORS.get(verb)
    if door is None or not isinstance(payload, dict):
        return None
    if payload.get("ok") is not False:
        return None
    for diagnostic in payload.get("diagnostics") or []:
        if not isinstance(diagnostic, dict):
            continue
        if diagnostic.get("severity", "error") != "error":
            continue
        code = diagnostic.get("code")
        if not code:
            return None
        category = diagnostic.get("category")
        if category in _NOT_GATE:
            return None
        return str(code), category, door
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
