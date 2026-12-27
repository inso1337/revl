"""A host process exposes its running session to the MCP verbs (issue #3459).

The compiler server drives one module global, `server.SESSION`. A host that
embeds revl (an engine, a served application) holds its own running
`Session`, and until now an MCP client could not reach it: the host could only
borrow the stage handlers behind a route of its own. `SessionListener` puts the
MCP Streamable HTTP transport of `http_transport` on the host's session, the
way `operator_listener.OperatorListener` puts it on a face's:

    listener = SessionListener(session, exposure=Exposure("127.0.0.1", 0),
                               profile_path="ops.profile")
    host, port = listener.start()      # MCP at http://host:port/mcp
    with listener.host_turn():         # the host's own swap takes the one lock
        session.swap(...)
    listener.stop()

What that gives, and nothing more:

  * **Off by default.** A host that constructs no listener opens no socket and
    leaves `server.SESSION` alone; `revl mcp serve` is unchanged.
  * **Authenticated per request.** A profile is required, exactly as on the
    operator listener: a bearer secret matching a `key sha256:` line, or a
    client certificate under mutual TLS. A request without one is refused
    before dispatch, and every verb is gated by the caller's grants.
  * **No authority the host did not give.** The listener never writes the
    authoring trust (`server.AUTHORING`): the host sets it once with
    `set_authoring_trust`, and it is shared by the host's own calls and every
    attached operator. No verb reaches it, so a client cannot widen it.
  * **No fork.** A fork replaces the server's session with a branch the host
    does not hold, so `revl_fork` and `revl_fork_confirm` are refused here
    (`HOST_NO_FORK`), whatever the caller's grants.
  * **One lock.** Requests hold the transport's dispatch lock; `host_turn()`
    takes the same lock for the host's own changes. `around_dispatch(fn)`, when
    given, runs each request inside that lock (a host pauses its own loop
    there), so it must not wait on anything that takes `host_turn()`.
  * **Never a browser's.** It takes no `--allow-origin`, and like every revl
    listener it refuses a non-loopback address without TLS.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

from .http_guard import Exposure
from .http_transport import ENDPOINT, HttpTransport, ServerDispatcher, TransportError
from .live_profile import DEFAULT_SETTLE_MS

#: The verbs a host's session is never driven by here: a fork rebinds the
#: server's session to a branch the host does not hold.
HOST_REFUSED_TOOLS = frozenset({"revl_fork", "revl_fork_confirm"})

#: A refused id-less call (a JSON-RPC notification) is dropped, not dispatched.
#: It must NOT fall through to the server's `handle`: the server executes the
#: verb (`_call_tool`, server.py:8461) before its own `request_id is None`
#: check discards the response (server.py:8507), so falling through would run
#: a fork the host refused. A notification gets no response, so the refusal is
#: a drop, but a drop that does not dispatch. On the shipped HTTP path
#: `HttpTransport.process` already answers 202 for notifications before
#: dispatch (http_transport.py:715-718); this sentinel covers direct and
#: embedded use of `HostDispatcher`.
_DROP_REFUSED_NOTIFICATION = object()


class HostDispatcher(ServerDispatcher):
    """The compiler server's `handle`, without the fork verbs, run inside the
    host's `around_dispatch` when it gave one."""

    def __init__(self, server_module, around_dispatch=None) -> None:
        super().__init__(server_module)
        self.around = around_dispatch

    def handle(self, message: dict):
        refused = self._refusal(message)
        if refused is _DROP_REFUSED_NOTIFICATION:
            return None
        if refused is not None:
            return refused
        if self.around is None:
            return self.server.handle(message)
        return self.around(lambda: self.server.handle(message))

    def _refusal(self, message):
        if not isinstance(message, dict) or message.get("method") != "tools/call":
            return None
        params = message.get("params") or {}
        # a call through the `revl_verbs` hatch answers as the verb it names
        name = self.server._called_verb(params.get("name"),
                                        params.get("arguments") or {})
        if name not in HOST_REFUSED_TOOLS:
            return None
        payload = self.server._session_error(
            f"`{name}` is refused: this session belongs to a host process that "
            f"holds it directly, so it cannot be forked here; change it in "
            f"place with `revl_swap`, or ask the host to fork",
            refusal_code="HOST_NO_FORK")
        if message.get("id") is None:
            # a notification: no response to send, so the refusal is a drop
            # that must not dispatch (issue #4827)
            return _DROP_REFUSED_NOTIFICATION
        return {"jsonrpc": "2.0", "id": message["id"], "result": {
            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "isError": True,
            "structuredContent": payload,
        }}


class SessionListener:
    """The MCP HTTP transport on a host's session (see the module docstring)."""

    def __init__(self, session, *, exposure: Exposure,
                 profile_path: str | None = None, registry=None,
                 auth: str = "bearer", settle_ms: int = DEFAULT_SETTLE_MS,
                 around_dispatch=None, server_module=None) -> None:
        if server_module is None:
            from . import server as server_module  # noqa: PLC0415
        if session is None:
            raise TransportError("the host listener has no session to serve")
        if not profile_path and registry is None:
            raise TransportError(
                "a host listener needs an operator profile: every request on "
                "it is bound to one of its operators")
        if exposure.allow_origins:
            raise TransportError(
                "a host listener takes no allowed origin: it is never called "
                "from a browser page")
        self.session = session
        self.server = server_module
        self.transport = HttpTransport(HostDispatcher(server_module, around_dispatch),
                                       registry=registry, exposure=exposure,
                                       auth=auth, server_module=server_module,
                                       profile_path=profile_path,
                                       profile_settle_ms=settle_ms)
        self._saved_session = None
        self._running = False

    @property
    def exposure(self) -> Exposure:
        return self.transport.exposure

    def start(self) -> tuple[str, int]:
        """Bind and point the compiler server at the host's session. Raises
        `TransportError` when it cannot start."""
        if self._running:
            raise TransportError("the host listener is already running")
        self._saved_session = self.server.SESSION
        self.server.SESSION = self.session
        try:
            address = self.transport.start()
        except BaseException:
            self.server.SESSION = self._saved_session
            raise
        self._running = True
        return address

    def stop(self) -> None:
        if not self._running:
            return
        self.transport.stop()
        self.server.SESSION = self._saved_session
        self._running = False

    @contextmanager
    def host_turn(self):
        """Hold the dispatch lock for the host's own change, so no attached
        request runs beside it. Yields the session the verbs drive."""
        with self.transport.binding.lock:
            yield self.server.SESSION if self._running else self.session

    def describe(self) -> list[str]:
        """The start-up lines a host can print for this listener."""
        scheme = "https" if self.exposure.tls else "http"
        lines = [f"host session: MCP on {scheme}://{self.exposure.host}:"
                 f"{self.exposure.port_in_use}{ENDPOINT} (auth: "
                 f"{self.transport.authenticator.mode}; operators only, no "
                 f"browser origin)"]
        if self.transport.latch.path:
            lines.append(f"out-of-band E-Stop: revl estop --latch "
                         f"{self.transport.latch.path}")
        return lines
