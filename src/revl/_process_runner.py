"""One process of a placement composition (spawned by src/revl/placement.py).

Reads a spec (argv[1] -> JSON) describing this process's slice of the
composition, and brings it up on a cordis-py Context:

  * load the keys it must consume from other processes as bridge proxies —
    each same-composition proxy is first RE-ADMITTED against this process's
    own running manifest (item 337 Seam 2, `_boot_wiring_decision`) before it
    is wired; a proxy that fails admission is refused, never wired, and the
    refusal FAILS THE BOOT (`BootRefused`: no `UP`, non-zero exit) rather than
    leaving a half-dead composition behind;
  * load its own components (in IR load order);
  * serve the keys it provides that other processes need;
  * run any probe expressions against its provided services;
  * hold until SIGTERM, then tear down (consumers first) and exit.

While it holds, it also reads newline-delimited JSON *control* commands on
stdin — the channel `revl swap <component> --to <backend>` uses to drive a
live migration (docs/swap.md). The command it always understands:

  {"op": "repoint", "key": "<k>", "socket": "<successor.sock>"}

  {"op": "repoint", "key": "<k>", "socket": "<successor.sock>",
   "component": "<c>", "backend": "<tier>",
   "gate_version": {"api": "...", "language": "...", "frontier": "..."}}

which re-points the proxy for `<k>` from its current provider to a successor
serving at `<socket>` — a *planned cutover*, not the peer-death withdrawal a
provider vanishing would trigger (`bridge._Client.repoint`). The `component`
and `backend` fields carry the admissible identity of the successor so this
process can RE-ADMIT it against its own running manifest before accepting the
cutover (item 337, `_repoint_decision`); a socket-only repoint with no such
reference is refused fail-closed. The wire's `component` is only a SELECTOR,
never an authorization: this process binds it to `<k>` against its own manifest
(`_providers_of`) and sanctions `<socket>` against its own placement directory
(`_sanction_address`) before the cutover is applied, so a selector naming an
unrelated component, or an address the receiver does not sanction, is refused.
`gate_version` names the gate SURFACE that admitted the successor upstream; the
receiver compares it against its own (`_gate_surface_compatible`) and refuses a
crossing whose gate `api` differs from its own, so two ends that do not cover
the same surface never trust each other's agreement (item 337 seam identity).
The process acknowledges an accepted repoint with `[name] REPOINTED <k> -> <socket>`.

Under `revl run --placement --wal` the spec carries `wal`, this process's own
write-ahead log (issue #1477, `_ProcessWal`), and a second command applies:

  {"op": "commit-wal"}

which the conductor sends once every process is UP. It stamps the WAL's
`activation-complete` and is acknowledged with `[name] WAL COMMITTED`.

All output is line-prefixed with the process name so the conductor can
interleave several of these into one readable log. `[name] UP` marks a process
fully loaded; `[name] DOWN` marks a clean teardown, followed by a per-process
no-residue proof (`[name] residue ...`) so a provider torn down by a swap
proves it left nothing behind.
"""

from __future__ import annotations

import ast
import asyncio
import contextvars
import json
import os
import signal
import sys
import threading
import time
import types
import uuid
from pathlib import Path

from ._paths import backends_root, python_backend_emitter


# item 443: how often an ARMED process re-reads the latch, and the status it
_ESTOP_POLL = 0.05
_ESTOP_EXIT = 75


# ---------------------------------------------------------------------------
# the runner's own redaction funnel (issue #814; advisory GHSA-4x4q-296m-9x9x)
#
# `runtime._record` funnels every host-trace event through
# `confidential.redact_text` at ONE choke point; the bridge funnels every seam
# reply through `seam_failure`. This runner's own log channels — the probe
# lines, the E-Stop inventory, and any exception text this process is about to
# print — sat OUTSIDE both funnels, so a value a declared `Secret[T]` marking
# had registered reached the operator console verbatim on exactly the paths
# the composition's own code never sees. The funnel reads the SAME registry
# the runtime marks (`confidential` ships next to `runtime.py`, with the same
# path-loaded fallback), so a marking registered anywhere in this process is
# honoured here too: one marking, one set of remembered values, one more sink.
#
# `main()`'s catch-all is the same rule applied to the LAST unguarded channel:
# an exception this process does not otherwise catch used to escape as a bare
# traceback to stderr, which the conductor merges verbatim (stderr=STDOUT).
# A traceback is also unreadable noise in an interleaved log; one redacted
# line, exit non-zero, keeps the failure machine-visible without it.

_FUNNEL = None


def _funnel():
    """The `confidential` module, imported through the same trusted-loader
    window the runtime uses — with the path-loaded fallback for the suites
    that load this file by absolute path."""
    global _FUNNEL
    if _FUNNEL is None:
        backend_dir = str(backends_root() / "python")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        try:
            import confidential  # noqa: PLC0415
        except ModuleNotFoundError:  # pragma: no cover — path-loaded runner
            import importlib.util
            _spec = importlib.util.spec_from_file_location(
                "confidential", os.path.join(backend_dir, "confidential.py"))
            confidential = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(confidential)
            sys.modules.setdefault("confidential", confidential)
        _FUNNEL = confidential
    return _FUNNEL


def _redact(text: str) -> str:
    """Registered-secret scrub for free-form text this process prints."""
    out = _funnel().redact_text(text)
    return out if isinstance(out, str) else text


def redact_text(text: str) -> str:
    """The same scrub, for free-form text another module hands back to a
    caller. `mcp.session._fiber_activation_error` reads the exception cordis
    recorded on a FAILED fiber with it (issue #3142): that text came from a
    host body rather than from revl, so it can quote a registered `Secret[T]`
    value, and `revl_load` / `revl_state` return it. One registry, one funnel,
    one more sink."""
    return _redact(text)


def _redact_call(text: str, args) -> str:
    """The two-stage funnel (item 421 F5) for a failure text this process
    prints on its OWN behalf: the call's own argument values first, then the
    registered secrets — the same contract `bridge.seam_failure` gives a wire
    reply, applied to the runner's in-process error channel."""
    out = _funnel().redact_call_text(text, args)
    return out if isinstance(out, str) else text


def _funnel_line(text: str) -> None:
    """Emit one free-form console line through the same registry funnel.

    issue #814: `run()`'s `log()` funnels the CHANNEL-format lines (`probe`,
    `host`, `serve`, ...), but three more kinds of line are matched
    STRUCTURALLY by the conductor instead of carrying channel fields, so they
    cannot be composed by `log()`:

      * `[name] UP` and `[name] DOWN`: compared exactly by `placement.pump`,
      * `[name] HALTED <json>`: `startswith` plus `json.loads` (item 443,
        printed by `_estop_watch`),
      * `[name] REPOINTED <key> -> <socket>`: matched by `_re_repoint`.

    They are composed here instead. The scrub is identity for a line holding
    none of the registered secrets, so the bytes the conductor's parser sees
    are unchanged unless the line really carried one. The residue report is
    parsed by nobody; it goes through here with the rest.
    """
    print(_redact(text), flush=True)


def _estop_watch(name: str, runtime_mod, poll: float = _ESTOP_POLL) -> None:
    """The child half of the operator E-Stop (docs/design/443-estop.md).

    A crossing seam already refuses the moment the latch is armed, so an
    ACTIVE process halts by itself. An IDLE one — parked waiting to be stopped
    — crosses nothing, and would sit there through the emergency. This watcher
    closes that gap: it engages the halt on the button, prints the in-flight
    inventory the conductor merges into its report, and then dies where it
    stands.

    `os._exit` is the point, not a shortcut. A normal exit would run the LIFO
    teardown — replaying inverses, flushing deferred emissions, printing a
    residue proof — which is exactly the graceful unwind an E-Stop exists to
    NOT do. The entries stay stranded, their WAL descriptors stay on disk with
    no discharge behind them, and `revl recover` reads them back, because an
    E-Stop is deliberately shaped to look like a crash to the recovery path."""
    while True:
        record = runtime_mod.estop_from_latch()
        if record is not None:
            inventory = {
                "process": name,
                "verdict": "halted",
                "reason": record.get("reason"),
                "operator": record.get("operator"),
                "activations": record.get("activations") or [],
                # the at-most-one dispatched-and-unconfirmed crossing per
                # activation, and every entry registered but never attempted
                "inFlight": record.get("inFlight") or [],
                "stranded": record.get("stranded") or [],
                "resumable": False,
            }
            # issue #814: the inventory's `stranded` entries carry the repr of
            # each stranded resource (runtime._strand_registered), which can
            # embed a connection string or handle — funnel it like every other
            # line this process prints.
            _funnel_line(f"[{name}] HALTED {json.dumps(inventory)}")
            sys.stdout.flush()
            os._exit(_ESTOP_EXIT)  # noqa: SLF001 — no teardown, by design
        time.sleep(poll)


