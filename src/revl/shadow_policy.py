'''Shadow routing for a POLICY candidate on live crossings, and the
unshadowable report for a component candidate (issue #1192, 'Coverage still
missing', first slice).

THE POLICY CANDIDATE
--------------------
Policy evaluation is a pure function of a crossing: the component, the
capability token it reaches and, for a realm-scoped rule, the realms it joins.
So a policy candidate can be shadowed on the LIVE crossings a gate decides
with no effect to withhold: :class:`PolicyShadow` decides each crossing under
the incumbent and hands that decision back, and on the crossings the share
selects it also decides it under the candidate and records the pair.

The decision is the one `revl simulate policy-diff` reads
(`revl.policy_diff.verdict`, which is `revl.policy.capability_verdict` plus
the realm rule), so the shadow and the offline diff cannot disagree about what
a policy says. A divergence names the crossing it came from, the direction of
the refusal change and the budget ceilings the token declares, and the
unmodelled legs whose surface moved (`revl.policy_diff.moved_legs`). An
undecided decision on either side is a divergence, never agreement: a shadow
that counted it as agreeing would report a change it cannot see as clean.

The share and the selection are `revl.shadow_routing`'s own (`Share`,
`selects`), so the same salt shadows the same crossings on a replay.

THE COMPONENT CANDIDATE
-----------------------
Component candidates are not shadowed yet: effect withholding is not designed.
What this module does fix is the rule they must follow, the one
`revl.counterfactual` already holds by its imports: a candidate's effects are
answered from recorded responses or refused. :func:`shadow_component` hands the
candidate a :class:`RecordedEffects` and nothing else; an effect with no
recorded response raises :class:`Unshadowable` at the request, before any
response exists, and the run is reported UNSHADOWABLE with the effect named
even when the candidate swallows the exception. It is never run against the
live world through this seam. Python cannot stop a candidate that reaches a
live effect by some other reference, so the guarantee is the seam's, not a
sandbox's.
'''

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from . import policy_diff
from . import shadow_routing as routing

POLICY_SHADOW_KIND = 'revl.shadow-policy'
POLICY_SHADOW_VERSION = '1.0'

ALLOW = policy_diff.ALLOW
DENY = policy_diff.DENY
UNDECIDED = policy_diff.UNDECIDED

#: How a divergent pair moved. Four values: the candidate refuses what the
#: incumbent admits, admits what it refuses, cannot decide what one side
#: decides, or decides the same way while a leg this decision does not read
#: moved underneath it.
CANDIDATE_REFUSES = 'candidate-refuses'
CANDIDATE_ADMITS = 'candidate-admits'
UNDECIDED_DECISION = 'undecided-decision'
LEG_MOVED = 'leg-moved'
REFUSAL_MOVES = (CANDIDATE_ADMITS, CANDIDATE_REFUSES, LEG_MOVED,
                 UNDECIDED_DECISION)

#: What a component shadow run came to.
ANSWERED = 'answered'
UNSHADOWABLE = 'unshadowable'
FAULTED = 'faulted'
COMPONENT_STATUSES = (ANSWERED, FAULTED, UNSHADOWABLE)


# ---------------------------------------------------------------------------
# the policy candidate
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Crossing:
    '''One live crossing a gate decides: who reaches what, at which step.

    ``realms`` is ``None`` when the caller does not know them, which leaves a
    realm-scoped rule undecided rather than silently permissive.'''

    component: str
    step_index: int
    token: str
    realms: Optional[frozenset] = None

    @property
    def key(self) -> tuple:
        return (self.component, self.step_index)


@dataclass(frozen=True)
class ServedDecision:
    '''What one crossing was handed back: always the incumbent's decision.'''

    crossing: tuple
    shadowed: bool
    served: str


@dataclass(frozen=True)
class PolicyDivergence:
    '''A shadowed crossing on which the two policies do not agree.'''

    crossing: tuple
    token: str
    realms: tuple
    incumbent: str
    candidate: str
    refusal: str
    budget: dict = field(default_factory=dict)
    legs: tuple = ()

    def as_dict(self) -> dict:
        return {'crossing': list(self.crossing), 'token': self.token,
                'realms': list(self.realms), 'incumbent': self.incumbent,
                'candidate': self.candidate, 'refusal': self.refusal,
                'budget': dict(self.budget), 'legs': list(self.legs)}


