"""Signed peer capability + attestation advertisement for the verifiable
private peer pool (#480, Primitive 1).

A private pool needs a peer to PROVE, not merely claim, what it is willing to
run and what it can attest about itself before the dispatcher (Primitive 2) will
hand it a grant. This module is that proof: a :class:`PeerOffer` binds a stable
peer identity to an :class:`Attestation` (trust level, region, hardware, and the
resources it will lend) and a ``grant_ceiling`` — the MOST authority the peer
will ever accept — and signs the whole record so a verifier can confirm its
provenance without trusting the wire.

Why this reuses ``attest`` wholesale
------------------------------------
``attest.py`` already signs "this exact composition passed the gate": a
canonical, sort-keyed, separator-stable serialization hashed and MAC'd with a
stdlib ``hmac`` keyed signature, plus a non-secret ``key_id`` fingerprint so a
verifier learns WHICH key signed without seeing it. A peer offer signs "this
exact peer offers this exact attestation and grant ceiling" — the same
primitive, a different payload. So this module borrows ``attest``'s
``_canonical_bytes`` and ``key_id`` verbatim and mirrors its
MAC-then-envelope verification order. It pulls in no new crypto dependency
(``attest`` is deliberately stdlib-only), and it touches no lexer, typecheck,
selfhost, or rust emit — so it is Python-only and drags no gate crate.

The MAC carries its OWN domain-separation prefix (:data:`SIGN_DOMAIN`,
``revl.peer-offer/v1``), distinct from ``attest``'s ``revl.attestation/v2`` and
``deploy``'s receipt domain. Without it, ``hmac(key, canonical(body))`` is the
same construction all three use, so an attestation or a deploy receipt could be
replayed as a peer offer under a shared key. Three protocols, three domains.

What a signature does and does NOT prove
----------------------------------------
The signature proves PROVENANCE — that the holder of a known key authored this
offer — not good runtime behavior. A peer that advertises ``trust: verified`` it
did not earn is still caught only at the level the placement file is trusted
(design A7): matching happens on a verified signature, but the wire stays
hostile and the #475 hostile-wire TCK is the consumer that keeps it honest. The
monotonicity invariant (Primitive 3) bounds what a peer may RECEIVE; it does not
bound what a malicious peer may DO with received authority — that is the
sandbox/seam's job.

The seam to Primitive 3
-----------------------
:func:`offer_eligible` matches an offer against a :class:`PlacementSlot`. Point
(c) of that match — the offer's ``grant_ceiling`` must COVER the grant the slot
would hand it — is computed with the very ``cap_order.covers_set`` the
authority-monotonicity invariant uses. So the dispatcher never offers a peer a
grant the peer's own advertised ceiling does not cover, and the invariant
guarantees that ceiling is itself covered by the delegating composition.

The seam to attested TEE placement (#475, issue #827)
-----------------------------------------------------
An :class:`Attestation` facet is ASSERTED by the peer and signed with the peer's
own key, so it says what the peer claims, not what the peer is: whoever holds the
offer key can claim any region, any hardware, any trust level. A slot whose
requirements include a trusted execution environment therefore cannot be
enforced by reading the offer's own words, and an ``attestation`` member saying
so is decoration. Such a slot carries a typed
:class:`~revl.tee_attestation.TeeRequirement` and the offer carries a
``tee_proof`` member: enclave evidence signed by whoever quotes the enclave,
naming the approved bundle, the permitted measurement, the region, the network
posture and this placement's challenge. :func:`offer_eligible` refuses every
offer without one, so the acceptance path for an attested placement is
unreachable by assertion. The probe runs immediately after the offer's own
signature verifies and only ever refuses, so a slot that demands nothing pays a
single ``is None`` and a slot that demands everything can never be satisfied by
the peer typing a word.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping, MutableSet, Optional, Sequence

from . import cap_order
from .attest import NotCanonicalizable, _canonical_bytes, key_id
from .tee_attestation import (
    AttestedRun,
    TeeRequirement,
    open_attested_run,
    tee_admits,
)
from .tee_quote import AttestationRoot

# The peer-offer envelope identity (mirrors `attest`'s kind/version idea: a
# self-identifying tag plus a MAJOR.MINOR line, additive within a MAJOR).
OFFER_KIND = "revl.peer-offer"
OFFER_VERSION = "1.0"

# The member exists and is VALIDATED so an asymmetric upgrade is an additive
# change, exactly as `attest.SIGN_ALG`. Issue #1278 is that upgrade: a second
# spelling, never a second meaning. `sign_alg` SELECTS the verifier and a record
# is checked under the one it names and no other, so a record whose asymmetric
# signature fails is refused rather than retried under the shared key. That is
# the fail-closed direction, and the absence of a fallback is the whole point:
# a downgrade an attacker can trigger is not a migration path.
SIGN_ALG = "hmac-sha256"

#: The asymmetric spelling, owned by `peer_identity` so the two cannot drift.
SIGN_ALG_ECDSA = "ecdsa-p256-sha256"

#: Every algorithm a peer-offer envelope may name. A record naming anything else
#: is refused; nothing is defaulted.
SIGN_ALGS: tuple[str, ...] = (SIGN_ALG, SIGN_ALG_ECDSA)

#: The domain-separation prefix folded into every peer-offer MAC. It carries the
#: envelope version, so a v1 offer cannot be replayed as a future v2 one, and it
#: differs from `attest.SIGN_DOMAIN` / the deploy-receipt domain so a signature
#: from one protocol never verifies as another under a shared key.
SIGN_DOMAIN = b"revl.peer-offer/v1\x00"

SIGNATURE_FIELD = "signature"

#: Peer trust levels, LEAST to MOST trusted. `verified` is the floor a signed
#: offer clears by having its signature verify; `attested` adds a hardware/root
#: attestation; `local` is a peer under the operator's own control. The order is
#: what a placement's `trust >= verified` floor and the dispatcher's
#: secret-bearing gate (`>= attested`, "never a bare verified offer") compare
#: against. `trusted` is accepted as a synonym for `local` (design prose names
#: the {attested, local} set "trusted").
TRUST_ORDER: dict[str, int] = {"verified": 0, "attested": 1, "local": 2}
_TRUST_ALIASES = {"trusted": "local"}


class OfferError(ValueError):
    """A peer offer is malformed at construction time (bad trust level, a
    negative resource, an unparseable grant-ceiling capability). Distinct from a
    verification refusal, which is reported as ``(ok, reason)`` and never
    raises, so a hostile peer-supplied record cannot break that contract."""


def _trust_rank(level: str) -> int:
    """The rank of a trust level, resolving the `trusted`->`local` synonym.
    Raises :class:`OfferError` for an unknown level — fail-closed: an
    unrecognized trust word is never silently treated as some default."""
    canon = _TRUST_ALIASES.get(level, level)
    if canon not in TRUST_ORDER:
        raise OfferError(
            f"unknown trust level {level!r}; expected one of "
            f"{', '.join(sorted(TRUST_ORDER))}")
    return TRUST_ORDER[canon]


@dataclass(frozen=True)
class ResourceOffer:
    """The resources a peer will lend: CPU cores, memory, and the longest job
    it will accept. All non-negative; ``max_time_s`` is a wall-clock ceiling in
    seconds. Compared against a slot's :class:`ResourceNeed` facet-by-facet."""

    cores: int = 0
    memory_bytes: int = 0
    max_time_s: float = 0.0

    def satisfies(self, need: "ResourceNeed") -> bool:
        """True iff this offer meets or exceeds every facet of ``need``."""
        return (self.cores >= need.cores
                and self.memory_bytes >= need.memory_bytes
                and self.max_time_s >= need.max_time_s)

    def as_dict(self) -> dict:
        return {"cores": self.cores, "memory_bytes": self.memory_bytes,
                "max_time_s": self.max_time_s}