def _start_estop_watch(name: str, runtime_mod) -> threading.Thread:
    """Start the E-Stop watcher for this process (`_estop_watch`), carrying the
    calling thread's context: the runtime's trace is context-local (issue
    #3380), so the halt the watcher engages from the latch records its console
    line like every other host event only if the watcher's thread has the
    trace `run()` installed."""
    thread = threading.Thread(target=contextvars.copy_context().run,
                              args=(_estop_watch, name, runtime_mod),
                              name="revl-estop", daemon=True)
    thread.start()
    return thread


def _eval_probe(expr: str, namespace: dict, args_out: list | None = None,
                reasons: dict | None = None):
    """Evaluate one probe: `key.method(literal, ...)` — and nothing else.

    A placement file is *data*, not a program. Probes are therefore parsed and
    dispatched, never `eval`'d: the admitted grammar is exactly the one the
    rust backend already required (`placement.py::_parse_probe`) — one method
    call on one key this process holds, with literal arguments
    (`ast.literal_eval`). No builtins, no imports, no attribute chains, no
    expressions. Anything else is refused with a message naming the form.

    `reasons` maps a held key with no live value to why (issue #1513: a key
    isolated in several realms, or an inactive provider in a named realm), so
    the refusal names the realm instead of reporting a missing method.
    """
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"cannot parse probe (expected key.method(arg, ...)): {exc}") from exc
    call = tree.body
    if (not isinstance(call, ast.Call)
            or not isinstance(call.func, ast.Attribute)
            or not isinstance(call.func.value, ast.Name)
            or call.keywords):
        raise ValueError("probe must be of the form key.method(arg, ...)")
    key, method = call.func.value.id, call.func.attr
    if key not in namespace:
        held = ", ".join(sorted(namespace)) or "none"
        raise ValueError(f"{key!r} is not a key this process holds (holds: {held})")
    try:
        args = [ast.literal_eval(arg) for arg in call.args]
    except ValueError as exc:
        raise ValueError(f"probe arguments must be literals ({exc})") from exc
    if args_out is not None:
        # issue #814: hand the parsed literals back so the caller's error path
        # can run the two-stage funnel (the call's own argument values first)
        # even when the DISPATCH raises after the parse succeeded.
        args_out.extend(args)
    if namespace[key] is None and (reasons or {}).get(key):
        raise ValueError(reasons[key])
    target = getattr(namespace[key], method, None)
    if not callable(target):
        raise ValueError(f"{key!r} has no method {method!r}")
    return target(*args)


class BootRefused(RuntimeError):
    """This process REFUSED to wire one or more of its boot-time seams and can
    therefore not come up (item 337 Seam 2).

    A refusal at the REPOINT seam leaves a healthy composition running — the
    proxy keeps its current target, no blip — so a log line is the right
    weight there. A refusal at the BOOT seam has no healthy prior state to fall
    back on: the consumer's own components were compiled against a dependency
    that is now unwired, so every call into it fails at runtime with a
    `'<key>' has no method ...`. Continuing produced a half-dead composition
    that still printed `UP` and still exited 0, which is the failure mode that
    let a broken seam ship. So a refused boot proxy is a BOOT FAILURE: the
    process names every refused key, never prints `UP`, and exits non-zero, and
    the conductor's own `--once` gate ("processes did not come up") turns that
    into a non-zero `revl run --placement` exit.
    """


def _install_model_schedule(spec: dict) -> None:
    """Re-derive this host's model schedule and install it (item 515).

    The conductor hands the schedule in `spec["modelSchedule"]`. This process
    recomputes it from `spec["files"]`, its own components and the host's
    declared devices carried in the same entry, and refuses to boot on a
    missing schedule, an unexpected one, or any difference, so the device a
    role is answered with at run time (`revl.model_placement`) is one the
    composition's own files lead to. A host that routes no model action was
    handed nothing and installs nothing.
    """
    from revl import model_placement, model_schedule  # noqa: PLC0415
    name = spec["name"]
    try:
        resident = model_schedule.verify_handoff(
            spec["files"], name, spec.get("components") or [],
            spec.get(model_schedule.SPEC_KEY))
    except model_schedule.ScheduleRefusal as exc:
        raise BootRefused(f"[{name}] BOOT REFUSED: {exc}") from None
    if resident is not None:
        # the entry's devices were validated by `verify_handoff` above
        classes = {d["name"]: d["device"]
                   for d in (spec.get(model_schedule.SPEC_KEY) or {})
                   .get("devices") or ()}
        model_placement.install(name, resident, classes)


def _open_model_hosts(spec: dict, running_ir: dict, log) -> dict:
    """Bind, provide-ready and OPEN this process's model hosts (item 515 S2).

    The conductor names the provider configuration in `spec["providers"]`.
    The keys served here are re-derived from this process's own components
    and the composition's files rather than read off the spec, and the
    configuration is checked again against the program's placement. Opening a
    host acquires the provision of each managed role it routes to, which loads
    the member on the device `revl.model_placement` answers, the one the
    schedule installed just before chose. Any refusal is a refused boot, and
    whatever was loaded before it is unloaded again first.
    """
    from revl import model_placement, providers  # noqa: PLC0415
    from revl.errors import RevlError  # noqa: PLC0415
    name = spec["name"]
    own = set(spec.get("components") or ())
    try:
        every = providers.bind_for_run(running_ir, spec["files"],
                                       spec["providers"])
        needed = {key for comp in running_ir.get("components") or ()
                  if comp.get("name") in own
                  for key in (comp.get("requires") or {}) if key in every}
        hosts = {key: every[key] for key in sorted(needed)}
        providers.open_hosts(hosts)
    except (providers.ProviderConfigError, providers.PlacementRefused,
            providers.ProviderError, providers.ProvisionRefused,
            model_placement.ModelPlacementRefused, RevlError,
            OSError) as exc:
        raise BootRefused(f"[{name}] BOOT REFUSED: {exc}") from None
    for line in providers.provision_summaries(hosts):
        log("model", "provision", line)
    return hosts


async def _close_model_hosts(hosts: dict, disposers: list, log) -> dict:
    """Withdraw the model hosts, release their provisions, and return the
    residue (`{role: [problem, ...]}`), empty when every member is gone."""
    from revl import providers  # noqa: PLC0415
    for dispose in reversed(disposers):
        try:
            joined = dispose._join() if hasattr(dispose, "_join") else dispose()
            if hasattr(joined, "__await__"):
                await joined
        except Exception as exc:  # noqa: BLE001 - the residue proof reports it
            log("model", "withdraw", f"failed: {type(exc).__name__}: {exc}")
    disposers.clear()
    for failure in providers.close_hosts(hosts):
        log("model", "release", f"failed: {failure}")
    for line in providers.provision_summaries(hosts):
        log("model", "provision", line)
    return providers.provision_residue(hosts)


def _has_provisions(hosts: dict) -> bool:
    from revl import providers  # noqa: PLC0415
    return providers.has_provisions(hosts)


def _load_module(ir: dict, wal: "_ProcessWal | None" = None) -> types.ModuleType:
    # the python backend's own emitter, never whichever backend directory is
    # first on sys.path for the bare name `emit` (issues #1449, #2204)
    emit = python_backend_emitter()

    source = emit.emit(ir)
    module = types.ModuleType("revl_proc_mod")
    sys.modules[module.__name__] = module
    exec(compile(source, "<revl-proc>", "exec"), module.__dict__)
    if wal is not None:
        # between exec and plugin, as the single-process driver does it: the
        # recorder replaces each component's `apply`, and a fiber's context
        # chain is fixed at plugin time.
        wal.open(module, source, ir)
    return module


