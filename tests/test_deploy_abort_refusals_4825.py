"""The ABORT leg of the runner protocol fails closed (issue #4825).

The ABORT leg (:func:`deploy.serve_abort_request` on the runner,
:func:`deploy.request_abort` on the conductor) rode on PR #4167 with no tests
of its own. This file locks in the six refusal branches, modeled on the
COMMIT-leg siblings in `test_deploy_commit_runner_118.py`:

  * a malformed abort request REFUSES on the runner (LINK_TRANSPORT);
  * a runner with no signing key REFUSES rather than answering unsigned, and
    still echoes the challenge;
  * a reply that does not echo this request's challenge is refused;
  * a REFUSE verdict is not a settlement, so the conductor never reports a
    rollback it did not obtain;
  * an ABORTED receipt whose signature does not verify is unattributable;
  * an ABORTED receipt in the wrong phase (commit-load, re-signed so the
    signature check passes) is refused as not an abort-unload record.

The ABORT leg never touches the staged bytes (the runner loads nothing that
outlives its exchange), so these tests need no bundle fixture: synthetic
bundle paths are enough.

The file also carries the docs-agreement guard for the docstrings fixed
under the same issue (the ABORT routing, the three phases, and the
fail-closed driver list), scanned from the source with `ast` the way
`test_deploy_docs_2716.py` scans the admission table.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from revl import deploy  # noqa: E402

DEPLOY_SRC = ROOT / "src" / "revl" / "deploy.py"

# The HOST's own receipt-signing key (design R5: the receipt key is the host's
# identity). The conductor never holds it to sign; it only checks the reply.
HOST_KEY = b"item-118-abort-refusals-4825-host-key"


def _abort_request(challenge="abort-challenge-0"):
    return deploy.AbortRequest(bundle="/staged/app", backend="python",
                               challenge=challenge)


# ---------------------------------------------------------------------------
# the runner refuses what it cannot parse or cannot sign
# ---------------------------------------------------------------------------


def test_malformed_abort_request_refuses_on_the_runner():
    """A request the runner cannot parse must refuse, never settle on a guess."""
    response = deploy.serve_abort_request(
        {"kind": deploy.ABORT_REQUEST_KIND,
         "version": deploy.ABORT_PROTOCOL_VERSION,
         "backend": "python", "challenge": "c"},  # no `bundle`
        host_key=HOST_KEY)
    parsed = deploy.AbortResponse.from_wire(response)
    assert parsed.receipt["verdict"] == deploy.REFUSE
    assert parsed.receipt["link"] == deploy.LINK_TRANSPORT


def test_runner_with_no_signing_key_refuses_to_abort():
    """With no host key the runner cannot mint an attributable settlement, so it
    REFUSES rather than returning an unsigned ABORT, and still echoes the
    challenge so the conductor can bind the refusal to its request."""
    request = _abort_request()
    response = deploy.serve_abort_request(request.to_wire(), host_key=None)
    parsed = deploy.AbortResponse.from_wire(response)
    assert parsed.receipt["verdict"] == deploy.REFUSE
    assert parsed.receipt["link"] == deploy.LINK_TRANSPORT
    assert parsed.challenge == request.challenge


# ---------------------------------------------------------------------------
# the conductor refuses what does not answer THIS request
# ---------------------------------------------------------------------------


class _ReplaysAWrongChallenge:
    def __init__(self, inner):
        self._inner = inner

    def send(self, request_wire, *, now=None):
        response = self._inner.send(request_wire, now=now)
        response["challenge"] = "some-other-exchange"
        return response


def test_abort_reply_that_does_not_echo_the_challenge_is_refused():
    runner = deploy.InProcessTransport(host_key=HOST_KEY)
    ok, reason, receipt = deploy.request_abort(
        _ReplaysAWrongChallenge(runner), _abort_request(), host_key=HOST_KEY)
    assert not ok
    assert receipt["verdict"] == deploy.REFUSE
    assert receipt["link"] == deploy.LINK_TRANSPORT
    assert "challenge" in reason


def test_abort_refuse_verdict_is_not_a_settlement():
    """A REFUSE receipt answers the request but settles nothing: the conductor
    reports the host as not having settled its slice, never as rolled back."""
    runner = deploy.InProcessTransport(host_key=None)
    ok, reason, receipt = deploy.request_abort(
        runner, _abort_request(), host_key=HOST_KEY)
    assert not ok
    assert receipt["verdict"] == deploy.REFUSE
    assert "did not settle" in reason


# ---------------------------------------------------------------------------
# an ABORTED receipt must be attributable and in the ABORT phase
# ---------------------------------------------------------------------------


class _FlipsTheReceiptSignature:
    def __init__(self, inner):
        self._inner = inner

    def send(self, request_wire, *, now=None):
        response = self._inner.send(request_wire, now=now)
        signature = response["receipt"]["signature"]
        response["receipt"]["signature"] = (
            ("0" if signature[0] != "0" else "1") + signature[1:])
        return response


def test_unsigned_abort_receipt_is_refused():
    """An ABORTED receipt that does not verify against the host's key cannot be
    attributed to the host, so the rollback is not claimed."""
    runner = deploy.InProcessTransport(host_key=HOST_KEY)
    ok, reason, receipt = deploy.request_abort(
        _FlipsTheReceiptSignature(runner), _abort_request(), host_key=HOST_KEY)
    assert not ok
    assert "unattributable" in reason


class _ReSignsWithAWrongPhase:
    """Mutates the receipt's phase and re-signs it with the host's key, so the
    signature check passes and only the phase check can refuse."""

    def __init__(self, inner, host_key):
        self._inner = inner
        self._host_key = host_key

    def send(self, request_wire, *, now=None):
        response = self._inner.send(request_wire, now=now)
        receipt = response["receipt"]
        receipt["phase"] = deploy.COMMIT_PHASE
        receipt["signature"] = deploy._receipt_mac(receipt, self._host_key)
        return response


def test_wrong_phase_abort_receipt_is_refused():
    """A correctly signed receipt in the COMMIT phase is not an ABORT
    settlement: a commit-load record can never stand in for an abort-unload
    one, even when the host's own key signed it."""
    runner = deploy.InProcessTransport(host_key=HOST_KEY)
    ok, reason, receipt = deploy.request_abort(
        _ReSignsWithAWrongPhase(runner, HOST_KEY), _abort_request(),
        host_key=HOST_KEY)
    assert not ok
    assert deploy.ABORT_PHASE in reason
    assert deploy.COMMIT_PHASE in reason