@dataclass(frozen=True)
class ResourceNeed:
    """The minimum resources a placement slot needs. An offer is resource-
    eligible iff its :class:`ResourceOffer` ``satisfies`` this."""

    cores: int = 0
    memory_bytes: int = 0
    max_time_s: float = 0.0


@dataclass(frozen=True)
class Attestation:
    """What a peer PROVES about itself, not merely claims: its trust level and
    the placement facets a slot matches against.

    ``trust`` is one of :data:`TRUST_ORDER` (or the ``trusted`` synonym).
    ``region`` and ``hardware`` are opaque discrete facets matched against a
    slot's allowed sets. ``resource_offer`` is what the peer will lend."""

    trust: str
    region: str = ""
    hardware: str = ""
    resource_offer: ResourceOffer = field(default_factory=ResourceOffer)

    def __post_init__(self) -> None:
        _trust_rank(self.trust)  # fail-closed on an unknown level, at build time
        for facet in ("cores", "memory_bytes", "max_time_s"):
            if getattr(self.resource_offer, facet) < 0:
                raise OfferError(
                    f"resource_offer.{facet} is negative; a resource offer is a "
                    f"non-negative allowance")

    def as_dict(self) -> dict:
        return {"trust": self.trust, "region": self.region,
                "hardware": self.hardware,
                "resource_offer": self.resource_offer.as_dict()}