class _ProcessWal:
    """This process's own write-ahead log under `revl run --placement --wal`
    (issue #1477).

    One WAL per process, written by the same `replay.Recorder` the
    single-process driver uses, so `revl recover` reads it with no new reader.
    It is opened before activation, so every crossing is written ahead of it
    mattering. Its `activation-complete` marker is NOT stamped when this
    process's own components finish: a placement's activation is the whole
    composition's, so the marker waits for the conductor's `commit-wal`
    command, which it sends only once every process is UP. A crash before that
    leaves every process's WAL uncommitted, and recover rolls all of them back,
    as it would the same composition run in one process."""

    def __init__(self, path: str, components: list, *,
                 process: str = "", run: "int | None" = None) -> None:
        self.path = path
        self.components = list(components)
        self.process = process
        self.run = run
        self.recorder = None
        self.committed = False

    def mark_up(self) -> None:
        """Record that this process is up, just before it prints `UP` (issue
        #3234): the record `revl recover` requires before it trusts the
        placement index's `committed` line for this process."""
        self.recorder.wal.record_process_up(self.process, self.run,
                                            self.components)

    def open(self, module, source: str, ir: dict) -> None:
        import replay  # noqa: PLC0415  backend dir already on sys.path

        self.recorder = replay.Recorder(ir)
        self.recorder.register_source("<revl-proc>", source)
        self.recorder.activation_origin()
        self.recorder.timelines.clear()
        self.recorder.instrument(module, ir)
        self.recorder.open_wal(self.path, 1)

    def commit(self) -> None:
        if not self.committed:
            self.recorder.commit_wal(self.components)
            self.committed = True

    def close(self) -> None:
        """Close at an orderly teardown. `run-complete` only after a commit:
        an orderly stop of a placement that never came fully UP is an
        activation that did not finish, which is what a WAL with no
        `activation-complete` says."""
        self.recorder.close_wal(clean=self.committed)


# ---------------------------------------------------------------------------
# item 337 admission seams: the anchors the RECEIVER holds on its own.
#
# Mesh property 1 (docs/design/337-polyglot-admission-mesh.md:94) is that every
# input to a seam decision is receiver-controlled: "the wire supplies only which
# component to re-admit and onto which tier". A selector is therefore not an
# authorization. Two things must be receiver-derived beyond the manifest itself:
#
#   * the BINDING of the selector to the key whose proxy moves — otherwise any
#     admissible (component, backend) pair in the composition is a pass token
#     for ANY key;
#   * the ADDRESS the proxy is actually pointed at — the address IS the whole
#     effect of a repoint or a boot wiring, so admitting a selector and then
#     applying an unjudged address judges the wrong thing entirely.
#
# `_providers_of` supplies the first, `_seam_anchor` + `_sanction_address` the
# second. All three read only state this process already holds: its own
# compiled manifest, and the placement directory it was handed its own spec in.
# ---------------------------------------------------------------------------


def _providers_of(running_ir: dict, key: str) -> set[str]:
    """The components of THIS process's own running manifest that provide `key`.

    The same key -> component map `placement.py` builds (`key_component`,
    `placement.py:1742`), recomputed here from `running_ir =
    compile_cached(spec["files"], PLACEMENT_BOOT_FLAGS)` rather than believed
    off the wire. It answers
    two receiver-derived questions: is the selector the wire named genuinely the
    provider of this key, and — since a key this composition provides nowhere is
    by definition not a member of it — is a proxy a same-composition seam at
    all. The `remote` flag is never consulted for the latter: a flag is wire
    state, and a same-composition key carrying `remote: true` must not skip the
    gate.
    """
    return {c["name"] for c in (running_ir.get("components") or [])
            if key in (c.get("provides") or {})}


def _tls_identity(tls) -> tuple | None:
    """The (cert, key, ca, identity) a seam's mTLS block presents, realpath'd —
    or None when the block is absent or incomplete. `server_hostname` is
    deliberately excluded: it legitimately differs per peer (`placement.py`
    `_sni`), while the identity material does not."""
    if not isinstance(tls, dict):
        return None
    cert, key, ca, identity = (tls.get("cert"), tls.get("key"),
                               tls.get("ca"), tls.get("identity"))
    if not (cert and key and ca and identity):
        return None
    return (os.path.realpath(str(cert)), os.path.realpath(str(key)),
            os.path.realpath(str(ca)), str(identity))


def _seam_anchor(spec: dict, spec_path=None) -> dict:
    """The address anchors this process holds INDEPENDENTLY of any one seam
    entry, computed once at boot. Returns `{"dir": <placement dir or None>,
    "tls": <this process's own mTLS identity or None>}`.

    * `dir` is the directory this process was handed its OWN spec in
      (`argv[1]`), which the conductor creates with `mkdtemp` at 0700 and is the
      only place it ever binds a seam socket (`placement.py:1751-1754`,
      `2316`, and the swap successor's `new_sock`, `2427`). It comes from the
      exec'd argv, never from the spec JSON, so an edit to the JSON cannot move
      it — that is exactly what makes it a receiver-side anchor for a UDS
      address.
    * `tls` is the one mTLS identity this process itself presents on network
      seams; placement stamps the SAME `certs[pname]` material on this process's
      `serve` endpoint and on every network proxy it holds
      (`placement.py:1961-1969`), so a unanimous value is this receiver's own
      trust anchor. Disagreement (an injected entry carrying foreign material)
      collapses it to None, which refuses every network seam — fail closed.
    """
    directory = None
    if spec_path:
        directory = os.path.realpath(os.path.dirname(os.path.abspath(str(spec_path))))
    blocks = [((spec.get("serve") or {}).get("endpoint") or {}).get("tls")]
    for info in (spec.get("proxies") or {}).values():
        if isinstance(info, dict) and isinstance(info.get("endpoint"), dict):
            blocks.append(info["endpoint"].get("tls"))
    identities = {ident for ident in (_tls_identity(b) for b in blocks) if ident}
    return {"dir": directory, "tls": identities.pop() if len(identities) == 1 else None}


def _sanction_address(target, anchor: dict | None) -> str | None:
    """Judge the ADDRESS a proxy is about to be pointed at against what this
    receiver independently sanctions. Returns None when sanctioned, else the
    reason to REFUSE.

    A local UDS seam is sanctioned by containment in this process's own
    placement directory: the conductor binds every seam socket there and nowhere
    else, the directory is 0700, and the receiver learned it from its argv
    rather than from the spec. `/tmp/attacker.sock` is therefore not an address
    this receiver sanctions, whoever named it.

    A network seam is sanctioned by this process's own mTLS trust anchor: the
    receiver cannot enumerate the composition's machines (the addresses live in
    the placement manifest, which it does not hold), but it does hold the
    identity + CA it was itself issued, and a network seam is by construction
    "the two processes that hold CA-signed certs" (`bridge.TlsConfig`), not
    whoever can reach a port. An endpoint with no mTLS material, or material
    that is not this process's own, is refused. THE HONEST LIMIT, named rather
    than smuggled past: a spec edit that copies this process's own material onto
    a foreign host:port passes this check and is then stopped one layer down, at
    the handshake, because the foreign host holds no CA-signed leaf.

    Indeterminate is a refusal in both shapes: no placement directory, or no
    single mTLS identity of its own, means the receiver cannot sanction the
    address and therefore does not.
    """
    if isinstance(target, str):
        target = {"socket": target}
    if not isinstance(target, dict):
        return "seam target is neither a socket path nor an endpoint mapping"
    anchor = anchor or {}
    if target.get("host") is None:
        path = target.get("socket") or target.get("path")
        if not path:
            return "seam target carries no address; refused fail-closed (item 337)"
        anchor_dir = anchor.get("dir")
        if not anchor_dir:
            return ("receiver holds no placement directory of its own to sanction a "
                    "socket address against; refused fail-closed (item 337)")
        path = str(path)
        parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        if parent != anchor_dir:
            return (f"socket {path!r} is outside this process's placement directory "
                    f"{anchor_dir!r} — not an address this receiver sanctions")
        if not os.path.basename(path).endswith(".sock"):
            return f"socket {path!r} is not a seam socket in the placement directory"
        return None
    if not str(target.get("host") or "") or not isinstance(target.get("port"), int):
        return "network seam target has no host/port; refused fail-closed (item 337)"
    identity = _tls_identity(target.get("tls"))
    if identity is None:
        return ("network seam target carries no complete mTLS material "
                "(cert/key/ca/identity) — not an address this receiver sanctions")
    if anchor.get("tls") is None:
        return ("receiver holds no single mTLS identity of its own to sanction a "
                "network seam against; refused fail-closed (item 337)")
    if identity != anchor["tls"]:
        return ("network seam target is not anchored on this process's own mTLS "
                "identity and CA — not an address this receiver sanctions")
    return None


