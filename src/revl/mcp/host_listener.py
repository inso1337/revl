"""A host process exposes the session it already runs to the MCP verbs (issue #3459).

The compiler server dispatches against one module-level `SESSION`. A process
that embeds revl and holds its own live `Session` (an agent engine, a service
with a composition loaded in-process) had no way to put an MCP client on that
session: the operator listener of `revl serve --http` (issue #1553) needed an
HTTP face. `SessionListener` is that listener without the face:

    from revl.mcp.host_listener import SessionListener
    from revl.mcp.http_guard import Exposure

    listener = SessionListener(session, exposure=Exposure("127.0.0.1", 0),
                               profile_path="ops.profile",
                               around_dispatch=host.pause_loop)
    host, port = listener.start()     # MCP Streamable HTTP at /mcp
    with listener.host_turn():        # the host's own swap takes the same lock
        session.swap(...)
    listener.stop()

Off by default: nothing listens unless a host constructs one and starts it.

What a caller can do through it is exactly what the HTTP transport of
`revl mcp serve --http` serves, on the host's session:

  * **Authenticated per request.** A bearer secret matching a `key sha256:`
    line of the profile, or a client certificate under mutual TLS; no
    credential, or a wrong one, is refused (401) before anything is
    dispatched. A profile is required: there is no anonymous listener.
  * **Gated by the same profile.** Every grant-gated verb (`revl_swap`,
    `revl_undo`, `revl_load`, `revl_call`, `revl_approve`, ...) is decided by
    `operator.decide` for the authenticated operator, as on any revl
    listener. `revl_check`, `revl_plan` and `revl_admit` compile a candidate
    and change nothing.
  * **Never a browser's.** It takes no allowed origin, so a request carrying
    an `Origin` header is refused, and like every revl listener it refuses a
    non-loopback address without TLS.
  * **No fork.** `revl_fork` and `revl_fork_confirm` are refused by name
    (`HOST_NO_FORK`), even for an operator granted `fork`, directly or through
    the `revl_verbs` hatch: the host holds this session object, and a fork
    would leave the compiler server pointing at a branch the host never sees.

Authoring trust is the host's. The compiler server's `AUTHORING` is one module
value shared by the host's own in-process calls and every remote operator. The
listener never writes it; the host sets it once with
`server.set_authoring_trust(...)`, and no verb reaches that function.

Lock order. There is one lock, the transport's dispatch lock. `host_turn()`
holds it around the host's own code; each request runs inside it, and calls
`around_dispatch(fn)` (when given) inside it. So the lock is always taken
first, then whatever `around_dispatch` takes: an `around_dispatch` must never
wait on a code path that enters `host_turn()`.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

from .disclosure import resolved_call
from .http_guard import Exposure
from .http_transport import ENDPOINT, HttpTransport, ServerDispatcher, TransportError
from .live_profile import DEFAULT_SETTLE_MS

#: The verbs a host-owned session never serves (both map to the `fork` grant).
HOST_REFUSED_VERBS = frozenset({"revl_fork", "revl_fork_confirm"})

HOST_NO_FORK_MESSAGE = (
    "`{verb}` is refused on a host session listener: the host process holds "
    "this session object directly, and a fork would move the MCP verbs to a "
    "branch the host never sees")
HOST_NO_FORK_PLAIN = (
    "this session belongs to a host process that holds it directly, so it "
    "cannot be forked here; change it in place with `revl_swap`, or ask the "
    "host to fork")


class HostDispatcher(ServerDispatcher):
    """The compiler server's `handle` for a host's session: the fork verbs are
    refused by name, and every other request runs inside `around_dispatch`
    when the host gave one."""

    def __init__(self, server_module, around_dispatch=None) -> None:
        super().__init__(server_module)
        self.around = around_dispatch

    def handle(self, message: dict):
        if message.get("method") == "tools/call":
            verb, _arguments = resolved_call(message.get("params"))
            if verb in HOST_REFUSED_VERBS:
                return self._refuse_fork(message.get("id"), verb)
        if self.around is None:
            return self.server.handle(message)
        return self.around(lambda: self.server.handle(message))

    def _refuse_fork(self, request_id, verb: str) -> dict:
        from .session import SessionError  # noqa: PLC0415

        error = SessionError(HOST_NO_FORK_MESSAGE.format(verb=verb),
                             code="HOST_NO_FORK", plain=HOST_NO_FORK_PLAIN)
        payload = self.server._session_error(
            error, category="session", **self.server._refusal_code(error))
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "content": [{"type": "text", "text": json.dumps(
                self.server._actionable_first(payload), indent=2)}],
            "isError": True,
            "structuredContent": payload,
        }}


class SessionListener:
    """The MCP HTTP transport on a host's live session (see the module
    docstring)."""

    #: what the listener calls itself in refusals and start-up lines
    label = "the session listener"

    def __init__(self, session=None, *, exposure: Exposure,
                 profile_path: str | None = None, registry=None,
                 auth: str = "bearer", settle_ms: int = DEFAULT_SETTLE_MS,
                 around_dispatch=None, server_module=None) -> None:
        if server_module is None:
            from . import server as server_module  # noqa: PLC0415
        if not profile_path and registry is None:
            raise TransportError(self._needs_profile())
        if exposure.allow_origins:
            raise TransportError(self._no_origin())
        self._session = session
        self.server = server_module
        self.transport = HttpTransport(self._dispatcher(server_module, around_dispatch),
                                       registry=registry, exposure=exposure,
                                       auth=auth, server_module=server_module,
                                       profile_path=profile_path,
                                       profile_settle_ms=settle_ms)
        self._saved_session = None
        self._running = False

    # -- what a subclass changes ---------------------------------------------

    def _needs_profile(self) -> str:
        return (f"{self.label} needs an operator profile (`profile_path` or "
                f"`registry`): every request on it is bound to one of its "
                f"operators")

    def _no_origin(self) -> str:
        return (f"{self.label} takes no allowed origin: it is never called from "
                f"a browser page")

    def _dispatcher(self, server_module, around_dispatch):
        return HostDispatcher(server_module, around_dispatch)

    def _target(self):
        """The session to serve, read when the listener starts."""
        if self._session is None:
            raise TransportError(f"{self.label} has no session to serve")
        return self._session

    def _before_start(self) -> None:
        """Checks that refuse a start, raising `TransportError`."""

    def _attached(self) -> None:
        """Wiring done once the transport listens."""

    def _detached(self) -> None:
        """Undo `_attached`, after the transport stopped."""

    # -- lifecycle -----------------------------------------------------------

    @property
    def exposure(self) -> Exposure:
        return self.transport.exposure

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> tuple[str, int]:
        """Bind, and point the compiler server at the session while the listener
        runs. Raises `TransportError` when it cannot start."""
        session = self._target()
        self._before_start()
        self._saved_session = self.server.SESSION
        self.server.SESSION = session
        try:
            address = self.transport.start()
        except BaseException:
            self.server.SESSION = self._saved_session
            raise
        self._attached()
        self._running = True
        return address

    def stop(self) -> None:
        if not self._running:
            return
        # the transport first, so no request is left on the lock
        self.transport.stop()
        self._detached()
        self.server.SESSION = self._saved_session
        self._running = False

    @contextmanager
    def host_turn(self):
        """Hold the dispatch lock around the host's own work on the session (a
        swap, an undo, a ship), so no MCP request runs in the middle of it.
        Never enter it from inside `around_dispatch`."""
        with self.transport.binding.lock:
            yield

    def _latched(self) -> bool:
        return self.transport.latch.record() is not None

    def describe(self) -> list[str]:
        """The start-up lines a host prints for this listener."""
        scheme = "https" if self.exposure.tls else "http"
        lines = [f"{self._kind()}: MCP on {scheme}://{self.exposure.host}:"
                 f"{self.exposure.port_in_use}{ENDPOINT} (auth: "
                 f"{self.transport.authenticator.mode}; operators only, no "
                 f"browser origin)"]
        if self.transport.latch.path:
            lines.append(f"out-of-band E-Stop: revl estop --latch "
                         f"{self.transport.latch.path}")
        return lines

    def _kind(self) -> str:
        return "session listener"
