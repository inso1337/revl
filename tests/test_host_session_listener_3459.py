"""A host process exposes the session it already runs to the MCP verbs (issue #3459).

`revl.mcp.host_listener.SessionListener` is the operator listener of
`revl serve --http` (issue #1553) without the face: the MCP HTTP transport on a
`Session` the host holds in-process. The claims under test:

  * an MCP client checks, plans, admits, swaps and undoes on the host's own
    session, and the host's own calls see each change;
  * the listener authenticates every request and gates the verbs by the
    profile, as every revl listener does;
  * it never widens the authoring trust, which is the host's and shared;
  * it refuses both fork verbs, even for an operator granted `fork`;
  * the host's own turn and an MCP request take one lock, and each request
    runs inside the host's `around_dispatch`;
  * nothing listens unless a host constructs and starts a listener.

The live half drives a real cordis-py composition and skips without the pinned
fork; a skip is not a pass.
"""

import hashlib
import http.client
import importlib.util
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
_BACKEND = ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:  # `runtime`, imported only by cordis tests
    sys.path.insert(0, str(_BACKEND))

from revl import compile_source  # noqa: E402
from revl.mcp import server  # noqa: E402
from revl.mcp.http_guard import Exposure  # noqa: E402
from revl.mcp.http_transport import PROTOCOL_VERSION, TransportError  # noqa: E402
from revl.mcp.operator import parse_profile  # noqa: E402

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="booting a composition needs the cordis-py runtime; install it with "
           "`sh backends/python/setup.sh` and run under its venv",
)

SECRETS = {"ops": "ops-secret-3459", "reader": "reader-secret-3459",
           "forker": "forker-secret-3459"}


def _profile() -> str:
    grants = {"ops": "swap, undo, approve", "reader": "lease",
              "forker": "fork, swap"}
    lines = []
    for token, verbs in grants.items():
        digest = hashlib.sha256(SECRETS[token].encode("utf-8")).hexdigest()
        lines.append(f"operator {token} key sha256:{digest}")
        lines.append(f"operator {token} may {verbs} on *")
    return "\n".join(lines) + "\n"


PROFILE = _profile()


def _source(version: int) -> str:
    return f'''
service Info {{ fn version() -> Int }}
service Calc {{ fn double(n: Int) -> Int }}
component Agent provides info: Info {{
  provide info {{ fn version() = {version} }}
}}
component Helper provides calc: Calc {{
  provide calc {{ fn double(n) = n + n }}
}}
'''


V1, V2 = _source(1), _source(2)
# an untrusted author may not declare host code: G8 under the default trust
WITH_EXTERN = 'extern pure fn one() -> Int = @py {\n    return 1\n}\n' + _source(3)


# ---------------------------------------------------------------- clients

def _rpc(port, method, params=None, *, token=None, name=None, headers=None):
    """One MCP request over HTTP: (status, JSON body)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    sent = {"Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION, "Mcp-Method": method}
    if name is not None:
        sent["Mcp-Name"] = name
    if token is not None:
        sent["Authorization"] = f"Bearer {token}"
    sent.update(headers or {})
    params = dict(params or {})
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                       "io.modelcontextprotocol/clientCapabilities": {}}
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    conn.request("POST", "/mcp", body=json.dumps(message).encode("utf-8"),
                 headers=sent)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response.status, (json.loads(payload) if payload else None)


def _mcp(port, name, arguments=None, *, token=None, header_name=None):
    return _rpc(port, "tools/call", {"name": name, "arguments": arguments or {}},
                token=token, name=header_name or name)


def _op(port, who, name, arguments=None, *, header_name=None):
    """An operator's verdict (`structuredContent`) for one tool call."""
    status, body = _mcp(port, name, arguments, token=SECRETS[who],
                        header_name=header_name)
    assert status == 200, (status, body)
    return body["result"]["structuredContent"]


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def placeholder(monkeypatch):
    from revl.mcp.leases import LeaseBook
    from revl.mcp.session import Session

    held = Session()
    held.leases = LeaseBook()
    monkeypatch.setattr(server, "SESSION", held)
    return held


