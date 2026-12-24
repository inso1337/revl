'''A verifier role for the pool, and a combine step that takes only outputs a
verifier approved (docs/design/pool-claim-verifier.md).

Three small things:

* ``build_brief`` / ``check_brief``: a worker brief is exactly ``task``,
  ``budget`` and one scoped ``capability``. Nothing else has a member to
  travel in, and nothing wider than the member's grant is handed down.
* ``check_claim`` / ``verify_claim``: a verifier re-derives a mechanically
  checkable claim (``digest``, ``schema``, ``recompute``) and signs a verdict.
  Free text is not a claim kind and is refused on ``claim-kind``.
* ``check_verdict`` / ``combine``: the combine function is handed approved
  outputs only. Every other output is returned refused with its named link.

The checking side never raises: a hostile record gets a refusal. The issuing
side raises :class:`VerifyError`, because its caller holds the key.'''

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from . import cap_order, peer_authority, peer_identity
from .attest import NotCanonicalizable, _canonical_bytes
from .interchange import _JSON_TYPES

VERDICT_KIND = 'revl.pool-claim-verdict'
VERDICT_VERSION = '1.0'
#: Distinct from every other pool domain, so a verdict signature never
#: verifies as a task, a receipt or an attestation under the same key.
VERDICT_DOMAIN = b'revl.pool-claim-verdict/v1' + bytes([0])

APPROVED = 'approved'
REJECTED = 'rejected'

CLAIM_DIGEST = 'digest'
CLAIM_SCHEMA = 'schema'
CLAIM_RECOMPUTE = 'recompute'
#: The claim kinds a verifier may check. Closed by decision: free text,
#: claims about effects and non-deterministic results are not here.
CLAIM_KINDS: tuple[str, ...] = (CLAIM_DIGEST, CLAIM_SCHEMA, CLAIM_RECOMPUTE)

#: The only members a worker brief has.
BRIEF_FIELDS: tuple[str, ...] = ('budget', 'capability', 'task')

#: The JSON type names a schema claim may declare. Read from the one
#: definition in `interchange` rather than spelled again here (issue #1285).
SCHEMA_TYPES: tuple[str, ...] = tuple(sorted(_JSON_TYPES))

LINK_CLAIM_KIND = 'claim-kind'
LINK_CLAIM_SHAPE = 'claim-shape'
LINK_CLAIM_MISMATCH = 'claim-mismatch'
LINK_BRIEF_FIELD = 'brief-field'
LINK_BRIEF_CAPABILITY = 'brief-capability'
LINK_BRIEF_WIDENING = 'brief-widening'
LINK_VERDICT_MISSING = 'verdict-missing'
LINK_VERDICT_SHAPE = 'verdict-shape'
LINK_VERDICT_AUTHORITY = 'verdict-authority'
LINK_VERIFIER_IS_ATTESTOR = 'verifier-is-attestor'
LINK_SELF_VERIFICATION = 'self-verification'
LINK_VERDICT_SIGNATURE = 'verdict-signature'
LINK_VERDICT_BINDING = 'verdict-binding'
LINK_VERDICT_REJECTED = 'verdict-rejected'


class VerifyError(ValueError):
    '''Raised only on the issuing side (building a brief, signing a verdict),
    where the caller holds the key and a mistake is a programming error.'''

    def __init__(self, link: str, reason: str) -> None:
        super().__init__(f'{link}: {reason}')
        self.link = link
        self.reason = reason


def output_digest(output: Any) -> str:
    '''sha256 over the bytes, or over the canonical JSON of anything else, so
    two orderings of one mapping are one digest.'''
    if isinstance(output, (bytes, bytearray)):
        return hashlib.sha256(bytes(output)).hexdigest()
    return hashlib.sha256(_canonical_bytes(output)).hexdigest()


def claim_digest(claim: Mapping[str, Any]) -> str:
    '''The digest a verdict binds its claim by.'''
    return hashlib.sha256(_canonical_bytes(dict(claim))).hexdigest()


# ---------------------------------------------------------------------------
# the worker brief
# ---------------------------------------------------------------------------