@dataclass(frozen=True)
class PeerOffer:
    """A peer's signed advertisement: identity + attestation + grant ceiling.

    ``grant_ceiling`` is the MOST authority the peer will ever accept, spelled in
    ``cap_order``'s grammar. The dispatcher (Primitive 2) may hand this peer only
    a grant this ceiling COVERS (`cap_order.covers_set` empty), which is the seam
    to the monotonicity invariant (Primitive 3).

    ``tee_proof`` is the optional enclave evidence (a record signed by whoever
    quotes the enclave, see ``revl.tee_attestation``) that a slot demanding
    ``attested_tee`` requires. It rides INSIDE the signed body, so removing it
    from a signed offer breaks the offer's own signature and the peer cannot drop
    a proof it has already presented.
    """

    peer_id: str
    attestation: Attestation
    grant_ceiling: tuple[str, ...] = ()
    tee_proof: Optional[Mapping] = None

    def __post_init__(self) -> None:
        if not self.peer_id:
            raise OfferError("a peer offer needs a non-empty peer_id")
        # fail-closed: an unparseable ceiling capability raises now, not silently
        # at match time where it might read as "covers nothing" and be skipped.
        for cap in self.grant_ceiling:
            cap_order.parse_cap(cap)
        if self.tee_proof is not None and not isinstance(self.tee_proof, Mapping):
            raise OfferError(
                f"tee_proof must be an enclave evidence object or absent, got "
                f"{type(self.tee_proof).__name__}")

    def ceiling_caps(self) -> list[cap_order.Cap]:
        return [cap_order.parse_cap(c) for c in self.grant_ceiling]

    def body(self) -> dict:
        """The signed body of the offer — every member EXCEPT the signature, in
        a shape whose canonical bytes are a pure function of the offer's
        content. ``grant_ceiling`` is sorted so member order never changes the
        signature. ``tee_proof`` is omitted when absent, which keeps the bytes of
        an offer that makes no TEE claim identical to a pre-#475 offer."""
        body = {
            "kind": OFFER_KIND,
            "version": OFFER_VERSION,
            "peer_id": self.peer_id,
            "attestation": self.attestation.as_dict(),
            "grant_ceiling": sorted(self.grant_ceiling),
            "sign_alg": SIGN_ALG,
        }
        if self.tee_proof is not None:
            body["tee_proof"] = dict(self.tee_proof)
        return body


def _sign(body: Mapping, key: bytes) -> str:
    """HMAC-SHA256 over :data:`SIGN_DOMAIN` ++ the canonical body bytes, hex.
    ``body`` is the record with any ``signature`` member removed; canonical
    serialization sorts keys, so member order does not affect the signature."""
    import hashlib  # noqa: PLC0415 — lazy, no import side effect
    import hmac  # noqa: PLC0415

    signed = {k: v for k, v in body.items() if k != SIGNATURE_FIELD}
    return hmac.new(bytes(key), SIGN_DOMAIN + _canonical_bytes(signed),
                    hashlib.sha256).hexdigest()


