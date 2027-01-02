"""The `deterministic` audit profile (`revl audit --profile deterministic`).

The first slice of a deterministic subset (docs/design/deterministic-profile.md).
A component is in the profile when nothing reachable from it reads an ambient
source: the clock (a host extern that reads time, or an `every`/`after`
timer), the network, the filesystem, randomness, the process environment, or
host code whose effects the compiler cannot see. Such a component can be run
again on the same inputs and give the same result.

`extern pure` does not admit a host body: it is the author's claim about code
the compiler cannot read (DESIGN.md, `extern pure`), so every host extern the
component reaches is listed, classified by its declared capability scope, its
name and its host body text, and anything not recognised is `host`.

The report also lists every loop and every recursion reachable from the
component whose iteration count `cardinality` cannot bound. In this slice they
are reported, not refused: the step model that would bound them is a design
note, not a metering implementation.

The analysis reads the IR only. A program compiled without asking for the
profile is untouched.
"""

from __future__ import annotations

import re

PROFILE = "deterministic"

_NETWORK_HEADS = frozenset({"net", "http", "socket", "a2a"})
_FS_HEADS = frozenset({"fs"})

# checked in order; the first rule that matches names the category
_NAME_RULES = (
    ("time", re.compile(r"now|clock|time|monotonic|sleep|date")),
    ("randomness", re.compile(r"rand|uuid|nonce|entropy")),
    ("environment", re.compile(r"(^|_)env(_|$)|environ")),
)

_BODY_RULES = (
    ("time", re.compile(
        r"\bimport time\b|\bfrom time\b|\btime\.|datetime|Date\.now|"
        r"performance\.now|System\.currentTimeMillis|Instant\.now|"
        r"SystemTime|time\.Now")),
    ("randomness", re.compile(
        r"\bimport random\b|\bfrom random\b|\brandom\.|\bsecrets\b|urandom|"
        r"Math\.random|getRandomValues|randomUUID|rand::")),
    ("network", re.compile(
        r"\bsocket\b|urllib|\brequests\b|http\.client|\bfetch\(|"
        r"XMLHttpRequest|net/http")),
    ("filesystem", re.compile(
        r"\bopen\(|os\.path|pathlib|shutil|os\.(remove|makedirs|listdir|rename)|"
        r"readFileSync|writeFileSync|std::fs")),
    ("environment", re.compile(r"os\.environ|getenv|process\.env|std::env")),
)

_REASONS = {
    "time": "reads the clock",
    "randomness": "reads a source of randomness",
    "network": "crosses the network",
    "filesystem": "reads or writes the filesystem",
    "environment": "reads the process environment",
    "host": "host code whose effects the compiler cannot check",
}


def extern_category(ext: dict | None) -> str:
    """The ambient source one host extern reaches: its declared capability
    scope first, then its name, then its host body text; `host` when none of
    them says, because opaque host code is not shown to be deterministic."""
    if ext is None:
        return "host"
    heads = {str(token).split("(", 1)[0].split(".", 1)[0]
             for token in ext.get("capabilities") or ()}
    if heads & _NETWORK_HEADS:
        return "network"
    if heads & _FS_HEADS:
        return "filesystem"
    name = str(ext.get("name") or "").lower()
    for category, rule in _NAME_RULES:
        if rule.search(name):
            return category
    for _tier, text in sorted((ext.get("bodies") or {}).items()):
        if not isinstance(text, str):
            continue
        for category, rule in _BODY_RULES:
            if rule.search(text):
                return category
    return "host"


def _timer_steps(node, out: list) -> None:
    if isinstance(node, dict):
        if node.get("step") == "timer":
            out.append(node)
        for value in node.values():
            _timer_steps(value, out)
    elif isinstance(node, list):
        for value in node:
            _timer_steps(value, out)


