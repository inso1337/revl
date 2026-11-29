"""Serve a composition's OWN operations as MCP tools — the fourth quadrant.

`revl mcp serve` serves the *compiler's* tools (revl_check, revl_swap …): an
agent operates the toolchain. This is the mirror image: boot one composition
and put *its provided operations* on the wire, so an agent (or any MCP client)
calls the running system directly — `cache.get`, `bus.send` — instead of
driving the compiler.

Why this is the only trustworthy `readOnlyHint` in MCP. Everywhere else a
tool's `readOnlyHint`/`destructiveHint` is an assertion by the server author,
and nothing checks it — the tool-poisoning trust gap. Here every tool is
projected by :func:`revl.mcp.schema.tools_from_ir` from the *checked* emission
classification: a tool is read-only because the compiler refused to compile
its provider otherwise, a destructive tool names the boundary it crosses, and
the implementation behind the tool surface can only change through the
admission gate. The hints are compiler-derived, not author-asserted.

The plumbing already exists: `tools_from_ir` is the projection, and a
:class:`revl.mcp.session.Session` already boots a composition and drives a
provided operation via ``Session.call``. This module is the wiring — projected
tools onto the JSON-RPC wire, each ``tools/call`` routed to the live session —
plus a config-to-boot story (:func:`serve_composition`) so a standalone
``revl serve --mcp app.rvl`` can stand a composition up on its own.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from contextlib import contextmanager

from . import identity as _identity
from .approval import ApprovalRequired, two_step_payload
from .schema import tools_from_ir
from .session import Session, SessionError
from .surface import DeclaredTypes, Withheld, withheld_operations

PROTOCOL_VERSION = "2024-11-05"


def _positional(arguments: dict, param_names: list[str]) -> list:
    """Named MCP arguments -> the positional list ``Session.call`` wants.

    The projected `inputSchema.properties` is insertion-ordered in the
    operation's declared parameter order (schema.py builds it by walking
    `params`), so the property keys ARE the call signature. A missing optional
    parameter becomes a `None` in place; trailing omitted parameters are
    dropped so the provider's own default applies rather than a forced `None`.
    """
    args = [arguments.get(name) for name in param_names]
    while args and param_names[len(args) - 1] not in arguments:
        args.pop()
    return args


class ComposedServer:
    """A booted composition, its provided operations advertised as MCP tools.

    One live :class:`Session` drives the composition; each advertised tool
    resolves to a ``(key, method, param_names)`` route, and a ``tools/call``
    lands on ``Session.call`` against the running system.

    An operation with an authority parameter (`surface.withheld_operations`:
    a `Principal`, or a declared `Trusted[...]`) is WITHHELD: it is not
    advertised, and a ``tools/call`` naming it is refused by name before the
    session is touched (item 569 B1). `declared` is
    `surface.declared_param_types(files)`; without it only `Principal` is
    visible, since the IR does not carry `Trusted[...]`.
    """

    def __init__(self, session: Session, composition: str = "revl",
                 declared: DeclaredTypes | None = None) -> None:
        self.session = session
        self.composition = composition
        self._advertised: list[dict] = []
        self._routes: dict[str, tuple[str, str, list[str]]] = {}
        self._withheld: dict[str, Withheld] = {}
        self._project(session.ir or {}, declared)

    def _project(self, ir: dict, declared: DeclaredTypes | None = None) -> None:
        """Reuse the schema projection, and remember how each tool name maps
        back onto a provided key + operation for dispatch."""
        self._advertised = []
        self._routes = {}
        self._withheld = {}
        withheld = withheld_operations(ir, declared)
        for tool in tools_from_ir(ir, composition=self.composition):
            provenance = tool.get("x-revl") or {}
            key = provenance.get("key")
            method = provenance.get("operation")
            if (key, method) in withheld:
                self._withheld[tool["name"]] = withheld[(key, method)]
                continue
            params = list((tool.get("inputSchema") or {}).get("properties") or {})
            self._routes[tool["name"]] = (key, method, params)
            self._advertised.append(tool)

    # -- protocol ----------------------------------------------------------

    def _call_tool(self, name: str, arguments: dict) -> dict:
        key, method, param_names = self._routes[name]
        args = _positional(arguments or {}, param_names)
        try:
            return {"ok": True, **self.session.call(key, method, args)}
        except SessionError as error:
            return {"ok": False, "diagnostics": [{
                "severity": "error", "code": "REVL", "category": "session",
                "message": str(error),
            }]}
        except ApprovalRequired as exc:
            # roadmap 425 F4, second surface: `ApprovalRequired` is not a
            # `SessionError`, so it used to land in the catch-all below and come
            # back as an opaque `"ApprovalRequired: ..."` runtime diagnostic with
            # no ticket and no hash. Fail-closed either way (the crossing does
            # not fire), but unapprovable: this server advertises only the
            # composition's own operations, so without the ticket a caller has
            # nothing to relay and the crossing can never be allowed to happen.
            return two_step_payload(
                exc.ticket,
                how_to_approve="This server advertises the composition's own "
                               "operations only — there is no approve verb on "
                               "this wire. Relay the ticket to the operator, "
                               "who mints the yes against the same session "
                               "(`revl_approve` on the compiler server, whose "
                               "`hash` this ticket carries); the identical "
                               "re-issue then fires once.")
        except Exception as exc:  # the callee raised — a result, not a crash
            return {"ok": False, "raised": True, "diagnostics": [{
                "severity": "error", "code": "REVL", "category": "runtime",
                "message": f"{type(exc).__name__}: {exc}",
            }], "trace": self.session.state().get("trace", [])}

    def handle(self, message: dict) -> dict | None:
        method = message.get("method")
        request_id = message.get("id")

        if method == "initialize":
            manifest = (self.session.ir or {}).get("manifest") or {}
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                # issue #2007: the name says WHICH composition; the identity
                # says which compiler built and is answering for it. This wire
                # serves no `revl_state`, so `serverInfo` is the only place a
                # client can pin the revision it is talking to.
                "serverInfo": {"name": f"revl:{self.composition}", "version": "2.0",
                               **_identity.identity()},
                "instructions": (
                    "These tools ARE a running revl composition "
                    f"({' -> '.join(manifest.get('loadOrder') or []) or 'empty'}). "
                    "Every readOnlyHint/destructiveHint is derived by the compiler "
                    "from the checked emission classification, not asserted by an "
                    "author: a tool is read-only only where the checker refused "
                    "unreverted mutation."),
            }
        elif method == "tools/list":
            result = {"tools": self._advertised}
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            if name in self._withheld:
                return _error(request_id, -32602, self._withheld[name].message())
            if name not in self._routes:
                return _error(request_id, -32602, f"unknown tool: {name}")
            payload = self._call_tool(name, params.get("arguments") or {})
            result = {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                "isError": not payload.get("ok", False),
                "structuredContent": payload,
            }
        elif method in ("notifications/initialized", "initialized"):
            return None
        elif method == "ping":
            result = {}
        else:
            if request_id is None:
                return None
            return _error(request_id, -32601, f"method not found: {method}")

        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def serve(self, stdin=None, stdout=None) -> int:
        """Read newline-delimited JSON-RPC from stdin until EOF."""
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                stdout.write(json.dumps(_error(None, -32700, "parse error")) + "\n")
                stdout.flush()
                continue
            response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response) + "\n")
                stdout.flush()
        return 0


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": code, "message": message}}


@contextmanager
def stopping():
    """Issue #3437: signals while a served composition is being torn down.

    The stop is already under way, so another signal means the operator will
    not wait: it forces the exit (128 + the signal). Without this a teardown
    stuck in a blocking `undo` would make the process unstoppable, and the
    interrupt the serve loops use would land inside the teardown and skip the
    undos still to run. Off the main thread nothing can be installed and
    nothing changes."""
    def on_signal(signum, _frame):
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(128 + signum)

    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, on_signal)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        for signum, before in previous.items():
            signal.signal(signum, before)


def unload_served(session, *, label: str) -> bool:
    """Issue #3437: the end of a served composition is its teardown. Every
    `undo` runs, in order, and the residue proof is reported on stderr (stdout
    may be the protocol stream). True when nothing was left behind. A session
    double without `unload`, and a forked parent that was retired at the fork,
    have nothing to tear down."""
    unload = getattr(session, "unload", None)
    if unload is None or getattr(session, "_frozen", False):
        return True
    try:
        report = unload()
    except Exception as exc:  # noqa: BLE001 - the stop must still finish and say so
        print(f"{label}: teardown failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False
    clean = (bool(report.get("noResidue", True))
             and not report.get("compensationResidue"))
    print(f"{label}: teardown: "
          + ("no residue" if clean else "RESIDUE LEFT"),
          file=sys.stderr, flush=True)
    return clean


def serve_composition(ir: dict, config: dict | None = None, *,
                      composition: str = "revl", stdin=None, stdout=None,
                      declared: DeclaredTypes | None = None,
                      wall_clock: bool = False) -> int:
    """Boot `ir` into a live session and serve its provided operations.

    Booting is admission: a composition is loaded through the same
    `Session.load` a live `revl_load` runs, so open typed holes are refused
    here exactly as they are there. The caller (the CLI entry) owns the config
    preflight, mirroring `revl run` — config reaches each component at boot.
    """
    session = Session()
    # origin is left None: this served composition exposes no snapshot tool, so
    # there is nothing to replay through the gate later (session.py documents
    # None as "this session cannot be snapshotted").
    session.load(ir, config or {}, origin=None)
    # issue #3440: while the composition is served live, drive the timer
    # clock from the wall so `every` timers fire. getattr: a test double
    # session may not carry the pump methods.
    if wall_clock:
        _start = getattr(session, "start_wall_clock", None)
        if _start is not None:
            _start()
    server = ComposedServer(session, composition=composition, declared=declared)
    for withheld in server._withheld.values():
        # stderr: stdout is the protocol stream
        print(f"revl serve --mcp: withheld: {withheld.message()}", file=sys.stderr)
    code = 0
    try:
        code = server.serve(stdin, stdout)
    except KeyboardInterrupt:
        # SIGINT, or the SIGTERM the CLI turns into one: an orderly stop
        pass
    finally:
        with stopping():
            _stop = getattr(session, "stop_wall_clock", None)
            if _stop is not None:
                _stop()
            if not unload_served(session, label="revl serve --mcp"):
                code = code or 1
    return code