def _gate_surface_compatible(claimed) -> str | None:
    """Compare the gate SURFACE the seam declares against this receiver's own,
    item 337 (`docs/design/337-polyglot-admission-mesh.md`, "What identity a
    seam carries"). Returns None when the two ends may trust each other's
    agreement, else the reason to REFUSE.

    A seam re-admission is only meaningful if the two ends agree on what surface
    each gate covers: the conductor stamps the surface that ADMITTED the crossing
    upstream (`gate.gate_version()`, uniformly the reference gate, since the
    conductor compiled once) onto the selector, and the receiver checks it
    against `gate.gate_version()` of its OWN gate before it trusts a re-admission.
    A differing gate `api` is a differing verdict/wire contract — the two gates
    do not cover the same surface, so their agreement cannot be trusted — and is
    REFUSED fail-closed, with both `frontier`s named so the skew is ATTRIBUTABLE
    rather than mysterious (the design's "Skew attributable" exit).

    This receiver is the py runner, whose gate is the FULL reference compiler
    (`gate_version().frontier == reference-full:<lang>`, the maximal surface), so
    a matching `api` is always coverable here and the check passes — the
    frontier-SUBSET direction (a native receiver behind a reference sender
    refusing a construct outside its self-host frontier) belongs to that tier's
    own embedded gate and is deferred with it. On a homogeneous py fleet both
    ends share one install, so `api` matches and this is a strict no-op.

    A seam that declares NO surface (`claimed is None`) is tolerated: the
    selector, binding, address and full re-admission checks still run unchanged,
    so an entry written before this field existed keeps its verdict. A surface
    that is declared but unreadable is a broken declaration and fails closed."""
    if claimed is None:
        return None
    from revl import gate  # noqa: PLC0415
    own = gate.gate_version()
    if not isinstance(claimed, dict) or not claimed.get("api"):
        return ("seam declares a gate surface this receiver cannot read "
                f"({claimed!r}); refused fail-closed (item 337 gate-version skew)")
    if claimed["api"] != own["api"]:
        return (f"seam declares gate surface api {claimed['api']!r} "
                f"(frontier {claimed.get('frontier')!r}) but this receiver's gate "
                f"is api {own['api']!r} (frontier {own.get('frontier')!r}); the two "
                "gates cover different surfaces, so their agreement cannot be "
                "trusted — refused fail-closed (item 337 gate-version skew)")
    return None


def _selector_binding(running_ir: dict, key: str, component: str) -> str | None:
    """Bind the wire's SELECTOR to the key whose proxy actually moves. Returns
    None when `component` is genuinely a provider of `key` in this process's own
    running manifest, else the reason to REFUSE. Without this, admission of any
    component in the composition is a pass token for a repoint or a wiring of
    any OTHER key."""
    providers = _providers_of(running_ir, key)
    if not providers:
        return (f"key {key!r} is provided by no component of this process's own "
                f"running manifest; refused fail-closed (item 337)")
    if component not in providers:
        return (f"component {component!r} does not provide key {key!r} — this "
                f"process's own manifest names {', '.join(sorted(providers))}; an "
                "unrelated component is not an admission token for this key")
    return None


def _repoint_decision(spec_files: list, running_ir: dict, cmd: dict,
                      anchor: dict | None = None) -> tuple[bool, str | None]:
    """Decide whether a `repoint` control command may be accepted, item 337.

    A `repoint` re-points a live proxy onto a successor provider. It must pass
    the SAME admission gate boot and `revl swap` use, so it can never substitute
    an un-admitted provider at a placement seam. The wire command therefore
    carries the successor's admissible identity (`component`, `backend`), and
    this process re-admits that component against its OWN running manifest via
    `placement.swap_admission` (the standalone admission gate, `placement.py`),
    which is exactly what the conductor ran and is what this process has in
    scope: every process spec carries the full composition source, so
    `running_ir = compile_cached(spec["files"], PLACEMENT_BOOT_FLAGS)` IS the
    running manifest, with no extra transport. (`gate.admit_into` admits a
    fresh source into a manifest,
    the add-a-component shape, not a tier re-point, so `swap_admission` is the
    fit here.) Returns (True, None) to accept, or (False, reason) to REFUSE.

    Fail-closed: a legacy socket-only command that carries no admissible
    reference is REFUSED, never silently accepted. This is a planned-cutover
    gate only; the peer-death withdrawal path (`bridge._Client`) is untouched.

    The selector alone is NOT the decision. Before `swap_admission` runs at all,
    two receiver-derived checks bind the verdict to the thing that actually
    changes: `_selector_binding` refuses a `component` that this process's own
    manifest does not name as the provider of `cmd["key"]`, and
    `_sanction_address` refuses a `cmd["socket"]` outside the placement
    directory this process was handed its own spec in. Admitting a component
    while re-pointing a key at an unjudged address judged the wrong thing.

    And before any of that, `_gate_surface_compatible` refuses a successor whose
    declared gate `api` differs from this receiver's own: two ends that do not
    cover the same surface cannot trust each other's admission agreement (item
    337 seam identity). A repoint that declares no `gate_version` is tolerated.
    """
    key = cmd.get("key")
    component, backend = cmd.get("component"), cmd.get("backend")
    if not key:
        return False, "repoint names no key; refused fail-closed (item 337)"
    if not component or not backend:
        return False, ("repoint carries no admissible successor reference "
                       "(component/backend); refused fail-closed (item 337)")
    problem = _gate_surface_compatible(cmd.get("gate_version"))
    if problem:
        return False, problem
    problem = _selector_binding(running_ir, key, component)
    if problem:
        return False, problem
    problem = _sanction_address(cmd.get("socket"), anchor)
    if problem:
        return False, problem
    from revl.placement import swap_admission  # noqa: PLC0415
    try:
        _candidate, error = swap_admission(list(spec_files), running_ir, component, backend)
    except Exception as exc:  # noqa: BLE001  any admission failure fails closed
        return False, f"admission raised {type(exc).__name__}: {exc}"
    if error is not None:
        return False, error.splitlines()[0]
    return True, None