def deterministic_report(ir: dict) -> dict:
    """`{"profile", "refused", "components": {name: {"ambient", "unbounded"}}}`.

    `ambient` lists each ambient source reachable from the component
    (`category`, `name`, `reason`); `refused` is true when any component has
    one. `unbounded` lists each loop or recursion reachable from it that
    `cardinality` cannot bound (`kind`, `function`, `reason`)."""
    from .boundary import (  # noqa: PLC0415 — lazy, like cardinality
        _UNKNOWN_DISPATCH, _boundary, _extern_reachability, _fn_call_names)
    from .cardinality import _cert_reason, _certify_recursion  # noqa: PLC0415
    from .emission_analysis import _calls_in, _emitting_extern_names  # noqa: PLC0415
    from .lower import _find_loop_step  # noqa: PLC0415

    boundary = _boundary(ir)
    reach = _extern_reachability(ir)
    extern_by_name = {ext["name"]: ext for ext in ir.get("externs") or []}
    fns = ir.get("functions") or []
    if isinstance(fns, dict):
        fns = list(fns.values())
    fn_by_name = {fn.get("name"): fn for fn in fns}
    fn_names = set(fn_by_name)
    direct: dict[str, set] = {}
    for name, decl in fn_by_name.items():
        called: set = set()
        _fn_call_names(decl.get("body") or [], called)
        direct[name] = called & fn_names

    def closure(starts) -> set:
        seen = set(starts)
        stack = list(starts)
        while stack:
            for succ in direct.get(stack.pop(), ()):
                if succ not in seen:
                    seen.add(succ)
                    stack.append(succ)
        return seen

    recursive = {name for name in fn_names if name in closure(direct[name])}
    has_loop = {name for name, decl in fn_by_name.items()
                if _find_loop_step(decl.get("body") or []) is not None}
    fn_caps_map = _emitting_extern_names(fns, ir.get("externs") or [])
    types = ir.get("types") or {}
    uncertified: dict[str, str | None] = {}

    def recursion_gap(name: str) -> str | None:
        """Why the recursion through `name` has no certified bound, or None
        when `cardinality`'s decreasing-fuel certification accepts it."""
        if name not in uncertified:
            cert = _certify_recursion(
                name, fn_by_name[name], direct, recursive, closure({name}),
                reach, fn_caps_map, has_loop, _UNKNOWN_DISPATCH, types=types)
            uncertified[name] = (None if cert.get("ok")
                                 else _cert_reason(cert.get("reason_kind"), name))
        return uncertified[name]

    components: dict[str, dict] = {}
    for comp in ir.get("components") or []:
        name = comp["name"]
        body = comp.get("body") or []
        ambient = []
        for ext in (boundary.get(name) or {}).get("externs") or []:
            if ext["name"] == _UNKNOWN_DISPATCH:
                ambient.append({
                    "category": "host", "name": _UNKNOWN_DISPATCH,
                    "reason": "a first-class function dispatch; what runs "
                              "is not statically nameable"})
                continue
            category = extern_category(extern_by_name.get(ext["name"]))
            ambient.append({"category": category, "name": ext["name"],
                            "reason": _REASONS[category]})
        timers: list = []
        _timer_steps(body, timers)
        for step in timers:
            ambient.append({
                "category": "time",
                "name": f"{step.get('mode')} {step.get('interval_ms')}ms",
                "reason": "a timer fires on the clock"})
        ambient.sort(key=lambda s: (s["category"], s["name"]))

        starts: set = set()
        _fn_call_names(body, starts)
        _calls_in(body, starts, values=starts)
        unbounded = []
        if _find_loop_step(body) is not None:
            unbounded.append({
                "kind": "loop", "function": None,
                "reason": f"a `while`/`for` loop in component `{name}` has "
                          "no static iteration bound"})
        for fname in sorted(closure(starts & fn_names)):
            if fname in has_loop:
                unbounded.append({
                    "kind": "loop", "function": fname,
                    "reason": f"a `while`/`for` loop in `{fname}` has no "
                              "static iteration bound"})
            if fname in recursive:
                gap = recursion_gap(fname)
                if gap is not None:
                    unbounded.append({"kind": "recursion", "function": fname,
                                      "reason": gap})
        components[name] = {"ambient": ambient, "unbounded": unbounded}

    return {"profile": PROFILE,
            "refused": any(c["ambient"] for c in components.values()),
            "components": components}


def render(report: dict) -> str:
    """The human rendering of `deterministic_report`."""
    verdict = "REFUSED" if report["refused"] else "accepted"
    lines = [f"deterministic profile: {verdict}"]
    for name, entry in report["components"].items():
        lines.append(f"\ncomponent {name}")
        if not entry["ambient"]:
            lines.append("  ambient sources: none")
        for source in entry["ambient"]:
            lines.append(f"  ambient {source['category']}: {source['name']} "
                         f"({source['reason']})")
        for row in entry["unbounded"]:
            where = row["function"] or f"component {name}"
            lines.append(f"  unbounded {row['kind']}: {where} ({row['reason']})")
    return "\n".join(lines)
