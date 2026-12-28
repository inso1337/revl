"""A verifier role in the pool, the worker brief, and a combine step that takes
only approved outputs (docs/design/pool-claim-verifier.md,
`src/revl/pool_verify.py`).

The acceptance clauses, each a test below:

1. One worker and one verifier: an output the verifier rejects never reaches
   the combine step (`test_rejected_output_never_reaches_combine`).
2. A worker brief contains no field outside task, budget and the scoped
   capability (`test_brief_has_exactly_three_fields` and the refusals).
3. Free text is not a claim kind (`test_free_text_claim_is_refused`).
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from revl import peer_authority  # noqa: E402
from revl import peer_identity as pi  # noqa: E402
from revl import peer_pool as pp  # noqa: E402
from revl import pool_verify as pv  # noqa: E402
from revl.attest import key_id  # noqa: E402

OP_KEY = b"pool-operator-key-verifier"

#: Fixture-only identities: the seeds are committed, so these keys are public.
WORKER_ID = pi.identity_from_seed("peer-worker", b"seed/worker/verifier")
VERIFIER_ID = pi.identity_from_seed("peer-verifier", b"seed/verifier/verifier")
ATTESTOR_ID = pi.identity_from_seed("attestor", b"seed/attestor/verifier")


def square_sum(a, b):
    return {"value": a * a + b * b}


FUNCTIONS = {"square_sum": square_sum}


def make_charter(**overrides):
    spec = dict(
        pool_id="lab-verify",
        ceiling=("compute()",),
        tiers={pp.ENTRY_TIER: pp.TierGrant(caps=("compute()",))},
        admit_key_ids=(key_id(OP_KEY),),
        revoke_key_ids=(key_id(OP_KEY),),
        attest_key_ids=(ATTESTOR_ID.key_id,),
        verify_key_ids=(VERIFIER_ID.key_id,),
        identity_mode=pp.MODE_ASYMMETRIC)
    spec.update(overrides)
    return pp.sign_charter(pp.PoolCharter(**spec), OP_KEY)


def directory():
    found = pi.IdentityDirectory()
    for identity in (WORKER_ID, VERIFIER_ID, ATTESTOR_ID):
        found.register(identity.public())
    return found


def entry(task_id, output, claim, signer=VERIFIER_ID):
    verdict = pv.verify_claim(task_id=task_id, worker_id=WORKER_ID.peer_id,
                              claim=claim, output=output, identity=signer,
                              functions=FUNCTIONS)
    return {"task_id": task_id, "worker_id": WORKER_ID.peer_id,
            "claim": claim, "output": output, "verdict": verdict}


class Combiner:
    def __init__(self):
        self.seen = []

    def __call__(self, outputs):
        self.seen.append(list(outputs))
        return len(outputs)


# ---------------------------------------------------------------------------
# acceptance 1: one worker, one verifier, a rejected output never combines
# ---------------------------------------------------------------------------


def test_rejected_output_never_reaches_combine():
    claim = {"kind": "recompute", "function": "square_sum",
             "inputs": [3, 4]}
    good = entry("t-good", {"value": 25}, claim)
    bad = entry("t-bad", {"value": 26}, claim)
    assert good["verdict"]["verdict"] == pv.APPROVED
    assert bad["verdict"]["verdict"] == pv.REJECTED
    combiner = Combiner()
    result = pv.combine([good, bad], combiner,
                        charter_record=make_charter(), directory=directory())
    assert combiner.seen == [[{"value": 25}]]
    assert result["approved"] == ["t-good"]
    assert [r["link"] for r in result["refused"]] == [pv.LINK_VERDICT_REJECTED]
    assert result["ok"] is False


def test_only_rejected_output_does_not_call_combine():
    claim = {"kind": "digest", "digest": pv.output_digest(b"right")}
    combiner = Combiner()
    result = pv.combine([entry("t1", b"wrong", claim)], combiner,
                        charter_record=make_charter(), directory=directory())
    assert combiner.seen == []
    assert result["combined"] is None


def test_unverified_output_is_refused():
    combiner = Combiner()
    result = pv.combine([{"task_id": "t1", "worker_id": WORKER_ID.peer_id,
                          "claim": {"kind": "digest", "digest": "x"},
                          "output": b"x", "verdict": None}],
                        combiner, charter_record=make_charter(),
                        directory=directory())
    assert combiner.seen == []
    assert result["refused"][0]["link"] == pv.LINK_VERDICT_MISSING


def test_approved_verdict_moved_to_another_output_is_refused():
    claim = {"kind": "schema", "schema": {"required": {"n": "integer"}}}
    moved = entry("t1", {"n": 1}, claim)
    moved["output"] = {"n": 2}
    combiner = Combiner()
    result = pv.combine([moved], combiner, charter_record=make_charter(),
                        directory=directory())
    assert combiner.seen == []
    assert result["refused"][0]["link"] == pv.LINK_VERDICT_BINDING


def test_edited_verdict_is_refused():
    claim = {"kind": "digest", "digest": pv.output_digest(b"right")}
    forged = entry("t1", b"wrong", claim)
    forged["verdict"] = dict(forged["verdict"], verdict=pv.APPROVED)
    combiner = Combiner()
    result = pv.combine([forged], combiner, charter_record=make_charter(),
                        directory=directory())
    assert combiner.seen == []
    assert result["refused"][0]["link"] == pv.LINK_VERDICT_SIGNATURE


# ---------------------------------------------------------------------------
# the roles stay separate
# ---------------------------------------------------------------------------


def test_worker_cannot_verify_its_own_claim():
    claim = {"kind": "digest", "digest": pv.output_digest(b"x")}
    with pytest.raises(pv.VerifyError) as caught:
        entry("t1", b"x", claim, signer=WORKER_ID)
    assert caught.value.link == pv.LINK_SELF_VERIFICATION


def test_worker_key_named_as_verifier_is_still_self_verification():
    claim = {"kind": "digest", "digest": pv.output_digest(b"x")}
    alias = pi.PeerIdentity(peer_id="peer-alias",
                            private_key=WORKER_ID.private_key)
    record = entry("t1", b"x", claim, signer=alias)
    charter = make_charter(verify_key_ids=(WORKER_ID.key_id,))
    combiner = Combiner()
    result = pv.combine([record], combiner, charter_record=charter,
                        directory=directory())
    assert combiner.seen == []
    assert result["refused"][0]["link"] == pv.LINK_SELF_VERIFICATION


def test_attestor_cannot_verify():
    claim = {"kind": "digest", "digest": pv.output_digest(b"x")}
    record = entry("t1", b"x", claim, signer=ATTESTOR_ID)
    charter = make_charter(verify_key_ids=(ATTESTOR_ID.key_id,))
    result = pv.combine([record], Combiner(), charter_record=charter,
                        directory=directory())
    assert result["refused"][0]["link"] == pv.LINK_VERIFIER_IS_ATTESTOR


def test_key_outside_verify_key_ids_has_no_authority():
    claim = {"kind": "digest", "digest": pv.output_digest(b"x")}
    charter = make_charter(verify_key_ids=())
    result = pv.combine([entry("t1", b"x", claim)], Combiner(),
                        charter_record=charter, directory=directory())
    assert result["refused"][0]["link"] == pv.LINK_VERDICT_AUTHORITY


# ---------------------------------------------------------------------------
# claim kinds: what a verifier may and may not check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("claim,output", [
    ({"kind": "digest", "digest": pv.output_digest({"a": 1, "b": 2})},
     {"b": 2, "a": 1}),
    ({"kind": "schema", "schema": {"required": {"a": "integer",
                                                    "s": "string"}}},
     {"a": 1, "s": "x"}),
    ({"kind": "recompute", "function": "square_sum", "inputs": [1, 2]},
     {"value": 5}),
])
def test_mechanical_claims_that_hold_are_approved(claim, output):
    assert pv.check_claim(claim, output, functions=FUNCTIONS)[0] == ""


@pytest.mark.parametrize("claim,output,link", [
    ({"kind": "digest", "digest": "0" * 64}, b"x", pv.LINK_CLAIM_MISMATCH),
    ({"kind": "schema", "schema": {"required": {"a": "integer"}}},
     {"a": True}, pv.LINK_CLAIM_MISMATCH),
    ({"kind": "schema", "schema": {"required": {"a": "integer"}}},
     {"a": 1, "secret": "x"}, pv.LINK_CLAIM_MISMATCH),
    ({"kind": "recompute", "function": "square_sum", "inputs": [1, 2]},
     {"value": 6}, pv.LINK_CLAIM_MISMATCH),
    ({"kind": "recompute", "function": "eval", "inputs": ["1"]},
     1, pv.LINK_CLAIM_SHAPE),
])
def test_mechanical_claims_that_fail_are_rejected(claim, output, link):
    assert pv.check_claim(claim, output, functions=FUNCTIONS)[0] == link


@pytest.mark.parametrize("kind", ["free-text", "summary", "research", None])
def test_free_text_claim_is_refused(kind):
    claim = {"kind": kind, "text": "the paper says X"}
    link, reason = pv.check_claim(claim, "the paper says X")
    assert link == pv.LINK_CLAIM_KIND
    assert "free text" in reason
    verdict = pv.verify_claim(task_id="t1", worker_id=WORKER_ID.peer_id,
                              claim=claim, output="x", identity=VERIFIER_ID)
    assert verdict["verdict"] == pv.REJECTED


# ---------------------------------------------------------------------------
# acceptance 2: the worker brief
# ---------------------------------------------------------------------------

GRANT = peer_authority.Grant(
    holder="peer:peer-worker",
    caps=('net.fetch(host="api.internal")',),
    budgets={"retries": 3})


def test_brief_has_exactly_three_fields():
    brief = pv.build_brief(task="fetch the index", budget={"retries": 2},
                           capability='net.fetch(host="api.internal")',
                           grant=GRANT)
    assert sorted(brief) == ["budget", "capability", "task"]
    assert sorted(brief) == sorted(pv.BRIEF_FIELDS)


@pytest.mark.parametrize("extra", ["secret", "token", "context", "env"])
def test_brief_with_another_field_is_refused(extra):
    brief = {"task": "t", "budget": {}, "capability":
             'net.fetch(host="api.internal")', extra: "x"}
    assert pv.check_brief(brief, grant=GRANT)[0] == pv.LINK_BRIEF_FIELD


def test_brief_capability_must_be_scoped():
    with pytest.raises(pv.VerifyError) as caught:
        pv.build_brief(task="t", budget={}, capability="net.fetch",
                       grant=GRANT)
    assert caught.value.link == pv.LINK_BRIEF_CAPABILITY


@pytest.mark.parametrize("capability,budget", [
    ('net.fetch(host="evil.example")', {}),
    ('net.fetch(host="api.internal")', {"retries": 4}),
    ('net.fetch(host="api.internal")', {"money": 1}),
])
def test_brief_wider_than_the_grant_is_refused(capability, budget):
    with pytest.raises(pv.VerifyError) as caught:
        pv.build_brief(task="t", budget=budget, capability=capability,
                       grant=GRANT)
    assert caught.value.link == pv.LINK_BRIEF_WIDENING


# ---------------------------------------------------------------------------
# the charter's verify_key_ids
# ---------------------------------------------------------------------------


def test_charter_without_verifiers_keeps_its_body():
    charter = make_charter(verify_key_ids=())
    assert "verify_key_ids" not in charter
    assert pp.verify_charter(charter, OP_KEY)[0]


def test_charter_with_verifiers_round_trips():
    charter = make_charter()
    assert charter["verify_key_ids"] == [VERIFIER_ID.key_id]
    ok, reason = pp.verify_charter(charter, OP_KEY)
    assert ok, reason
    assert pp.charter_from_record(charter).verify_key_ids == (
        VERIFIER_ID.key_id,)


def test_charter_with_empty_verify_list_is_refused():
    body = pp.PoolCharter(
        pool_id="lab-verify", ceiling=("compute()",),
        tiers={pp.ENTRY_TIER: pp.TierGrant(caps=("compute()",))},
        identity_mode=pp.MODE_ASYMMETRIC).body()
    body["verify_key_ids"] = []
    body["key_id"] = key_id(OP_KEY)
    body[pp.SIGNATURE_FIELD] = pp._mac(pp.CHARTER_DOMAIN, body, OP_KEY)
    ok, reason = pp.verify_charter(body, OP_KEY)
    assert not ok
    assert "verify_key_ids" in reason
