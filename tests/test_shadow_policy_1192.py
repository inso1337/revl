'''Shadow routing for a POLICY candidate on live crossings (issue #1192,
'Coverage still missing', first slice), and the unshadowable report for a
component candidate that needs an effect with no recorded response.

Every test drives `revl.shadow_policy` through the calls a gate site makes:
one crossing at a time, the decision it is handed back is the one it acts on.
'''

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from revl import shadow_policy as sp  # noqa: E402
from revl import shadow_routing as sr  # noqa: E402
from revl.policy import parse_policy  # noqa: E402

# `net*` and not `net`: a bare glob does not open a token that binds a
# ceiling (the gate refuses `net(calls=3)` under `may reach net`, as
# tests/test_468_policy_diff.py pins), so the wide policy names the cone.
WIDE = 'component Agent* may reach llm, kv, net*'
NARROW = 'component Agent* may reach llm, kv'
REALM_SCOPED = 'realm billing may not reach net'


def _crossings():
    return [sp.Crossing('AgentSummarize', 0, 'llm'),
            sp.Crossing('AgentSummarize', 1, 'kv'),
            sp.Crossing('AgentLeak', 0, 'net(calls=3)'),
            sp.Crossing('AgentLeak', 1, 'net')]


def _run(incumbent, candidate, crossings, **kw):
    shadow = sp.PolicyShadow(parse_policy(incumbent), parse_policy(candidate),
                             **kw)
    served = [shadow.offer(crossing) for crossing in crossings]
    return served, shadow.ledger()


# ---------------------------------------------------------------------------
# the policy candidate
# ---------------------------------------------------------------------------

def test_the_incumbent_decision_is_served_and_the_divergence_names_its_crossing():
    served, ledger = _run(WIDE, NARROW, _crossings())

    # The candidate denies net and the incumbent allows it: what the gate is
    # handed back is the incumbent's allow on every crossing.
    assert served == ['allow'] * 4
    assert [s.served for s in ledger.served] == ['allow'] * 4
    assert ledger.candidate_calls == 4

    first = ledger.first_divergence
    assert first is not None
    assert first.crossing == ('AgentLeak', 0)
    assert first.token == 'net(calls=3)'
    assert (first.incumbent, first.candidate) == ('allow', 'deny')
    assert first.refusal == sp.CANDIDATE_REFUSES
    assert first.budget == {'calls': '3'}
    assert [d.crossing for d in ledger.divergences] == [('AgentLeak', 0),
                                                        ('AgentLeak', 1)]
    assert ledger.divergences[1].budget == {}
    assert ledger.agreed == 2
    text = sp.render(ledger)
    assert 'AgentLeak' in text and 'net(calls=3)' in text


def test_a_candidate_that_widens_is_reported_as_admitting_what_was_refused():
    served, ledger = _run(NARROW, WIDE, _crossings())
    assert served == ['allow', 'allow', 'deny', 'deny']
    first = ledger.first_divergence
    assert first.crossing == ('AgentLeak', 0)
    assert (first.incumbent, first.candidate) == ('deny', 'allow')
    assert first.refusal == sp.CANDIDATE_ADMITS


def test_an_identical_candidate_agrees_on_every_crossing():
    served, ledger = _run(WIDE, WIDE, _crossings())
    assert served == ['allow'] * 4
    assert ledger.first_divergence is None
    assert ledger.divergences == ()
    assert ledger.agreed == 4


def test_the_share_decides_which_crossings_consult_the_candidate():
    served, ledger = _run(WIDE, NARROW, _crossings(), share=sr.NOTHING)
    assert served == ['allow'] * 4
    assert ledger.candidate_calls == 0
    assert ledger.first_divergence is None
    assert not any(s.shadowed for s in ledger.served)


def test_an_undecidable_candidate_decision_is_a_divergence_not_agreement():
    # A realm-scoped rule with no realms for the crossing is undecided, and an
    # undecided candidate decision must not count as agreeing with an allow.
    served, ledger = _run(WIDE, WIDE + chr(10) + REALM_SCOPED,
                          [sp.Crossing('AgentLeak', 0, 'net')])
    assert served == ['allow']
    first = ledger.first_divergence
    assert first is not None
    assert first.candidate == 'undecided'
    assert first.refusal == sp.UNDECIDED_DECISION
    assert ledger.agreed == 0


def test_with_realms_the_realm_scoped_candidate_decides_and_is_attributed():
    served, ledger = _run(WIDE, WIDE + chr(10) + REALM_SCOPED,
                          [sp.Crossing('AgentLeak', 0, 'net',
                                       realms=frozenset({'billing'})),
                           sp.Crossing('AgentSummarize', 0, 'net',
                                       realms=frozenset({'support'}))])
    assert served == ['allow', 'allow']
    assert [d.crossing for d in ledger.divergences] == [('AgentLeak', 0)]
    assert ledger.divergences[0].candidate == 'deny'
    assert ledger.divergences[0].realms == ('billing',)


# ---------------------------------------------------------------------------
# a component candidate: effects are answered from recordings or refused
# ---------------------------------------------------------------------------

def test_a_component_candidate_needing_an_unrecorded_effect_is_unshadowable():
    executed = []

    def live_push(key):
        executed.append(key)
        return 'sent'

    def candidate(effects):
        response = effects.request('net.push', ('k',))
        # Reached only if the request were answered: the live effect the
        # candidate holds is never run in shadow.
        return live_push(response)

    result = sp.shadow_component(candidate, recorded={})
    assert result.status == sp.UNSHADOWABLE
    assert result.effect == ('net.push', ('k',))
    assert result.value is None
    assert executed == []


def test_a_candidate_that_swallows_the_refusal_is_still_unshadowable():
    def candidate(effects):
        try:
            effects.request('net.push', ('k',))
        except Exception:  # noqa: BLE001 - the candidate under test misbehaves
            pass
        return 'made up'

    result = sp.shadow_component(candidate, recorded={})
    assert result.status == sp.UNSHADOWABLE
    assert result.value is None


def test_a_recorded_effect_is_answered_from_the_recording():
    def candidate(effects):
        return effects.request('net.push', ('k',)) + '!'

    result = sp.shadow_component(candidate,
                                 recorded={('net.push', ('k',)): 'ok'})
    assert result.status == sp.ANSWERED
    assert result.value == 'ok!'
    assert result.effect is None
