"""A host process exposes its running session to the MCP verbs (issue #3459).

`host_listener.SessionListener` puts the MCP HTTP transport on a session the
host holds, with no face. The claims under test:

  * an MCP client runs check, plan, admit, swap and undo against the
    composition the host is running, and the host sees the swap;
  * a request with no credential, or a wrong one, is refused before dispatch,
    and an operator without the `swap` grant cannot swap;
  * an attached client cannot widen its trust: no listed verb sets the
    authoring trust, host code is still refused under the host's trust,
    `asToken` cannot name another operator, and the listener never writes
    `server.AUTHORING`;
  * both fork verbs are refused, whatever the caller's grants;
  * `host_turn()` and a request share one lock, and `around_dispatch` wraps
    each request;
  * a host that constructs no listener exposes nothing.

The live tests drive a real cordis-py composition and skip without the pinned
fork; a skip is not a pass.
"""

import hashlib
import http.client
import importlib.util
import io
import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
_BACKEND = ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:  # `runtime`, imported only by cordis tests
    sys.path.insert(0, str(_BACKEND))

from revl import compile_source  # noqa: E402
from revl.mcp import server  # noqa: E402
from revl.mcp.host_listener import (HOST_REFUSED_TOOLS, HostDispatcher,  # noqa: E402
                                    SessionListener)
from revl.mcp.http_guard import Exposure  # noqa: E402
from revl.mcp.http_transport import PROTOCOL_VERSION, TransportError  # noqa: E402
from revl.mcp.operator import parse_profile  # noqa: E402

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="booting a composition needs the cordis-py runtime; install it with "
           "`sh backends/python/setup.sh` and run under its venv",
)

SECRETS = {"ops": "ops-secret-3459", "reader": "reader-secret-3459"}


def _profile() -> str:
    grants = {"ops": "swap, undo, fork, call", "reader": "lease"}
    lines = []
    for token, verbs in grants.items():
        digest = hashlib.sha256(SECRETS[token].encode("utf-8")).hexdigest()
        lines.append(f"operator {token} key sha256:{digest}")
        lines.append(f"operator {token} may {verbs} on *")
    return "\n".join(lines) + "\n"


PROFILE = _profile()


def _source(version: int) -> str:
    return f'''
service Info {{
  fn version() -> Int
}}
component Agent provides info: Info {{
  provide info {{
    fn version() = {version}
  }}
}}
'''


V1 = _source(1)
V2 = _source(2)
WITH_EXTERN = '''
extern pure fn seven() -> Int = @py {
    return 7
}
service Info {
  fn version() -> Int
}
component Agent provides info: Info {
  provide info {
    fn version() = seven()
  }
}
'''


# ---------------------------------------------------------------- clients

#: port -> the listener's transport, so a request can be driven through it
_TRANSPORTS: dict = {}


def _mcp(port, name, arguments=None, *, token=None, method="tools/call"):
    """One MCP request through the listener's own transport: (status, JSON
    body). It runs the transport's whole request path (the Host and Origin
    guard, authentication, framing, dispatch) on an in-memory request, so the
    suite also runs where a sandbox refuses a loopback connect; the socket
    itself is the shared `HttpTransport`'s, covered by the 1553 and 3430
    suites."""
    headers = http.client.HTTPMessage()
    for key, value in {"Host": f"127.0.0.1:{port}",
                       "Content-Type": "application/json",
                       "Accept": "application/json, text/event-stream",
                       "MCP-Protocol-Version": PROTOCOL_VERSION,
                       "Mcp-Method": method}.items():
        headers[key] = value
    params = {"_meta": {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                        "io.modelcontextprotocol/clientCapabilities": {}}}
    if method == "tools/call":
        headers["Mcp-Name"] = name
        params.update({"name": name, "arguments": arguments or {}})
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    body = json.dumps(message).encode("utf-8")
    headers["Content-Length"] = str(len(body))
    request = types.SimpleNamespace(headers=headers, path="/mcp",
                                    request=object(), rfile=io.BytesIO(body),
                                    wfile=io.BytesIO(), connection=None)
    status, reply, _extra = _TRANSPORTS[port].respond(request, "POST")
    stream = getattr(request, "_revl_stream", None)
    assert stream is None or not stream.finish(reply), "an SSE reply"
    return status, reply


def _operator(port, who, name, arguments=None):
    """An operator's verdict (`structuredContent`) for one tool call."""
    status, body = _mcp(port, name, arguments, token=SECRETS[who])
    assert status == 200, (status, body)
    return body["result"]["structuredContent"]


# ---------------------------------------------------------------- the host