def sign_offer(offer: PeerOffer, key: bytes) -> dict:
    """Build a signed peer-offer record: the offer body plus a ``key_id``
    fingerprint and a ``signature`` over the whole body. Pure and deterministic
    given ``(offer, key)`` — the same inputs always produce byte-identical
    output, which is what makes the round-trip testable.

    The signature covers every member (kind, version, peer_id, attestation,
    grant_ceiling, sign_alg, key_id), so altering, dropping, or adding any one
    breaks it exactly as a tampered attestation does."""
    if not isinstance(key, (bytes, bytearray)) or not key:
        raise OfferError("signing key must be non-empty bytes")
    body = offer.body()
    body["key_id"] = key_id(bytes(key))
    body[SIGNATURE_FIELD] = _sign(body, key)
    return body


def _validate_envelope(record: Mapping) -> str:
    """Is this authentic record even a peer offer of the shape we accept?
    Returns a refusal reason, or ``""`` when well formed. A MAC proves
    authorship, not that what was authored means what a reader assumes, so every
    fixed-meaning member is checked here (mirrors ``attest._validate_envelope``).
    """
    for member, expected in (("kind", OFFER_KIND),
                             ("version", OFFER_VERSION)):
        if record.get(member) != expected:
            return (f"envelope refused: {member} is {record.get(member)!r}, "
                    f"expected {expected!r}")
    if record.get("sign_alg") not in SIGN_ALGS:
        return (f"envelope refused: sign_alg is {record.get('sign_alg')!r}, "
                f"expected one of {', '.join(SIGN_ALGS)}")

    peer_id = record.get("peer_id")
    if not isinstance(peer_id, str) or not peer_id:
        return f"envelope refused: peer_id is not a non-empty string ({peer_id!r})"

    att = record.get("attestation")
    if not isinstance(att, dict):
        return f"envelope refused: attestation is not an object ({att!r})"
    trust = att.get("trust")
    canon = _TRUST_ALIASES.get(trust, trust) if isinstance(trust, str) else trust
    if canon not in TRUST_ORDER:
        return (f"envelope refused: attestation.trust is {trust!r}, expected one "
                f"of {', '.join(sorted(TRUST_ORDER))}")
    for facet in ("region", "hardware"):
        if not isinstance(att.get(facet), str):
            return f"envelope refused: attestation.{facet} is not a string ({att.get(facet)!r})"
    ro = att.get("resource_offer")
    if not isinstance(ro, dict):
        return f"envelope refused: attestation.resource_offer is not an object ({ro!r})"
    for facet in ("cores", "memory_bytes", "max_time_s"):
        val = ro.get(facet)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or val < 0:
            return (f"envelope refused: resource_offer.{facet} is not a "
                    f"non-negative number ({val!r})")

    ceiling = record.get("grant_ceiling")
    if not isinstance(ceiling, list) or not all(isinstance(c, str) for c in ceiling):
        return f"envelope refused: grant_ceiling is not a list of capability strings ({ceiling!r})"
    try:
        for cap in ceiling:
            cap_order.parse_cap(cap)
    except cap_order.CapError as error:
        return f"envelope refused: grant_ceiling has an unparseable capability ({error})"

    # A #475 enclave proof is carried, not interpreted, here: whether it satisfies
    # a placement is `tee_admits`, which needs the slot and the attester key. All
    # this envelope fixes is that the member is an object when present, so a
    # string can never be read as "some proof was offered".
    proof = record.get("tee_proof")
    if proof is not None and not isinstance(proof, Mapping):
        return f"envelope refused: tee_proof is not an object ({proof!r})"

    kid = record.get("key_id")
    import re  # noqa: PLC0415
    if not isinstance(kid, str) or not re.fullmatch(r"[0-9a-f]{16}", kid):
        return f"envelope refused: key_id is not a key fingerprint ({kid!r})"
    return ""