def check_brief(brief: Any, *, grant: Any) -> tuple[str, str]:
    '''``(link, reason)``; the link is empty when the brief is acceptable.'''
    if not isinstance(brief, Mapping):
        return LINK_BRIEF_FIELD, 'the brief is not an object'
    extra = sorted(str(k) for k in brief if k not in BRIEF_FIELDS)
    if extra:
        named = ', '.join(extra)
        return LINK_BRIEF_FIELD, (
            f'the brief carries {named}; a worker is told the task, a budget '
            f'and one scoped capability, and nothing else')
    missing = [name for name in BRIEF_FIELDS if name not in brief]
    if missing:
        named = ', '.join(missing)
        return LINK_BRIEF_FIELD, f'the brief has no {named}'
    task = brief['task']
    if not isinstance(task, str) or not task:
        return LINK_BRIEF_FIELD, 'task is not a non-empty string'
    budget = brief['budget']
    if not isinstance(budget, Mapping):
        return LINK_BRIEF_FIELD, 'budget is not a map of allowances'
    for name, amount in budget.items():
        if not isinstance(name, str) or not name or isinstance(amount, bool) \
                or not isinstance(amount, int) or amount < 0:
            return LINK_BRIEF_FIELD, (
                f'budget {name!r} is {amount!r}; a budget is a non-negative '
                f'integer allowance')
    capability = brief['capability']
    if not isinstance(capability, str):
        return LINK_BRIEF_CAPABILITY, 'capability is not a string'
    try:
        cap = cap_order.parse_cap(capability)
    except cap_order.CapError as error:
        return LINK_BRIEF_CAPABILITY, f'capability cannot be read: {error}'
    if not cap.params:
        return LINK_BRIEF_CAPABILITY, (
            f'capability {capability!r} is a bare token, so it is not scoped; '
            f'name the resource it reaches')
    if not isinstance(grant, peer_authority.Grant):
        return LINK_BRIEF_WIDENING, 'no grant to check the brief against'
    try:
        caps, budgets = peer_authority.grant_widenings(
            grant, peer_authority.Grant(holder='brief', caps=(capability,),
                                        budgets=dict(budget)))
    except ValueError as error:
        return LINK_BRIEF_WIDENING, f'the grant cannot be read: {error}'
    if caps or budgets:
        named = ', '.join(list(caps) + [b[0] for b in budgets])
        return LINK_BRIEF_WIDENING, (
            f'the brief hands down more than the member holds: {named}')
    return '', 'the brief is the task, a budget and one scoped capability'


def build_brief(*, task: str, budget: Mapping[str, int], capability: str,
                grant: peer_authority.Grant) -> dict:
    '''The brief a worker is sent: these three members and no other.'''
    brief = {'task': task, 'budget': budget, 'capability': capability}
    link, reason = check_brief(brief, grant=grant)
    if link:
        raise VerifyError(link, reason)
    return {'task': task,
            'budget': {name: budget[name] for name in sorted(budget)},
            'capability': cap_order.parse_cap(capability).to_str()}


# ---------------------------------------------------------------------------
# checking a claim
# ---------------------------------------------------------------------------


def _type_ok(value: Any, type_name: str) -> bool:
    if type_name == 'string':
        return isinstance(value, str)
    if type_name == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == 'boolean':
        return isinstance(value, bool)
    if type_name == 'null':
        return value is None
    if type_name == 'object':
        return isinstance(value, Mapping)
    return isinstance(value, (list, tuple))


def _check_schema(schema: Any, output: Any) -> tuple[str, str]:
    if not isinstance(schema, Mapping) or \
            not isinstance(schema.get('required'), Mapping):
        return LINK_CLAIM_SHAPE, ('a schema claim needs schema.required, a map '
                                  'of member name to type')
    required = schema['required']
    for name, type_name in required.items():
        if not isinstance(name, str) or type_name not in SCHEMA_TYPES:
            return LINK_CLAIM_SHAPE, (
                f'schema member {name!r} has type {type_name!r}, not a '
                f'known type')
    if not isinstance(output, Mapping):
        return LINK_CLAIM_MISMATCH, (
            f'the output is {type(output).__name__}, the schema describes an '
            f'object')
    missing = [name for name in sorted(required) if name not in output]
    if missing:
        return LINK_CLAIM_MISMATCH, f'the output lacks {missing}'
    extra = sorted(str(k) for k in output if k not in required)
    if extra:
        return LINK_CLAIM_MISMATCH, f'the output carries undeclared {extra}'
    for name in sorted(required):
        if not _type_ok(output[name], required[name]):
            return LINK_CLAIM_MISMATCH, (
                f'member {name!r} is {type(output[name]).__name__}, the '
                f'schema says {required[name]}')
    return '', 'the output matches the schema'