class _Host:
    """A host process: its own running session, and a listener on it."""

    def __init__(self, tmp_path, around_dispatch=None):
        from revl.mcp.session import Session

        self.session = Session()
        self.session._wal_path = str(tmp_path / "session.wal")
        self.session.approval_policy = "auto"
        self.session.load(compile_source(V1, "info_3459.rvl"), record=True,
                          origin={"source": V1})
        self.listener = SessionListener(
            self.session, exposure=Exposure("127.0.0.1", 0),
            registry=parse_profile(PROFILE), around_dispatch=around_dispatch,
            server_module=server)
        self.listener.start()
        self.port = self.listener.exposure.port_in_use
        _TRANSPORTS[self.port] = self.listener.transport

    def op(self, name, arguments=None, who="ops"):
        return _operator(self.port, who, name, arguments)

    def version(self):
        """The host's own call on the running composition."""
        with self.listener.host_turn() as session:
            answer = session.call("info", "version", {})
        return answer["result"]

    def close(self):
        import runtime as rt

        self.listener.stop()
        try:
            if self.session.loaded and not self.session.halted:
                self.session.unload()
        finally:
            rt.clear_estop()
            rt._LIVE_FRAMES.clear()


@pytest.fixture
def placeholder(monkeypatch):
    from revl.mcp.leases import LeaseBook
    from revl.mcp.session import Session

    session = Session()
    session.leases = LeaseBook()
    monkeypatch.setattr(server, "SESSION", session)
    return session


@pytest.fixture
def host(tmp_path, placeholder):
    built = _Host(tmp_path)
    yield built
    built.close()
    assert server.SESSION is placeholder, "the listener put the server back"


# ---------------------------------------------------------------- the verbs

@needs_runtime
def test_the_verbs_reach_the_composition_the_host_is_running(host):
    assert server.SESSION is host.session
    assert host.version() == 1
    generation = host.session._generation

    checked = host.op("revl_check", {"source": V2})
    assert checked["ok"] is True, checked

    planned = host.op("revl_plan", {"source": V2})
    assert planned["ok"] is True and planned.get("against") == "session", planned
    assert host.version() == 1, "a plan applies nothing"

    admitted = host.op("revl_admit", {"source": V2, "manifest": host.session.ir,
                                      "replacing": ["Agent"]})
    assert admitted["ok"] is True, admitted

    swapped = host.op("revl_swap", {"source": V2})
    assert swapped["ok"] is True and swapped.get("swapped") is not False, swapped
    assert host.session._generation > generation
    assert host.version() == 2, "the host sees the swap"

    undone = host.op("revl_undo")
    assert undone["ok"] is True, undone
    assert host.version() == 1


# ---------------------------------------------------------------- identity

@needs_runtime
def test_an_unauthenticated_or_unauthorised_client_is_refused(host):
    status, _ = _mcp(host.port, "revl_swap", {"source": V2})
    assert status == 401
    status, _ = _mcp(host.port, "revl_swap", {"source": V2}, token="not-a-key")
    assert status == 401
    assert host.version() == 1

    refused = host.op("revl_swap", {"source": V2}, who="reader")
    assert refused["ok"] is False, refused
    assert host.version() == 1


@needs_runtime
def test_an_attached_client_cannot_widen_its_trust(host):
    before = server.AUTHORING
    status, body = _mcp(host.port, None, token=SECRETS["ops"], method="tools/list")
    assert status == 200, body
    listed = {tool["name"] for tool in body["result"]["tools"]}
    assert not {name for name in listed if "trust" in name or "author" in name}

    # host code under the host's default trust is refused for an operator too
    refused = host.op("revl_check", {"source": WITH_EXTERN})
    assert refused["ok"] is False, refused

    # an operator cannot act as another one
    status, body = _mcp(host.port, "revl_swap",
                        {"source": V2, "asToken": "ops"}, token=SECRETS["reader"])
    assert status != 200 or body["result"]["structuredContent"]["ok"] is False, body
    assert host.version() == 1

    host.listener.stop()
    assert server.AUTHORING is before, "the listener never wrote the trust"


@needs_runtime
@pytest.mark.parametrize("verb", sorted(HOST_REFUSED_TOOLS))
def test_a_fork_is_refused_for_an_operator_holding_the_grant(host, verb):
    refused = host.op(verb, {"at": -1} if verb == "revl_fork" else {"hash": "x"})
    assert refused["ok"] is False, refused
    assert refused["code"] == "HOST_NO_FORK", refused
    assert server.SESSION is host.session


# ---------------------------------------------------------------- the lock