def verify_offer(record: Mapping, key: bytes) -> tuple[bool, str]:
    """Check a signed peer-offer record with ``key``. Returns ``(ok, reason)``
    and NEVER raises — a hostile peer-supplied record must not be able to break
    that contract (the wire is hostile; #475 is the consumer).

    Order mirrors ``attest.verify_attestation``: prove authenticity (the MAC)
    FIRST, then validate the envelope. A ``revl.attestation`` or a deploy receipt
    signed with this key fails the MAC here — domain separation — rather than
    being read as a peer offer."""
    if not isinstance(key, (bytes, bytearray)) or not key:
        return False, "no signing key provided"
    if not isinstance(record, Mapping):
        return False, "peer offer is not an object"
    given = record.get(SIGNATURE_FIELD)
    if not isinstance(given, str):
        return False, "peer offer has no signature"

    import hmac  # noqa: PLC0415
    try:
        expected = _sign(record, key)
    except NotCanonicalizable as error:
        return False, f"peer offer cannot be verified: {error}"
    if not hmac.compare_digest(expected, given):
        return False, ("signature mismatch: wrong key, or the offer was tampered "
                       "with after signing")

    envelope = _validate_envelope(record)
    if envelope:
        return False, envelope
    return True, "valid: peer offer is authentic and well formed"


def sign_offer_identity(offer: PeerOffer, identity) -> dict:
    """Sign a peer offer with the peer's own ASYMMETRIC identity (issue #1278).

    Same body, same domain, a different signer. The record that comes back is
    verifiable by any holder of the peer's public key, where the
    :func:`sign_offer` record is verifiable only by a holder of the peer's
    secret, which in a shared-key deployment is also everyone who could have
    forged it.

    ``identity`` is a :class:`revl.peer_identity.PeerIdentity`. The import is
    local so ``peer_offer`` keeps no import-time dependency on the identity
    module, which depends on ``tee_quote``."""
    from .peer_identity import sign_record  # noqa: PLC0415

    body = offer.body()
    body["sign_alg"] = SIGN_ALG_ECDSA
    return sign_record(SIGN_DOMAIN, body, identity)


def verify_offer_identity(record: Mapping, public_key: bytes) -> tuple[bool, str]:
    """Check an asymmetrically signed peer offer against a PINNED public key.

    ``(ok, reason)``; never raises, exactly as :func:`verify_offer` does not.
    Order is the same too: prove authenticity first, then validate the envelope,
    so nothing is read off a record whose author is not established."""
    from .peer_identity import verify_record  # noqa: PLC0415

    if not isinstance(record, Mapping):
        return False, "peer offer is not an object"
    ok, reason = verify_record(SIGN_DOMAIN, record, public_key)
    if not ok:
        return False, reason
    envelope = _validate_envelope(record)
    if envelope:
        return False, envelope
    return True, "valid: peer offer is authentic under the pinned public key"


@dataclass(frozen=True)
class PlacementSlot:
    """A placement slot the dispatcher wants to fill: the constraints a peer must
    satisfy and the grant the slot would hand a matched peer.

    ``trust_floor`` is the minimum trust level (`trust >= floor`). ``regions`` /
    ``hardware`` are the allowed discrete sets — ``None`` means "any". ``need`` is
    the minimum resource offer. ``grant`` / ``budgets`` are the authority the slot
    hands the peer; an eligible peer's ``grant_ceiling`` must COVER ``grant``.

    ``attested_tee`` is the typed requirement to run inside an approved enclave
    in a permitted region with the outbound network forbidden
    (:class:`~revl.tee_attestation.TeeRequirement`), or ``None`` when the slot
    makes no such demand. Unlike the facets above it is NOT compared against the
    offer's own words: a floor on ``trust`` is satisfied by the peer typing a
    word into a signed record, so a slot that needs a confidential worker must
    require evidence it cannot author."""

    trust_floor: str = "verified"
    regions: Optional[frozenset[str]] = None
    hardware: Optional[frozenset[str]] = None
    need: ResourceNeed = field(default_factory=ResourceNeed)
    grant: tuple[str, ...] = ()
    budgets: Mapping[str, int] = field(default_factory=dict)
    attested_tee: Optional[TeeRequirement] = None

    def grant_caps(self) -> list[cap_order.Cap]:
        return [cap_order.parse_cap(c) for c in self.grant]