def _boot_wiring_decision(spec_files: list, running_ir: dict, key: str, info: dict,
                          anchor: dict | None = None) -> tuple[bool, str | None]:
    """Decide whether a boot-time bridge proxy may be wired to its provider,
    item 337 Seam 2 (`docs/design/337-polyglot-admission-mesh.md`).

    This is the landed repoint seam (`_repoint_decision`, above) moved one
    event earlier: instead of re-admitting a successor at a live cutover, the
    CONSUMER re-admits its provider before the INITIAL proxy wiring at boot.
    `info` is this process's own `spec["proxies"][key]` entry; placement.py
    already stamps the provider's admissible identity (`component`, `backend`)
    onto every same-composition proxy entry, so the selector is already in
    hand — no new transport. The gate runs against `running_ir =
    compile_cached(spec["files"], PLACEMENT_BOOT_FLAGS)`, exactly the manifest
    this process already computes at boot.

    THE QUESTION IS A RE-ADMISSION, NOT A SWAP. `_repoint_decision` asks
    `swap_admission`: "may this component be MOVED to that tier", which is
    right at a cutover, where a live consumer's in-address-space call site is
    about to become a cross-process one. At boot nothing moves: the provider is
    already on its tier, the seam already exists, and this consumer's call sites
    were compiled against that seam from the start. Asking the swap question
    here refused seams the conductor deliberately sanctioned — an
    address-space-bound (sync `fn`/`emission`) service across a same-tier
    py<->py seam is PERMITTED at plan time by construction, and across tiers it
    is permitted-and-reported — so a legitimate composition booted half-dead,
    its proxy silently unwired. `placement.seam_readmission` asks the plan-time
    question instead: recompile against the running manifest, then run the
    conductor's own `cross_tier_boundary_check` over the seam topology. Same
    gate, same verdict, independently re-derived by the receiver.

    Fail-closed, same three properties as `_repoint_decision`: a proxy entry
    carrying no admissible reference (component/backend) is REFUSED, never
    silently wired; any failure to reach a verdict fails closed; and a refused
    proxy is never wired at all. Whether an entry is a same-composition seam at
    all is decided by the CALLER from the receiver's own manifest
    (`_apply_boot_wiring` -> `_providers_of`), never from the entry's `remote`
    flag; a genuine cross-composition seam (item 151) is Seam 3, a different,
    deferred seam.

    And, as at the repoint seam, the selector is not the decision: the entry's
    `component` must be bound to `key` by this process's own manifest
    (`_selector_binding`), and the address the proxy would actually be pointed
    at — `info["endpoint"] or info["socket"]`, which is the whole effect of the
    wiring — must be sanctioned by the receiver's own anchors
    (`_sanction_address`). Keeping an honest selector while swapping the
    address underneath it is exactly the "injected wiring" this seam exists to
    catch. Those two are receiver-side BINDING and ADDRESS questions, orthogonal
    to which admission question the bound selector is then put to: they run
    first and unchanged, so `seam_readmission` only ever judges a selector this
    manifest already names as the provider of `key`, at an address this receiver
    already sanctions. `_gate_surface_compatible` runs first of all: a provider
    whose declared gate `api` differs from this receiver's own is refused before
    binding or address, since two ends on different gate surfaces cannot trust
    each other's admission agreement (item 337 seam identity); a proxy entry that
    declares no `gate_version` is tolerated.

    The honest limit (named in the design, not smuggled past it): at boot the
    consumer holds the SAME centrally-sliced source the conductor already
    compiled from, so this catches a race or an injected wiring (a proxy
    pointed somewhere the manifest does not sanction) and a tier-seam
    violation — it cannot catch a provider whose actual running bytes differ
    from the source this consumer holds.
    """
    component, backend = info.get("component"), info.get("backend")
    if not component or not backend:
        return False, ("boot proxy carries no admissible provider reference "
                       "(component/backend); refused fail-closed (item 337)")
    problem = _gate_surface_compatible(info.get("gate_version"))
    if problem:
        return False, problem
    problem = _selector_binding(running_ir, key, component)
    if problem:
        return False, problem
    problem = _sanction_address(info.get("endpoint") or info.get("socket"), anchor)
    if problem:
        return False, problem
    from revl.placement import seam_readmission  # noqa: PLC0415
    try:
        # `from_backend="py"` is this consumer's OWN tier — it is the py runner,
        # so the seam being judged is (py consumer <- `backend` provider),
        # which is the seam the conductor planned, not a hypothetical move.
        _candidate, error = seam_readmission(list(spec_files), running_ir,
                                             component, backend, from_backend="py")
    except Exception as exc:  # noqa: BLE001  any admission failure fails closed
        return False, f"admission raised {type(exc).__name__}: {exc}"
    if error is not None:
        return False, error.splitlines()[0]
    return True, None


async def _apply_boot_wiring(key: str, info: dict, spec_files: list, running_ir: dict,
                             wire, log=None, anchor: dict | None = None) -> bool:
    """Decide, then (only if admitted) perform one boot-time proxy wiring —
    item 337 Seam 2. `wire` is the actual proxy setup (async: builds the bridge
    proxy and awaits its fiber, in `run()` below); it is invoked ONLY when the
    named provider passes `_boot_wiring_decision`. Returns True when the proxy
    was wired, False when it was REFUSED — in which case `wire` is never
    called at all, so the refusal actually blocks the wiring rather than
    merely producing a diagnostic. Split out of `run()`'s boot loop so the
    admission seam is unit-testable without a live Context, mirroring
    `_apply_repoint`.

    Whether this entry is in scope is decided from the RECEIVER's own manifest,
    not from the entry: a key some component of `running_ir` provides is a
    same-composition seam and IS gated, whatever the entry's `remote` flag
    says. Only a key this composition provides nowhere is a genuine
    cross-composition handoff (item 151), which is Seam 3 — a different,
    deferred seam with its own trust-anchor requirement — and wires ungated.
    Believing a wire-carried `remote: true` instead let one flag skip the gate
    on a key this process's own manifest owns.
    """
    if _providers_of(running_ir, key):
        ok, reason = _boot_wiring_decision(spec_files, running_ir, key, info, anchor)
        if not ok:
            if log:
                log("proxy", key, f"REFUSED (admission): {reason}")
            return False
    elif log:
        log("proxy", key, "cross-composition remote (Seam 3): not Seam-2 gated")
    await wire()
    return True


def _apply_repoint(cmd: dict, clients: dict, spec_files: list, running_ir: dict,
                   log=None, anchor: dict | None = None) -> bool:
    """Apply one `repoint` command: re-admit the successor against the running
    manifest, and ONLY on admission re-point the proxy's `_Client`. Returns True
    when the proxy was re-pointed, False when the command was refused (the proxy
    keeps serving its CURRENT target, no blip). Split out of the control loop so
    the admission seam is unit-testable (item 337)."""
    key, sock = cmd.get("key"), cmd.get("socket")
    client = clients.get(key)
    if client is None:
        if log:
            log("repoint", key or "?", "no such proxy in this process")
        return False
    ok, reason = _repoint_decision(spec_files, running_ir, cmd, anchor)
    if not ok:
        if log:
            log("repoint", key, f"REFUSED (admission): {reason}")
        return False
    try:
        client.repoint(sock)
        return True
    except OSError as exc:
        if log:
            log("repoint", key, f"FAILED {type(exc).__name__}: {exc}")
        return False


class _RealmView:
    """What `bridge.serve` reads a served key through: `get(key)` resolves it
    the way a caller outside every realm does (`revl.run.resolve_key`), so a
    key provided in `realm("wa")` is served from `wa`, not looked up in the
    shared root realm where it is not (issue #1513)."""

    def __init__(self, root, runtime_mod, ir: dict) -> None:
        self._root = root
        self._runtime = runtime_mod
        self._ir = ir

    def get(self, key: str):
        from revl.run import resolve_key  # noqa: PLC0415
        return resolve_key(self._root, self._runtime, self._ir, key)