@dataclass(frozen=True)
class PolicyLedger:
    '''The accumulated shadow window of one policy candidate.'''

    served: tuple = ()
    divergences: tuple = ()
    candidate_calls: int = 0
    agreed: int = 0

    @property
    def first_divergence(self) -> Optional[PolicyDivergence]:
        return self.divergences[0] if self.divergences else None

    def as_dict(self) -> dict:
        return {
            'kind': POLICY_SHADOW_KIND, 'version': POLICY_SHADOW_VERSION,
            'offered': len(self.served),
            'shadowed': sum(1 for s in self.served if s.shadowed),
            'candidate_calls': self.candidate_calls,
            'agreed': self.agreed,
            'divergences': [d.as_dict() for d in self.divergences],
        }


def budget_of(token: str) -> dict:
    '''The budget ceilings a capability token declares, as ``{name: text}``.

    Read through the capability partial order (`split_ceilings`), the same
    projection the policy diff's blast radius reports.'''
    _token, _resource, ceilings = policy_diff._cap_token(token)
    return {str(name): str(value)
            for name, value in sorted((ceilings or {}).items())}


def _refusal(incumbent: str, candidate: str) -> str:
    if UNDECIDED in (incumbent, candidate):
        return UNDECIDED_DECISION
    if incumbent == candidate:
        return LEG_MOVED
    return CANDIDATE_REFUSES if candidate == DENY else CANDIDATE_ADMITS


class PolicyShadow:
    '''Serve the incumbent policy's decision, record the candidate's.

    :meth:`offer` is called once per live crossing by the site that gates it,
    and its return is the decision that site acts on: the incumbent's, on
    every crossing, shadowed or not. The candidate is evaluated only on the
    crossings the share selects.'''

    def __init__(self, incumbent, candidate, *,
                 share: routing.Share = routing.EVERYTHING, salt: str = ''):
        if not isinstance(share, routing.Share) or not share.valid():
            raise ValueError(f'share {share!r} is not a rational n/d with '
                             f'd > 0 and 0 <= n <= d')
        if not isinstance(salt, str):
            raise ValueError(f'salt {salt!r} is not a string')
        self.incumbent = incumbent
        self.candidate = candidate
        self.share = share
        self.salt = salt
        # Only `share` and `salt` are read by `selects`; the names are the
        # schedule's own and are never compared.
        self._route = routing.ShadowRoute(
            component='policy', action='decide', realm='*',
            incumbent_role='incumbent', candidate_role='candidate',
            share=share, salt=salt)
        self._served: list = []
        self._divergences: list = []
        self._calls = 0
        self._agreed = 0

    def offer(self, crossing: Crossing) -> str:
        if not isinstance(crossing, Crossing):
            raise TypeError(f'{crossing!r} is not a Crossing')
        served = policy_diff.verdict(self.incumbent, crossing.component,
                                     crossing.token, crossing.realms)
        shadowed = routing.selects(self._route, crossing.key)
        self._served.append(ServedDecision(crossing.key, shadowed, served))
        if not shadowed:
            return served
        self._calls += 1
        candidate = policy_diff.verdict(self.candidate, crossing.component,
                                        crossing.token, crossing.realms)
        legs = policy_diff.moved_legs(self.incumbent, self.candidate,
                                      crossing.component, crossing.token,
                                      crossing.realms)
        if served == candidate and served != UNDECIDED and not legs:
            self._agreed += 1
            return served
        self._divergences.append(PolicyDivergence(
            crossing=crossing.key, token=crossing.token,
            realms=tuple(sorted(crossing.realms or ())),
            incumbent=served, candidate=candidate,
            refusal=_refusal(served, candidate),
            budget=budget_of(crossing.token), legs=tuple(legs)))
        return served

    def ledger(self) -> PolicyLedger:
        return PolicyLedger(served=tuple(self._served),
                            divergences=tuple(self._divergences),
                            candidate_calls=self._calls, agreed=self._agreed)


