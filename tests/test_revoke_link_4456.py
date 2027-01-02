"""withdraw names the revoke-authority refusal link, not the admit one (issue #4456, P3-PP-007).

WHAT WAS WRONG. `peer_pool.withdraw` refused a caller whose key is not in the
charter's `revoke_key_ids` with `LINK_ADMITTING_AUTHORITY` — the link for the
ADMIT authority check. A debugger reading the refusal would look at the
admit-authority list, not the revoke-authority list, and chase the wrong
charter field.

WHAT IT DOES NOW. The refusal names `LINK_REVOKING_AUTHORITY`, a distinct
link added to `REFUSAL_LINKS`. The admit path keeps `LINK_ADMITTING_AUTHORITY`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_peer_pool_admission import (  # noqa: E402
    OP_KEY, fresh_roster, make_charter, make_join, run_admit,
)
from revl import peer_pool as pp  # noqa: E402


def _key_id(seed: bytes) -> str:
    from test_peer_pool_admission import key_id
    return key_id(seed)


def test_withdraw_with_non_revoke_key_names_revoking_authority():
    """A caller whose key is not in revoke_key_ids gets the revoke link.

    The link VALUE is checked (not the constant name) so this test also runs
    on the base, where the constant does not exist yet — and fails there
    because the base returns the wrong link value.
    """
    charter = make_charter(revoke_key_ids=(_key_id(b"revoker"),))
    record = pp.sign_charter(charter, OP_KEY)
    roster = fresh_roster(record)
    assert run_admit(record, make_join(record), roster=roster)["verdict"] == pp.ADMIT
    receipt = pp.withdraw(record, "alpha", "because", charter_key=OP_KEY,
                          roster=roster, revoking_key_id=_key_id(OP_KEY))
    assert receipt["link"] == "revoking-authority"
    assert "alpha" in roster.members, "a refused withdrawal must not remove"


def test_admit_with_non_admit_key_still_names_admitting_authority():
    """The admit path keeps its own link — the two are now distinct."""
    record = pp.sign_charter(make_charter(), OP_KEY)
    receipt = run_admit(record, make_join(record), admitting=_key_id(b"someone"))
    assert receipt["link"] == "admitting-authority"


def test_revoking_authority_is_in_refusal_links():
    links = getattr(pp, "REFUSAL_LINKS", ())
    assert "revoking-authority" in links
    assert "revoking-authority" != "admitting-authority"