async def _flush() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def run(spec: dict, spec_path=None) -> None:
    name = spec["name"]
    # item 337: the address anchors this process holds independently of any one
    # seam entry — the placement directory it was handed its own spec in (from
    # argv, not from the spec JSON) and the mTLS identity it presents itself.
    # Every seam address, at boot and at a live cutover, is judged against these.
    anchor = _seam_anchor(spec, spec_path)
    backend_dir = str(backends_root() / "python")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    import bridge  # noqa: PLC0415
    import runtime as runtime_mod  # noqa: PLC0415
    from cordis import Context  # noqa: PLC0415
    from cordis.fiber import FiberState  # noqa: PLC0415
    # issue #1889: a call this process sends from inside a recorded crossing
    # names the crossing by this process, so its provider's records can too
    bridge.CALLER_PROCESS = name

    # item 443: arm the operator E-Stop BEFORE the composition is compiled, let
    # alone activated. Armed here, every crossing this process ever makes is
    # behind the latch, including the ones it makes while booting; the watcher
    # covers the idle case, where nothing crosses at all. Unarmed is the
    # default, and an unarmed process reads no latch and starts no thread.
    estop_latch = spec.get("estopLatch") or os.environ.get("REVL_ESTOP_LATCH")
    if estop_latch:
        runtime_mod.arm_estop_latch(estop_latch)

    def log(channel: str, subject: str, detail: str = "") -> None:
        # issue #814: the funnel for every CHANNEL-format console line this
        # process prints -- the runner-side twin of `runtime._record`'s funnel.
        # A probe result, a repoint failure quoting a seam address, a host
        # event interpolating a key: all scrubbed here, so a sink added to this
        # file tomorrow reads an already-redacted line. The lines the conductor
        # matches STRUCTURALLY (`UP`, `DOWN`, `REPOINTED`, the item 443 HALTED
        # inventory) carry no channel fields to pad and go through
        # `_funnel_line` instead, as does the residue report, which nobody
        # parses. Three `print` calls and no others: this one,
        # `_funnel_line`'s, and `main()`'s FATAL line (which runs
        # `_redact_call`). Nothing in this file reaches a console unscrubbed.
        print(f"[{name}] {channel:<6}| {_redact(subject):<16}| {_redact(detail)}".rstrip(), flush=True)

    runtime_mod.set_trace(lambda event: log("host", event.split(" ", 1)[0],
                                            event.split(" ", 1)[1] if " " in event else ""))
    if estop_latch:
        # the watcher starts once the trace is installed, and under a copy of
        # this context: the trace is context-local (issue #3380), and the halt
        # the watcher engages records its `host | estop` line through it
        _start_estop_watch(name, runtime_mod)

    from revl.compile_cache import PLACEMENT_BOOT_FLAGS, compile_cached  # noqa: PLC0415
    # The full composition IR this process compiles from `spec["files"]`. Every
    # process spec carries the whole composition source, so this is the RUNNING
    # manifest a re-pointed successor must re-admit against at the seam (item
    # 337, `_repoint_decision`); it also feeds the emitter for this slice.
    # Issue #4394 (PERF-45): served through the whole-compile cache the
    # conductor seeded at plan time, so an N-process placement pays one
    # compile instead of N. The entry is content-keyed and every read it
    # records is re-hashed before it is served, so a hit is the IR a cold
    # compile gives; a miss (cache off, changed sources, a sandboxed boot
    # whose mounts read differently) compiles cold and stores, as before.
    running_ir = compile_cached(spec["files"], PLACEMENT_BOOT_FLAGS)
    # issue #1513: every by-key lookup in this process (the probe namespace, the
    # served seam) goes through run.py's one resolver, and every component and
    # proxy is plugged into its realm, as `revl run` and `revl mcp` plug them.
    from revl.run import host_realm, resolve_key, unserved_key_reason  # noqa: PLC0415
    # item 515: install this host's model schedule BEFORE anything activates,
    # so a component's first model call already reads the scheduled device.
    # Re-derived from the files, never believed off the spec.
    _install_model_schedule(spec)
    wal = (_ProcessWal(spec["wal"], spec["components"], process=name,
                       run=spec.get("walRun")) if spec.get("wal") else None)
    module = _load_module(running_ir, wal)
    # Trusted stdlib support modules are imported while the loader path still
    # exists; their `@py` bodies run at call time, after the removal below, so
    # the body's `import` must resolve from sys.modules (src/revl/stdlib_hosts.py).
    from revl.stdlib_hosts import preload_stdlib_host_modules  # noqa: PLC0415
    preload_stdlib_host_modules()
    # The backend directory is a trusted LOADER path for the runtime's own
    # first-party modules (`emit`, `runtime`, `bridge`), not an ambient import
    # capability for user-authored `@py` bodies. Keep it on sys.path through the
    # emit + module load above so `emit` resolves, then drop it before any user
    # body runs at call time. (User `@py` bodies are refused a backend import
    # statically at compile time by `_check_user_py_body_imports`; this removal
    # keeps the ambient path from being a second, dynamic door.)
    if backend_dir in sys.path:
        sys.path.remove(backend_dir)
    root = Context()
    root.on("internal/status", lambda _this, fiber, old:
            log("fiber", fiber.name, f"{FiberState(old).name} -> {FiberState(fiber.state).name}"))

    fibers: list[tuple[str, object]] = []
    # key -> the proxy's _Client, so a `repoint` control command can carry the
    # seam to a successor without disposing the proxy fiber.
    clients: dict[str, object] = {}
    baseline_disposables = root.fiber._disposables.length

    # 0. model hosts (item 515 S2): with a provider configuration in the spec,
    # the model keys this process's components require are served here, by
    # hosts whose managed roles are loaded now, on the scheduled devices,
    # before any proxy is wired or component activated. A refused load is a
    # refused boot with nothing loaded.
    model_hosts: dict = {}
    model_disposers: list = []
    if spec.get("providers"):
        model_hosts = _open_model_hosts(spec, running_ir, log)
        for key, host in model_hosts.items():
            model_disposers.append(root.reflect.provide(key, host))

    # 1. proxies for keys provided by other processes. A proxy targets either a
    # local UDS (`socket`) or a network TCP+mTLS seam (`endpoint`); the bridge
    # normalizes both to an `Endpoint`. The deadline/withdrawal/canonical machinery
    # applies unchanged over either transport (docs/network-placement.md).
    refused: list[str] = []
    # issues #4237, #4238: the declared types this process decodes a seam value
    # by, from the document it compiled itself.
    from revl.placement import seam_typing  # noqa: PLC0415
    services = {k: s for c in running_ir.get("components") or [] if c["name"] in spec["components"]
                for k, s in (c.get("provides") or {}).items()}
    services.update((k, info.get("service")) for k, info in (spec.get("proxies") or {}).items())
    typing = seam_typing(running_ir, services)
    for key, info in (spec.get("proxies") or {}).items():
        # item 337 Seam 2: before wiring a same-composition proxy, re-admit its
        # provider against OUR OWN running manifest (`_apply_boot_wiring` ->
        # `_boot_wiring_decision`), asking the plan-time seam question the
        # conductor answered rather than the relocation question `revl swap`
        # asks. A refused provider is never wired — `_wire` never runs — and
        # the refusal is FATAL to this process (`BootRefused` below): an unwired
        # dependency is a half-dead composition, not a survivable degradation.
        # That covers a refused ADDRESS too, judged there against this process's
        # own anchors. Whether an entry is in scope is read off our own manifest
        # (`_providers_of`), never off its `remote` flag; only a key this
        # composition provides nowhere is the genuinely separate composition of
        # item 151, Seam 3, out of scope here, and wires ungated.
        async def _wire(key=key, info=info) -> None:
            target = info.get("endpoint") or info["socket"]
            # item 118 S1 / roadmap 421 F8: placement.py hands every local (UDS)
            # proxy entry a `correlation` block, namely this consumer's own
            # peer identity and secret, plus the composition it is scoped to.
            # Seal a fresh envelope per call (a fresh idempotency key each
            # time, so a captured-and-replayed request collides with the one
            # already admitted and is refused) rather than one static envelope
            # reused across calls. Absent (a network or item-151 seam, or a
            # spec from before this wiring existed), the wire is byte-identical
            # to before.
            corr = info.get("correlation")
            correlation = None
            if corr:
                from revl.deploy import Correlation, seal  # noqa: PLC0415
                # A LOCAL (UDS) entry carries a `secret` and the envelope is
                # SEALED with it. A NETWORK entry carries none by design (item
                # 118 §1.4b): the receiver scopes dedup by the identity the mTLS
                # handshake proved, so the envelope needs no HMAC — and a secret
                # is exactly what a cross-composition caller could never hold.
                # Both stamp a fresh idempotency key per call, so a captured
                # request replayed against the provider collides with the
                # crossing already admitted and is refused.
                secret = (bytes.fromhex(corr["secret"])
                          if corr.get("secret") else None)
                composition_id = corr["composition_id"]
                peer_identity = corr["peer_identity"]

                def correlation(k, method, _secret=secret, _cid=composition_id,
                                _peer=peer_identity):
                    envelope = Correlation(composition_id=_cid, generation=0,
                                           peer_identity=_peer,
                                           effect_id=f"{k}.{method}",
                                           idempotency_key=uuid.uuid4().hex)
                    if _secret is None:
                        return envelope.to_wire()
                    return seal(envelope, _secret)
            proxy = bridge.proxy_component(key, info["methods"], target, module,
                                           deadline=info.get("deadline"),
                                           deadlines=info.get("deadlines"),
                                           async_methods=info.get("async_methods"),
                                           correlation=correlation, typing=typing)
            clients[key] = proxy["_client"]
            # the proxy stands in for a remote provider, so it is provided in
            # that provider's realm: a local consumer isolated into the same
            # realm (G3 links only same-realm edges) resolves it there.
            realm = host_realm(running_ir, key)
            if isinstance(realm, str):
                proxy = {**proxy, "isolate": {key: realm}}
            fiber = runtime_mod.plug(root, proxy)
            await fiber
            await _flush()
            fibers.append((f"{key}-proxy", fiber))
            log("proxy", key, f"-> {bridge.Endpoint.from_spec(target).describe()}")

        if not await _apply_boot_wiring(key, info, spec["files"], running_ir,
                                        _wire, log=log, anchor=anchor):
            refused.append(key)

    if refused:
        # Every refused seam is already logged with its reason; fail once,
        # naming them all, BEFORE loading anything. Nothing is up yet (the
        # proxy loop is the first boot phase), so there is nothing to tear down.
        raise BootRefused(
            f"[{name}] BOOT REFUSED: seam(s) {', '.join(refused)} failed "
            "re-admission at this consumer (item 337 Seam 2); a process cannot "
            "come up with an unwired dependency — see the REFUSED line(s) above")

    # 2. this process's own components. G3 proves the dependency graph is a
    # checked DAG, so independent branches are provably independent and boot
    # concurrently; only real provider -> consumer edges serialize (§46,
    # docs/parallel-activation.md). `depends` carries those intra-process edges,
    # reconstructed by placement.py from the compiler's inject/provides
    # structure. Absent it (a spec written before §46), fall back to the old
    # strictly-sequential chain so nothing becomes *less* ordered.
    from revl.activation import (activate_concurrent,  # noqa: PLC0415
                                 sequential_prereqs, teardown_lifo)

    components = list(spec["components"])
    prereqs = spec.get("depends")
    if prereqs is None:
        prereqs = sequential_prereqs(components)

    async def _activate(component: str):
        config = (spec.get("config") or {}).get(component, {})
        fiber = runtime_mod.plug(root, getattr(module, component), config)
        await fiber
        await _flush()
        log("load", component, f"state={FiberState(fiber.state).name}")
        return fiber

    completion, errors = await activate_concurrent(components, prereqs, _activate)
    # completion is a valid topological order (a task finishes only after its
    # prereqs did); teardown reverses it, so consumers fall before providers —
    # LIFO within every chain, revert semantics preserved (G7).
    for component, fiber in completion:
        fibers.append((component, fiber))
    for component, exc in errors:
        log("load", component, f"ERROR {type(exc).__name__}: {exc}")

    # 3. serve the keys other processes need
    server = None
    serve = spec.get("serve")
    if serve:
        # `methods` (key -> declared operations) is the stub's allowlist; fall
        # back to the bare key list for a spec written before it existed. The
        # served endpoint is a UDS (`socket`) or a network TCP+mTLS seam
        # (`endpoint`); over TCP the provider demands the consumer's cert (mTLS).
        serve_target = serve.get("endpoint") or serve["socket"]
        # item 118 S1 / roadmap 421 F8: a local (UDS) `serve` block carries the
        # secret table placement.py built for it, one entry per consumer of
        # these keys within THIS composition, so this seam runs the same
        # `CorrelationGuard` `tests/test_deploy_118.py` exercises instead of
        # leaving it unwired. Absent (a network provider, or a spec predating
        # this wiring) `correlation` stays None and the wire is unchanged.
        guard = None
        corr = serve.get("correlation")
        if corr:
            from revl.deploy import CorrelationGuard  # noqa: PLC0415
            guard = CorrelationGuard({identity: bytes.fromhex(secret_hex)
                                      for identity, secret_hex in corr["peers"].items()})
        # item 118 §1.4b: a NETWORK `serve` block may instead carry `peers`, the
        # declared set of mTLS identities allowed to call this seam. It is the
        # network counterpart of the correlation guard and a WEAKER property —
        # the handshake proves who is calling, the allowlist decides whether that
        # one may, and neither can dedup, because an off-placement peer cannot
        # hold this boot's secret and so sends no envelope. Absent, the wire is
        # unchanged and every identity the shared CA signed is answered.
        allow = None
        if serve.get("peers"):
            from revl.deploy import PeerAllowlist  # noqa: PLC0415
            allow = PeerAllowlist(serve["peers"])
        # item 118 §1.4b: the freshness gate a network seam CAN carry. It holds
        # no secret — dedup is scoped by the identity the mTLS handshake proved
        # — so placement.py installs it on every network `serve` block, whether
        # or not an allowlist was declared, and it refuses no caller that used
        # to be answered (a crossing with no idempotency key is dispatched as
        # before). Absent (a UDS seam, or a spec predating this) it stays None.
        replay = None
        rspec = serve.get("replay")
        if rspec:
            from revl.deploy import TransportReplayGuard  # noqa: PLC0415
            replay = TransportReplayGuard(
                per_peer=int(rspec.get("per_peer") or 1024),
                max_peers=int(rspec.get("max_peers") or 64))
        server = await bridge.serve(_RealmView(root, runtime_mod, running_ir),
                                    serve.get("methods") or serve["keys"], serve_target,
                                    module=module, correlation=guard, peers=allow,
                                    replay=replay, typing=typing)
        # The level this seam achieved, named on the seam's own log line so it is
        # readable where the seam is, not only in the conductor's audit block.
        fresh = " + replay-checked" if replay is not None else ""
        if guard is not None:
            level = " (correlation-guarded)"
        elif allow is not None:
            level = f" (peer-pinned: {len(allow)} declared peer(s){fresh})"
        elif replay is not None:
            level = (" (UNVERIFIED: no peer admission — any caller that reaches "
                     "it; replays refused)")
        else:
            level = " (UNVERIFIED: no peer admission — any caller that reaches it)"
        log("serve", ", ".join(serve["keys"]),
            f"-> {bridge.Endpoint.from_spec(serve_target).describe()}" + level)

    # 4. probes: call provided services (may cross a seam), print results
    namespace = {key: resolve_key(root, runtime_mod, running_ir, key)
                 for key in (spec.get("provides") or [])}
    for key in spec.get("proxies") or {}:
        namespace[key] = resolve_key(root, runtime_mod, running_ir, key)
    reasons = {key: unserved_key_reason(running_ir, key)
               for key, value in namespace.items() if value is None}
    for expr in spec.get("probe") or []:
        args: list = []
        try:
            value = _eval_probe(expr, namespace, args_out=args, reasons=reasons)
            if hasattr(value, "__await__"):
                value = await value
            await _flush()
            log("probe", expr, f"=> {value!r}")
        except Exception as exc:  # noqa: BLE001
            # issue #814: the probe dispatches IN-PROCESS, so `bridge.seam_failure`
            # (the wire reply's funnel) never runs on this path — a `KeyError`
            # quoting a secret argument used to reach the console verbatim. The
            # two-stage funnel: this call's own literal arguments first, then
            # the registered secrets (via `log`).
            log("probe", expr,
                "ERROR " + _redact_call(f"{type(exc).__name__}: {exc}", args))

    # 5. hold until the conductor stops us, then tear down consumers first.
    #
    # THE HANDLERS GO UP BEFORE THE `UP` LINE, and that ordering is the whole
    # contract. `[name] UP` is what the conductor waits on: `run_placement`'s
    # `--once` path blocks on `len(up) == len(children)` and then calls
    # `stop_all` immediately, so the SIGTERM can land microseconds after this
    # print. Printing first left a window in which the default SIGTERM
    # disposition was still installed, and a signal arriving inside it killed
    # the process outright — no LIFO unwind, no inverses replayed, no residue
    # proof, no `DOWN`. Worse, that death is SILENT: the child has exited by the
    # time `_stop_all` looks, so `proc.poll()` is not None, the kill path that
    # records a stranded child is never reached, and a placement that tore down
    # nothing reports rc 0.
    #
    # The window belongs to the LAST process to boot — every earlier one is
    # still being waited on — which is why it was the consumer, the one process
    # with an inverse (`store.remove`) and a residue proof to run, that lost it.
    # Installed here, a signal arriving in the same window merely sets the event
    # and `await stop.wait()` returns at once: the unwind runs either way, and
    # `UP` means what it says — loaded, serving, AND able to be stopped.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # pragma: no cover (non-unix)
            pass

    # issue #3234: the process-up record goes to the WAL before the `UP` line,
    # so a placement index's `committed` line (written once every process
    # printed `UP`) is never ahead of the record recover requires behind it
    if wal is not None:
        wal.mark_up()
    _funnel_line(f"[{name}] UP")

    # A control channel on stdin: the conductor pushes `repoint` commands here
    # to migrate a proxy to a successor provider (`revl swap`). Runs on a
    # daemon thread — `_Client.repoint` is thread-safe (its own lock) — and
    # hands results back to the loop only to log them in order.
    def control_reader() -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except json.JSONDecodeError:
                continue
            if cmd.get("op") == "commit-wal" and wal is not None:
                # issue #1477: every process is UP, so the placement's
                # activation is complete. Stamped on the loop, the only thread
                # that writes this WAL.
                asyncio.run_coroutine_threadsafe(_commit_wal(), loop).result()
                _funnel_line(f"[{name}] WAL COMMITTED")
            elif cmd.get("op") == "repoint":
                # item 337: a repoint must pass the SAME admission gate as boot
                # and `revl swap` before it can substitute a provider at this
                # seam. `_apply_repoint` re-admits the named successor against
                # our running manifest and re-points the `_Client` ONLY on
                # admission; on refusal the proxy keeps its current target (no
                # blip). This is the planned-cutover path only, distinct from
                # the peer-death withdrawal `bridge._Client` drives.
                if _apply_repoint(cmd, clients, spec["files"], running_ir, log=log,
                                  anchor=anchor):
                    _funnel_line(f"[{name}] REPOINTED {cmd.get('key')} -> "
                                 f"{cmd.get('socket')}")

    async def _commit_wal() -> None:
        wal.commit()

    threading.Thread(target=control_reader, name="revl-control", daemon=True).start()

    await stop.wait()

    # LIFO teardown: `fibers` is [proxies..., own components in completion
    # order], and completion is a valid topological order, so reversing it tears
    # consumers down before providers within every chain (G7 revert semantics),
    # then releases the external proxies last. teardown_lifo centralizes that
    # reverse-order guarantee; disposal stays sequential (best-effort).
    async def _dispose(_label, fiber):
        try:
            await fiber.dispose()
            await _flush()
        except Exception:  # noqa: BLE001  teardown is best-effort
            pass

    await teardown_lifo(fibers, _dispose)
    if server is not None:
        server.close()
    # item 515 S2: the model hosts go after every component that could call
    # them, and the last release of a role unloads its member
    model_residue = (await _close_model_hosts(model_hosts, model_disposers, log)
                     if model_hosts else {})
    managed = bool(model_hosts) and _has_provisions(model_hosts)

    # per-process no-residue proof: a provider torn down by a swap (or the
    # whole placement stopping) must leave its Context empty — the distributed
    # form of `revl run`'s residue report (src/revl/run.py::_teardown).
    checks = {
        "registry": root.registry.size == 0,
        "provisions": root.reflect.store == {},
        "effects": root.fiber._disposables.length == baseline_disposables,
        "models": not model_residue,
    }
    detail = (f"registry={root.registry.size} provisions={sorted(root.reflect.store)} "
              f"disposables={root.fiber._disposables.length}/{baseline_disposables}")
    if managed:
        detail += " models=" + ("; ".join(
            f"{role}: {', '.join(problems)}"
            for role, problems in sorted(model_residue.items())) or "unloaded")
    verdict = "no residue" if all(checks.values()) else "RESIDUE LEFT"
    if wal is not None:
        wal.close()
    _funnel_line(f"[{name}] residue {verdict} | {detail}")
    _funnel_line(f"[{name}] DOWN")