def offer_eligible(record: Mapping, slot: PlacementSlot, key: bytes, *,
                   attester_key: Optional[bytes] = None,
                   root: Optional[AttestationRoot] = None,
                   require_hardware_root: bool = False,
                   tee_ledger: Optional[MutableSet[tuple[str, str]]] = None,
                   now: Optional[datetime] = None) -> tuple[bool, str]:
    """Is a signed offer ELIGIBLE for ``slot``? Returns ``(eligible, reason)``.

    Gates, in order:

    (a) **provenance, both halves** — the signature verifies
        (:func:`verify_offer`), proving WHO is speaking, and, when the slot
        demands an attested TEE, the offer's enclave evidence is admitted by
        :func:`~revl.tee_attestation.tee_admits`, proving WHAT is running. The
        second half runs only for a validly signed offer, so no third party can
        burn a peer's challenge nonce with junk, and it only ever REFUSES: an
        asserted ``trust: attested`` never reaches the accept path;
    (b) the attested facets satisfy the slot: ``trust`` at or above the floor,
        ``region``/``hardware`` in the allowed sets, resources at or above need;
    (c) the offer's ``grant_ceiling`` COVERS the grant the slot would hand it,
        under ``cap_order.covers_set`` — the peer never receives a grant its own
        advertised ceiling does not cover. This is the seam to Primitive 3.

    ``root`` is the attestation root an enclave evidence is verified against: a
    :class:`~revl.tee_quote.HardwareRoot` holding keys the OPERATOR pinned, which
    the peer does not hold. ``attester_key`` is the pre-root spelling and selects
    the development symmetric-MAC verifier, which is not an attestation root and
    labels every verdict it reaches; ``require_hardware_root=True`` refuses it.
    One or the other is required when (and only used when) ``slot.attested_tee``
    is set, and supplying both refuses rather than picking one. ``tee_ledger`` is
    the caller's ``(nonce, peer_id)`` admission ledger, which :func:`tee_admits`
    consumes on success; without it a demanding slot refuses rather than accept a
    proof it cannot check for replay.

    Never raises: an unparseable slot grant is reported as ineligible, so a
    caller iterating candidate peers cannot be crashed by one bad slot.

    :func:`offer_admission` is the same gates with the result half attached: it
    returns the :class:`~revl.tee_attestation.AttestedRun` a result must arrive
    through, instead of only the verdict."""
    _, ok, reason = _offer_gates(
        record, slot, key, enclave_key=None, attester_key=attester_key,
        root=root, require_hardware_root=require_hardware_root,
        require_bound_receipt_key=False, tee_ledger=tee_ledger, now=now)
    return ok, reason


@dataclass(frozen=True)
class MemberVerdict:
    """One roster member's answer from :func:`admissible_set`: whether it was
    kept for the slot and the reason, which on a drop names the first gate
    that refused it (the gates :func:`offer_eligible` applies, in its order)."""

    peer_id: str
    admissible: bool
    reason: str


def admissible_set(roster: Sequence[str], offers: Mapping[str, Mapping],
                   slot: PlacementSlot, keys: Mapping[str, bytes],
                   **gates) -> tuple[MemberVerdict, ...]:
    """The members of ``roster`` whose signed offer is eligible for ``slot``,
    each with the reason it was kept or dropped. Pure: the same inputs give
    the same verdicts, in roster order.

    ``roster`` is the admitted members in the pool's order; ``offers`` maps a
    peer id to that peer's signed offer and ``keys`` to the key it is checked
    under. Every filter is :func:`offer_eligible`'s, so there is one policy
    and not a second one here. An offer from a peer outside the roster is
    never admissible: it is reported as dropped after the members, so a
    caller sees it was offered and refused. ``gates`` is passed through to
    :func:`offer_eligible` (an attestation root, a replay ledger)."""
    verdicts: list[MemberVerdict] = []
    members = list(roster)
    for peer_id in members:
        verdicts.append(MemberVerdict(peer_id, *_member_eligible(
            peer_id, offers, slot, keys, gates)))
    for peer_id in sorted(p for p in offers if p not in set(members)):
        verdicts.append(MemberVerdict(
            str(peer_id), False,
            "not a roster member: an offer is read only from an admitted "
            "member of the pool"))
    return tuple(verdicts)