@needs_runtime
def test_host_turn_and_a_request_share_one_lock(host):
    answered = []

    def request():
        answered.append(host.op("revl_swap", {"source": V2}))

    with host.listener.host_turn():
        worker = threading.Thread(target=request)
        worker.start()
        time.sleep(0.3)
        assert answered == [], "the request waited for the host's turn"
    worker.join(timeout=60)
    assert answered and answered[0]["ok"] is True, answered
    assert host.version() == 2


@needs_runtime
def test_around_dispatch_runs_each_request(tmp_path, placeholder):
    seen = []

    def around(fn):
        seen.append(True)
        return fn()

    built = _Host(tmp_path, around_dispatch=around)
    try:
        assert built.op("revl_check", {"source": V2})["ok"] is True
        assert seen == [True]
    finally:
        built.close()
    assert server.SESSION is placeholder


# ---------------------------------------------------------------- runtime-free

def test_a_host_with_no_listener_exposes_nothing(placeholder):
    from revl.mcp.session import Session

    Session()
    assert server.SESSION is placeholder


def test_the_listener_refuses_to_start_without_a_profile_or_with_an_origin():
    from revl.mcp.session import Session

    with pytest.raises(TransportError):
        SessionListener(Session(), exposure=Exposure("127.0.0.1", 0))
    with pytest.raises(TransportError):
        SessionListener(None, exposure=Exposure("127.0.0.1", 0),
                        registry=parse_profile(PROFILE))


def test_the_dispatcher_refuses_a_fork_through_the_hatch_too():
    dispatcher = HostDispatcher(server)
    answer = dispatcher.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                "params": {"name": "revl_verbs", "arguments": {
                                    "name": "revl_fork", "args": {"at": -1}}}})
    payload = answer["result"]["structuredContent"]
    assert answer["result"]["isError"] is True
    assert payload["code"] == "HOST_NO_FORK", payload


class _RecordingServer:
    """A stub server module for the dispatcher (issue #4827): every `handle`
    call is recorded, so a test can assert a verb was NOT executed. Verb
    resolution and the refusal payload delegate to the real server module, so
    the dispatcher under test sees the same names and codes as in production."""

    def __init__(self):
        self.handled = []

    def _called_verb(self, name, arguments):
        return server._called_verb(name, arguments)

    def _session_error(self, message, **kwargs):
        return server._session_error(message, **kwargs)

    def handle(self, message):
        self.handled.append(message)
        return {"jsonrpc": "2.0", "id": message.get("id"),
                "result": {"executed": message["params"]["name"]}}


#: the arguments each verb takes in the dispatcher tests below
_VERB_ARGS = {"revl_fork": {"at": -1}, "revl_fork_confirm": {"hash": "x"},
              "revl_check": {"source": "x"}}


def _tools_call(verb, hatch):
    """The params of a tools/call naming `verb`, directly or through the
    `revl_verbs` hatch (a hatch call answers as the verb it names)."""
    arguments = _VERB_ARGS[verb]
    if hatch:
        return {"name": "revl_verbs",
                "arguments": {"name": verb, "args": arguments}}
    return {"name": verb, "arguments": arguments}


@pytest.mark.parametrize("verb", sorted(HOST_REFUSED_TOOLS))
@pytest.mark.parametrize("hatch", [False, True], ids=["direct", "hatch"])
def test_an_idless_fork_call_is_refused_and_not_dispatched(verb, hatch):
    """Issue #4827: an id-less tools/call (a JSON-RPC notification) naming a
    refused verb must be dropped, not dispatched. `_refusal` used to return
    None for id-less messages, so `handle` fell through to `server.handle`,
    which EXECUTES the verb (`_call_tool`) and only then discards the response
    at its own `request_id is None` check. A notification gets no response, so
    the refusal is a drop, but a drop that does not dispatch."""
    stub = _RecordingServer()
    dispatcher = HostDispatcher(stub)
    message = {"jsonrpc": "2.0", "method": "tools/call",
               "params": _tools_call(verb, hatch)}
    assert dispatcher.handle(message) is None, "a notification gets no response"
    assert stub.handled == [], "the refused verb must not reach the server"


@pytest.mark.parametrize("hatch", [False, True], ids=["direct", "hatch"])
def test_an_idless_allowed_call_is_still_dispatched(hatch):
    """Control against over-refusal (issue #4827): an id-less call naming an
    ALLOWED verb is not refused and still reaches the server, which answers
    the notification with None of its own."""
    stub = _RecordingServer()
    dispatcher = HostDispatcher(stub)
    message = {"jsonrpc": "2.0", "method": "tools/call",
               "params": _tools_call("revl_check", hatch)}
    answer = dispatcher.handle(message)
    assert answer is not None, "the stub answered, so the call was dispatched"
    assert stub.handled == [message]