# The label every FATAL line carries. `main()` reads it out of the spec before
# any thread starts; until then "?" is the honest label, because a process that
# cannot read its own spec is a failure that has no name yet.
_FATAL_NAME = "?"


def _fatal_line(exc: BaseException) -> None:
    """The one FATAL line this process prints for a failure that no load-path or
    probe-path funnel saw (issue #814).

    Composed in one place because TWO channels reach it — `main()`'s catch-all
    and the thread hook below — and a channel that spelled its own line would be
    free to forget the funnel. `_redact_call` with no arguments: these failures
    are not a seam reply, so there is no argument list to scrub first, only the
    registered secrets. Redact, do not delete: the exception type and the
    sentence around the value stay readable, which is what makes the line
    diagnosable at all.
    """
    print(f"[{_FATAL_NAME}] FATAL {_redact_call(f'{type(exc).__name__}: {exc}', ())}",
          file=sys.stderr, flush=True)


def _thread_fatal(args: threading.ExceptHookArgs) -> None:
    """The uncaught-failure funnel for every thread that is not the main one.

    `run()` starts two: `revl-estop` and `revl-control`. A raise inside either
    reaches `threading.excepthook`, whose DEFAULT prints the traceback verbatim
    on stderr — which the conductor merges (`placement.py::pump` spawns children
    with `stderr=STDOUT`), and the exception's message quotes whatever the
    failing frame interpolated. The catch-all in `main()` cannot see it: the
    exception never leaves the thread that raised it, so it never reaches
    `asyncio.run`.

    `os._exit` rather than `raise SystemExit`: this runs ON the failing thread,
    so raising here would only hand a second failure back to the hook that
    called us, and the process has to die without the teardown's `DOWN` line
    (E7) — the same rule `_estop_watch` follows when it halts. The thread's
    traceback is deliberately NOT printed: it is the unfunnelled channel, and
    its frames are what the line above just redacted. A `SystemExit` raised in a
    thread is not a failure (the default hook ignores it, and so does this one).
    """
    if args.exc_type is SystemExit:
        return
    _fatal_line(args.exc_value)
    sys.stderr.flush()
    os._exit(1)