def _member_eligible(peer_id: str, offers: Mapping[str, Mapping],
                     slot: PlacementSlot, keys: Mapping[str, bytes],
                     gates: Mapping) -> tuple[bool, str]:
    record = offers.get(peer_id)
    if not isinstance(record, Mapping):
        return False, "no signed offer from this member"
    key = keys.get(peer_id)
    if not isinstance(key, (bytes, bytearray)) or not key:
        return False, "no key is pinned for this member"
    if record.get("peer_id") != peer_id:
        return False, (f"the offer names peer {record.get('peer_id')!r}, not "
                       f"the member {peer_id!r}")
    return offer_eligible(record, slot, bytes(key), **gates)


def confirm_ranked(pick: Optional[str], roster: Sequence[str],
                   offers: Mapping[str, Mapping], slot: PlacementSlot,
                   keys: Mapping[str, bytes], **gates
                   ) -> tuple[Optional[str], str]:
    """Re-apply the admissible-set filters to the member a ranker picked.

    A ranker (a heuristic or a model) may only reorder members that were
    already admissible: ``(pick, reason)`` when ``pick`` is a roster member
    the filters keep, ``(None, reason)`` otherwise, so a ranker can never add
    a member."""
    if pick is None or pick not in list(roster):
        return None, (f"refused: the ranker picked {pick!r}, which is not a "
                      f"roster member")
    ok, reason = _member_eligible(pick, offers, slot, keys, gates)
    if not ok:
        return None, (f"refused: the ranker picked {pick!r}, which is not "
                      f"admissible: {reason}")
    return pick, reason


def offer_admission(record: Mapping, slot: PlacementSlot, key: bytes, *,
                    enclave_key: bytes,
                    attester_key: Optional[bytes] = None,
                    root: Optional[AttestationRoot] = None,
                    require_hardware_root: bool = False,
                    require_bound_receipt_key: bool = True,
                    tee_ledger: Optional[MutableSet[tuple[str, str]]] = None,
                    now: Optional[datetime] = None
                    ) -> tuple[Optional[AttestedRun], str]:
    """:func:`offer_eligible` for a slot that DEMANDS an attested TEE, returning
    the run a result must come back through. ``(run, reason)`` on admission,
    ``(None, reason)`` on every refusal, and it never raises.

    Every gate `offer_eligible` applies applies here, with the same reason text,
    and the run is returned only when ALL of them pass: an offer that is admitted
    by the attestation and then fails on trust, region, resources or the grant
    ceiling yields no run, so the delivery path a composition holds is only ever
    one it was fully eligible for.

    A slot that demands no attested TEE is refused rather than given a run that
    checks nothing: the delivery gate means something only because an admission
    decided the peer, the bundle and the challenge it is bound to. Use
    :func:`offer_eligible` for those.

    ``enclave_key`` is the key the composition checks returned results against,
    and :func:`~revl.tee_attestation.open_attested_run` refuses a run whose
    results could never be checked — no key, the peer's own key, or a key the
    attestation did not name — BEFORE the worker is asked to run anything."""
    if slot.attested_tee is None:
        return None, ("the slot demands no attested TEE, so there is no attested "
                      "run for a result to arrive through: a delivery gate is "
                      "only meaningful for a run an attestation admitted")
    run, ok, reason = _offer_gates(
        record, slot, key, enclave_key=enclave_key, attester_key=attester_key,
        root=root, require_hardware_root=require_hardware_root,
        require_bound_receipt_key=require_bound_receipt_key,
        tee_ledger=tee_ledger, now=now)
    if not ok:
        return None, reason
    return run, reason