def _check_recompute(claim: Mapping[str, Any], actual: str,
                     functions: Mapping[str, Callable[..., Any]]
                     ) -> tuple[str, str]:
    name = claim.get('function')
    inputs = claim.get('inputs')
    if not isinstance(name, str) or not isinstance(inputs, list):
        return LINK_CLAIM_SHAPE, ('a recompute claim names a function and a '
                                  'list of inputs')
    function = functions.get(name)
    if function is None:
        return LINK_CLAIM_SHAPE, (
            f'{name!r} is not a function this verifier has registered; the '
            f'function comes from the verifier, never from the claim')
    try:
        expected = output_digest(function(*inputs))
    except Exception as error:  # noqa: BLE001 - any failure is a rejection
        return LINK_CLAIM_MISMATCH, f'recomputing {name} failed: {error}'
    if expected != actual:
        return LINK_CLAIM_MISMATCH, (
            f'{name} recomputes to {expected[:16]}, the output is '
            f'{actual[:16]}')
    return '', f'the output is what {name} recomputes'


def check_claim(claim: Any, output: Any, *,
                functions: Optional[Mapping[str, Callable[..., Any]]] = None
                ) -> tuple[str, str]:
    '''Re-derive one claim. ``(link, reason)``; the link is empty when the
    claim holds. Never raises.'''
    if not isinstance(claim, Mapping):
        return LINK_CLAIM_SHAPE, 'the claim is not an object'
    kind = claim.get('kind')
    if kind not in CLAIM_KINDS:
        known = ', '.join(CLAIM_KINDS)
        return LINK_CLAIM_KIND, (
            f'claim kind {kind!r} is not one a verifier can check '
            f'mechanically ({known}); free text is not covered')
    try:
        actual = output_digest(output)
    except (NotCanonicalizable, TypeError, ValueError) as error:
        return LINK_CLAIM_SHAPE, f'the output cannot be digested: {error}'
    if kind == CLAIM_DIGEST:
        claimed = claim.get('digest')
        if not isinstance(claimed, str) or not claimed:
            return LINK_CLAIM_SHAPE, 'a digest claim names no digest'
        if claimed != actual:
            return LINK_CLAIM_MISMATCH, (
                f'the output hashes to {actual[:16]}, the claim names '
                f'{claimed[:16]}')
        return '', 'the output hashes to the claimed digest'
    if kind == CLAIM_SCHEMA:
        return _check_schema(claim.get('schema'), output)
    return _check_recompute(claim, actual, functions or {})


# ---------------------------------------------------------------------------
# the verdict
# ---------------------------------------------------------------------------