def main() -> None:
    global _FATAL_NAME
    # The spec PATH, not just its contents: the directory the conductor wrote
    # this process's spec into is the placement directory (0700, mkdtemp) and is
    # the receiver's anchor for judging seam addresses (item 337,
    # `_seam_anchor`). It arrives through argv, so an edit to the spec JSON
    # cannot move it.
    spec_path = sys.argv[1]
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    _FATAL_NAME = spec.get("name") or "?"
    # The thread channel, armed BEFORE `run()` can start a thread — the two
    # threads above are exactly the ones `main()`'s catch-all cannot reach.
    threading.excepthook = _thread_fatal
    try:
        asyncio.run(run(spec, spec_path=spec_path))
    except BootRefused as exc:
        # On stdout, so it lands in the conductor's interleaved trace next to
        # the REFUSED line that caused it — and exit non-zero, so a refused
        # seam is machine-visible instead of a note under a green run.
        _funnel_line(str(exc))
        raise SystemExit(1) from None
    except Exception as exc:  # noqa: BLE001 — issue #814, the main thread's channel
        # An exception the load path (BootRefused) and the probe path do not
        # catch — a raise inside an async fiber's own bookkeeping, a config
        # hook, a serve setup — used to escape as a bare traceback to stderr,
        # which the conductor merges verbatim: the exception MESSAGE quotes
        # whatever the failing frame interpolated, and no funnel ever saw it.
        # One redacted line, non-zero exit: still loud, still machine-visible,
        # no longer an unanalysed crossing. KeyboardInterrupt/SystemExit pass
        # through untouched (no user data in them, and the default handling is
        # what an operator Ctrl-C expects). The threads `run()` starts reach the
        # same line through `_thread_fatal`; this is the main thread's half.
        _fatal_line(exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
