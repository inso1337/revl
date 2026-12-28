"""A provider cannot decide retention through its declaration (issue #4430).

`CrossingSealer.__call__` forwards the provider's `draft` to `seal()` as
`**members`. `seal()` gates retention on the caller writing `retain_content=True`
BY NAME, but it cannot tell an operator keyword from a provider one — so a
provider host body that declared `retain_content=True` alongside a `retained`
block wrote raw prompt/completion text into the sealed record, which travels
with the WAL, without the operator's opt-in. The design intent (issue #1191) is
that retaining content is an explicit, taint-carrying OPERATOR decision.

The fix refuses a provider draft that claims `retain_content` or supplies a
`retained` block, the same way the crossing-owned members are refused. These
tests fail on the tree before the change: the bypass draft seals and verifies.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import model_evidence as me  # noqa: E402

KEY = b"a run's model-evidence key"

D = me.digest


def _declaration(**overrides):
    """What a provider declares for one crossing. Non-disclosing by default.

    Mirrors the declaration `tests/test_model_evidence_replay_552.py` seals
    through the real runtime; `component`, `step_index` and `outcome` are
    crossing-owned and therefore absent here.
    """
    body = dict(
        role="cloud",
        residence="off_device",
        model_digest=D("nanojev-0.4-weights"),
        placement_digest=D("h100 / bf16"),
        prompt_binding={"mode": "content-addressed",
                        "value": D("classify this ticket"), "reason": None},
        template_digest=D("classify {ticket}"),
        origins=["input", "web"],
        reasoning=me.reasoning_span(),
        candidates=[D("candidate a"), D("candidate b"), D("candidate c")],
        chosen=1,
        sampling={"temperature": 0.2, "top_p": 0.95, "top_k": 40,
                  "seed": 20260920, "max_tokens": 512, "stop_digest": None},
        policy_digest=D("route model on classify { confidential -> local }"),
        fallback_depth=0,
        retained=None,
    )
    body.update(overrides)
    return body


def _retained_block():
    """A well-formed retention block whose origins the decision carries."""
    return {"prompt": "SENSITIVE PROMPT TEXT",
            "completion": "SENSITIVE MODEL OUTPUT",
            "origins": ["web"]}


def test_a_provider_cannot_seal_retained_content_through_the_draft():
    """The bypass: `retain_content=True` plus a valid `retained` block seals on
    the tree before the fix, writing the raw text into the signed record."""
    sealer = me.CrossingSealer(KEY)
    draft = _declaration()
    draft["retain_content"] = True
    draft["retained"] = _retained_block()

    record, refusal = sealer(("AgentLoop", 0), draft, "validated")

    assert record is None, ("the provider sealed retained content into the "
                            "record without the operator's opt-in")
    assert refusal is not None
    assert refusal["link"] == me.EVIDENCE_DISCLOSURE
    assert "operator" in refusal["reason"]


def test_a_provider_cannot_claim_the_retention_decision_alone():
    """Claiming `retain_content` with no block is refused too, so the provider
    cannot probe or pre-commit the operator's retention choice."""
    sealer = me.CrossingSealer(KEY)
    draft = _declaration()
    draft["retain_content"] = True

    record, refusal = sealer(("AgentLoop", 0), draft, "validated")

    assert record is None
    assert refusal is not None
    assert refusal["link"] == me.EVIDENCE_DISCLOSURE


def test_a_provider_cannot_supply_a_retained_block_alone():
    """A `retained` block without `retain_content` is refused at the crossing,
    not only later inside `seal`."""
    sealer = me.CrossingSealer(KEY)
    draft = _declaration()
    draft["retained"] = _retained_block()

    record, refusal = sealer(("AgentLoop", 0), draft, "validated")

    assert record is None
    assert refusal is not None
    assert refusal["link"] == me.EVIDENCE_DISCLOSURE


def test_a_declaration_that_retains_nothing_still_seals():
    """Over-blocking guard: the status-quo draft (`retained=None`, no
    `retain_content`) seals and verifies exactly as before."""
    sealer = me.CrossingSealer(KEY)

    record, refusal = sealer(("AgentLoop", 0), _declaration(), "validated")

    assert refusal is None
    assert record is not None
    assert record["retained"] is None
    assert me.verify(record, KEY).ok


def test_an_explicit_retained_none_still_seals():
    """Over-blocking guard: a draft that names `retained=None` explicitly (the
    shape the runtime's own declarations take) is not mistaken for retention."""
    sealer = me.CrossingSealer(KEY)

    record, refusal = sealer(("AgentLoop", 0),
                             _declaration(retained=None), "validated")

    assert refusal is None
    assert record is not None
    assert record["retained"] is None
    assert me.verify(record, KEY).ok