def _offer_gates(record: Mapping, slot: PlacementSlot, key: bytes, *,
                 enclave_key: Optional[bytes],
                 attester_key: Optional[bytes],
                 root: Optional[AttestationRoot],
                 require_hardware_root: bool,
                 require_bound_receipt_key: bool,
                 tee_ledger: Optional[MutableSet[tuple[str, str]]],
                 now: Optional[datetime]
                 ) -> tuple[Optional[AttestedRun], bool, str]:
    """The gates both entry points share, and the single place their verdicts are
    decided, so `offer_eligible` and `offer_admission` cannot disagree about
    whether a peer is eligible.

    `enclave_key` is `None` for `offer_eligible`, which reaches `tee_admits`
    directly and produces no run; when it is supplied the attestation gate is
    `open_attested_run` instead, whose refusal reasons on the shared gates are
    `tee_admits`' own, verbatim."""
    run: Optional[AttestedRun] = None
    ok, reason = verify_offer(record, key)
    if not ok:
        return None, False, f"signature: {reason}"

    # Gate (a), second half: a signed offer proves WHO is speaking, which is all a
    # placement needs until it needs a confidential worker. This runs only for a
    # validly signed offer, so junk cannot burn a peer's challenge nonce, and it
    # only ever refuses, so `trust: attested` typed into a signed record is not a
    # path to the accept side of a slot that demands attested hardware.
    if slot.attested_tee is not None:
        proof = record.get("tee_proof")
        if not isinstance(proof, Mapping):
            return None, False, ("attestation: the slot requires an attested TEE but the "
                                 "offer carries no enclave evidence, so there is nothing "
                                 "to check the requirement against")
        if enclave_key is None:
            admitted, reason = tee_admits(
                proof, slot.attested_tee,
                peer_id=record.get("peer_id", ""),
                peer_key=key,
                attester_key=attester_key,
                root=root,
                require_hardware_root=require_hardware_root,
                now=now,
                replay_ledger=tee_ledger)
        else:
            run, reason = open_attested_run(
                proof, slot.attested_tee,
                peer_id=record.get("peer_id", ""),
                peer_key=key,
                enclave_key=enclave_key,
                attester_key=attester_key,
                root=root,
                require_hardware_root=require_hardware_root,
                require_bound_receipt_key=require_bound_receipt_key,
                now=now,
                replay_ledger=tee_ledger)
            admitted = run is not None
        if not admitted:
            return None, False, f"attestation: {reason}"

    att = record["attestation"]
    if _trust_rank(att["trust"]) < _trust_rank(slot.trust_floor):
        return None, False, (f"trust {att['trust']!r} is below the slot floor "
                             f"{slot.trust_floor!r}")
    if slot.regions is not None and att.get("region", "") not in slot.regions:
        return None, False, (f"region {att.get('region', '')!r} not in the "
                             f"slot's allowed set {sorted(slot.regions)}")
    if slot.hardware is not None and att.get("hardware", "") not in slot.hardware:
        return None, False, (f"hardware {att.get('hardware', '')!r} not in the "
                             f"slot's allowed set {sorted(slot.hardware)}")
    ro = att["resource_offer"]
    offered = ResourceOffer(int(ro["cores"]), int(ro["memory_bytes"]),
                            float(ro["max_time_s"]))
    if not offered.satisfies(slot.need):
        return None, False, (f"resource offer {offered.as_dict()} does not meet "
                             f"the slot need cores>={slot.need.cores}, "
                             f"memory_bytes>={slot.need.memory_bytes}, "
                             f"max_time_s>={slot.need.max_time_s}")

    try:
        ceiling = [cap_order.parse_cap(c) for c in record["grant_ceiling"]]
        wanted = slot.grant_caps()
    except cap_order.CapError as error:
        return None, False, f"a capability spelling is unparseable: {error}"
    uncovered = cap_order.covers_set(ceiling, wanted)
    if uncovered:
        names = ", ".join(sorted(f"`{c.to_str()}`" for c in uncovered))
        return None, False, (f"the slot grant exceeds the peer's advertised "
                             f"ceiling: {names} not covered by grant_ceiling")
    return run, True, ("eligible: signature verifies, facets satisfy, ceiling "
                       "covers the grant")
