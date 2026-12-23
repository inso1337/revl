"""What a run says about components that did not come up (issues #3436, #4128).

One wording and one rule for every `revl run` path that reports it (the py
driver, `run_ts`, `run_java`): a component that ended FAILED fails the run, and
each component left PENDING behind it is named with the failed component it
waits on. A component that is PENDING with no failed component above it is
still waiting for something that may arrive; it is not a failure and is not
named here.
"""

from __future__ import annotations

import sys


def _required_providers(ir: dict) -> dict[str, list]:
    """component -> the provider of each key it needs before it can start, or
    ``None`` for a key nothing in the composition provides. A routed key is
    left out: its router resolves it per call, so it never holds a start back."""
    from .query import Composition  # noqa: PLC0415 - lazy: query imports lower

    index = Composition(ir)
    out: dict[str, list] = {}
    for comp in ir.get("components") or []:
        name = comp["name"]
        routed = comp.get("routes") or {}
        out[name] = [index.provider(name, key)
                     for key in comp.get("requires") or {} if key not in routed]
    return out


def split_down(ir: dict, down) -> tuple[list[str], list[str]]:
    """Split the components that did not come up into ``(failed, pending)``,
    for a runtime that has no PENDING state (cordis4j raises for an unmet
    requirement as it does for a failed body). A component whose required
    provider is absent or also down never had a chance to start: PENDING. The
    others failed on their own."""
    down = list(down)
    needs = _required_providers(ir)
    pending = [name for name in down
               if any(p is None or p in down for p in needs.get(name, []))]
    return [name for name in down if name not in pending], pending


def waits_on_failed(ir: dict, failed, pending) -> dict[str, list[str]]:
    """Each PENDING component that waits, directly or through other PENDING
    components, on a FAILED one -> the failed components at the root."""
    needs = _required_providers(ir)
    out: dict[str, list[str]] = {}
    for name in pending:
        roots: list[str] = []
        seen = {name}
        todo = list(needs.get(name, []))
        while todo:
            provider = todo.pop(0)
            if provider is None or provider in seen:
                continue
            seen.add(provider)
            if provider in failed:
                roots.append(provider)
            elif provider in pending:
                todo.extend(needs.get(provider, []))
        if roots:
            out[name] = roots
    return out


def describe(failed, blocked: dict[str, list[str]]) -> list[str]:
    """The clauses of the run's closing `error:` line; empty for a clean run."""
    clauses = []
    if failed:
        clauses.append("component(s) FAILED: " + ", ".join(failed))
    if blocked:
        clauses.append("component(s) left PENDING: " + ", ".join(
            f"{name} (waits on {' and '.join(roots)})"
            for name, roots in blocked.items()))
    return clauses


def child_exit_code(ir: dict, failed, pending, proof_out: dict | None) -> int:
    """The exit code of a `--once` child run that completed its round-trip and
    proved no residue: 1, with the reason on stderr, when a component FAILED.
    ``proof_out`` is told, so the fault sweep (which arms the failure itself)
    can tell this from a run that did not complete."""
    if not failed:
        return 0
    print("error: " + "; ".join(describe(
        failed, waits_on_failed(ir, failed, pending))), file=sys.stderr, flush=True)
    if proof_out is not None:
        proof_out["componentsFailed"] = True
    return 1