class _Host:
    """A host process: its own session, and a listener exposing it."""

    def __init__(self, tmp_path, *, loaded, around_dispatch=None):
        from revl.mcp.host_listener import SessionListener
        from revl.mcp.session import Session

        self.session = Session()
        self.session._wal_path = str(tmp_path / "host.wal")
        self.session.approval_policy = "auto"
        if loaded:
            self.session.load(compile_source(V1, "host_3459.rvl"), record=True,
                              origin={"source": V1})
        self.listener = SessionListener(
            self.session, exposure=Exposure("127.0.0.1", 0),
            registry=parse_profile(PROFILE), around_dispatch=around_dispatch,
            server_module=server)
        self.listener.start()
        self.port = self.listener.exposure.port_in_use

    def op(self, name, arguments=None, who="ops", **kw):
        return _op(self.port, who, name, arguments, **kw)

    def close(self):
        self.listener.stop()
        if self.session.loaded and not self.session.halted:
            import runtime as rt

            try:
                self.session.unload()
            finally:
                rt.clear_estop()
                rt._LIVE_FRAMES.clear()


@pytest.fixture
def host(tmp_path, placeholder):
    built = _Host(tmp_path, loaded=False)
    yield built
    built.close()
    assert server.SESSION is placeholder, "the listener put the server back"


@pytest.fixture
def live_host(tmp_path, placeholder):
    built = _Host(tmp_path, loaded=True)
    yield built
    built.close()
    assert server.SESSION is placeholder, "the listener put the server back"


def _version(session):
    return session.call("info", "version")["result"]


# ---------------------------------------------------------------- 1. the verbs

@needs_runtime
def test_an_mcp_client_changes_the_session_the_host_holds(live_host):
    session = live_host.session
    assert server.SESSION is session
    assert _version(session) == 1
    generation = session._generation

    checked = live_host.op("revl_check", {"source": V2})
    assert checked["ok"] is True, checked
    plan = live_host.op("revl_plan", {"source": V2})
    assert plan["ok"] is True and plan.get("against") == "session", plan
    admitted = live_host.op("revl_admit", {"source": V2, "manifest": session.ir})
    assert admitted["ok"] is True and admitted["admitted"] is True, admitted
    assert _version(session) == 1, "check, plan and admit change nothing"
    assert session._generation == generation

    swapped = live_host.op("revl_swap", {"source": V2})
    assert swapped["ok"] is True, swapped
    assert session._generation > generation
    # the host's own call on the swapped component sees the new body
    assert _version(session) == 2
    assert session.call("calc", "double", [4])["result"] == 8

    undone = live_host.op("revl_undo")
    assert undone["ok"] is True, undone
    assert _version(session) == 1


# ---------------------------------------------------------------- 2. identity

def test_no_credential_and_a_wrong_key_are_refused_before_dispatch(host):
    assert _mcp(host.port, "revl_check", {"source": V2})[0] == 401
    assert _mcp(host.port, "revl_check", {"source": V2}, token="nope")[0] == 401


@needs_runtime
def test_an_operator_without_the_swap_grant_cannot_swap(live_host):
    refused = live_host.op("revl_swap", {"source": V2}, who="reader")
    assert refused["ok"] is False, refused
    assert "swap" in json.dumps(refused["diagnostics"]), refused
    assert _version(live_host.session) == 1


def test_the_listener_needs_a_profile_and_refuses_a_browser_origin(placeholder):
    from revl.mcp.host_listener import SessionListener

    with pytest.raises(TransportError, match="operator profile"):
        SessionListener(object(), exposure=Exposure("127.0.0.1", 0))
    with pytest.raises(TransportError, match="no allowed origin"):
        SessionListener(object(), exposure=Exposure(
            "127.0.0.1", 0, allow_origins=("https://app.example.com",)),
            registry=parse_profile(PROFILE))
    with pytest.raises(TransportError, match="without TLS"):
        SessionListener(object(), exposure=Exposure("10.0.0.5", 0),
                        registry=parse_profile(PROFILE)).start()
    assert server.SESSION is placeholder