# ---------------------------------------------------------------------------
# docs agreement: the corrected docstrings name the ABORT leg
# ---------------------------------------------------------------------------

#: symbol -> (substrings the docstring must carry, substrings it must not).
#: Methods are keyed "Class.method"; the scanner below resolves them.
DOCSTRING_EXPECTATIONS = {
    "serve_deploy_request": (["serve_abort_request", "ABORT_REQUEST_KIND"], []),
    "InProcessTransport": (["serve_abort_request", "all three phases"],
                           ["BOTH phases"]),
    "InProcessTransport.send": (["serve_abort_request"], []),
    "ProcessRunnerTransport": (["ABORT abort-requests", "all three phases",
                                "request_abort"], ["BOTH phases"]),
    "deploy_admit_command": (["serve_abort_request", "all three phases"],
                             ["BOTH phases"]),
}


def _docstrings() -> dict[str, str]:
    tree = ast.parse(DEPLOY_SRC.read_text(encoding="utf-8"))
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name in DOCSTRING_EXPECTATIONS:
                found[node.name] = ast.get_docstring(node) or ""
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qualified = f"{node.name}.{child.name}"
                    if qualified in DOCSTRING_EXPECTATIONS:
                        found[qualified] = ast.get_docstring(child) or ""
        elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in DOCSTRING_EXPECTATIONS):
            found[node.name] = ast.get_docstring(node) or ""
    return found


def test_docstring_scan_finds_the_abort_leg_sites():
    # Positive control: the scan must see every guarded docstring, or the
    # guard below would pass vacuously.
    assert set(_docstrings()) == set(DOCSTRING_EXPECTATIONS)


def test_deploy_docstrings_describe_the_abort_leg():
    """Issue #4825: the docstrings that rode on PR #4167 describing only
    PREPARE and COMMIT must name the ABORT routing, the three phases, and
    request_abort in the fail-closed driver list, so a regression to the
    stale text fails here."""
    docs = _docstrings()
    for name, (required, forbidden) in DOCSTRING_EXPECTATIONS.items():
        for needle in required:
            assert needle in docs[name], \
                f"{name} docstring no longer mentions {needle!r}"
        for needle in forbidden:
            assert needle not in docs[name], \
                f"{name} docstring regressed to the stale {needle!r} wording"