def verify_claim(*, task_id: str, worker_id: str, claim: Mapping[str, Any],
                 output: Any, identity: peer_identity.PeerIdentity,
                 functions: Optional[Mapping[str, Callable[..., Any]]] = None,
                 at: Optional[datetime] = None) -> dict:
    '''Check a worker's claim and sign the verdict, approved or rejected.'''
    if not isinstance(identity, peer_identity.PeerIdentity):
        raise VerifyError(LINK_VERDICT_SIGNATURE,
                          'signing a verdict needs the verifier PeerIdentity')
    if identity.peer_id == worker_id:
        raise VerifyError(LINK_SELF_VERIFICATION,
                          f'{worker_id!r} may not verify its own claim')
    try:
        bound_claim = claim_digest(claim)
        bound_output = output_digest(output)
    except (NotCanonicalizable, TypeError, ValueError) as error:
        raise VerifyError(LINK_CLAIM_SHAPE,
                          f'the claim or output cannot be digested: {error}')
    link, reason = check_claim(claim, output, functions=functions)
    when = (at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    body = {
        'kind': VERDICT_KIND,
        'version': VERDICT_VERSION,
        'task_id': task_id,
        'worker_id': worker_id,
        'verifier_id': identity.peer_id,
        'claim_kind': str(claim.get('kind', '')),
        'claim_digest': bound_claim,
        'output_digest': bound_output,
        'verdict': REJECTED if link else APPROVED,
        'link': link,
        'reason': reason,
        'issued_at': when.isoformat(timespec='seconds'),
    }
    return peer_identity.sign_record(VERDICT_DOMAIN, body, identity)


def check_verdict(verdict: Any, *, task_id: str, worker_id: str, claim: Any,
                  output: Any, verify_key_ids: Sequence[str],
                  attest_key_ids: Sequence[str],
                  directory: Any) -> tuple[str, str]:
    '''May this output be used? ``(link, reason)``; the link is empty only for
    an authentic, authorised, bound, approved verdict. Never raises.'''
    if verdict is None:
        return LINK_VERDICT_MISSING, 'no verifier checked this output'
    if not isinstance(verdict, Mapping) or \
            verdict.get('kind') != VERDICT_KIND or \
            verdict.get('version') != VERDICT_VERSION:
        return LINK_VERDICT_SHAPE, 'the record is not a claim verdict'
    verifier_id = verdict.get('verifier_id')
    key = verdict.get(peer_identity.KEY_ID_FIELD)
    if not isinstance(verifier_id, str) or not verifier_id or \
            not isinstance(key, str):
        return LINK_VERDICT_SHAPE, 'the verdict names no verifier or key'
    if key in tuple(attest_key_ids):
        return LINK_VERIFIER_IS_ATTESTOR, (
            f'key {key} attests receipts; attesting a receipt is not checking '
            f'its claim, so it may not also verify')
    if key not in tuple(verify_key_ids):
        return LINK_VERDICT_AUTHORITY, (
            f'key {key} is not one the charter names in verify_key_ids')
    if not isinstance(directory, peer_identity.IdentityDirectory):
        return LINK_VERDICT_SIGNATURE, 'no identity directory to check against'
    if verifier_id == worker_id or directory.lookup(worker_id, key) is not None:
        return LINK_SELF_VERIFICATION, (
            f'the verdict is signed by {worker_id!r}, whose claim it checks')
    record = directory.lookup(verifier_id, key)
    if record is None:
        return LINK_VERDICT_SIGNATURE, (
            f'no key {key} is pinned for verifier {verifier_id!r}')
    ok, why = peer_identity.verify_record(VERDICT_DOMAIN, verdict,
                                          record.public_key)
    if not ok:
        return LINK_VERDICT_SIGNATURE, why
    if record.status != peer_identity.KEY_ACTIVE:
        return LINK_VERDICT_AUTHORITY, (
            f'key {key} of {verifier_id!r} is {record.status}')
    try:
        expected = {'task_id': task_id, 'worker_id': worker_id,
                    'claim_digest': claim_digest(claim),
                    'output_digest': output_digest(output)}
    except (NotCanonicalizable, TypeError, ValueError) as error:
        return LINK_VERDICT_BINDING, f'the claim or output cannot be digested: {error}'
    for name, value in expected.items():
        if verdict.get(name) != value:
            return LINK_VERDICT_BINDING, (
                f'the verdict is about another {name.replace("_", " ")}')
    if verdict.get('verdict') != APPROVED:
        return LINK_VERDICT_REJECTED, (
            f'the verifier rejected the claim: {verdict.get("reason", "")}')
    return '', f'approved by {verifier_id!r}'


# ---------------------------------------------------------------------------
# the combine step
# ---------------------------------------------------------------------------


def combine(entries: Sequence[Mapping[str, Any]],
            combine_fn: Callable[[list], Any], *,
            charter_record: Mapping[str, Any], directory: Any) -> dict:
    '''Hand ``combine_fn`` the outputs a verifier approved, and only those.

    ``entries`` are ``{task_id, worker_id, claim, output, verdict}``; a
    missing verdict is a refusal. ``charter_record`` is a VERIFIED charter: its
    ``verify_key_ids`` say who may approve and its ``attest_key_ids`` who may
    not. ``combine_fn`` is not called when nothing was approved.'''
    verify_ids = tuple(charter_record.get('verify_key_ids') or ())
    attest_ids = tuple(charter_record.get('attest_key_ids') or ())
    approved: list[str] = []
    outputs: list[Any] = []
    refused: list[dict] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            refused.append({'task_id': '', 'link': LINK_VERDICT_SHAPE,
                            'reason': 'the entry is not an object'})
            continue
        task_id = str(entry.get('task_id', ''))
        link, reason = check_verdict(
            entry.get('verdict'), task_id=task_id,
            worker_id=str(entry.get('worker_id', '')),
            claim=entry.get('claim'), output=entry.get('output'),
            verify_key_ids=verify_ids, attest_key_ids=attest_ids,
            directory=directory)
        if link:
            refused.append({'task_id': task_id, 'link': link,
                            'reason': reason})
            continue
        approved.append(task_id)
        outputs.append(entry.get('output'))
    combined = combine_fn(outputs) if outputs else None
    return {'ok': not refused, 'combined': combined, 'approved': approved,
            'refused': refused}