# ---------------------------------------------------------------- 3. trust

def test_the_listener_cannot_widen_the_authoring_trust(tmp_path, placeholder):
    before = server.AUTHORING
    built = _Host(tmp_path, loaded=False)
    try:
        status, body = _rpc(built.port, "tools/list", token=SECRETS["ops"])
        assert status == 200, (status, body)
        names = [tool["name"] for tool in body["result"]["tools"]]
        assert names and not [n for n in names
                              if "authoring" in n or "trust" in n], names
        assert server.set_authoring_trust not in server._HANDLERS.values()

        refused = built.op("revl_check", {"source": WITH_EXTERN})
        assert refused["ok"] is False, refused
        assert "G8" in [d.get("code") for d in refused["diagnostics"]], refused

        status, body = _mcp(built.port, "revl_approve",
                            {"hash": "0" * 64, "asToken": "reader"},
                            token=SECRETS["ops"])
        assert status == 200, (status, body)
        cast = body["result"]["structuredContent"]
        assert cast["ok"] is False and "casts only as itself" in \
            cast["diagnostics"][0]["message"], cast
    finally:
        built.close()
    assert server.AUTHORING is before, "the listener never wrote AUTHORING"


# ---------------------------------------------------------------- 4. no fork

@pytest.mark.parametrize("verb", ["revl_fork", "revl_fork_confirm"])
def test_both_fork_verbs_are_refused_for_an_operator_granted_fork(host, verb):
    refused = host.op(verb, {}, who="forker")
    assert refused["ok"] is False and refused["code"] == "HOST_NO_FORK", refused
    detail = refused["diagnostics"][0]
    assert detail["category"] == "session" and detail["plain"], detail
    assert server.SESSION is host.session


def test_the_hatch_cannot_reach_a_fork_verb(host):
    refused = host.op("revl_verbs", {"name": "revl_fork_confirm", "args": {}},
                      who="forker", header_name="revl_fork_confirm")
    assert refused["ok"] is False and refused["code"] == "HOST_NO_FORK", refused
    assert server.SESSION is host.session


def test_host_no_fork_has_an_explain_entry():
    from revl import diagnostics

    assert diagnostics.OTHER_CODES["HOST_NO_FORK"]["category"] == "session"


# ---------------------------------------------------------------- 5. one lock

def test_the_host_turn_and_a_request_take_one_lock(tmp_path, placeholder):
    seen = []

    def pause(fn):
        seen.append("paused")
        try:
            return fn()
        finally:
            seen.append("resumed")

    built = _Host(tmp_path, loaded=False, around_dispatch=pause)
    try:
        answered = threading.Event()
        verdicts = []

        def request():
            verdicts.append(built.op("revl_check", {"source": V2}))
            answered.set()

        with built.listener.host_turn():
            assert built.listener.transport.binding.lock.locked()
            worker = threading.Thread(target=request, daemon=True)
            worker.start()
            assert not answered.wait(0.5), "the request ran inside the host turn"
            assert seen == []
        assert answered.wait(60), "the request never ran after the host turn"
        worker.join(timeout=5)
        assert verdicts[0]["ok"] is True, verdicts
        assert seen == ["paused", "resumed"]
    finally:
        built.close()
    assert server.SESSION is placeholder


# ---------------------------------------------------------------- 6. off by default

def test_a_host_without_a_started_listener_exposes_nothing(placeholder):
    from revl.mcp.host_listener import SessionListener
    from revl.mcp.session import Session

    session = Session()
    assert server.SESSION is placeholder
    listener = SessionListener(session, exposure=Exposure("127.0.0.1", 0),
                               registry=parse_profile(PROFILE))
    assert listener.transport.listener is None, "constructing binds no socket"
    assert not listener.running
    listener.stop()   # a listener never started stops as a no-op
    assert server.SESSION is placeholder


def test_the_operator_listener_is_a_session_listener():
    from revl.mcp.host_listener import SessionListener
    from revl.mcp.operator_listener import OperatorListener

    assert issubclass(OperatorListener, SessionListener)