def render(ledger: PolicyLedger) -> str:
    shadowed = sum(1 for s in ledger.served if s.shadowed)
    out = [f'{POLICY_SHADOW_KIND} {POLICY_SHADOW_VERSION}',
           f'crossings offered: {len(ledger.served)}, shadowed: {shadowed}, '
           f'agreed: {ledger.agreed}, diverged: {len(ledger.divergences)}',
           'served: the incumbent decision on every crossing']
    first = ledger.first_divergence
    if first is None:
        out.append('no divergence')
        return chr(10).join(out)
    component, index = first.crossing
    out.append(f'first divergence: {component} step {index} reaching '
               f'`{first.token}`: incumbent {first.incumbent}, candidate '
               f'{first.candidate} ({first.refusal})')
    if first.budget:
        out.append('  budget: ' + ', '.join(
            f'{k}={v}' for k, v in first.budget.items()))
    if first.realms:
        out.append('  realms: ' + ', '.join(first.realms))
    if first.legs:
        out.append('  legs moved: ' + ', '.join(first.legs))
    return chr(10).join(out)


# ---------------------------------------------------------------------------
# the component candidate
# ---------------------------------------------------------------------------

class Unshadowable(RuntimeError):
    '''The candidate asked for an effect no recording answers.'''

    def __init__(self, effect: tuple):
        super().__init__(f'effect {effect[0]!r} with arguments {effect[1]!r} '
                         f'has no recorded response; a shadowed candidate is '
                         f'never run against the live world')
        self.effect = effect


class RecordedEffects:
    '''The only effect seam a shadowed component candidate holds: recorded
    responses, keyed by ``(effect, args)``, and a refusal for anything else.'''

    def __init__(self, recorded: Mapping[tuple, Any]):
        self._recorded = dict(recorded or {})
        self.missing: list = []

    def request(self, effect: str, args: tuple = ()) -> Any:
        key = (effect, tuple(args))
        if key in self._recorded:
            return self._recorded[key]
        self.missing.append(key)
        raise Unshadowable(key)


@dataclass(frozen=True)
class ComponentShadow:
    '''What a component shadow run came to. ``value`` is the candidate's answer
    only when every effect it asked for was answered from a recording.'''

    status: str
    value: Any = None
    effect: Optional[tuple] = None
    reason: str = ''


def shadow_component(candidate: Callable[[RecordedEffects], Any], *,
                     recorded: Mapping[tuple, Any]) -> ComponentShadow:
    effects = RecordedEffects(recorded)
    try:
        value = candidate(effects)
    except Unshadowable as refusal:
        return ComponentShadow(UNSHADOWABLE, effect=refusal.effect,
                               reason=str(refusal))
    except Exception as fault:  # noqa: BLE001 - reported, never served
        if effects.missing:
            return ComponentShadow(UNSHADOWABLE, effect=effects.missing[0],
                                   reason=str(Unshadowable(effects.missing[0])))
        return ComponentShadow(FAULTED, reason=f'{type(fault).__name__}: '
                                               f'{fault}')
    if effects.missing:
        # The candidate swallowed the refusal: whatever it returned was made
        # without the response it asked for, so it is not an answer.
        return ComponentShadow(UNSHADOWABLE, effect=effects.missing[0],
                               reason=str(Unshadowable(effects.missing[0])))
    return ComponentShadow(ANSWERED, value=value)


__all__ = [
    'POLICY_SHADOW_KIND', 'POLICY_SHADOW_VERSION', 'ALLOW', 'DENY',
    'UNDECIDED', 'CANDIDATE_REFUSES', 'CANDIDATE_ADMITS',
    'UNDECIDED_DECISION', 'LEG_MOVED', 'REFUSAL_MOVES', 'ANSWERED',
    'UNSHADOWABLE', 'FAULTED', 'COMPONENT_STATUSES', 'Crossing',
    'ServedDecision', 'PolicyDivergence', 'PolicyLedger', 'PolicyShadow',
    'budget_of', 'render', 'Unshadowable', 'RecordedEffects',
    'ComponentShadow', 'shadow_component',
]
