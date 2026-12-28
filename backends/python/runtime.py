"""Host-runtime adapter and stub stdlib for the revl cordis-py backend.

This module is everything an emitted component imports.  It has two halves:

* **Adapter** — :class:`Frame`, the per-activation accumulator that maps the
  IR's component-level LIFO recovery (R1) onto cordis-py's effect protocol.
  cordis-py unloads a fiber's *top-level* effects concurrently (its
  `asyncio.gather` mirrors the upstream `Promise.all`) and only guarantees
  LIFO order *within* a single effect's yielded disposers.  The emitter
  therefore compiles a component body to exactly one `ctx.effect(generator)`
  whose yields are the accumulated inverses, and `Frame` adopts any effects
  registered later by provide-method calls so they are drained — newest
  first — ahead of the activation-time inverses.

* **Host stdlib** — the `Pool` / `Map` / `Job` host builtins required by
  docs/backend-ir.md.  `Map` is a real in-memory map; `Pool` is a real
  bounded connection pool over a deterministic fake database; `Job` is a
  real cancellable asynchronous unit of work.  All three record every
  operation so demos and tests can assert ordering.

  This module is the **reference definition** of the Pool/Job semantics — see
  ":ref:`pool-job-semantics`" below.  The cordis (TS), cordis-rs and cordis4j
  tiers implement the same state machines and point back here; a tier that
  drifts from this text is a bug in that tier, not a local dialect.
"""

from __future__ import annotations

import contextvars
import dataclasses
import hashlib
import hmac
import inspect
import itertools
import json
import os
import re
import threading
import time
import types
import weakref
from collections import OrderedDict, deque
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Optional

# `asyncio` is imported by the functions that use it, not here (issue #4064): it
# is a third of this module's import time, and an emitted module that needs only
# `Ok`/`Err` never runs a coroutine. A program that does has it loaded already.
if TYPE_CHECKING:
    import asyncio

# The confidentiality choke point (item 256 Slice 3): `confidential.py`, the
# sibling module this runtime and the recorder both read, so a `Secret[T]` value
# is redacted in ONE place rather than at each printer. It ships next to this
# file and must travel with it.
#
# The fallback covers this module being loaded BY PATH with its own directory off
# `sys.path` (`spec_from_file_location(".../runtime.py")`, which several suites
# do). A bare import cannot survive that, and continuing without the module would
# mean continuing to leak, so this raises rather than degrades.
try:
    import confidential
except ModuleNotFoundError:  # pragma: no cover — path-loaded copy of this module
    import importlib.util as _importlib_util
    import sys as _sys

    _confidential_spec = _importlib_util.spec_from_file_location(
        "confidential",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "confidential.py"))
    confidential = _importlib_util.module_from_spec(_confidential_spec)
    _confidential_spec.loader.exec_module(confidential)
    _sys.modules.setdefault("confidential", confidential)

# item 247 second-pass (F5): a process-monotonic registration index stamped on
# every transactional/compensation entry at construction, so the escrow can be
# replayed LIFO (reverse registration) even when no WAL is attached and every
# `seq` is None. Reverse-`seq` alone collapses to a stable-sort no-op there,
# leaving a data-losing FIFO replay of overlapping idempotent-total inverses
# (the item-369 hazard). See `SessionOwner.finalize_abort`.
_ENTRY_STAMP = itertools.count()

__all__ = [
    "CeilingCapsMissing", "CeilingExceeded", "CeilingUnmetered",
    "Clock", "ConfigError", "ConfigSchema", "FaultProbe", "Frame", "Job", "JobCancelled",
    "JobHandle", "LeaseHandle", "LeaseRefused", "Map", "Pool", "PoolError",
    "EstopHalted", "EstopRefused", "fail_error",
    "SessionCommitError", "SessionOwner",
    "SpawnHandle", "StateIncompatible",
    "EventContract",
    "Stream", "StreamFaulted", "StreamSource", "Subscription", "STREAM_CLOSED",
    "TimerHandle", "TransientError", "TransportFault", "add_trace", "arm_fault_probe", "clear_session_owner",
    "disarm_fault_probe",
    "fmt", "live_instances", "plug", "realm_label", "remove_trace", "resolved_config",
    "retry_idempotent", "schedule_after", "schedule_every", "session_owner",
    "set_session_owner", "set_trace", "spawn",
    "trace_observers",
    # item 443: the operator E-Stop (docs/design/443-estop.md)
    "arm_estop_latch", "clear_estop", "estop", "estop_engaged",
    "estop_from_latch", "estop_latch_path", "estop_residue", "estop_state",
    # issue #2758: the drift control's read-only actuator
    "ReadOnlyRefused", "arm_read_only_latch", "read_only_engaged",
    "read_only_latch_path",
    # issue #1932: the built-in `Result` cases, defined ONCE for every module
    "Ok", "Err",
    # issue #3449: the skip sentinel, defined ONCE for every module
    "_RevlSkip",
]


# ---------------------------------------------------------------------------
# The built-in `Result` cases (issue #1932)
# ---------------------------------------------------------------------------
#
# `Ok`/`Err` are defined HERE, once, and imported by every emitted module that
# uses the built-in `Result`, rather than written into each module as
# `class Ok:` / `class Err:` by the emitter.
#
# Why the module boundary forces this. Every emitted module is its own
# `types.ModuleType` (`backends/python/loader.py`, `src/revl/run.py`), and a
# class statement executed twice defines two *distinct* class objects. A
# per-module `class Ok` therefore made each module's `Ok` a different type:
# a `Result` a PRODUCER returns (`Ok("forty-two")` from another module) failed
# `isinstance(value, Ok)` in the CONSUMER — `match` tests against its own `Ok`
# — so no arm matched and the module raised
# `TypeError: non-exhaustive match` on a value that was, in every sense the
# program can express, an `Ok`. `Str`/`Int`/record/`List` values crossed the
# same boundary unharmed precisely because they are host types with one
# process-wide identity already; `Result` was the one builtin whose identity
# was per-module. Importing the classes from this module gives the whole
# process the single definition the driver itself holds
# (`_Driver.runtime`, `src/revl/run.py`), which is also the module every
# component-bearing emitted module already resolves `Frame`/`fmt`/… through.
#
# The classes are deliberately the same shape the emitter wrote per module
# (`__slots__`, one `value` field, value equality, value hash), so only the
# identity changes — the observable surface of an `Ok`/`Err` is otherwise
# byte-for-byte what it was.
class Ok:
    """The success case of the built-in `Result[T, E]`."""

    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value

    def __eq__(self, other):
        return isinstance(other, Ok) and other.value == self.value

    def __hash__(self):
        return hash(("Ok", self.value))


class Err:
    """The failure case of the built-in `Result[T, E]`."""

    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value

    def __eq__(self, other):
        return isinstance(other, Err) and other.value == self.value

    def __hash__(self):
        return hash(("Err", self.value))


# ---------------------------------------------------------------------------
# The skip sentinel (issue #3449)
# ---------------------------------------------------------------------------
#
# Defined HERE, once, for the same reason `Ok`/`Err` are (see the comment
# above them): every emitted module is its own `types.ModuleType`, so a
# `class _RevlSkip` written into each module that carries a skipped test
# would be a DIFFERENT class object per module, and the runner could not
# catch it by isinstance: it would have to recognise the raise by a marker
# attribute instead, and ANY exception carrying that attribute would then
# read as a skip, masking a real failure as one (the review concern on
# PR #4241). Importing the class from this module gives the runner and every
# emitted module the one definition the whole process shares, exactly like
# the `Result` cases. The emitter imports it only when a test carries a
# `skip` modifier, so a skip-free document's output is byte-identical.
class _RevlSkip(Exception):
    """Raised by a test carrying a `skip "reason"` modifier, before its body
    runs (docs/design/dx/1-test-and-assert.md, issue #3449).

    The single argument is the reason string; `str(error)` is the reason the
    runner reports. The runner catches this class by isinstance: only the
    genuine sentinel skips, never an arbitrary exception."""


# ---------------------------------------------------------------------------
# Delivery semantics (docs/delivery-semantics.md, roadmap item 44)
# ---------------------------------------------------------------------------
#
# The IR promotes idempotency to a checked property: `emission idempotent fn`.
# Only that promise earns the runtime a new right — to *auto-retry* the
# emission on a transient failure, because re-delivering it is defined to have
# the same effect as delivering it once (`f(f(x)) == f(x)` on the server).
#
# A host signals "this failure was transient — the emission did not durably
# land, so re-issuing it is well-defined" by raising `TransientError`. Any
# other exception is a real error and is never retried. And a `TransientError`
# from a *non*-idempotent emission is still never retried: without the checked
# property, a second delivery could double the effect, so the runtime has no
# right to it. This is the whole point of making idempotency a checked flag.

class TransientError(RuntimeError):
    """A host-signalled transient delivery failure of an emission.

    Raising this from an emission's host body tells the runtime the emission
    did not durably land (a dropped connection, a 503, a timeout before the
    server committed). The runtime retries it *iff* the emission is declared
    `idempotent`; for any other emission it propagates unchanged.
    """


#: The duck-typed marker the activation runtime keys on to recognise a
#: transport fault, regardless of the concrete class that carries it (item 439
#: T0). An exception whose ``_revl_transport_fault`` attribute is truthy — this
#: class, or the small class a synthesized `@py` remote body defines inline
#: (which cannot import this module) — is a synthesized remote crossing that
#: FAILED under `on_failure(withdraw)`. It carries ``_revl_row`` (the composition
#: row label the crossing was declared on) and ``_revl_crossing`` (the method
#: that failed) so the runtime knows which provider to withdraw. Keying on the
#: attribute rather than on class identity is what lets the exec'd emitted
#: module and this module share one contract without sharing an import.
_TRANSPORT_FAULT_MARKER = "_revl_transport_fault"


class TransportFault(RuntimeError):
    """A synthesized remote provider's declared crossing faulted (item 439
    slice T0, issue #118, docs/design/439-a2a-task-lifecycle.md decision 4).

    A `remote` row's synthesized `@py` body raises a transport fault — a
    connection error, a crossing deadline, a JSON-RPC error, a non-terminal
    task — under the default `on_failure(withdraw)`. Until this slice that
    fault only unwound the calling fiber; the activation runtime now MAPS it to
    provider WITHDRAWAL, so the provider is withdrawn and every consumer
    deactivates reactively (R2/R3), exactly as peer death does. Under
    `on_failure(result)` no fault is raised — the failure is the `Err` — so the
    provider stays wired.

    This is the DECLARED type for that fault, subclassing ``RuntimeError`` so a
    body or test that catches ``RuntimeError`` still sees it. It carries the
    ``_revl_transport_fault`` marker plus ``_revl_row``/``_revl_crossing`` so the
    runtime can attribute the withdrawal to the row and crossing that failed.
    The emitted `@py` body cannot import this module, so it defines its own
    marker-bearing class inline; the runtime recognises both by the marker
    (see :data:`_TRANSPORT_FAULT_MARKER`), never by class identity."""

    _revl_transport_fault = True

    def __init__(self, message: str, *, row: str = "", crossing: str = "") -> None:
        super().__init__(message)
        self._revl_row = row
        self._revl_crossing = crossing


async def retry_idempotent(call, *, idempotent: bool = False,
                           attempts: int = 3, where: str = ""):
    """Invoke ``call`` and, for an idempotent emission, auto-retry a transient
    failure up to ``attempts`` times.

    ``call`` is a zero-argument callable that performs one delivery; its result
    is awaited if awaitable. A :class:`TransientError` is retried only when
    ``idempotent`` is true — a non-idempotent emission gets exactly one attempt
    and the transient failure propagates. Every non-transient exception
    propagates immediately, retries or not.
    """
    budget = attempts if idempotent else 1
    last: TransientError | None = None
    for _ in range(budget):
        try:
            result = call()
            if inspect.isawaitable(result):
                result = await result
            return result
        except TransientError as exc:  # noqa: PERF203 — retry is the point
            last = exc
    # budget exhausted (or a single non-idempotent attempt): re-raise the
    # transient failure so the caller still sees a failed delivery
    raise last


class ResponseValidationError(RuntimeError):
    """Item 257: a `validated` emission's response failed to validate against
    the schema derived from its return type.

    This is a TYPED fault at the boundary, not a stringly parse error a body
    forgets to handle. The malformed response is DISCARDED before the body ever
    sees it (validation runs at the forward crossing, before the value binds and
    before the body resumes), so nothing downstream consumed it and no `emit`
    step fired on it. That is what makes a completion safe-to-retry ("a read with
    a cost", §5.1), but the retry BUDGET and loop are Slice 2; Slice 1 raises
    this typed fault without re-issuing. `retryable` records the classification
    so the audit surface and the Slice-2 loop can read it.
    """

    retryable = True

    def __init__(self, message: str, *, where: str = "", schema=None, value=None):
        super().__init__(message)
        self.where = where
        self.schema = schema
        # item 416c: `value` is the raw model response — untrusted, not itself
        # secret, but it may carry a secret the program's OWN prompt fed the
        # model back out verbatim. A host that logs this exception (a bare
        # `logger.exception`, a crash reporter serializing `__dict__`) reads
        # `.value` the same as it reads `str(exc)`, so the SAME scrub applies
        # here as to the message: exact-match only, never a heuristic, so an
        # ordinary malformed response — the common case a retry loop or a
        # developer needs to see in full — is retained verbatim.
        self.value = confidential.redact_value(value)


def _json_type_ok(value, json_type: str) -> bool:
    if json_type == "object":
        return isinstance(value, dict)
    if json_type == "array":
        return isinstance(value, list)
    if json_type == "string":
        return isinstance(value, str)
    if json_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if json_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if json_type == "boolean":
        return isinstance(value, bool)
    if json_type == "null":
        return value is None
    return True


def _json_schema_key(key) -> str:
    """Render one model-chosen object key for a validation fault (issue #3120).

    A JSON object key is untrusted response content just like a value: a model
    can echo a secret the program's own prompt fed it back out as a key. The
    key reaches the fault message directly (an unexpected property under a closed
    object) and, under `additionalProperties` as a schema, becomes part of the
    PATH a nested error is built from. The same exact-value scrub the const/enum
    branches apply to the observed value applies here; an ordinary key still
    renders verbatim, so a developer sees the real malformed response."""
    if confidential.is_secret_value(key):
        return confidential.REDACTED
    return str(key)


def _json_schema_error(value, schema, path: str = "$"):
    """Validate ``value`` against the derived JSON-Schema subset the revl mapping
    emits (item 257, §3). Returns an error string for the FIRST violation, or
    ``None`` when the value conforms. Covers exactly the constructs
    `json_schema_for` produces: primitive `type`, `const`, `enum`, `nullable`,
    `properties`/`required`/`additionalProperties` (bool or schema), `items`, and
    a discriminated `oneOf` (exactly one arm matches). No `$ref` (Slice 1 refuses
    cyclic types), so the walk is finite by construction."""
    if not isinstance(schema, dict):
        return None

    if "const" in schema:
        if value != schema["const"]:
            # item 416c: `value` is the raw, UNTRUSTED model response — never a
            # declared secret itself, but a secret the program fed into the
            # prompt can come back out of the model verbatim (§7b's model-
            # context sink again, from the return side). `schema["const"]` is
            # the program's OWN declared literal, never response content, so
            # it is left as-is; only the observed value goes through the same
            # exact-value scrub the WAL and the timeline already apply.
            return (f"{path}: expected const {schema['const']!r}, got "
                    f"{confidential.redact_value(value)!r}")
        return None

    # The `nullable` early return comes BEFORE `enum` and `oneOf`: `Opt[V]`
    # renders as `{**inner, "nullable": true}`, so for a named variant `V` the
    # flag rides on the union schema itself (`{"oneOf": [...], "nullable":
    # true}`). Checked after the arms, a null value matches no arm and is
    # refused before the flag is ever reached, so a `validated` emission whose
    # response has an `Opt[V]` member could never answer None for it — while
    # `decode R from v` (#3611) accepts the same document. `None` is a value
    # of `Opt[T]` whatever `T` renders as, so the flag decides first. (The
    # null-ambiguous `Opt`s — `Opt[Unit]`, `Opt[Opt[T]]` — never reach here,
    # refused by `fully_expressible` at the gate.)
    if schema.get("nullable") and value is None:
        return None

    if "enum" in schema:
        if value not in schema["enum"]:
            return (f"{path}: {confidential.redact_value(value)!r} is not one "
                    f"of {schema['enum']!r}")
        return None

    if "oneOf" in schema:
        matches = [arm for arm in schema["oneOf"]
                   if _json_schema_error(value, arm, path) is None]
        if len(matches) == 1:
            return None
        if not matches:
            return (f"{path}: value matches no arm of the union "
                    f"(a well-formed value names exactly one constructor)")
        return f"{path}: value is ambiguous, matching {len(matches)} union arms"

    json_type = schema.get("type")
    if json_type is not None and not _json_type_ok(value, json_type):
        return f"{path}: expected type {json_type!r}, got {type(value).__name__}"

    if json_type == "object" or isinstance(value, dict):
        if not isinstance(value, dict):
            return None
        props = schema.get("properties") or {}
        for name in schema.get("required") or []:
            if name not in value:
                return f"{path}: missing required property {name!r}"
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                err = _json_schema_error(item, props[key],
                                         f"{path}.{_json_schema_key(key)}")
                if err is not None:
                    return err
            elif extra is False:
                return (f"{path}: unexpected property "
                        f"{_json_schema_key(key)!r}")
            elif isinstance(extra, dict):
                err = _json_schema_error(item, extra,
                                         f"{path}.{_json_schema_key(key)}")
                if err is not None:
                    return err

    if json_type == "array" and isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, item in enumerate(value):
                err = _json_schema_error(item, items, f"{path}[{i}]")
                if err is not None:
                    return err

    return None


_VALIDATE_MISSING = object()


# ---------------------------------------------------------------------------
# issue #3611: `decode T from v` and `encode v`
#
# The codec between a parsed JSON value and a declared type. It reads the
# shape `type_schema.json_schema_for(T, validated=True)` describes, and so the
# shape `_json_schema_error` above checks at a `validated` boundary: records
# closed with every member required, an `Opt` member present and nullable, a
# variant as `{"tag": ..., "value": ...}`, a `Map[Str, V]` as an object, and
# `Bytes` as base64 text. Where that check only says yes or no, `decode` also
# BUILDS the revl value (records as dicts, variant cases from `ctors`, `Bytes`
# from base64) and, on a refusal, returns the first path that does not fit.
#
# `types` is the record/variant table for the nominal types `T` reaches, and
# `ctors` maps each variant to its case classes. The emitter writes both at the
# call site from the document's `types` section. The compiler has already
# refused every type the gate cannot express (and every `Secret` member), so
# the walk below never meets a `Result`, a non-`Str` map key, a null-ambiguous
# `Opt` or a cycle.
#
# A `DecodeError` names the path, the declared type and the KIND of JSON value
# found there (`_json_kind`), never the value: a refusal must not carry input
# text into a log. A map key or an unexpected member name is part of the path,
# and goes through the same secret scrub the `validated` check applies.

_INT_MIN, _INT_MAX = -(2 ** 63), 2 ** 63 - 1
_CODEC_SCALARS = frozenset(("Str", "Int", "Float", "Bool", "Bytes", "Unit"))


class _DecodeRefusal(Exception):
    def __init__(self, path: str, expected: str, found: str):
        super().__init__(path)
        self.path, self.expected, self.found = path, expected, found


def _codec_type(name: str):
    """`List[Str]` -> ("List", ["Str"]); a bare name -> (name, [])."""
    if "[" not in name or not name.endswith("]"):
        return name, []
    head, _, rest = name.partition("[")
    args, depth, start = [], 0, 0
    inner = rest[:-1]
    for i, ch in enumerate(inner):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(inner[start:i].strip())
            start = i + 1
    args.append(inner[start:].strip())
    return head, args


def _json_kind(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "non-JSON value"


def _variant_expected(name: str, spec: dict) -> str:
    cases = " | ".join(c.get("name", "") for c in spec.get("cases") or [])
    return f"{name} ({cases})"


def _decode_at(value, type_name: str, types: dict, ctors: dict, path: str):
    head, args = _codec_type(type_name)
    if type_name == "Str":
        if isinstance(value, str):
            return value
    elif type_name == "Int":
        if isinstance(value, int) and not isinstance(value, bool):
            if _INT_MIN <= value <= _INT_MAX:
                return value
            raise _DecodeRefusal(path, "Int", "integer out of range")
    elif type_name == "Float":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif type_name == "Bool":
        if isinstance(value, bool):
            return value
    elif type_name == "Unit":
        if value is None:
            return None
    elif type_name == "Bytes":
        if isinstance(value, str):
            import base64
            import binascii
            try:
                return base64.b64decode(value.encode("ascii"), validate=True)
            except (binascii.Error, UnicodeEncodeError, ValueError):
                raise _DecodeRefusal(path, "Bytes (base64)", "string") from None
        raise _DecodeRefusal(path, "Bytes (base64)", _json_kind(value))
    elif head == "Opt" and args:
        if value is None:
            return None
        if value is _VALIDATE_MISSING:
            raise _DecodeRefusal(path, f"{type_name} (null for None)", "missing")
        try:
            return _decode_at(value, args[0], types, ctors, path)
        except _DecodeRefusal as refusal:
            if refusal.path == path:
                raise _DecodeRefusal(path, f"{type_name} (null for None)",
                                     refusal.found) from None
            raise
    elif head == "List" and args:
        if isinstance(value, list):
            return [_decode_at(item, args[0], types, ctors, f"{path}[{i}]")
                    for i, item in enumerate(value)]
    elif head == "Map" and len(args) == 2:
        if isinstance(value, dict):
            # entries are checked in sorted key order, so the FIRST error is
            # the same on every tier (a JS object lists integer-like keys
            # first); the value keeps the document's order
            decoded = {key: _decode_at(value[key], args[1], types, ctors,
                                       f"{path}.{_json_schema_key(key)}")
                       for key in sorted(value)}
            return {key: decoded[key] for key in value}
    else:
        spec = types.get(type_name) or {}
        if spec.get("kind") == "record":
            if isinstance(value, dict):
                fields = spec.get("fields") or {}
                # an extra member is reported in sorted key order, then the
                # declared members in declared order (the same on every tier)
                for key in sorted(value):
                    item = value[key]
                    if key not in fields:
                        raise _DecodeRefusal(
                            f"{path}.{_json_schema_key(key)}",
                            f"no such member ({type_name} is closed)",
                            _json_kind(item))
                out = {}
                for field, ftype in fields.items():
                    item = value.get(field, _VALIDATE_MISSING)
                    if item is _VALIDATE_MISSING and _codec_type(ftype)[0] != "Opt":
                        raise _DecodeRefusal(f"{path}.{field}", ftype, "missing")
                    out[field] = _decode_at(item, ftype, types, ctors,
                                            f"{path}.{field}")
                return out
        elif spec.get("kind") == "variant":
            expected = _variant_expected(type_name, spec)
            if isinstance(value, dict):
                if "tag" not in value:
                    raise _DecodeRefusal(f"{path}.tag", expected, "missing")
                tag = value["tag"]
                case = next((c for c in spec.get("cases") or []
                             if c.get("name") == tag), None)
                if case is None:
                    raise _DecodeRefusal(
                        f"{path}.tag", expected,
                        "unknown case" if isinstance(tag, str) else _json_kind(tag))
                payload = case.get("payload")
                for key in sorted(value):
                    item = value[key]
                    if key == "tag" or (key == "value" and payload):
                        continue
                    raise _DecodeRefusal(
                        f"{path}.{_json_schema_key(key)}",
                        f"no such member ({type_name}.{tag} is closed)",
                        _json_kind(item))
                ctor = (ctors.get(type_name) or {}).get(tag)
                if payload:
                    if "value" not in value:
                        raise _DecodeRefusal(f"{path}.value", payload, "missing")
                    inner = _decode_at(value["value"], payload, types, ctors,
                                       f"{path}.value")
                    return ctor(inner)
                return ctor()
            raise _DecodeRefusal(path, expected, _json_kind(value))
        if value is _VALIDATE_MISSING:
            raise _DecodeRefusal(path, type_name, "missing")
        raise _DecodeRefusal(path, type_name, _json_kind(value))
    if value is _VALIDATE_MISSING:
        raise _DecodeRefusal(path, type_name, "missing")
    raise _DecodeRefusal(path, type_name, _json_kind(value))


def decode_value(value, type_name: str, types: dict, ctors: dict):
    """`decode T from v`: `Ok(<the revl value>)`, or `Err(<DecodeError>)` with
    the first path that does not fit `type_name`."""
    try:
        return Ok(_decode_at(value, type_name, types or {}, ctors or {}, "$"))
    except _DecodeRefusal as refusal:
        return Err({"path": refusal.path, "expected": refusal.expected,
                    "found": refusal.found})
    except RecursionError:
        return Err({"path": "$", "expected": type_name,
                    "found": "value nested too deeply"})


def _encode_at(value, type_name: str, types: dict, ctors: dict):
    head, args = _codec_type(type_name)
    if type_name in _CODEC_SCALARS:
        if type_name == "Bytes":
            import base64
            return base64.b64encode(bytes(value)).decode("ascii")
        if type_name == "Unit":
            return None
        if type_name == "Float":
            return float(value)
        return value
    if head == "Opt" and args:
        return None if value is None else _encode_at(value, args[0], types, ctors)
    if head == "List" and args:
        return [_encode_at(item, args[0], types, ctors) for item in value]
    if head == "Map" and len(args) == 2:
        return {key: _encode_at(item, args[1], types, ctors)
                for key, item in value.items()}
    spec = types.get(type_name) or {}
    if spec.get("kind") == "record":
        def field_of(name):
            return value[name] if isinstance(value, dict) else getattr(value, name)
        return {field: _encode_at(field_of(field), ftype, types, ctors)
                for field, ftype in (spec.get("fields") or {}).items()}
    if spec.get("kind") == "variant":
        classes = ctors.get(type_name) or {}
        for case in spec.get("cases") or []:
            name = case.get("name")
            cls = classes.get(name)
            if cls is not None and isinstance(value, cls):
                if case.get("payload"):
                    return {"tag": name,
                            "value": _encode_at(value.value, case["payload"],
                                                types, ctors)}
                return {"tag": name}
        raise TypeError(f"encode: a value that is no case of {type_name}")
    raise TypeError(f"encode: no JSON shape for {type_name}")


def encode_value(value, type_name: str, types: dict, ctors: dict):
    """`encode v`: the plain JSON value `decode` of `type_name` accepts, with
    every record member present (`None` as `null`) in declaration order."""
    return _encode_at(value, type_name, types or {}, ctors or {})


# ---------------------------------------------------------------------------
# item 513 slice 2: the provider seam
# (docs/design/542-grammar-constrained-decoding.md, §9)
#
# Slice 1 derived a decoding grammar and bound it in the IR, and nothing read
# it. This is the half that lets a provider receive it, and the half that makes
# an honoured decode a CHECKED claim rather than an assumed one.
#
# Three calls, and the split between them is the whole design:
#
#   `revl_decode_grammar(key)`  - look at the stated constraint. No claim.
#   `revl_constrain(key, dialects)` - take it, in the first dialect the provider
#       names that the crossing can supply. TAKING IT IS THE CLAIM: a provider
#       that calls this is saying "I constrained this decode with exactly this
#       artifact", and the claim is checked when the response settles.
#   `validate_response(..., grammar=...)` - the existing seam, now also deciding
#       whether a claim that was made is true.
#
# A provider that never calls `revl_constrain` claims nothing and is validated
# exactly as it was before, and the crossing records that the grammar was stated
# and not taken, so nothing downstream can read the crossing as constrained. A
# provider that DOES claim and then returns something outside the artifact it
# named gets a NAMED refusal (`GrammarNotHonouredError`) rather than a silent
# downgrade. That is the fail-open direction closed at the only point where a
# claim exists to be false.
# ---------------------------------------------------------------------------

class GrammarNotHonouredError(ResponseValidationError):
    """Item 513 (§9.3): a provider took the crossing's decoding constraint and
    returned a completion outside it.

    A subclass of :class:`ResponseValidationError` on purpose. It is a response
    fault of the same kind and the same retryability -- a re-issued completion may
    well be honoured -- so it rides item 257's existing retry loop and the body
    observes the same terminal typed fault on exhaustion. What the subclass adds
    is a NAME: "the provider said it constrained this decode and it did not" is a
    different operational problem from "the model answered badly", and a
    diagnostic that cannot tell them apart sends the reader to the wrong place.
    """


#: Every validated crossing's stated grammar, keyed `"Service.method"` for a
#: service operation and `"extern:name"` for an extern. Populated once at module
#: import by the emitted document (`register_grammars`), so a provider can find
#: the constraint for the crossing it is about to serve without the compiler
#: having to thread it through a call signature it does not own.
_revl_grammars: "dict[str, dict]" = {}

#: The claim a provider made for the completion currently in flight: the digest
#: of the artifact it took, or None. Fiber-local for the same reason the model-
#: hop registers are: two crossings can be in flight in one process and a claim
#: must not travel between them.
_revl_grammar_claim: "contextvars.ContextVar[Optional[str]]" = \
    contextvars.ContextVar("_revl_grammar_claim", default=None)


def register_grammars(table: dict) -> None:
    """Record the document's stated decoding grammars. Emitted once per module,
    and only when some crossing is `validated`, so a document with no validated
    crossing is byte-identical to one compiled before this slice."""
    _revl_grammars.update(table)


def revl_decode_grammar(key: str):
    """The constraint revl states for crossing ``key``, or None when that
    crossing states none. Reading it is not taking it: a provider that only
    wants to look (to log it, to decide whether it can honour it, to cache a
    compiled grammar under its digest) makes no claim and is verified exactly as
    before."""
    return _revl_grammars.get(key)


def revl_constrain(key: str, dialects=("gbnf",)):
    """Take crossing ``key``'s constraint in the first of ``dialects`` it can
    supply, and CLAIM to honour it. Returns ``(dialect, artifact, digest)``, or
    None when the crossing states no grammar or names no dialect the provider
    asked for.

    ``gbnf`` yields the grammar text; ``json-schema`` yields the schema object of
    the second dialect (§10), derived from the same crossing and carrying its own
    digest. The digest is returned so a provider may cache a compiled artifact
    under it, and it is what the claim is recorded as: naming one dialect while
    having constrained with the other is detectable rather than believed.

    A provider that cannot honour ANY dialect must not call this. Ignoring the
    grammar is a legitimate answer -- constraining a decode is a host concern and
    revl does not require a host to be able to -- and the cost of ignoring it is
    only that the crossing is no better off than it was before this item.
    """
    grammar = _revl_grammars.get(key)
    if not grammar:
        return None
    for dialect in dialects:
        if dialect == "gbnf" and grammar.get("format") == "gbnf":
            _revl_grammar_claim.set(grammar["digest"])
            return ("gbnf", grammar["text"], grammar["digest"])
        if dialect == "json-schema":
            wire = grammar.get("wire_schema")
            if wire:
                _revl_grammar_claim.set(wire["digest"])
                return ("json-schema", wire["schema"], wire["digest"])
    return None


def _take_grammar_claim():
    """Read and clear the in-flight claim. Cleared unconditionally so a claim
    cannot outlive the completion it was made for and be spent on the next one."""
    claim = _revl_grammar_claim.get()
    if claim is not None:
        _revl_grammar_claim.set(None)
    return claim


def grammar_honoured_error(value, schema, path: str = "$"):
    """The part of "this completion is inside the stated grammar" that survives
    into the DECODED value: every member of a closed object is present, and in
    the order the grammar pins. Returns an error string or None.

    Why this and not a grammar recogniser. The provider hands revl a decoded
    value, not the bytes it decoded, so whitespace, number spelling and string
    escaping are already gone and no recogniser can see them. What is NOT gone is
    member order, because Python preserves a JSON object's key order on load --
    and member order is exactly the thing the GBNF derivation pins (§5) and the
    thing item 257's validator is blind to. Closure and member presence are not
    part of the delta: the validator requires every declared member and refuses
    an undeclared one (issue #3196). So the value-observable addition here is
    member ORDER, which makes it the part worth checking separately.

    It is therefore necessary and not sufficient, and §9.5 says so plainly rather
    than letting "the grammar was honoured" read as a proof.
    """
    if not isinstance(schema, dict):
        return None
    if "oneOf" in schema:
        for arm in schema["oneOf"]:
            if _json_schema_error(value, arm, path) is None:
                return grammar_honoured_error(value, arm, path)
        return None                      # no arm matches: the validator's fault
    if schema.get("nullable") and value is None:
        return None
    if "properties" in schema and isinstance(value, dict):
        declared = list(schema["properties"])
        observed = list(value)
        if observed != declared:
            # item 416c / issue #3120: `observed` is the model's own member
            # list, so a member name the program's prompt fed the model can
            # come back here as a key; the path may already carry one from a
            # Map above. Both are scrubbed, exactly like the schema fault.
            rendered = [_json_schema_key(k) for k in observed]
            return (f"{path}: the stated grammar pins the members "
                    f"{declared!r}; the completion has {rendered!r}")
        for name, sub in schema["properties"].items():
            err = grammar_honoured_error(value[name], sub, f"{path}.{name}")
            if err is not None:
                return err
        return None
    extra = schema.get("additionalProperties")
    if isinstance(extra, dict) and isinstance(value, dict):
        for name, item in value.items():
            err = grammar_honoured_error(item, extra,
                                         f"{path}.{_json_schema_key(name)}")
            if err is not None:
                return err
        return None
    items = schema.get("items")
    if isinstance(items, dict) and isinstance(value, list):
        for i, item in enumerate(value):
            err = grammar_honoured_error(item, items, f"{path}[{i}]")
            if err is not None:
                return err
    return None


def _grammar_claim_error(value, schema, grammar):
    """Judge the in-flight claim against what arrived. None when there is nothing
    to judge (no grammar stated, or no provider claim) or when the claim holds."""
    claim = _take_grammar_claim()
    if isinstance(grammar, str):
        # The emitted call site names the crossing's REGISTRY KEY; the grammar
        # itself lives in the module's one registry.
        grammar = _revl_grammars.get(grammar)
    if not grammar or claim is None:
        return None
    digests = {grammar.get("digest")}
    wire = grammar.get("wire_schema") or {}
    digests.add(wire.get("digest"))
    if claim not in digests:
        # The provider constrained with SOMETHING, and not with what this
        # crossing states. That is worse than not constraining at all: the
        # caller would read the crossing as pinned to a type it was not pinned
        # to.
        return (f"the provider claims to have constrained this decode with "
                f"grammar {claim[:12]}..., which is not the grammar this "
                f"crossing states ({(grammar.get('digest') or '')[:12]}...)")
    if claim == wire.get("digest"):
        # The `json-schema` dialect promises schema-validity and nothing more,
        # so it is NOT held to the GBNF member order: JSON Schema does not
        # describe member order, and refusing a provider that honoured exactly
        # what it was handed is the false reject §5 forbids.
        #
        # The claim is judged against the artifact the provider was actually
        # handed: the WIRE schema, not the (nullable-spelled) schema item 257
        # validates against. When this seam landed the wire schema was strictly
        # tighter than the validator's, closing nested records 257 left open, so
        # skipping this check would have been fail-open. Issue #3196 closed the
        # record branch of the derived schema, so at value level the two now
        # agree and this is the named artifact re-checked rather than a stricter
        # residue. It stays because a claim must be checked against the artifact
        # it names even when the two derivations coincide. §10.3.
        return _json_schema_error(value, wire.get("schema") or {}, "$")
    return grammar_honoured_error(value, schema)


def validate_response(value, schema, where: str = "", constructors=None,
                      grammar=None):
    """Item 257 (§4): the validate-on-response seam. Check ``value`` against the
    derived ``schema`` REGARDLESS of what the provider did, and on success
    construct the revl ADT value from the validated tag/value so the tagged wire
    shape never leaks into the matched-over value (§3.2). On failure raise the
    typed :class:`ResponseValidationError` (the malformed value is discarded
    before the body sees it).

    ``constructors`` maps each case tag to its emitted ADT case class. Absent
    (a non-ADT validated return, e.g. a record or a primitive), the validated
    value is returned as-is.

    ``grammar`` (item 513 slice 2) is the constraint this crossing STATES. It
    changes nothing for a provider that ignored it; for one that took it through
    :func:`revl_constrain`, the claim is checked here and a false claim is a
    named :class:`GrammarNotHonouredError`. The schema check runs FIRST either
    way, so a response that is simply malformed is reported as malformed rather
    than as a broken provider contract."""
    err = _json_schema_error(value, schema, "$")
    if err is not None:
        _take_grammar_claim()
        raise ResponseValidationError(
            f"{where}: response failed validation: {err}"
            if where else f"response failed validation: {err}",
            where=where, schema=schema, value=value)
    claim_err = _grammar_claim_error(value, schema, grammar)
    if claim_err is not None:
        raise GrammarNotHonouredError(
            f"{where}: stated decoding grammar not honoured: {claim_err}"
            if where else f"stated decoding grammar not honoured: {claim_err}",
            where=where, schema=schema, value=value)
    if constructors and isinstance(value, dict) and "tag" in value:
        tag = value["tag"]
        ctor = constructors.get(tag)
        if ctor is None:
            raise ResponseValidationError(
                f"{where}: validated response tag {tag!r} names no constructor"
                if where else f"validated response tag {tag!r} names no constructor",
                where=where, schema=schema, value=value)
        payload = value.get("value", _VALIDATE_MISSING)
        return ctor() if payload is _VALIDATE_MISSING else ctor(payload)
    return value


def validate_retry(make_call, budget: int, schema, where: str = "",
                   constructors=None, site: "Optional[str]" = None,
                   grammar=None):
    """Item 257 (Slice 2, §5.2): the read-with-a-cost validation-retry loop.

    Fire ``make_call`` — the model completion call, and ONLY it — and validate its
    response with :func:`validate_response`. On a
    :class:`ResponseValidationError` (the malformed value is discarded before the
    body ever sees it, §5.3) re-issue the completion up to ``budget`` times, then
    surface the fault. Total attempts are ``budget + 1`` (the first plus ``budget``
    retries), a hard ceiling: exhaustion is the SAME terminal typed fault the body
    observes under `retry 0`, never an unbounded loop (§8, attack 4).

    The seam sits at the forward crossing, so a retry re-crosses the one-way model
    boundary again and re-incurs ONLY that crossing (another token charge); no
    downstream `emit` fired on the malformed value and no teardown entry was
    registered from it, so a re-issue doubles nothing the system executes (§5.3).
    This is keyed on ONE fault kind — the validation fault; a `TransientError` or
    any other host error is NOT retried here (a completion is not idempotent, §5.1)
    and propagates immediately.

    `site` (item 121 Slice 2) is the emitter's static identity for THIS
    completion call. Present, a validated response mints the fiber-local
    value-flow token under it (`revl_note_validated_completion`); absent — every
    call site the emitter did not analyse — nothing is minted and `producedSeq`
    honest-degrades to absent."""
    attempt = 0
    started = time.monotonic()
    while True:
        value = None
        try:
            # issue #1462: a provider may itself report that its completion is
            # outside the constraint it claimed (a byte-level grammar check it
            # can run and `validate_response` cannot). That is the same
            # response fault, so it is retried under the same budget.
            # item 250 Slice 3b: a crossing recorded inside `make_call` is this
            # completion's own, which is the scope exact replay answers in.
            in_call = _revl_in_model_call.set(True)
            try:
                value = make_call()
            finally:
                _revl_in_model_call.reset(in_call)
            validated = validate_response(value, schema, where, constructors,
                                          grammar)
        except ResponseValidationError as fault:  # noqa: PERF203 - retry is the point
            _take_grammar_claim()
            if attempt >= budget:
                # the raw return when there was one; a provider-raised fault
                # carries its (redacted) completion instead
                _revl_record_model_call(
                    started, attempt + 1, budget + 1,
                    value if value is not None else fault.value,
                    validated=False)
                raise
            attempt += 1
            continue
        # item 121: a validated model completion. Record the revl-measured
        # bracket, the attempt count against the static N+1 ceiling, and the
        # host-reported usage from the return, bound to the crossing `make_call`
        # just recorded, for the driver to read when it records THAT crossing's
        # `emit` event (§2.1; item 242 for why the binding is by crossing rather
        # than by fiber). Off-path for a non-model retry loop only in that
        # nothing reads the entry there.
        _revl_record_model_call(started, attempt + 1, budget + 1, value)
        # item 121 Slice 2: and mint the value-flow token for this static site,
        # naming the crossing the recorder just made for the winning attempt.
        revl_note_validated_completion(site)
        # item 518: consult the shadow observer for THIS crossing, after the
        # answer has validated. `served` is `None` while the route is a shadow —
        # the observer cannot change the answer — and is the candidate's answer
        # on a route the register holds as promoted, which is the cutover.
        served = _revl_serve_shadow(_revl_recorded_crossing.get(), value)
        return validated if served is None else served


class validate_started:  # noqa: N801: called like the other validate seams
    """The validate seam of a started completion (`let t = start …`, issue
    #3968): the task awaits the response and checks it, as the awaited call
    does in the body. Cancelling before the first tick closes the call's own
    coroutine, which nothing else would."""

    def __init__(self, awaitable, schema, where: str = "",
                 constructors=None, grammar=None) -> None:
        self._awaitable = awaitable
        self._check = (schema, where, constructors, grammar)

    async def _run(self):
        return validate_response(await self._awaitable, *self._check)

    def __await__(self):
        return self._run().__await__()

    def cancel(self) -> None:
        if inspect.iscoroutine(self._awaitable) \
                and inspect.getcoroutinestate(self._awaitable) == inspect.CORO_CREATED:
            self._awaitable.close()


async def validate_retry_async(make_call, budget: int, schema, where: str = "",
                               constructors=None, site: "Optional[str]" = None,
                               grammar=None):
    """Item 257 (Slice 2, §5.2): the async colour of :func:`validate_retry`.

    ``make_call`` returns a FRESH coroutine per attempt (the emitter passes the
    un-awaited completion call as the thunk), so awaiting it re-issues the one-way
    crossing each retry. Identical bound and fault semantics to the sync form: up
    to ``budget + 1`` attempts, only a :class:`ResponseValidationError` is
    retried, and exhaustion surfaces the terminal typed fault."""
    attempt = 0
    started = time.monotonic()
    while True:
        result = None
        try:
            # issue #1462: see `validate_retry`; a provider-reported response
            # fault is retried like one found here
            # item 250 Slice 3b: the same in-call scope as the sync colour; the
            # crossing is recorded while the coroutine runs, so the await is
            # inside it too.
            in_call = _revl_in_model_call.set(True)
            try:
                result = make_call()
                if inspect.isawaitable(result):
                    result = await result
            finally:
                _revl_in_model_call.reset(in_call)
            validated = validate_response(result, schema, where, constructors,
                                          grammar)
        except ResponseValidationError as fault:  # noqa: PERF203 - retry is the point
            _take_grammar_claim()
            if attempt >= budget:
                _revl_record_model_call(
                    started, attempt + 1, budget + 1,
                    result if result is not None else fault.value,
                    validated=False)
                raise
            attempt += 1
            continue
        _revl_record_model_call(started, attempt + 1, budget + 1, result)
        revl_note_validated_completion(site)
        # item 518: the async colour crosses the same seam. The observer is
        # synchronous on both, so one implementation serves both colours, and
        # the served answer — the candidate's on a promoted route, `None` on a
        # shadow — returns from both.
        served = _revl_serve_shadow(_revl_recorded_crossing.get(), result)
        return validated if served is None else served


# ---------------------------------------------------------------------------
# item 121: `revl trace` — the model hop as a first-class span
# (docs/design/121-revl-trace.md). The completion fires at exactly one runtime
# seam, `validate_retry` above, the only scope that sees the attempt count, the
# wall-clock bracket, the static N+1 ceiling, and the host usage metadata in one
# place (§2.1). These helpers assemble the `llm` payload the driver attaches to
# the crossing's `emit` event, bind that payload to the crossing it was measured
# at (item 242), mint the fiber-local value-flow token that gates `producedSeq`,
# and compute the salted, suppressible prompt digest.
# ---------------------------------------------------------------------------

# The origin markers item 256/249 attribute to a value. Spelled here as bare
# literals — matching `revl.taint.SECRET_ORIGIN`/`CONFIDENTIAL_ORIGIN` — so the
# emitted-code runtime stays free of a compiler-package import while the digest
# gate keeps the SAME meaning as the taint checker (§4 attack 1).
_REVL_SECRET_ORIGIN = "secret"
_REVL_CONFIDENTIAL_ORIGIN = "confidential"

# Per-run secret nonce keying the salted prompt digest (§4 attack 4b). Minted
# lazily once per process run and NEVER written to the trace or any span; salting
# defeats the cross-run confirmation oracle while preserving within-run "same
# prompt twice" equality (identical args under one run hash identically).
_revl_digest_nonce: "Optional[bytes]" = None


def revl_digest_nonce() -> bytes:
    """The per-run HMAC key for the prompt digest, minted on first use. Never
    serialised into the trace or a span (§4 attack 4b)."""
    global _revl_digest_nonce
    if _revl_digest_nonce is None:
        _revl_digest_nonce = os.urandom(32)
    return _revl_digest_nonce


def revl_reset_run_trace_state() -> None:
    """Reset the per-run trace state (mint a fresh digest nonce, clear the
    fiber-local model-hop registers: the crossing-keyed observation store, the
    recorded-crossing marker, and the value-flow token).

    Called by the driver at every generation boundary (`run._Driver._emit_module`,
    which is gen 1 for a plain run and gen N+1 for each `--watch` reload), and
    also the test seam. Item 416d: until that call was wired the contract line
    "called at run start" was false, and the state survived for the whole
    process."""
    global _revl_digest_nonce
    _revl_digest_nonce = None
    _revl_model_calls.set(())
    _revl_recorded_crossing.set(None)
    _revl_model_decision_sink.set(None)
    _revl_validated_completions.set(None)
    _revl_last_emission_index.set(None)
    _revl_pending_produced_by.set(None)
    # item 517 Slice 2: the evidence sealer is per-RUN state, so a generation
    # boundary drops it. A `--watch` reload that re-engages gets a fresh one; a
    # reload that does not is a run with no evidence, which reads as exactly
    # that rather than inheriting the previous generation's engagement.
    _revl_model_evidence_sealer.set(None)
    _revl_model_evidence_draft.set(None)
    # item 518: a generation boundary ends the window too. A shadow that
    # survived a `--watch` reload would accumulate one generation's crossings
    # into the next generation's ledger.
    _revl_shadow.set(None)
    _revl_in_shadow.set(False)
    _revl_shadow_faults.set(())


# item 242: the model-hop observations live in THIS fiber, KEYED BY THE CROSSING
# they were measured at — `(component, stepIndex)`, the identity the recorder
# mints for the `emit` step. Entries are `((crossing, observation), ...)`, oldest
# first, where an observation is `(latencySeconds, attempts, attemptCeiling,
# rawReturn)`. Written by `validate_retry` at the seam, read by the driver when
# it records that crossing.
#
# Why keyed and not a single register. The driver walks a step-back's
# `emissionsCrossed` NEWEST FIRST (`replay.Timeline.step_back` iterates
# `reversed(tail)`), so a bare "did this fiber observe a completion" register is
# consumed by whichever crossing the walk reaches first: a model completion
# followed by a later filesystem write got its model/token/cost/latency numbers
# attributed to the write. Fiber-locality alone cannot fix that — it isolates
# concurrent ACTIVATIONS, and both crossings are in one fiber. The crossing key
# isolates completions WITHIN one body, the same finer-than-fiber property the
# `producedSeq` token gets from the activation id: two completions in one body
# are two crossings, so they are two entries, and the walk order stops mattering.
#
# The value is REBUILT on every write, never mutated in place: a child Task
# copies the context by reference, so an in-place mutation would be visible to
# every fiber and would give back exactly the cross-attribution this keying
# exists to prevent.
_revl_model_calls: "contextvars.ContextVar[tuple]" = \
    contextvars.ContextVar("_revl_model_calls", default=())

# The crossing this fiber recorded most recently: `(component, stepIndex)`, or
# None when nothing has been recorded (recording off, or a hand-built timeline).
# Published by `replay.Timeline.record_emission` at RECORD time — which is inside
# `validate_retry`'s `make_call`, so when the seam returns, this names the
# completion's OWN crossing and nothing else's.
_revl_recorded_crossing: "contextvars.ContextVar[Optional[tuple]]" = \
    contextvars.ContextVar("_revl_recorded_crossing", default=None)

# item 250 Slice 3a: the durable sink for the crossing recorded most recently in
# this fiber, or None. The recorder publishes it beside the crossing key when a
# WAL is attached (`replay.Timeline.record_emission`), so the seam below can
# append a `model-decision` record for the completion it just measured WITHOUT
# the runtime holding a WAL handle. Consumed on write, exactly like the keyed
# observation: a later crossing that carried no completion never inherits it.
# None whenever recording is off or no WAL is attached, in which case the
# decision lives only on the trace (item 121) as before.
_revl_model_decision_sink: "contextvars.ContextVar[Optional[Callable]]" = \
    contextvars.ContextVar("_revl_model_decision_sink", default=None)

# ---------------------------------------------------------------------------
# item 517 Slice 2: the model decision as a SIGNED evidence object, sealed at
# the crossing that produced it.
#
# This module is stdlib-only by construction — it ships with the cordis-py
# runtime and imports nothing from `revl` — so it cannot take a MAC and must
# not learn how. A second copy of `revl.model_evidence`'s construction living
# here, beside a signing key, is the item 272 duplication mistake in the worst
# possible place. So the runtime holds a CALLABLE and knows nothing about what
# it does: exactly the shape Slice 3a's WAL sink already uses, and for the same
# reason (the runtime holds no WAL handle either).
#
#   `_revl_model_evidence_sealer`  the run's sealer, or None. Installed by
#                                  `revl_engage_model_evidence`. Its contract is
#                                  `(crossing, draft, outcome) -> (record, None)`
#                                  or `(None, {"link", "reason"})`; it is TOTAL,
#                                  so a malformed declaration is an answer here
#                                  and never an exception the runtime would have
#                                  to classify without the vocabulary to do it.
#   `_revl_model_evidence_draft`   what the PROVIDER declared for the crossing
#                                  it is making: which weights answered, on what
#                                  host profile, how the prompt was bound, what
#                                  the candidates were, under which policy. revl
#                                  cannot see any of that through an opaque host
#                                  body, so it is declared or it is absent, and
#                                  absent is a refusal rather than a guess.
#
# Both are contextvars for the reason every register above is: a child Task
# copies rather than shares, so two live activations never cross-attribute.
# ---------------------------------------------------------------------------

_revl_model_evidence_sealer: "contextvars.ContextVar[Optional[Callable]]" = \
    contextvars.ContextVar("_revl_model_evidence_sealer", default=None)

_revl_model_evidence_draft: "contextvars.ContextVar[Optional[dict]]" = \
    contextvars.ContextVar("_revl_model_evidence_draft", default=None)


class RevlModelEvidenceRefused(RuntimeError):
    """A model crossing could not be sealed while evidence was ENGAGED.

    Raised out of the crossing, which is the whole point: a run that asked for
    every model decision to be accountable and then made one it cannot account
    for must not proceed as though it had. The refusal reaches the WAL FIRST
    (`evidenceRefused` on the crossing's `model-decision` record), so a
    post-mortem reader of the artifact sees which crossing refused and why even
    though the process died here.

    Carries `link` and `reason` verbatim from the sealer, so a caller branches
    on the check that fired rather than on the wording."""

    def __init__(self, link: str, reason: str, crossing=None):
        super().__init__(f"{link}: {reason}")
        self.link = link
        self.reason = reason
        self.crossing = crossing


def revl_engage_model_evidence(sealer: "Optional[Callable]") -> None:
    """Engage (or, with None, disengage) signed model-decision evidence for
    this run.

    OPT-IN, and that is a decision rather than a default. A run that does not
    engage writes precisely the `model-decision` record item 250 Slice 3a
    writes, byte for byte, and an offline reader reports "not sealed" instead
    of inferring anything — the same absent-by-default discipline the rest of
    the WAL keeps. A run that DOES engage has said every model crossing must be
    accountable, and from here a crossing that cannot be sealed stops the run
    (`RevlModelEvidenceRefused`) rather than degrading quietly to the unsigned
    record. Those are the only two behaviours; there is no third one where a
    crossing is silently unsealed on an engaged run.

    `sealer` is `revl.model_evidence.CrossingSealer` in this tree. It is passed
    as a bare callable so this module stays stdlib-only and holds no key."""
    _revl_model_evidence_sealer.set(sealer)


def revl_model_evidence_engaged() -> bool:
    """Whether this fiber's run has a sealer installed."""
    return _revl_model_evidence_sealer.get() is not None


def revl_declare_model_decision(**members) -> None:
    """The PROVIDER's declaration for the crossing it is about to make.

    Called from inside the host body that performs the completion, which is the
    only place that knows what this names: which weights answered
    (`model_digest`, with `model_digest_basis` saying whether that digest was
    checked against the loaded bytes or only declared), on what host profile
    (`placement_digest`, item 538's own digest, opaque to revl), how the prompt
    was bound (`prompt_binding`) and from which template
    (`template_digest`, or `template_absence_reason`), what the input carried
    (`origins`), what the candidates were and which was taken (`candidates`,
    `chosen`), how it was asked (`sampling`), under which rule
    (`policy_digest`), how far down the ladder and why (`fallback_depth`,
    `fallback_reason`), where it ran (`role`, `residence`), and how much of the
    model's reasoning span the host returned (`reasoning`: its `visibility`, a
    `tokens` count tagged `host-reported`, and a `digest` of returned reasoning
    text only when the origins permit one).

    `reasoning` is REQUIRED by envelope 3.0. A host that reported no span says
    `none-reported` rather than omitting the member, because an omitted member
    reads exactly like a run that had nothing to hide. The text itself is never
    declared; only its digest, and only over a non-disclosing input.

    It may NOT name `component`, `step_index` or `outcome`: the crossing is the
    one the recorder just made and the outcome is the one the validation seam
    measured, so a provider able to set them could seal a record about a
    crossing that never happened, or call an exhausted budget a validated
    answer. The sealer refuses a declaration that restates any of the three.

    CONSUMED by the crossing that follows, exactly like the keyed observation
    and the `producedBy` marker above: a later crossing never inherits an
    earlier provider's declaration. Declaring on a run with no sealer engaged
    is harmless and does nothing."""
    _revl_model_evidence_draft.set(dict(members))

# ---------------------------------------------------------------------------
# Slice 2: the value-flow token that gates `producedSeq` (§2.2, the NEW
# CRITICAL), and the identity bridge it rides on.
#
# The token can hold neither a trace seq nor an activation id, because neither
# exists on this side of the boundary: `_Driver._seq` is private to `run.py` and
# the activation id is synthesised at step-back time. The one identity that
# ALREADY crosses is `replay.Step.index` — assigned by the recorder during
# forward execution and handed to the driver at step-back as `entry["index"]`.
# So the token holds the completion emission's STEP INDEX, and the driver maps
# step index -> trace seq as it records the crossings (`run._Driver._replay`).
#
# Three fiber-local registers make that work:
#
#   `_revl_last_emission_index`   the recorder publishes each crossing's step
#                                 index here as it records it, so the seam can
#                                 name the completion crossing it just made;
#   `_revl_validated_completions` site id -> the step index of the completion
#                                 that STATIC site last validated in this fiber.
#                                 Keyed by SITE, not "last completion": with two
#                                 completions live in one body, "last" would
#                                 attribute the wrong one;
#   `_revl_pending_produced_by`   the marker `revl_produced_emit` sets around a
#                                 downstream crossing the EMITTER proved reads
#                                 the completion's binding; the recorder consumes
#                                 it and stamps `detail["producedBy"]`.
#
# All three are contextvars, so a child Task copies rather than shares them and
# two live activations of one component never cross-attribute. The activation
# check itself is the driver's: a `producedBy` naming a crossing outside the
# activation being recorded resolves to nothing and the edge is OMITTED.
# ---------------------------------------------------------------------------

_revl_last_emission_index: "contextvars.ContextVar[Optional[int]]" = \
    contextvars.ContextVar("_revl_last_emission_index", default=None)

_revl_validated_completions: "contextvars.ContextVar[Optional[dict]]" = \
    contextvars.ContextVar("_revl_validated_completions", default=None)

_revl_pending_produced_by: "contextvars.ContextVar[Optional[int]]" = \
    contextvars.ContextVar("_revl_pending_produced_by", default=None)


def revl_note_emission_index(component: "Optional[str]", index: "Optional[int]",
                             sink: "Optional[Callable]" = None) -> None:
    """Item 242: publish the crossing being recorded RIGHT NOW in this fiber.

    Called by `replay.Timeline.record_emission` as it mints the `emit` step, so
    the completion seam below can bind its observation to the crossing that
    carried it instead of leaving the driver to infer one at read time. Pure
    bookkeeping: it records nothing, redacts nothing, and a timeline built
    without a runtime (a hand-written test) simply never calls it.

    Item 121 Slice 2 rides the same publication: the value-flow token holds the
    completion crossing's STEP INDEX, so the bare index is published alongside
    the `(component, index)` crossing key for `revl_note_validated_completion`
    to name the crossing the recorder just made.

    Item 250 Slice 3a rides it too: `sink`, when the recorder has a WAL
    attached, is the callable that appends THIS crossing's `model-decision`
    record (`sink(llm, outcome, evidence=None, evidence_refused=None)`; item
    517 Slice 2 added the two keyword members, both absent by default so a run
    that seals nothing writes the Slice-3a record unchanged). It is published
    beside the key rather than
    looked up later because the seam that writes it runs after `make_call`
    returns, in the same fiber, with no WAL handle of its own. Absent (the
    default) means no durable sink: the decision stays trace-only."""
    _revl_recorded_crossing.set((component, index))
    _revl_last_emission_index.set(index)
    _revl_model_decision_sink.set(sink)


def revl_recorded_crossing() -> "Optional[tuple]":
    """The crossing this fiber recorded most recently, or None."""
    return _revl_recorded_crossing.get()


# ---------------------------------------------------------------------------
# item 518 (issue #1192): the shadow seam.
#
# A shadow serves a declared fraction of a model action to a SUCCESSOR role
# while the incumbent's answer stays the one handed back to the body. The
# scheduling, the selection, the stamping and the accounting are
# `revl.shadow_routing`'s and none of them are here: this module is everything
# an emitted component imports and it may not grow a dependency on the
# compiler package. What is here is the seam itself, one hook consulted at the
# completion crossing, whose return value IS the answer the body receives.
#
# Three properties the placement below is chosen for, each measured in
# `tests/test_shadow_runtime_518.py` and `tests/test_shadow_cutover_1192.py`
# rather than asserted here:
#
#   * The hook cannot change the answer while the route is a shadow. It is
#     called after the response has validated, and on a route the register does
#     not hold as promoted it returns `None` for every crossing, so
#     `validate_retry` returns the object `validate_response` produced whatever
#     the observer does. A route the register DOES hold as promoted is not a
#     shadow: it is the cutover a landed promotion bought, the hook returns the
#     successor's validated answer for it, and `validate_retry` serves that
#     instead. The distinction is the register's `live` flag and not this
#     seam's: the seam obeys, which is what makes the promotion revertible
#     (revert clears `live` and the next crossing is the incumbent's again).
#   * It fires once per crossing, on the attempt that validated, and it is
#     handed the crossing the recorder minted for that attempt. An exhausted
#     budget raises before it and is NOT shadowed: with no incumbent answer
#     there is nothing to compare a successor's against.
#   * A fault in the observer stops the SHADOW and never the incumbent. The
#     exception is caught, the hook is detached, and the fault is kept for the
#     operator to read (`revl_shadow_faults`), because a shadow that failed
#     silently would leave a window that looks short rather than broken. A
#     faulted hook returns `None`, so a fault can only ever leave the
#     incumbent's answer in place.
# ---------------------------------------------------------------------------

#: The observer, or None. Absent is the default and every path below is then a
#: no-op, which is what makes this seam additive: an emitted program that
#: never attaches one behaves exactly as it did before.
_revl_shadow: "contextvars.ContextVar[Optional[Callable]]" = \
    contextvars.ContextVar("_revl_shadow", default=None)

#: Re-entrancy. The successor's own completion crosses this same seam, so
#: without this register the observer would observe itself, unboundedly. Set
#: for the duration of the hook and RESTORED rather than cleared, so a nested
#: seam cannot re-arm the shadow from inside it.
_revl_in_shadow: "contextvars.ContextVar[bool]" = \
    contextvars.ContextVar("_revl_in_shadow", default=False)

#: `(crossing, repr(exception))` per swallowed observer fault, oldest first.
_revl_shadow_faults: "contextvars.ContextVar[tuple]" = \
    contextvars.ContextVar("_revl_shadow_faults", default=())


def revl_attach_shadow(observe: Callable) -> None:
    """Wire this fiber's model completion seam to a shadow observer.

    ``observe(crossing, value)`` is called with the ``(component, stepIndex)``
    crossing the recorder just minted and the RAW host return of the
    completion that validated, which is the value `revl_host_usage` reads and
    not the constructed response the body receives. Whether that crossing is
    served in shadow, whether the successor is consulted at all, and what is
    recorded are the observer's decisions: this seam decides nothing and reads
    no share, so the declared fraction lives in exactly one place.

    What the observer RETURNS is the answer the body receives: `None` leaves
    the incumbent's validated response in place, and anything else is served
    instead of it. That is the whole of the cutover — a promotion that lands
    is only a change of answer because the observer starts returning the
    successor's — and it is the observer's `live` route, not this seam, that
    decides which it returns.

    Attaching resets the fault list, because a fresh window's faults are its
    own."""
    _revl_shadow.set(observe)
    _revl_shadow_faults.set(())


def revl_detach_shadow() -> None:
    """Stop shadowing this fiber. Faults recorded so far are kept, so a caller
    that detaches on a fault can still read what the fault was."""
    _revl_shadow.set(None)


def revl_shadow_attached() -> bool:
    """Whether an observer is wired in this fiber."""
    return _revl_shadow.get() is not None


def revl_shadow_faults() -> tuple:
    """Every observer fault this seam swallowed, oldest first.

    Non-empty means the window is INCOMPLETE: the incumbent answered and the
    shadow did not, so a caller that reads a ledger without reading this reads
    a short window as a clean one."""
    return _revl_shadow_faults.get()


def _revl_serve_shadow(crossing, value):
    """Consult this fiber's shadow observer for one completion crossing.

    Returns the answer to serve, or `None` when the incumbent's validated
    answer stands. Every early return is `None`: no observer, a re-entrant
    crossing (the successor's own completion), a crossing with no key, and a
    faulted observer all leave the incumbent's answer in place, so no path
    through this function can lose a validated response.

    `value` is the raw host return the recorder was handed for this attempt.
    The observer may answer with a value; on a route the register holds as
    promoted that value is the one the body receives, and on a shadow the
    observer answers `None` and this returns `None` too."""
    observe = _revl_shadow.get()
    if observe is None or _revl_in_shadow.get():
        return None
    if not isinstance(crossing, tuple) or len(crossing) != 2 \
            or crossing[0] is None:
        # Recording is off, or the timeline was hand-built: there is no
        # crossing to key an observation on, and a shadow keyed on None would
        # accumulate every completion in the process under one key.
        return None
    token = _revl_in_shadow.set(True)
    try:
        return observe(crossing, value)
    except Exception as error:  # noqa: BLE001 - a shadow may not break the run
        _revl_shadow.set(None)
        _revl_shadow_faults.set((*_revl_shadow_faults.get(),
                                 (crossing, repr(error))))
        return None
    finally:
        _revl_in_shadow.reset(token)


# ---------------------------------------------------------------------------
# item 250 Slice 3b, the live half: exact replay serves a recorded answer.
#
# `revl.replay_branch` re-runs a recorded branch with every model crossing
# answered from its `model-decision` record instead of the model. The answer
# source is a CALLABLE for the same reason the WAL sink and the evidence sealer
# are: this module is stdlib-only, holds no WAL and verifies no seal. The
# source takes the `(component, stepIndex)` crossing and returns the recorded
# raw host return, or raises its own named refusal when the record holds no
# answer for that crossing. It never falls through to a live model call.
#
# Only a crossing recorded INSIDE `validate_retry`'s `make_call` is a model
# crossing (the rule Slice 3a writes its record by), so the recorder asks
# `revl_replay_serve` right after it records a crossing and this answers only
# while `_revl_in_model_call` is set. Every other crossing runs as recorded.
# ---------------------------------------------------------------------------

#: The engaged answer source, or None. Absent is the default and then
#: `revl_replay_serve` answers None for every crossing, so a run that never
#: engages one behaves exactly as before.
_revl_replay_answers: "contextvars.ContextVar[Optional[Callable]]" = \
    contextvars.ContextVar("_revl_replay_answers", default=None)

#: True while `validate_retry` is inside `make_call`, the scope in which a
#: recorded crossing is the model completion's own.
_revl_in_model_call: "contextvars.ContextVar[bool]" = \
    contextvars.ContextVar("_revl_in_model_call", default=False)


def revl_engage_replay_answers(source: "Optional[Callable]") -> None:
    """Engage (or, with None, disengage) exact replay for this fiber.

    `source(crossing)` returns the recorded raw host return for one model
    crossing, or raises. It is `revl.replay_branch.AnswerBook` in this tree."""
    _revl_replay_answers.set(source)


def revl_replay_answers_engaged() -> bool:
    """Whether this fiber serves model crossings from a record."""
    return _revl_replay_answers.get() is not None


def revl_replay_serve(component, index) -> "Optional[tuple]":
    """The recorded answer for the crossing the recorder just made, as
    `(answer,)`, or None when the crossing runs live.

    None when no source is engaged or the crossing is not a model completion's
    (recorded outside `make_call`). Otherwise the source answers or raises:
    a model crossing under exact replay is never handed to the host."""
    source = _revl_replay_answers.get()
    if source is None or not _revl_in_model_call.get():
        return None
    return (source((component, index)),)


def _revl_record_model_call(started: float, attempts: int, attempt_ceiling: int,
                            raw_return, validated: bool = True) -> None:
    """Stash this fiber's model-completion observation, KEYED BY THE CROSSING it
    was measured at, for the driver to read when it records that crossing's
    `emit` event. `latencySeconds` is the revl-measured BRACKET (§2.2): honest
    about what revl timed, silent about what the host `@py` body did inside it.

    Item 250 Slice 3a: the same observation is then written DURABLY through the
    fiber's model-decision sink when the recorder published one
    (`_revl_write_model_decision`); `validated` names the outcome on that
    record, and defaults to True for the seam's own unit tests.

    The key is `revl_recorded_crossing()` — the crossing `make_call` just
    recorded, which under a validation retry is the LAST attempt, the one whose
    return validated and is being measured here. A completion with no recorded
    crossing (recording off) keys on None and is never matched by a keyed take,
    which is right: with nothing recorded there is no crossing to attribute it
    to (item 242)."""
    latency = max(0.0, time.monotonic() - started)
    crossing = _revl_recorded_crossing.get()
    obs = (latency, attempts, attempt_ceiling, raw_return)
    entries = tuple(e for e in _revl_model_calls.get() if e[0] != crossing)
    _revl_model_calls.set((*entries, (crossing, obs)))
    _revl_write_model_decision(obs, validated)


class RevlUsageRefused(RuntimeError):
    """A host reported a usage field that is not a number.

    `tokensIn`, `tokensOut` and `cost.amount` are numbers the trace hop and the
    WAL model-decision record carry as numbers, and a reader will compare and
    sum them. A host that answered with text could put a registered
    `Secret[T]` value, or any other string, into a field that reads as a count;
    the refusal names the field and the type it saw and never echoes the value,
    so refusing cannot re-leak what it refused."""

    def __init__(self, field: str, value: Any) -> None:
        super().__init__(f"host-reported {field} is not a number "
                         f"(received {type(value).__name__})")
        self.field = field


def _revl_usage_number(value, field: str):
    """One host-reported usage field as a number, or None when it is absent.

    Issue #2527: strict on TYPE, deliberately. A JSON string is not a number
    even when it spells one, and coercing it would put a host-chosen digit
    string (a numeric secret included) into a field a reader trusts as a
    count. The refusal is the honest answer, and it names the field."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RevlUsageRefused(field, value)
    return value


def revl_host_usage(raw) -> tuple:
    """The HOST-REPORTED model/tokens/cost, best-effort read off a model
    completion's return value (item 121 §2.1). Byte-identical in behaviour to
    `revl.run._host_usage`, the driver's copy the trace uses, for every value
    they both accept; item 250 Slice 3a needs the same read at the crossing, on
    this side of the boundary, so the WAL record and the trace hop agree on
    what the host said. Pinned together by the Slice 3a tests.

    Issue #2527: this copy additionally COERCES the three numeric leaves
    (`tokensIn`, `tokensOut`, `cost.amount`) and refuses a value that is not a
    number by field name (`RevlUsageRefused`). This is the WAL's choke point:
    the model-decision record is durable evidence, so a host that answers with
    text instead of a count writes no record rather than a record whose
    numeric field is a string.

    Recognized ONLY when the return is a mapping carrying the conventional keys
    (top-level, or a nested ``usage`` object for the token counts); anything
    else honest-degrades to ``None`` for every field. Returns
    ``(model, tokens_in, tokens_out, cost)``."""
    if not isinstance(raw, dict):
        return None, None, None, None
    usage = raw.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    tokens_in = _revl_usage_number(
        raw.get("tokensIn", usage.get("tokensIn")), "tokensIn")
    tokens_out = _revl_usage_number(
        raw.get("tokensOut", usage.get("tokensOut")), "tokensOut")
    cost = raw.get("cost")
    cost = cost if isinstance(cost, dict) else None
    if cost is not None and "amount" in cost:
        cost = {**cost,
                "amount": _revl_usage_number(cost.get("amount"), "cost.amount")}
    return raw.get("model"), tokens_in, tokens_out, cost


def _revl_write_model_decision(obs: tuple, validated: bool) -> None:
    """Item 250 Slice 3a: make the completion the seam just measured DURABLE.

    Consumes this fiber's model-decision sink (published by the recorder beside
    the crossing key, see `revl_note_emission_index`) and hands it the SAME
    `llm` payload the trace hop carries (`revl_model_hop`), assembled from the
    revl-owned bracket and attempt count plus the host-reported usage. With no
    sink (recording off, no WAL attached, a hand-built timeline) this is a
    no-op and the decision lives only on the trace, exactly as before.

    Two trace fields are deliberately ABSENT here, stated rather than faked:
    `promptDigest` needs the compile-side taint certificate only the driver
    holds (item 444), and a digest written without that gate would be the
    CRITICAL item 121 §4 closes; `producedSeq` is a trace seq that does not
    exist on the WAL. Neither the prompt nor the response text is ever written.
    `outcome` says whether the response VALIDATED or the retry budget was
    EXHAUSTED (item 257): the crossing happened and cost tokens either way, so
    the record is written either way.

    Item 517 Slice 2 rides the same call. With a sealer engaged
    (`revl_engage_model_evidence`) the provider's declaration for this crossing
    is sealed into an evidence object and handed to the sink beside the `llm`
    payload, so one WAL record carries both the observation and the signed
    account of it and `revl.wal.model_decisions` indexes them together. Three
    outcomes, and no fourth:

    * **no sealer** — unchanged, byte for byte. The decision is recorded and
      not sealed, and an offline reader says exactly that.
    * **sealed** — the record carries `evidence`.
    * **engaged and unsealable** — the record carries `evidenceRefused` (the
      link and the reason), and `RevlModelEvidenceRefused` is then raised out
      of the crossing. The run does not continue as though the decision had
      been accounted for. The write happens BEFORE the raise, so the artifact
      states the refusal even though the process stops here."""
    sink = _revl_model_decision_sink.get()
    sealer = _revl_model_evidence_sealer.get()
    crossing = _revl_recorded_crossing.get()
    draft = _revl_model_evidence_draft.get()
    # The declaration is consumed whatever happens next, so a crossing that
    # carried no completion, or one on a run with no sealer, can never inherit
    # an earlier provider's declaration and seal it as its own.
    _revl_model_evidence_draft.set(None)
    if sink is None:
        if sealer is not None:
            # Engaged, and nowhere durable to put the record. This is the
            # fail-closed case that looks most like a no-op and is not one: the
            # run asked for every model decision to be accountable, and an
            # evidence object that is never written is not evidence.
            raise RevlModelEvidenceRefused(
                "incomplete",
                "model-decision evidence is engaged for this run and this "
                "crossing has no durable sink (no WAL is attached, or it was "
                "closed), so the sealed record would exist nowhere. An "
                "unwritten evidence object is not evidence",
                crossing)
        return
    _revl_model_decision_sink.set(None)
    latency, attempts, ceiling, raw = obs
    model, tokens_in, tokens_out, cost = revl_host_usage(raw)
    llm = revl_model_hop(
        model=model, tokens_in=tokens_in, tokens_out=tokens_out, cost=cost,
        latency_seconds=latency, attempts=attempts, attempt_ceiling=ceiling,
        verified_by=[])
    outcome = "validated" if validated else "exhausted"
    if sealer is None:
        sink(llm, outcome)
        return
    record, refusal = sealer(crossing, draft, outcome)
    # Write FIRST, raise second. The artifact is the thing a post-mortem reader
    # is handed, and it must say which crossing refused and why even when the
    # process stops here — otherwise a refused crossing is indistinguishable
    # from a run that never engaged evidence at all.
    sink(llm, outcome, evidence=record, evidence_refused=refusal)
    if refusal is not None:
        raise RevlModelEvidenceRefused(refusal.get("link", "incomplete"),
                                       refusal.get("reason", ""), crossing)


_REVL_ANY_CROSSING = object()


def revl_take_model_call(crossing=_REVL_ANY_CROSSING) -> "Optional[tuple]":
    """Consume and return a model-call observation from this fiber, or None.

    With a `crossing` — `(component, stepIndex)`, what the driver holds while
    recording one `emissionsCrossed` entry — this returns the observation
    measured AT THAT CROSSING and no other, so the newest-first walk order
    cannot hand a completion's numbers to a later non-model crossing (item 242).
    A crossing that carried no completion gets None and its record stays
    byte-identical to a pre-121 v2 emit.

    Called with no argument it consumes the most recent observation whatever its
    crossing — the pre-242 unkeyed behaviour, kept for the seam's own unit tests
    and for a caller that holds no crossing identity. Consuming always clears the
    entry, so a later emit cannot inherit a stale bracket either way."""
    entries = _revl_model_calls.get()
    if not entries:
        return None
    if crossing is _REVL_ANY_CROSSING:
        keep, (_, obs) = entries[:-1], entries[-1]
    else:
        hit = next((i for i, e in enumerate(entries) if e[0] == crossing), None)
        if hit is None:
            return None
        keep = entries[:hit] + entries[hit + 1:]
        obs = entries[hit][1]
    _revl_model_calls.set(keep)
    return obs


def revl_note_validated_completion(site: "Optional[str]",
                                   step_index: "Optional[int]" = None) -> None:
    """Mint the fiber-local value-flow token for completion `site`: the STEP
    INDEX of the model completion that site just validated in this fiber.

    `site` is the emitter's static identity for one `validated ... retry`
    completion call; keying on it (rather than on "the last completion in this
    fiber") is what keeps two completions in one body from cross-attributing.
    `step_index` defaults to the crossing the recorder last published; `None`
    (recording off, so no step index exists) CLEARS the site's token rather than
    minting a bogus one — honest-degrade, §2.2."""
    if site is None:
        return
    if step_index is None:
        step_index = _revl_last_emission_index.get()
    register = dict(_revl_validated_completions.get() or {})
    if step_index is None:
        register.pop(site, None)
    else:
        register[site] = step_index
    _revl_validated_completions.set(register)


def revl_produced_by(site: "Optional[str]") -> "Optional[int]":
    """The step index of the completion that `site` last validated in this
    fiber, or None (no token: recording off, a `Str`-returning non-validated
    completion, or a sibling fiber's token that this context never inherited)."""
    if site is None:
        return None
    return (_revl_validated_completions.get() or {}).get(site)


def revl_produced_emit(site: "Optional[str]", fn, *args, **kwargs):
    """Fire one boundary crossing whose ARGUMENTS the emitter proved read the
    binding produced by validated-completion `site` (§2.2, the static
    value-flow fact only the emitter can see).

    `fn` and `args` are already evaluated by the time this is called, so a
    crossing nested inside the arguments records BEFORE the marker is set and
    cannot consume it. The marker is fiber-local, consumed by the recorder at
    `record_emission`, and cleared here either way: with no token for `site`
    (recording off, or that site has not validated in this fiber) nothing is
    marked and the crossing is byte-identical to an unmarked one."""
    _revl_transparent_frame = True   # the recorder skips this frame for the site
    token = revl_produced_by(site)
    if token is None:
        return fn(*args, **kwargs)
    restore = _revl_pending_produced_by.set(token)
    try:
        return fn(*args, **kwargs)
    finally:
        _revl_pending_produced_by.reset(restore)


def revl_take_produced_by() -> "Optional[int]":
    """Consume this fiber's pending `producedBy` marker (or None). Consuming
    clears it, so exactly ONE crossing is stamped per marked call."""
    token = _revl_pending_produced_by.get()
    if token is not None:
        _revl_pending_produced_by.set(None)
    return token


#: The three ceiling parameter names, canonical after `cap_order` (`requests`
#: resolves to `calls`, `bytes` to `size`; `time` is already in ms). A symbolic
#: ceiling is refused by `cap_order`, so every one that reaches here is an int.
_CEILING_NAMES = ("calls", "size", "time")


def _split_cap_params(spelling: str) -> list:
    """The `name=value` parts inside a canonical capability spelling's
    parentheses, split on top-level commas only (a quoted value may contain a
    comma). Lexical, like the stored spelling itself; a spelling without
    parentheses has no parts."""
    start = spelling.find("(")
    if start < 0 or not spelling.endswith(")"):
        return []
    body = spelling[start + 1:-1]
    parts, buf, quote, escape = [], [], None, False
    for ch in body:
        if escape:
            buf.append(ch)
            escape = False
        elif ch == "\\":
            buf.append(ch)
            escape = True
        elif quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            buf.append(ch)
            quote = ch
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _declared_ceilings(capabilities) -> tuple:
    """The `(token, {kind: limit})` budget declarations a set of canonical
    capability spellings carries, for the crossing meter (issue #2688).

    The runtime receives the emitted module's declaration spellings verbatim, so
    it reads the already-canonical parameters lexically: only integer values on
    the three ceiling names take part, and a spelling with none is omitted. The
    token rides through to the fault and the trace, so both name the declaration
    a reviewer sees in the audit. A budget-free extern yields ()."""
    out = {}
    for spelling in capabilities or ():
        if not isinstance(spelling, str):
            continue
        limits = {}
        for part in _split_cap_params(spelling):
            name, sep, value = part.partition("=")
            name = name.strip()
            if sep and name in _CEILING_NAMES \
                    and value.strip().lstrip("-").isdigit():
                limits[name] = int(value.strip())
        if limits:
            out[spelling] = limits
    return tuple(out.items())


class CeilingExceeded(RuntimeError):
    """A declared emission ceiling was crossed while the program ran.

    The statement a declared budget makes is a run-time one: `calls` can be
    proved statically only for a body the cardinality analysis can count, and
    the `*/host-extern case` is exactly the one it cannot (`bytes` and `time`
    have no static analogue at all). This fault is the runtime answer: one
    named type for all three ceiling kinds and every tier, carrying the
    capability spelling, the kind, the declared limit and the observed count,
    so a caller can tell which budget refused what (issue #2688)."""

    def __init__(self, capability: str, kind: str, limit: int, observed: int,
                 component: "Optional[str]" = None) -> None:
        self.capability = capability
        self.kind = kind
        self.limit = limit
        self.observed = observed
        self.component = component
        where = f" in component {component!r}" if component else ""
        # issue #2845: the refusal carries the repair beside the diagnosis.
        # The minimal edit is the declaration's: raise this one limit to the
        # observed spend, or spend less per activation (one activation is the
        # unit a ceiling bounds, docs/design/260 §3).
        unit = {"calls": "crossings", "size": "payload bytes",
                "time": "milliseconds"}.get(kind, kind)
        self.repair = {
            "target": f"the `{kind}` ceiling of `{capability}`"
                      + (f" in component `{component}`" if component else ""),
            "edit": (f"raise the declared `{kind}` ceiling on `{capability}` "
                     f"from {limit} to at least {observed}, or make one "
                     f"activation spend at most {limit} {unit} on it"),
            "reason": (f"a declared {kind} ceiling bounds what one activation "
                       f"may spend on a capability, and this one would have "
                       f"spent {observed} against {limit}"),
        }
        super().__init__(
            f"declared {kind} ceiling {limit} on `{capability}` exceeded: "
            f"observed {observed}{where}")


class CeilingUnmetered(RuntimeError):
    """A budgeted crossing reached the runtime with no activation frame.

    The meter is per activation: an emitted component always installs a Frame,
    so this is a path that is not an activation at all. Refusing is the
    fail-closed choice: a declared ceiling that cannot be counted must not be
    treated as unbounded (issue #2688)."""

    def __init__(self, capability: str) -> None:
        self.capability = capability
        # issue #2845: no minimal edit is known (the path is not an activation
        # at all), so the refusal says so rather than omitting `repair`.
        self.repair = {
            "target": f"the crossing of `{capability}` outside an activation",
            "known": False,
            "reason": ("a declared ceiling is metered per activation, and "
                       "this crossing has no activation frame to count it"),
        }
        super().__init__(
            f"declared ceiling on `{capability}` was reached outside an "
            f"activation, so it cannot be metered")


class CeilingCapsMissing(RuntimeError):
    """A declared-ceiling crossing reached the seam with no capability spelling.

    The emitter tags a budgeted extern (and any local function that reaches
    one) with `_revl_declared_caps`, so the runtime can tell "this callee
    declares a ceiling" from "this callee declares none". If the declaration
    exists but the emitted call carries no `caps=`, the crossing would meter
    nothing and silently run unmetered: the exact bypass #2688 is fixing. The
    runtime refuses by name instead: a missing spelling is a wiring defect,
    never a license to fire (issue #2688)."""

    def __init__(self, capabilities: "tuple") -> None:
        self.capabilities = tuple(capabilities)
        named = ", ".join(f"`{spelling}`" for spelling in self.capabilities)
        # issue #2845: the refusal carries the repair beside the diagnosis. A
        # missing spelling is an emitter wiring defect, so the repair is a
        # re-emit with the current emitter rather than an edit to the source.
        self.repair = {
            "target": f"the emitted crossing of a callee declaring {named}",
            "command": ("re-emit the program with this checkout's emitter "
                        "(`revl build` or `revl_load` again) so the crossing "
                        "passes its declared capability spellings"),
            "reason": ("a callee that declares a ceiling must reach the "
                       "runtime seam with its capability spellings, or the "
                       "crossing would run unmetered"),
        }
        super().__init__(
            f"declared ceiling(s) {named} reached the runtime seam with no "
            f"capability spellings; refusing to fire an unmetered crossing")


def _ceiling_now() -> float:
    """The clock a declared `time` ceiling is measured against: the monotonic
    clock, never wall-clock (a clock adjustment must not move a deadline). Kept
    a module function so a test can substitute a controlled clock."""
    return time.monotonic()


def _extern_outcome(ctx, step, outcome: str, error, frame, ceilings: tuple) -> None:
    """Journal one extern crossing outcome, with the observed counts (issue
    #2688).

    The recorder hook (`_revl_record_extern_outcome`) writes the durable WAL
    record; the observed counts are the runtime half of the audit JSON, so the
    document names what the activation actually spent, not only the static
    ceiling spelling. A context that does not record (the real cordis one)
    makes this a no-op, exactly as before. `observed` is None for an unmetered
    crossing, keeping its record byte-identical."""
    callback = getattr(ctx, "_revl_record_extern_outcome", None)
    if not callable(callback):
        return
    observed = (frame._ceiling_observations(ceilings)
                if frame is not None else None)
    callback(step, outcome, error, observed)


class _MeteredEmission:
    """What a crossing that also registered a compensation returns.

    The emitted body yields `.compensation` onto the activation's disposer stack
    and ignores `.value` (an `emit` step never binds its result). A crossing with
    no compensation returns the host value unchanged, so every pre-#2688 shape is
    untouched."""

    __slots__ = ("value", "compensation")

    def __init__(self, value: Any, compensation: "_Compensation") -> None:
        self.value = value
        self.compensation = compensation


def _compensate_fired(compensation: "Optional[_Compensation]") -> None:
    """Owe the compensation of a crossing that FIRED and was then refused
    (issue #2688).

    The entry is registered at the seam when the host body returns, before the
    outcome (completion or a `time` refusal) is decided, but the emitted body
    yields it only on a successful return; the refusal raising out of the seam
    skips that line, so nothing would ever enqueue it for Phase 2. Enqueue it
    here instead. The frame's Phase-2 hook runs it after every Phase-1 inverse:
    `install`'s synchronous except for a sync body, and `begin` for an async
    one, whose unwind goes through cordis's asynchronous dispose path. Neither
    a crossing refused BEFORE it fired nor a host body that RAISED reaches this
    call with an entry: registration happens after the body returns, so nothing
    is owed when the crossing was never confirmed (item 247's rule,
    `declared_crossing`)."""
    if compensation is None:
        return
    compensation.frame._pending_compensations.append(compensation)


def extern_emit(ctx, name: "str", fn, args: "tuple", caps: "tuple" = (),
                compensate=None):
    """Fire a DIRECT host-extern emission (`emit announce(msg)`, a kind-3/4
    crossing) through the recording seam on `ctx` (item 414).

    `caps` is the extern's declared capability spellings, passed verbatim by the
    emitter only when one of them can carry a budget. `_declared_ceilings`
    turns them into `((token, {kind: limit}), ...)`; an extern that declares
    none keeps the pre-#2688 shape exactly. A declared one is metered by the
    activation frame BEFORE the record and the host body: the crossing is
    refused with :class:`CeilingExceeded` when it would take the observed
    `calls`, `size` (payload bytes) or elapsed `time` past its declared limit.

    Two fail-closed backstops guard the declaration itself. A budgeted callee
    (tagged `_revl_declared_caps` by the emitter) that arrives with empty `caps`
    is refused by name (:class:`CeilingCapsMissing`) instead of firing
    unmetered, and a budgeted crossing with no activation frame is refused
    (:class:`CeilingUnmetered`). The emitted seam journals the observed counts
    (`calls`, `bytes`, `elapsed`) with the outcome, so the audit JSON says what
    the run spent as well as what the declaration allows.

    `compensate`, when the emitter passes it, is a zero-arg factory that
    registers the step's compensation. It is called when the host body returns
    and BEFORE the outcome (completion or a `time` refusal) is decided, so the
    compensation is owed for a crossing that fired even when the fire is then
    refused: a `time` overrun is only observable when the host call returns
    (:meth:`Frame._check_time_ceilings`), and that crossing DID happen. Its
    outcome is journalled as `emitted-then-refused`, and its registered
    compensation is enqueued for Phase 2. A host body that RAISES registers
    nothing: the runtime cannot confirm that the crossing happened, item 247's
    stated rule for a bare emission (`declared_crossing`), and compensating a
    crossing that never acted is as wrong as dropping one that did. A crossing
    refused before it fires (calls, size, or a deadline already spent) is
    refused before the emission record, so it leaves no step in the WAL and
    registers no compensation: absence of a record is "never fired", and
    `emitted-then-refused` is "fired then refused". The returned
    :class:`_MeteredEmission` carries the entry the emitted body yields.

    Without this the py tier compiled such a crossing to a bare module-level
    call, so the recorder never saw it, the WAL carried no `KIND_EMISSION` step
    for a crossing the runtime itself documents as NOT revertible, and a recovery
    verdict over that timeline came back false-clean.

    The emitter routes ONLY the fire expressions it classified as a host-extern
    crossing here, so an ordinary call of the same extern never touches this
    seam. `fn` and `args` are already evaluated by the time this is called, the
    same record-then-fire order as the required-service seam: the record lands
    BEFORE the host body runs.

    `_revl_record_extern` lives only on the recorder's context wrapper; the real
    cordis `Context` returns None for a `_`-prefixed unknown name, so an
    un-recorded activation calls `fn` with exactly the arguments, and exactly the
    color (this frame returns the coroutine an async extern produced, for the
    caller's own `await`), it would have called it with before. The declared
    transparent frame keeps a recorded site on the emitted module's own line
    rather than on this helper."""
    _revl_transparent_frame = True
    # issue #1504: refuse BEFORE the crossing is recorded or its host body runs.
    # issue #2758: a read-only hold refuses the same new crossing, AFTER the
    # E-Stop so a suspend is never masked by a read-only hold.
    _estop_check(name)
    _read_only_check(name)
    # issue #2688: the declared ceiling, enforced at the same seam and before
    # the same point. Only a crossing that DECLARES a budget meters (and only a
    # budgeted crossing traces), so an undeclared one is byte-identical.
    #
    # FAIL CLOSED on a declaration the emitter failed to forward: a budgeted
    # callee carries `_revl_declared_caps` (set by the emitter), so empty caps
    # beside a non-empty tag is a wiring defect, not an unbounded extern. It is
    # refused by name rather than fired unmetered.
    declared_caps = getattr(fn, "_revl_declared_caps", ())
    ceilings = _declared_ceilings(caps) if caps else ()
    if declared_caps and not ceilings:
        raise CeilingCapsMissing(declared_caps)
    frame = None
    if ceilings:
        frame = _frame_for_ctx(ctx)
        if frame is None:
            raise CeilingUnmetered(ceilings[0][0])
        # Canonical payload bytes are measured for EVERY budgeted crossing, not
        # only when a `size` declaration is present: the audit record reports
        # the observed bytes beside calls and elapsed, and a 0 there when a
        # payload was never measured would be a false observation.
        payload = len(_revl_canonical_args_bytes(args))
        frame._meter_ceilings(ceilings, payload)
    record = getattr(ctx, "_revl_record_extern", None)
    step = record(name, args) if callable(record) else None
    # issue #2688: register the compensation when the host body RETURNS, and
    # before the outcome (completion or a time refusal) is decided. A body that
    # raises registers nothing: the runtime cannot confirm the crossing
    # happened, and item 247's rule is that a compensation is owed for an
    # emission that crossed. A time overrun is only observable on the return,
    # so registering here (not in the emitted body, and not before the body)
    # is exactly what keeps a fired-then-refused crossing compensable without
    # compensating a crossing that never acted.
    try:
        result = fn(*args)
    except BaseException as error:
        _extern_outcome(ctx, step, "emission-failed", error, frame, ceilings)
        raise
    if inspect.isawaitable(result):
        async def await_extern():
            try:
                value = await result
            except BaseException as error:
                _extern_outcome(ctx, step, "emission-failed", error,
                                frame, ceilings)
                raise
            # The await WAS the host body: it settled, so the crossing fired.
            # Register now, before the return check decides its outcome.
            compensation = (compensate() if compensate is not None else None)
            # issue #2688: the time check runs BEFORE the completion record.
            # Recording completion first wrote a receipt that said the crossing
            # finished while the ceiling check was about to refuse it, so the
            # WAL settled an over-budget emission. The host body already ran by
            # now, so the refusal is journalled as `emitted-then-refused` (never
            # `emission-refused`): the crossing happened and its compensation
            # stays owed.
            if frame is not None:
                try:
                    frame._check_time_ceilings(ceilings)
                except BaseException as error:
                    _extern_outcome(ctx, step, "emitted-then-refused", error,
                                    frame, ceilings)
                    _compensate_fired(compensation)
                    raise
            _extern_outcome(ctx, step, "emission-complete", None,
                            frame, ceilings)
            return (value if compensation is None
                    else _MeteredEmission(value, compensation))
        return await_extern()
    compensation = compensate() if compensate is not None else None
    if frame is not None:
        try:
            frame._check_time_ceilings(ceilings)
        except BaseException as error:
            _extern_outcome(ctx, step, "emitted-then-refused", error,
                            frame, ceilings)
            _compensate_fired(compensation)
            raise
    _extern_outcome(ctx, step, "emission-complete", None, frame, ceilings)
    return (result if compensation is None
            else _MeteredEmission(result, compensation))


def _revl_canonical_args_bytes(args) -> bytes:
    """A stable byte encoding of the revl-typed emission arguments (§2.3): the
    program-passed values the taint checker can see, NEVER the host-materialised
    request string (§4 attack 1, the CRITICAL)."""
    return json.dumps(args, separators=(",", ":"), sort_keys=True,
                      default=str, ensure_ascii=False).encode("utf-8")


def _revl_bytes_bucket(length: int) -> str:
    """A COARSE size bucket instead of an exact byte length, so the digest
    cannot serve as a length-narrowed confirmation oracle (§4 attack 4b)."""
    for hi, label in ((64, "0-64"), (256, "64-256"), (1024, "256-1k"),
                      (4096, "1k-4k"), (16384, "4k-16k"), (65536, "16k-64k")):
        if length < hi:
            return label
    return "64k+"


def revl_prompt_digest(args, arg_origins, taint_engaged: bool) -> "Optional[dict]":
    """The salted, suppressible prompt digest over the revl-typed args (§2.3, §4).

    `arg_origins` is the set of taint origins the checker attributes to the args
    (item 249/256), or None when the analysis is unavailable/disengaged.

    FAIL-CLOSED (§4 attack 1): a digest is emitted ONLY when taint analysis is
    engaged AND proves the args carry NEITHER a `secret` NOR a `confidential`
    origin. A secret/confidential arg SUPPRESSES the digest (returns None — the
    caller still records the hop, just without a digest); it NEVER refuses, so a
    `Secret[T]`-receiving model op stays a legal, compilable program (HIGH 2).
    Disengaged/unavailable analysis suppresses too (treated as unproven)."""
    if not taint_engaged or arg_origins is None:
        return None
    origins = set(arg_origins)
    if _REVL_SECRET_ORIGIN in origins or _REVL_CONFIDENTIAL_ORIGIN in origins:
        return None
    payload = _revl_canonical_args_bytes(args)
    mac = hmac.new(revl_digest_nonce(), payload, hashlib.sha256).hexdigest()
    return {"salted": "hmac-sha256:" + mac,
            "bytesBucket": _revl_bytes_bucket(len(payload)),
            "provenance": "revl-side-args"}


def _revl_hop_text(value):
    """Issue #2527 backstop: redact every host-reported leaf that is text.

    A number passes through untouched, so the ordinary shape of
    `tokensIn`/`tokensOut`/`cost.amount` is byte-identical; a caller that hands
    a string into one of those numeric slots still cannot carry a registered
    secret into either sink. A dict, list or tuple is rebuilt recursively
    (keys included): the provider wires pass the endpoint's JSON through as
    `usage.get(...)`, so a structured value is a real shape, and redacting
    only top-level strings would let the secret survive one level down. The
    rebuilt containers preserve their type and every non-secret value."""
    if isinstance(value, str):
        return confidential.redact_text(value)
    if isinstance(value, dict):
        return {_revl_hop_text(key): _revl_hop_text(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_revl_hop_text(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_revl_hop_text(item) for item in value)
    return value


def redact_text(value):
    """The text funnel for error text a residue record carries (issue #3348):
    the same `confidential.redact_text` scrub `fail_error` (#3141) and the
    `emission-failed` rows (#3279) apply, so a host inverse or flush that
    raises quoting a registered `Secret[T]` value cannot write the secret into
    a compensation/flush residue row or the teardown report. Exact-valued: an
    error that quotes no registered secret is byte-identical."""
    return confidential.redact_text(value) if isinstance(value, str) else value


def _error_record(error) -> dict:
    """`{"type", "message"}` for one recorded error, the message scrubbed
    through `redact_text` (issue #3348). Every residue/WAL site that records a
    host error's text routes through this, so none of them can leak a
    `Secret[T]` the error quoted."""
    return {"type": type(error).__name__, "message": redact_text(str(error))}


def revl_model_hop(*, model, tokens_in, tokens_out, cost, latency_seconds,
                   attempts, attempt_ceiling, verified_by,
                   produced_seq=None, prompt_digest=None,
                   schema_digest=None, grammar_digest=None, residence=None,
                   model_id_cap: int = 256) -> dict:
    """Assemble the `llm` payload for a model completion crossing (§2.2), with
    every field's provenance fixed and not host-negotiable.

    `model`/`tokens`/`cost` are HOST-REPORTED and unverifiable (§4 attack 2);
    `latency` is a REVL-MEASURED BRACKET; `attempts`/`attemptCeiling` are
    REVL-CONTROLLED (the one cross-checkable number, §3.2). `model` is a
    length-capped opaque string, never parsed or trusted (§4 attack 4a).
    `produced_seq`/`prompt_digest` are attached only when present (both
    honest-degrade to absent).

    Issue #2694: `schema_digest`/`grammar_digest`/`residence` identify the
    contract and placement of the crossing, and each is attached only when the
    caller resolved it from the compiled IR (they are not host-negotiable, so
    every one is `revl-controlled`). An absent value stays absent: a crossing
    with no grammar or no declared model role does not get a placeholder.

    Issue #2527: every host-reported STRING leaf (`model`, `cost.currency`,
    and the numeric slots `tokensIn`/`tokensOut`/`cost.amount` if a caller
    hands them text) is funnelled through `confidential.redact_text` before it
    can reach the trace or the WAL's model-decision record, the same
    exact-value scrub the console trace applies at `_record`. A structured
    value in a usage slot is rebuilt leaf by leaf, so a secret nested in a
    dict or list cannot pass through untouched. A host body that echoed a
    registered `Secret[T]` value into one of them would otherwise put it in
    the trace. The match is exact against values a declared `Secret[T]`
    marking registered, so a run with no secret is byte-identical. The WAL's
    read (`revl_host_usage`) refuses a non-numeric usage before it gets here;
    this backstop is what keeps the TRACE clean for a caller that does not go
    through that choke point. Redaction happens BEFORE the length cap, so a
    secret straddling the cap cannot survive as a truncated prefix."""
    model_text = str(model) if model is not None else None
    if model_text is not None:
        model_text = confidential.redact_text(model_text)[:model_id_cap]
    payload: dict = {
        "model": model_text,
        "modelProvenance": "host-reported",
        "tokensIn": _revl_hop_text(tokens_in),
        "tokensOut": _revl_hop_text(tokens_out),
        "usageProvenance": "host-reported",
        "latencySeconds": latency_seconds,
        "latencyProvenance": "revl-measured-bracket",
        "attempts": attempts,
        "attemptCeiling": attempt_ceiling,
        "attemptsProvenance": "revl-controlled",
        "verifiedBy": list(verified_by) if verified_by is not None else [],
    }
    if cost is not None:
        currency = _revl_hop_text(cost.get("currency"))
        payload["cost"] = {"amount": _revl_hop_text(cost.get("amount")),
                           "currency": currency,
                           "provenance": "host-reported"}
    if produced_seq:
        payload["producedSeq"] = list(produced_seq)
    if prompt_digest is not None:
        payload["promptDigest"] = prompt_digest
    if schema_digest is not None:
        payload["schemaDigest"] = {"digest": schema_digest,
                                   "provenance": "revl-controlled"}
    if grammar_digest is not None:
        payload["grammarDigest"] = {"digest": grammar_digest,
                                    "provenance": "revl-controlled"}
    if residence is not None:
        payload["residence"] = {"value": residence,
                                "provenance": "revl-controlled"}
    return payload


# ---------------------------------------------------------------------------
# v2: realm placement (docs/design-v2-realms.md)
# ---------------------------------------------------------------------------

class _RealmLabel:
    """The isolation label of one key in one realm. cordis compares isolate
    labels by object identity, so same-string sharing must go through one
    object — never rely on string interning."""

    __slots__ = ("name", "key")

    def __init__(self, name: str, key: str) -> None:
        self.name = name
        self.key = key

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<realm {self.name}/{self.key}>"


_REALM_LABELS: dict = {}


def realm_label(name: str, key: str) -> "_RealmLabel":
    """Process-wide `(realm, key)` -> label-object registry: equal realm
    strings share a realm (the paper §5.2.1 global-realm convention).

    Keyed by the key too, not by the realm string alone (issue #1543). cordis
    stores a provision under its isolation label (`ctx.isolate(name, label)`
    then `reflect.store[label]`), which is why its own loader mints one label
    per key inside a realm (`loader.Realm.access`). One label for the whole
    realm put `isolate db in realm("wa")` and `isolate api in realm("wa")` in
    the same slot."""
    label = _REALM_LABELS.get((name, key))
    if label is None:
        label = _REALM_LABELS[(name, key)] = _RealmLabel(name, key)
    return label


def plug(ctx, component: dict, config=None):
    """Load an emitted component honoring its realm placements: apply
    ctx.isolate(key, label) per entry BEFORE ctx.plugin — the fiber's
    context chain is fixed at plugin time, so isolation cannot happen
    inside apply."""
    # item 443: an activation is a fresh batch of boundary crossings, so an
    # engaged E-Stop refuses to start one. Placed here rather than deeper
    # because refusing BEFORE `ctx.plugin` means no frame, no accumulator and
    # nothing to strand — the cheapest possible halt.
    _estop_check(f"plug {component.get('name') or '<component>'}")
    scoped = ctx
    for key, realm in (component.get("isolate") or {}).items():
        scoped = scoped.isolate(key, realm_label(realm, key))
    return scoped.plugin(component, config)


# ---------------------------------------------------------------------------
# instance-parametric components (docs/design-v2-instances.md)
# ---------------------------------------------------------------------------

# -- live-instance state migration (roadmap item 10, hot-swap with instances) -
#
# Hot-swapping a template `T` to `T'` while instances of `T` are live must
# reconcile each live instance's *state* onto `T'` (docs/design-v2-instances.md
# "Not in phase 1", question 6). The swap engine (src/revl/mcp/session.py) drives
# the reconciliation; this section is the runtime substrate it stands on:
#
#   * a **live-instance registry** so the engine can enumerate the live
#     instances of a swapped template (`live_instances(name)`);
#   * per-activation **resource tracking** so an instance's migratable state —
#     the stateful host resources it acquired (its `Map`, …) — can be captured
#     and restored (`SpawnHandle.capture_state` / `.restore_state`).
#
# All of it is inert unless something spawns: no spawn ⇒ no registry entries, and
# the activation hook only records resources while a body is actually running.

#: fibers whose body is *currently* activating — a stack, innermost last. A host
#: resource created inside a body (`Map.new()`) registers onto the top frame, so
#: it is attributed to the activation (hence the instance) that acquired it.
#: Context-local (issue #3380): a tuple in a context variable, so a session on
#: another thread never sees this one's frames, and a task a body starts
#: inherits the body's frame with its copied context.
_ACTIVATING: "contextvars.ContextVar[tuple]" = contextvars.ContextVar(
    "_revl_activating", default=())

#: ctx -> the Frame of the activation on that context, for a context that
#: cannot carry the frame itself (no instance `__dict__`). Every cordis context
#: can, and carries it as `_REVL_FRAME` in its own `__dict__` (`_bind_frame`).
#:
#: Issue #1720: this map used to hold every frame. It is weak-keyed, but each
#: value (the frame) holds its key strongly (`frame.ctx`), so no entry was ever
#: collected, and through `frame._owner` every session that ever activated a
#: component stayed reachable from this module for the life of the process,
#: with its event loop and its open log. Stored on the context, a frame lives
#: exactly as long as its context does.
_FRAME_BY_CTX: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

_REVL_FRAME = "_revl_frame"


def _frame_slot(ctx: Any) -> "Optional[dict]":
    """The `__dict__` a context's frame lives in, or None when it has none.

    A recording wrapper (`replay._RecordingContext`) keeps the raw context in
    its own `_revl_ctx`, and both resolve to the RAW context's dict, so the
    frame is found by either (item 334). The dicts are read with `object`'s own
    attribute access on purpose: a cordis context's `__getattr__` walks to its
    PARENT for an underscored name, so a plain `getattr` on a child with no
    frame of its own would answer with the parent's frame."""
    try:
        own = object.__getattribute__(ctx, "__dict__")
    except (AttributeError, TypeError):
        return None
    inner = own.get("_revl_ctx")
    if inner is None:
        return own
    try:
        return object.__getattribute__(inner, "__dict__")
    except (AttributeError, TypeError):
        return own


def _bind_frame(ctx: Any, frame: "Frame") -> None:
    slot = _frame_slot(ctx)
    if slot is not None:
        slot[_REVL_FRAME] = frame
        return
    try:
        _FRAME_BY_CTX[ctx] = frame
    except TypeError:  # pragma: no cover — non-weakrefable ctx
        pass

#: component name -> the live `SpawnHandle`s of that template, in spawn order.
#: A list (not a set): the swap engine correlates old instances to the new ones
#: the successor template spawns *positionally*, and spawn order is deterministic.
_LIVE_INSTANCES: "dict[str, list[SpawnHandle]]" = {}


def _register_resource(resource: Any) -> None:
    """Attribute a freshly-created host resource to the activation acquiring it.

    Called from `_Closable.__init__`; a no-op when nothing is activating (a
    resource made outside any component body — e.g. a bare test — is not
    instance state and is simply not tracked)."""
    activating = _ACTIVATING.get()
    if activating:
        activating[-1]._resources.append(resource)


def _frame_for_ctx(ctx: Any) -> "Optional[Frame]":
    slot = _frame_slot(ctx)
    if slot is not None:
        return slot.get(_REVL_FRAME)
    try:
        return _FRAME_BY_CTX.get(ctx)
    except TypeError:  # pragma: no cover — non-weakrefable ctx
        return None


def live_instances(component: str) -> "list[SpawnHandle]":
    """The live instances of a template, in spawn order (the swap engine's
    enumeration point). A copy, so disposal during iteration is safe."""
    return list(_LIVE_INSTANCES.get(component, ()))


def _remember_instance(handle: "SpawnHandle") -> None:
    _LIVE_INSTANCES.setdefault(handle.component, []).append(handle)


def _forget_instance(handle: "SpawnHandle") -> None:
    bucket = _LIVE_INSTANCES.get(handle.component)
    if bucket is not None:
        try:
            bucket.remove(handle)
        except ValueError:
            pass
        if not bucket:
            _LIVE_INSTANCES.pop(handle.component, None)


class StateIncompatible(RuntimeError):
    """A live instance's captured state cannot migrate onto the successor
    template — the successor dropped or retyped a resource the instance held.
    Raised by `SpawnHandle.restore_state`; the swap engine turns it into an
    admission-style rejection and rolls back rather than dropping the state."""


class SpawnHandle:
    """The value a `spawn` acquisition binds: a live component instance, torn
    down by its own `.dispose()`.

    The instance is a child fiber of its spawner — its own nested teardown
    scope (item zero). `dispose()` unloads that fiber, running the instance's
    LIFO teardown *now*, independent of the spawner: a request-scoped instance
    is reclaimed when the request ends, never deferred to the component's
    teardown. Disposal is idempotent, so the spawner's own inverse
    (`yield lambda: s.dispose()`, or the frame-adopted safety net for a
    method-body spawn) is a harmless no-op once the instance is already gone."""

    __slots__ = ("_fiber", "component", "_disposed", "__weakref__")

    def __init__(self, fiber, component: str) -> None:
        self._fiber = fiber
        self.component = component
        self._disposed = False

    def dispose(self):
        """Unload the instance's fiber (its LIFO teardown). Returns the
        runtime's awaitable so a caller in an async context can `await` the
        reclamation; the emitted inverse is drained through the effect
        protocol, which already awaits an awaitable disposer."""
        if self._disposed:
            return None
        self._disposed = True
        _forget_instance(self)
        return self._fiber.dispose()

    # -- state migration (hot-swap with live instances) --------------------

    def _frame(self) -> "Optional[Frame]":
        """The instance's activation frame, which tracks the stateful host
        resources it acquired. `None` if the instance never activated (its
        provisions never came up) — nothing to migrate."""
        return _frame_for_ctx(self._fiber.ctx)

    def capture_state(self) -> list:
        """Snapshot this live instance's migratable state: the ordered vector
        of `(resource_type, state)` for each stateful host resource the
        instance acquired during activation. `state` is `None` for a resource
        with no `__revl_state__` (e.g. a `Pool`, whose checkout bookkeeping is
        transient) — its *type* is still pinned so the compat gate can require
        the successor to acquire an equivalent one.

        The vector's order is acquisition order (source order of the
        instance's `let-effect` steps), which the successor reproduces
        deterministically — that is what makes the positional restore sound."""
        frame = self._frame()
        resources = list(frame._resources) if frame is not None else []
        captured = []
        for res in resources:
            snap = res.__revl_state__() if hasattr(res, "__revl_state__") else None
            captured.append((type(res), snap))
        return captured

    def check_state(self, captured: list) -> None:
        """The state-compat gate, without mutating anything: raise
        `StateIncompatible` if a `capture_state()` vector cannot migrate onto
        this (fresh) instance, else return.

        The successor must have acquired a resource vector of the *same length*
        and, at each position, of the *same type*. Any divergence — a dropped
        resource, a retyped one, a changed count — means the successor cannot
        hold the predecessor's state, and silently losing it would be residue.
        Kept separate from `restore_state` so a whole cohort can be *checked*
        before any of it is *applied* — that is what makes a rejected migration
        roll back with nothing half-written."""
        resources = self._resource_vector()
        if len(resources) != len(captured):
            raise StateIncompatible(
                f"instance of {self.component!r} held {len(captured)} stateful "
                f"resource(s); the successor acquires {len(resources)} — state "
                f"cannot migrate without dropping or inventing a resource")
        for pos, (res, (old_type, _snap)) in enumerate(zip(resources, captured)):
            if type(res) is not old_type:
                raise StateIncompatible(
                    f"instance of {self.component!r}: resource #{pos} was "
                    f"{old_type.__name__}, the successor acquires "
                    f"{type(res).__name__} — retyped state cannot migrate")

    def restore_state(self, captured: list) -> None:
        """Migrate a checked `capture_state()` vector onto this instance: write
        each captured state back through its resource's `__revl_restore__`.
        Re-runs `check_state` so a direct caller is still gated."""
        self.check_state(captured)
        resources = self._resource_vector()
        for res, (_old_type, snap) in zip(resources, captured):
            if snap is not None:
                res.__revl_restore__(snap)

    def _resource_vector(self) -> list:
        frame = self._frame()
        return list(frame._resources) if frame is not None else []

    def get(self, key: str):
        """Read a provision the instance published, in *its* local realm.
        Only the spawner (which holds this handle) can reach it — a sibling
        instance, isolated into a different local realm, cannot (supervision-
        tree addressing, decision 1/2)."""
        return self._fiber.ctx.get(key)


def spawn(ctx, component: dict, config, realms):
    """Instantiate `component` at runtime as a child of the spawner, each key
    it provides isolated into a *fresh* LOCAL realm (unlabeled `ctx.isolate`,
    which mints a distinct identity per call). Two instances of one component
    therefore never collide on a provision — disjoint by construction, no
    config value known at link time (decision 3/5). Returns a
    :class:`SpawnHandle`."""
    scoped = ctx
    for key in realms or ():
        scoped = scoped.isolate(key)  # no label -> a fresh local realm per spawn
    fiber = scoped.plugin(component, dict(config or {}))
    handle = SpawnHandle(fiber, component.get("name"))
    _remember_instance(handle)  # so a hot-swap can enumerate live instances
    # If a recording context is threaded through the spawn, give it the chance to
    # wrap the handle so an emission reached off it (`emit s.inner.method()`) is
    # recorded in the WAL, the same as a required-service emission (replay.py's
    # `_SpawnRecorder`). The hook lives only on the recorder's context wrapper;
    # the real cordis `Context` returns None for a `_`-prefixed unknown name, so a
    # normal (un-recorded) activation is untouched. The registry above still holds
    # the REAL handle, so teardown and live-instance enumeration are unchanged.
    record = getattr(ctx, "_revl_record_spawn", None)
    if callable(record):
        return record(handle)
    return handle


# ---------------------------------------------------------------------------
# tracing (test/demo observability for the stub stdlib)
# ---------------------------------------------------------------------------

#: the primary trace callback. Context-local (issue #3380): each session's
#: driver installs its own before it drives its loop, and the tasks that loop
#: runs copy it, so two sessions on two threads each trace to their own sink.
_TRACE: "contextvars.ContextVar[Optional[Callable[[str], None]]]" = (
    contextvars.ContextVar("_revl_trace", default=None))
_observers: list = []


def set_trace(callback: Optional[Callable[[str], None]]) -> None:
    """Install *the primary* trace callback (the original single-observer API).

    Replaces whatever a previous ``set_trace`` installed; ``set_trace(None)``
    clears it.  Observers registered through :func:`add_trace` live in a
    separate list and are **not** disturbed by this call, so a demo can hold
    its own subscription across a driver's install/teardown of the primary
    callback.

    The callback is held in the calling context: a thread, or an asyncio task,
    and the tasks started from it afterwards. One installed inside a task is
    gone when that task ends.
    """
    _TRACE.set(callback)


def add_trace(callback: Callable[[str], None]) -> Callable[[], None]:
    """Subscribe an *additional* trace observer; returns its unsubscriber.

    Any number of observers may coexist.  Each event goes to the primary
    ``set_trace`` callback first (if any), then to every observer in
    subscription order.  The returned function is idempotent.
    """
    _observers.append(callback)
    state = {"live": True}

    def unsubscribe() -> None:
        if state["live"]:
            state["live"] = False
            try:
                _observers.remove(callback)
            except ValueError:  # already removed via remove_trace
                pass

    return unsubscribe


def remove_trace(callback: Callable[[str], None]) -> bool:
    """Unsubscribe an observer added with :func:`add_trace`."""
    try:
        _observers.remove(callback)
    except ValueError:
        return False
    return True


def trace_observers() -> int:
    """How many callbacks are currently receiving events (primary included)."""
    return len(_observers) + (1 if _TRACE.get() is not None else 0)


# item 259 slice 2 (docs/design/259-checked-parallel-emissions.md §4.1, HIGH-1):
# a contextvar-backed record-sink STACK. `_record` reads MODULE GLOBALS, so three
# interleaving parallel branches could not each hold a distinct sink. The sink is
# BUILT here: each parallel branch pushes a task-local buffer onto this stack for
# the duration of its host call, so a mid-call `_record` lands in the branch
# buffer instead of the real observers; the join pops and REPLAYS each buffer to
# the real sink IN PLAN ORDER, so the observable trace is the sequential
# concatenation even though the host calls overlapped (C1). Each branch is a
# distinct asyncio Task with its own copied context, so the buffers never collide,
# and the stack composes under nesting (a parallel group inside a parallel group).
_revl_record_sinks: "contextvars.ContextVar[tuple]" = contextvars.ContextVar(
    "_revl_record_sinks", default=())


def _record(event: str) -> None:
    # The confidentiality funnel for the host trace (item 421 F6). A trace event
    # is an f-string this file already interpolated a key / sql / stream item
    # into, so `confidential.redact_value`, which funnels a VALUE, cannot be
    # applied at the sink; and redacting at each `_record` CALL SITE would be
    # exactly the "at each printer" discipline `confidential.py` exists to
    # replace, leaving whatever site is added next open. So the scrub happens
    # here, at the one choke point every event passes through, before the event
    # can reach a branch buffer, the `set_trace` sink (the operator console,
    # forwarded to the conductor's stdout) or any observer.
    #
    # The match is EXACT against the values a declared `Secret[T]` marking
    # registered, never a pattern, so ordinary trace is byte-identical and a
    # composition that declares no secret pays a single empty-set test.
    event = confidential.redact_text(event)
    sinks = _revl_record_sinks.get()
    if sinks:
        # innermost installed branch sink wins: buffer for a plan-order replay at
        # the parallel group's join rather than emitting to the real sink now.
        sinks[-1].append(event)
        return
    trace = _TRACE.get()
    if trace is not None:
        trace(event)
    for observer in list(_observers):
        observer(event)


def declare_secret_types(table) -> None:
    """Declare the field types of the record types a declared `Secret[T]`
    reaches, for the redaction walk (item 421 F6).

    Emitted once per module and only when a declared secret type reaches a
    record, so a module whose secrets are all scalars emits no call and the
    walk keeps its previous behavior. Type NAMES only — no program data."""
    confidential.declare_secret_types(table)


def mark_secret(*values, _declared=None) -> None:
    """Remember that these values crossed at a declared `Secret[T]` receiver
    (item 421 F6). Emitted at the head of every provide method implementing an
    operation whose IR params carry `secret: true`.

    Why here and not only in the recorder: `replay.redact_args` already
    registers a declared receiver's argument, but the recorder is engaged only
    under `revl run --record` / `--wal` / an MCP `revl_load(record=True)`. A
    plain `revl run` prints the SAME host trace with no recorder attached, which
    is exactly the console the audit read the secret off, so the positional
    marking has to fire from the emitted program itself. Registration is
    idempotent and exact-valued, so doing it in both places costs one set
    insert.

    `_declared` is the declared type of each value, positionally, when the
    emitter knows it. A `Map` and a record are both a `dict` on this tier, so
    the walk needs it to know whether a key is the caller's data or a field
    name; `None` for a value whose declared type was not threaded keeps the
    previous behavior."""
    for index, value in enumerate(values):
        declared = None
        if _declared is not None and index < len(_declared):
            declared = _declared[index]
        confidential.register_secret_tree(value, None, declared)


def secret_result(fn=None, *, _declared=None):
    """Decorator on an extern whose DECLARED return was `Secret[T]`: item 256
    §7a's origin, where a confidential value enters the value world.

    `mark_secret` covers the RECEIVER end of a crossing, which is enough when the
    value crosses one; it is not enough for the body that PRODUCES it and then
    uses it locally (`let t = emit mint(); effect store.insert(t, v)`, the shape
    the audit read off the console). Marking at the origin covers both, and is
    the narrowest place to do it: one wrapper per declared extern, not one per
    call site, and the verbatim `@py` body is untouched.

    `_declared` is the declared return type, emitted only when it is a shape the
    walk has to distinguish (a `Map`); a bare `@secret_result` leaves it `None`
    and keeps the previous values-only behavior, so a scalar-returning extern
    emits exactly what it did before.

    Registration is the ONLY effect: the value is returned unchanged, so the
    program's semantics are byte-identical and only what a trace or a seam error
    may SAY about it changes."""
    def _wrap(fn):
        if inspect.iscoroutinefunction(fn):
            async def _secret_result_async(*args, **kwargs):
                value = await fn(*args, **kwargs)
                confidential.register_secret_tree(value, None, _declared)
                return value
            _secret_result_async.__name__ = fn.__name__
            _secret_result_async.__qualname__ = fn.__qualname__
            _secret_result_async.__doc__ = fn.__doc__
            return _secret_result_async

        def _secret_result_sync(*args, **kwargs):
            value = fn(*args, **kwargs)
            # A sync extern that hands back an awaitable is a colour error the
            # ref thunk already refuses; here we simply do not touch it, so the
            # wrapper never awaits on a caller's behalf.
            if not inspect.isawaitable(value):
                confidential.register_secret_tree(value, None, _declared)
            return value
        _secret_result_sync.__name__ = fn.__name__
        _secret_result_sync.__qualname__ = fn.__qualname__
        _secret_result_sync.__doc__ = fn.__doc__
        return _secret_result_sync

    if fn is None:
        return _wrap
    return _wrap(fn)


# ---------------------------------------------------------------------------
# item 259 slice 2: checked parallel emissions - the py runtime fan-out
# ---------------------------------------------------------------------------
#
# A parallel GROUP is a run of emissions the checker proved independent (disjoint
# declared capabilities, or same-key `commutative`). The emitter renders a group
# of size > 1 as `_revl_parallel([...])` followed by a PLAN-ORDER join. Three
# obligations shape the helpers below (docs/design/259-checked-parallel-
# emissions.md §3, §4.1):
#
#   * Concurrency. `_revl_parallel` fires every branch under the ONE cordis event
#     loop via `asyncio.gather` - no threads (schedule.py decision 3), so
#     "concurrent" means the branches' `await` points interleave cooperatively:
#     three host round trips are in flight at once, ~max(latencies) not sum.
#
#   * Byte-identical audit (C1). Host extern bodies call `_record` mid-fire, so a
#     naive gather would interleave those records nondeterministically. Each
#     branch instead runs under a branch-local record sink (the contextvar stack
#     above); its mid-fire records buffer, and the join replays them in PLAN
#     ORDER. Records emitted OFF the awaiting task (Clock.fire / Job completion /
#     spawn) would escape the buffer, which is why the emitter admits only
#     emissions whose records are produced synchronously on-task (§3.2).
#
#   * Teardown-EFFECT equivalence, NOT byte-identical `accumulated` (§3.3, the
#     CRITICAL). A branch that faults or is diverted changes the fired-and-
#     registered SET versus a sequential early exit. `_revl_parallel` always
#     drives the WHOLE group to quiescence (every branch captured, none left
#     in-flight to race teardown); the emitted join then registers each
#     SUCCESSFUL branch's compensation in plan order and `_revl_raise_first`
#     re-raises the first fault. The emitter forms a group only from members with
#     idempotent forward delivery and idempotent-or-absent compensation, so
#     over-firing a member under a fault or an A1 divert and then compensating it
#     leaves the same world state a skipped sequential tail would. Byte-identical
#     `accumulated` is neither claimed nor needed for the fault/divert path.


class _RevlBranchResult:
    """One parallel branch's captured outcome, replayed at the join in plan order.

    `records` is the branch-local audit buffer; `ok`/`value` carry a clean result
    and `error` a fault. A divert (a deadline / sibling-fault / cancel that lands
    at the branch's `await`) arrives as a ``CancelledError`` and rides the same
    `error` slot, so the join treats a diverted branch exactly like a faulted one:
    it does not register that member's compensation, and re-raises to unwind."""

    __slots__ = ("ok", "value", "error", "records")

    def __init__(self, ok: bool, value: Any, error: Optional[BaseException],
                 records: list) -> None:
        self.ok = ok
        self.value = value
        self.error = error
        self.records = records


async def _revl_branch(thunk: Callable[[], Any]) -> _RevlBranchResult:
    """Fire one group member under a branch-local record sink and CAPTURE its
    outcome - never raise. A fault or a divert (``CancelledError``) is caught and
    surfaced at the join in plan order, so `gather` always drives every branch to
    quiescence and no in-flight branch races the activation's teardown.

    The sink is pushed inside this coroutine, which `gather` runs as its own Task
    with a copied context, so the push is task-local and sibling branches never
    see each other's buffer."""
    import asyncio  # noqa: PLC0415 - only a parallel group needs it

    buffer: list = []
    token = _revl_record_sinks.set(_revl_record_sinks.get() + (buffer,))
    try:
        value = thunk()
        if inspect.isawaitable(value):
            value = await value
        return _RevlBranchResult(True, value, None, buffer)
    except asyncio.CancelledError as exc:  # a divert landing at this branch's await
        return _RevlBranchResult(False, None, exc, buffer)
    except Exception as exc:  # noqa: BLE001 - re-raised in plan order at the join
        return _RevlBranchResult(False, None, exc, buffer)
    finally:
        _revl_record_sinks.reset(token)


async def _revl_parallel(thunks) -> list:
    """Fire a group's branches concurrently under the single cordis loop and
    rejoin. Returns the branch outcomes in the SAME order as `thunks` (plan
    order), regardless of completion order, so the emitted join is single-threaded
    and in plan order.

    Every branch captures its own outcome (`_revl_branch` never raises), so the
    gather always completes: the whole group is driven to quiescence even when a
    member faults or is diverted (§3.3, §5)."""
    thunks = list(thunks)
    if not thunks:
        return []
    import asyncio  # noqa: PLC0415 - only a parallel group needs it

    return list(await asyncio.gather(*(_revl_branch(t) for t in thunks)))


def _revl_flush(records) -> None:
    """Replay one branch's buffered audit records to the sink, in order. Routing
    back through `_record` nests correctly under an OUTER branch sink (a group
    inside a group), because this branch's own sink is already popped by now."""
    for event in records:
        _record(event)


def _revl_raise_first(outcomes) -> None:
    """Re-raise the first faulted-or-diverted branch's error in PLAN order, after
    every successful branch's compensation has been registered at the join. A
    clean group is a no-op. Raising here (not inside `_revl_parallel`) is what
    lets the join register the fired members' compensations FIRST, so the
    subsequent L-Raise teardown unwinds a correctly-ordered stack (P/G7)."""
    for outcome in outcomes:
        if not outcome.ok:
            raise outcome.error


# ---------------------------------------------------------------------------
# fault probe: instrumentation for `fault test` (docs/fault-tests.md)
# ---------------------------------------------------------------------------


class FaultProbe:
    """Records one component activation's inverse accumulation and replay.

    A `fault test` needs two orders to compare: the order in which the
    activation *accumulated* its inverses, and the order in which the runtime
    actually *ran* them while unwinding.  Both are observed here rather than
    reconstructed from the host trace, because a host trace only sees effects
    that touch a stub builtin — a `provide` withdrawal or a pure closure undo
    leaves no trace event at all, and those are exactly the inverses an
    L-Raise regression would drop.

    The probe wraps the component body generator installed by
    :meth:`Frame.install` and tags every yielded disposer with its
    accumulation index; the wrapper appends that index to :attr:`ran` when the
    runtime disposes it.  R1/A8 hold iff ``ran == list(reversed(accumulated))``.

    Only the component named at arming time is instrumented, so siblings in
    the same composition run exactly as they normally would.
    """

    __slots__ = ("component", "accumulated", "ran", "_n", "frame")

    def __init__(self, component: str) -> None:
        self.component = component
        self.accumulated: list = []   # accumulation indices, in order
        self.ran: list = []           # the same indices, in disposal order
        self._n = 0
        # the activation frame this probe instrumented, so the harness can
        # read the merged residue (`compensation_residue`) the teardown
        # recorded. A Phase-1 inverse that RAISED is residue the probe's own
        # `ran`/`never_ran` counters cannot see: continue-and-record means the
        # inverse DID run, it just did not land (docs/design/teardown-
        # contract.md). Without this the judge would call such a teardown
        # clean — strictly less honest than the pre-guard skip it replaces.
        self.frame: Optional["Frame"] = None

    # -- instrumentation ---------------------------------------------------

    def _tag(self, value: Any, frame: "Frame") -> Any:
        """Wrap one yielded disposer; pass anything else through untouched."""
        if not callable(value):
            return value            # `yield None` — an A1 iteration boundary
        if getattr(value, "__self__", None) is frame:
            return value            # `yield frame.drain` — the accumulator itself
        self._n += 1
        index = self._n
        self.accumulated.append(index)

        def _instrumented(_index=index, _undo=value):
            self.ran.append(_index)
            return _undo()

        # keep the underlying entry reachable through the wrapper: `Frame`'s
        # Phase-1 guard (which sits OUTSIDE this instrumentation) reads it to
        # pick the residue severity and name the inverse.
        _instrumented._revl_entry = value
        return _instrumented

    def instrument(self, body: Callable, frame: "Frame") -> Callable:
        """Return a body generator function equivalent to *body*, tagged.

        cordis iterates an effect body with a plain ``for``/``async for`` and
        never ``send``s or ``throw``s into it (see cordis fiber ``_execute``),
        so a re-yielding wrapper is protocol-faithful.
        """
        self.frame = frame
        if inspect.isasyncgenfunction(body):
            async def _async_wrapper():
                async for value in body():
                    yield self._tag(value, frame)
            return _async_wrapper

        def _wrapper():
            for value in body():
                yield self._tag(value, frame)
        return _wrapper

    # -- results -----------------------------------------------------------

    def lifo_violation(self) -> Optional[tuple]:
        """``(position, ran_index, expected_index)`` for the first inverse that
        broke LIFO, or ``None`` when the replay was exact.

        ``ran_index`` is ``None`` when the replay simply stopped early — an
        inverse that never ran is a LIFO violation too, and the more serious
        one, so it is reported here rather than silently passing.
        """
        expected = list(reversed(self.accumulated))
        for position, index in enumerate(self.ran):
            if position >= len(expected):
                return (position + 1, index, None)
            if expected[position] != index:
                return (position + 1, index, expected[position])
        if len(self.ran) != len(expected):
            return (len(self.ran) + 1, None, expected[len(self.ran)])
        return None

    def never_ran(self) -> list:
        """Accumulation indices whose inverse was never disposed."""
        ran = set(self.ran)
        return [index for index in self.accumulated if index not in ran]

    def residue(self) -> list:
        """The merged residue records the instrumented activation's teardown
        left behind — a Phase-1 inverse that raised (`bracket-fault` /
        `restore-residue`) or a Phase-2 offset that did not land
        (`compensation-residue`). Empty for a teardown that landed clean."""
        frame = self.frame
        return list(frame.compensation_residue) if frame is not None else []


_fault_probe: Optional[FaultProbe] = None


def arm_fault_probe(component: str) -> FaultProbe:
    """Instrument the next activation of *component*; returns the probe.

    Process-global and single-slot on purpose: a fault test drives exactly one
    activation at a time, and a leftover probe from a crashed run is visible
    rather than silently accumulating.
    """
    global _fault_probe
    _fault_probe = FaultProbe(component)
    return _fault_probe


def disarm_fault_probe() -> None:
    global _fault_probe
    _fault_probe = None


# ---------------------------------------------------------------------------
# adapter: the component accumulator
# ---------------------------------------------------------------------------


def _named_call_method(undo: Callable[[Any], Any]) -> str:
    """Best-effort inverse name for a WAL discharge-descriptor's `call.method`.

    243's grammar declares `undo` as an ordinary pure-expression call (docs/
    design/243-witnessed-externs.md, note 1): `_witnessed_step` in emit.py
    compiles the call site to `lambda result: <declared undo>(...)`, so the
    lambda's own bytecode references the declared inverse's name as a global
    lookup — `co_names[0]` recovers it without needing the call-site metadata
    the (separate, parallel) lower.py enablement slice will eventually thread
    through. Falls back to the callable's own `__name__` (or a fixed label)
    for anything that is not a plain generated lambda, e.g. a hand-built test
    fixture — never raises, this is best-effort naming for the descriptor,
    not the replay path itself."""
    code = getattr(undo, "__code__", None)
    if code is not None and code.co_names:
        return code.co_names[0]
    return getattr(undo, "__name__", None) or "undo"


def _emission_for(timeline: Any, fn: Callable, crossing: Optional[str]) -> Any:
    """The recorded emission a compensation offsets (`Timeline.emission_for`),
    or None for a timeline that cannot say (an older or hand-built one)."""
    finder = getattr(timeline, "emission_for", None)
    return finder(fn, crossing) if callable(finder) else None


def _descriptor_call(call: Optional[dict], fn: Callable, receiver: str,
                     args: list) -> tuple:
    """`(receiver, method, args)` for a WAL discharge descriptor.

    `call` is the named call the emitter derived at the registration site,
    `{"receiver", "method", "args"}`, with the arguments evaluated at
    registration (teardown-contract.md: "args captured at registration,
    WAL-serializable"). `receiver` is the required-service KEY for a service
    call and `None` for an extern or module fn, which lives in the emitted
    module. It is written verbatim, so `replay_descriptors` can re-issue it in a
    fresh process. Without one (a hand-built frame, an unrecognised shape) the
    descriptor keeps its previous best-effort naming: the component, the
    closure's first global, and `args`."""
    if isinstance(call, dict) and isinstance(call.get("method"), str):
        captured = call.get("args")
        return (call.get("receiver"), call["method"],
                list(captured) if isinstance(captured, (list, tuple)) else None)
    return receiver, _named_call_method(fn), args


class _Transactional:
    """The disposer for one witnessed (transactional) effect (item 243).

    A bracket disposer replays its inverse on every teardown — clean unload and
    abort alike — because releasing an acquired handle is always right. A
    transactional disposer is different: the mutation IS the deliverable, so on
    a clean COMMIT (the activation completed and is now unloading cleanly) the
    inverse must NOT run and the witness is dropped; only an ABORT (a
    mid-activation failure that unwinds before the activation ever committed)
    replays it. Both branches drop the inverse and witness references so a
    discharged transaction leaves no rollback state alive (witness GC).

    The commit signal is read from the owning frame at disposal time, not
    captured at registration, because whether the activation commits is not yet
    known when the effect runs — it depends on whether a LATER step aborts."""

    # `_estop_stranded` (item 443): this entry is already on the halt
    # inventory. The inventory is built in two halves — named at the halt, then
    # completed at `Frame._guard` as the unwind hands disposers over — so the
    # flag is what keeps an entry from being counted twice.
    __slots__ = ("frame", "witness", "_undo", "discharged", "replayed", "seq",
                 "_escrowed", "stamp", "undo_idempotent", "component", "method",
                 "_estop_stranded", "scope")

    def __init__(self, frame: "Frame", undo: Callable[[Any], Any], witness: Any,
                 undo_idempotent: bool = False,
                 scope: Optional[dict] = None) -> None:
        self.frame = frame
        self._undo = undo
        self.witness = witness
        # item 872: the capability scope the SOURCE declared for this crossing
        # (`witnessed[caps]`, handed over by the emitted registration). The
        # recorder reads it off this entry (`replay._declared_scope`) and writes
        # it to the WAL, which is the only durable statement of what a recorded
        # inverse may reach. Before item 872 nothing carried it here at all, so
        # every recorded effect read as host-confined and the item 250 fork
        # rewind fired a recorded outbound `net` inverse (issue 872).
        self.scope: Optional[dict] = scope
        # the crossing's identity, captured HERE at registration and never
        # re-read at teardown (teardown-contract.md, "No data hazard") — the
        # compensation entry's own `component`/`method` pair, so a Phase-1
        # `restore-residue` record can NAME the restore that failed even
        # though `__call__` has already dropped `_undo` by then.
        self.component: Optional[str] = frame.name
        self.method: Optional[str] = _named_call_method(undo)
        # item 309: whether the author declared `undo idempotent`. A declared
        # inverse replays freely and needs NO fence; an undeclared one is fenced
        # before its Phase-1 apply so recover cannot double-apply it after an
        # abort-then-crash (option a, §3a). Absent (`False`) is every pre-309
        # witnessed extern, so the abort path is byte-identical for them.
        self.undo_idempotent = undo_idempotent
        self.discharged = False   # committed: inverse skipped, mutation persists
        self.replayed = False     # aborted: inverse ran, mutation reverted
        # item 247 second-pass (F5): process-monotonic registration index, so an
        # escrow with no WAL (every seq is None) still replays LIFO.
        self.stamp = next(_ENTRY_STAMP)
        # the WAL discharge-descriptor's `seq` this entry was registered under
        # (bridge slice: connects Slice 2a to the WAL/recover foundation), or
        # `None` when no WriteAheadLog is attached (a plain run) — see
        # `Frame._wal`/`Frame.transactional`.
        self.seq: Optional[int] = None
        # item 245: escrowed under a session owner whose verdict is still
        # pending (a mid-session withdrawal). Held once — neither discharged nor
        # replayed — until the owner settles the verdict and disposes it.
        self._escrowed = False
        self._estop_stranded = False   # item 443

    def __call__(self) -> Any:
        if _hold_for_session(self):
            return None
        if self.frame._committed:
            # commit: discharge. The mutation stays; drop the inverse + witness
            # so no rollback state survives a committed transaction (GC).
            self.discharged = True
            self._undo = None
            self.witness = None
            return None
        return self._replay()

    def _replay(self) -> Any:
        """The abort branch: replay the declared inverse. Also called directly
        by a failed UI transaction unit (`Frame._unwind_ui_unit`), which settles
        its own entries before the activation's commit-vs-abort bit exists."""
        # issue #1504: an inverse is a crossing too. Under a halt it is
        # stranded, never run, whichever path reached it (a cordis unwind, a
        # method entry's drain, the session escrow, a failed UI transaction
        # unit's own unwind).
        if _estop_poll():
            self.frame._record_estop_stranded(self)
            return None
        # abort: replay the declared inverse against the captured witness, then
        # drop both references (idempotent single-shot, so a re-entrant unwind
        # or a `revl recover` pass does not run it twice).
        self.replayed = True
        undo, self._undo = self._undo, None
        witness, self.witness = self.witness, None
        if undo is None:  # pragma: no cover — single-flight guard
            return None
        # item 309 §3a, option (a): fence an UNDECLARED inverse's own Phase-1
        # apply. The fence is fsync-appended to the WAL BEFORE the inverse runs,
        # so if the process dies here (abort-then-crash), `revl recover` finds
        # the fence, does NOT re-apply, and reports the honest fenced residue —
        # at-most-once holds across abort-then-crash. A DECLARED-idempotent
        # inverse replays freely and writes no fence (a payoff of declaring).
        if not self.undo_idempotent and self.seq is not None:
            wal = self.frame._wal()
            if wal is not None:
                wal.record_fence(self.seq)
        return undo(witness)


#: Phase-2 bound config surface (docs/design/teardown-contract.md, "the
#: bound rule"): two environment variables in the existing `REVL_*`
#: convention, identical spelling on every tier, read once per activation
#: (`Frame.__init__`) so a change mid-run cannot move an already-aborting
#: activation's deadline. Provisional defaults pinned by the contract
#: (open question 1): budget 5000 ms, per-call 1000 ms.
_COMPENSATION_BUDGET_ENV = "REVL_COMPENSATION_BUDGET_MS"
_COMPENSATION_PER_CALL_ENV = "REVL_COMPENSATION_PER_CALL_MS"
_COMPENSATION_BUDGET_DEFAULT_MS = 5000
_COMPENSATION_PER_CALL_DEFAULT_MS = 1000


def _read_bound_seconds(env_name: str, default_ms: int) -> Optional[float]:
    """Read one `REVL_*_MS` bound: unset -> the tier-uniform default; `0` ->
    no bound (`None`, teardown-contract.md: "the between-compensation check
    still runs and records nothing expired"); an unparsable value -> the
    default, same as unset (never crash an activation over a malformed
    host env var). Returns seconds, `time.monotonic`'s unit."""
    raw = os.environ.get(env_name)
    if raw is None:
        ms = default_ms
    else:
        try:
            ms = int(raw)
        except ValueError:
            ms = default_ms
    if ms == 0:
        return None
    return ms / 1000.0


#: The merged residue schema's `kind` discriminator (docs/design/teardown-
#: contract.md, "The merged residue schema"), one spelling per tier. Phase 1
#: has two severities — a failed BRACKET inverse is contract-grade
#: (`bracket-fault`: the inverse claimed G5 infallibility and lied), a failed
#: WITNESSED restore is the anticipated case (`restore-residue`, 243 rule 6).
#: Phase 2's best-effort offset is `compensation-residue`.
_BRACKET_FAULT = "bracket-fault"
_RESTORE_RESIDUE = "restore-residue"
_COMPENSATION_RESIDUE = "compensation-residue"


def _residue_record(entry: Any, *, outcome: str,
                    attempted_flag: bool, attempted: Optional[dict],
                    error: dict, kind: str = _COMPENSATION_RESIDUE,
                    component: Optional[str] = None,
                    method: Optional[str] = None) -> dict:
    """One merged-residue fact (item 247 gap 2, design Decision 2).

    A best-effort offset that raised (`failed`) or never got to run under the
    Phase-2 budget (`not-attempted`) is residue: a crossing whose compensation
    was OWED but did not land. So is a Phase-1 inverse that RAISED — the
    bracket/witnessed arm, `kind` `bracket-fault`/`restore-residue`. Every
    such record carries `state: "unresolved"` — the third audit state joining
    `bare`/`compensated` — and NAMES the crossing it was offsetting or
    reverting (`component`, `method`, WAL `seq`), so the audit surface
    (`revl.query`/`revl.erase_report`) and the 246 session-boundary report can
    enumerate it rather than let an in-memory list silently grow.

    `component`/`method` default to the entry's own identity; a Phase-1
    BRACKET disposer is a bare closure with no entry object behind it, so the
    frame passes its own name and a best-effort inverse label instead."""
    return {
        "kind": kind,
        "state": "unresolved",
        "component": getattr(entry, "component", None) if component is None else component,
        "method": getattr(entry, "method", None) if method is None else method,
        "seq": getattr(entry, "seq", None),
        "attemptedFlag": attempted_flag,
        "attempted": attempted,
        "outcome": outcome,
        "error": error,
    }


def _inverse_label(disposer: Any) -> Optional[str]:
    """A best-effort name for the inverse a Phase-1 disposer runs, for the
    residue record's `method` field.

    An emitted bracket disposer is a bare `lambda: <undo>` (backends/python/
    emit.py), so there is no entry object carrying an identity. The lambda's
    own code object does carry one: the undo is a call, and the callee's name
    is the last global/attribute the closure loads (`lambda: a.close()` ->
    `close`, `lambda: close_b(b)` -> `close_b`). Best-effort by construction —
    `None` when nothing is readable — but it is what lets the record NAME the
    inverse that faulted instead of reporting an anonymous failure."""
    entry = getattr(disposer, "_revl_entry", disposer)
    method = getattr(entry, "_revl_method", None) or getattr(entry, "method", None)
    if method is not None:
        return method
    code = getattr(entry, "__code__", None)
    names = getattr(code, "co_names", ()) if code is not None else ()
    return names[-1] if names else None


def _phase1_kind(disposer: Any) -> str:
    """The residue severity for a Phase-1 disposer that raised. A witnessed
    (transactional) restore is the ANTICIPATED failure (`restore-residue`,
    243 rule 6); anything else on the Phase-1 stack is a bracket inverse that
    claimed G5 infallibility, so its raise is contract-grade
    (`bracket-fault`) — teardown-contract.md, "the two severities"."""
    entry = getattr(disposer, "_revl_entry", disposer)
    if isinstance(entry, _Transactional):
        return _RESTORE_RESIDUE
    if isinstance(entry, _Compensation):
        return _COMPENSATION_RESIDUE
    return _BRACKET_FAULT


class _Compensation:
    """The disposer for one compensation entry (item 247, docs/design/
    teardown-contract.md 'the three entry kinds, one stack'). Registered at
    an `emit ... compensate ...` step, it joins the SAME per-activation LIFO
    disposer stack as bracket and transactional entries — there is no second
    list (the contract's decision 1: the distinction lives in the entry, not
    in a separate structure).

    A compensation offsets an EMISSION that already crossed the boundary
    (mail sent, message published); it cannot be reversed, only offset. Like
    a transactional entry, a clean COMMIT discharges it — it never runs,
    because the emission itself is the deliverable and best-effort cleanup
    on success would be wrong. Unlike a transactional entry, an ABORT does
    NOT run it inline during the Phase-1 unwind: interleaved with the proof
    inverses in one pass, a raising compensation could leave a LATER (older)
    bracket/transactional inverse un-run, which is strictly worse residue
    (teardown-contract.md, "why two phases", reason 1). So `__call__` — the
    Phase-1 encounter, invoked by cordis's own LIFO disposal — never invokes
    `fn`. It only ENQUEUES this entry on the owning frame's
    `_pending_compensations`, in the exact order cordis's reverse-registration
    unwind encounters it (already the correct Phase-2 LIFO order — newest
    compensation first), and returns immediately, a Phase-1 no-op.

    `Frame.install`'s post-unwind hook drains that queue — actually invoking
    `fn` — only after the WHOLE Phase-1 pass has finished, via
    `_run_phase2`. This is the "compensation disposer enqueues itself ...
    and drains the queue in a post-unwind hook" mechanism teardown-
    contract.md names as natural on a cordis tier, where the runtime unwinds
    every disposer in one synchronous stack-position pass."""

    # `_estop_stranded`: see `_Transactional.__slots__` (item 443).
    __slots__ = ("frame", "fn", "discharged", "ran", "failed", "error", "seq",
                 "_escrowed", "component", "method", "stamp", "_estop_stranded",
                 "emission_step")

    def __init__(self, frame: "Frame", fn: Callable[[], Any],
                 method: Optional[str] = None) -> None:
        self.frame = frame
        self.fn = fn
        self.discharged = False   # committed: never runs, deliverable persists
        self.ran = False          # Phase 2: actually invoked (any outcome)
        self.failed = False       # Phase 2: invoked and raised (continue-and-record)
        self.error: Optional[BaseException] = None
        # item 247 gap 2: the offset emission's identity, so a residue record
        # NAMES the crossing it was offsetting on the audit surface (design
        # Decision 2: "the record names the original emission it was offsetting").
        # `component` is the activation the compensation belongs to; `method` is
        # the offsetting call the emitter wrote (from `_named_call_method`).
        self.component: Optional[str] = frame.name
        self.method: Optional[str] = method
        # the WAL discharge-descriptor's `seq` this entry was registered
        # under (mirrors `_Transactional.seq`), or `None` when no
        # WriteAheadLog is attached.
        self.seq: Optional[int] = None
        # item 245: escrowed under a session owner with a pending verdict.
        self._escrowed = False
        self._estop_stranded = False   # item 443
        # item 247 second-pass (F5): process-monotonic registration index, so an
        # escrow with no WAL (every seq is None) still replays LIFO.
        self.stamp = next(_ENTRY_STAMP)
        # issue #1369: the recorded emission this compensation offsets, when
        # the recorder saw it. The recorder pairs the yielded entry by this
        # rather than by the entry's own source line, which it does not have.
        self.emission_step: Any = None

    def __call__(self) -> Any:
        if _hold_for_session(self):
            return None
        if self.frame._committed:
            # commit: discharge. The emission was the deliverable; a
            # best-effort offset on success would be wrong to run.
            self.discharged = True
            self.fn = None
            return None
        # abort, Phase-1 encounter: defer to Phase 2 — do not invoke `fn`
        # here. Enqueueing (rather than running immediately) is what keeps a
        # failing compensation from ever interrupting proof replay.
        self.frame._pending_compensations.append(self)
        return None

    def _run_phase2(self) -> None:
        """Phase 2 only: actually invoke the compensation. Best-effort — it
        catches and records rather than raising, so one failed offset never
        fails the abort and never blocks the remaining ones (teardown-
        contract.md's continue-and-record rule, `compensation-residue`
        severity)."""
        # issue #1504: a compensation is a crossing. Under a halt it is
        # stranded, never run, on every path that reaches it.
        if _estop_poll():
            self.frame._record_estop_stranded(self)
            return
        self.ran = True
        fn, self.fn = self.fn, None
        if fn is None:  # pragma: no cover — single-flight guard
            return
        try:
            fn()
        except BaseException as error:  # noqa: BLE001 — anticipated, best-effort
            self.failed = True
            self.error = error


# ---------------------------------------------------------------------------
# Declared compensations in provide methods, and the UI transaction unit
# ---------------------------------------------------------------------------
#
# ONE registration path for an extern that DECLARES `compensate` (item 254) or
# a computer-use capability (item 522). The emitter decorates every such
# extern with `declared_crossing(...)`, and wraps every provide method that
# can reach one in a call scope (`Frame.call_scope` or, for a computer-use
# method, `Frame.ui_transaction`). Inside a scope the decorator registers the
# extern's declared compensation through `Frame.compensation_method`, the
# same call a site-spelled `emit ... compensate ...` makes, AFTER the host body
# returns (item 247's register-after-fire order), wherever the crossing is
# written: a statement, a `let`, a `return`, an argument, an `if` arm.
#
# Before this, only a site-spelled `emit ... compensate ...` registered in a
# provide method. An extern's declared `compensate` (the item-254 shape, and the
# only form item 522 slice 1 checks) registered nowhere in a method body, so an
# abort could not undo what the program declared undoable.
#
# The ACTIVATION body keeps its own path: its compensations are yielded onto
# cordis's disposer stack so they interleave with brackets (item 247), and the
# decorator is a pass-through while an activation step runs.
#
# The UI transaction unit (issue #1369, docs/design/538-ui-transactions.md §10)
# is a scope that SETTLES on failure. On a clean return nothing changes: the
# entries stay parked on the activation frame like any provide-method entry.
# On a failure the unit settles its OWN entries at once, with the teardown
# contract's two phases scoped to them: witnessed inverses newest first, then
# compensations newest first. The failure then propagates unchanged. A plain
# `call_scope` never settles: a failed call's entries stay parked for the
# activation's verdict, exactly as a site-spelled compensation's always have.
#
# The substrate still performs every crossing, compensations included: they are
# the `@py` bodies of the declared inverses. What revl owns, and what runs here,
# is the order and the membership (538 §3: `compensate` is the phase revl owns).

#: The scope the current task is inside, or None. A context variable and not a
#: module global, so two concurrent tool calls on one frame each see their own
#: scope, and `_CallScope.__exit__` restores the previous value on every path.
_CALL_SCOPE: "contextvars.ContextVar[Optional[_CallScope]]" = contextvars.ContextVar(
    "revl_call_scope", default=None)


class _CallScope:
    """One provide-method call's registration scope: the context manager
    `Frame.call_scope` and `Frame.ui_transaction` return. It records which
    declared crossings started, which one raised, and which witnessed and
    compensation entries this call registered. `settles` is True for a UI
    transaction unit only."""

    __slots__ = ("frame", "name", "settles", "crossed", "failed_step",
                 "transactional", "compensations", "labels", "_token",
                 "_activating")

    def __init__(self, frame: "Frame", name: str, settles: bool) -> None:
        self.frame = frame
        self.name = name
        self.settles = settles
        self.crossed: list = []          # declared crossings started, in order
        self.failed_step: Optional[str] = None
        self.transactional: list = []    # `_Transactional` entries this call registered
        self.compensations: list = []    # `_Compensation` entries this call registered
        self.labels: dict = {}           # id(entry) -> the crossing it offsets
        self._token = None
        self._activating = 0

    def __enter__(self) -> "_CallScope":
        # an activation that starts INSIDE this call (a spawn) registers on its
        # own frame's cordis stack; `declared_crossing` compares depths
        self._activating = len(_ACTIVATING.get())
        self._token = _CALL_SCOPE.set(self)
        return self

    def __exit__(self, exc_type, error, _tb) -> bool:
        _CALL_SCOPE.reset(self._token)
        if exc_type is not None and self.settles:
            self.frame._unwind_ui_unit(self, error)
        return False   # the failure always propagates

    def _register(self, label: str, compensate: Optional[Callable[[], Any]],
                  call: Optional[dict] = None) -> None:
        """Register the crossing's DECLARED compensation on the frame, through
        the same `Frame.compensation_method` a site-spelled one uses."""
        if compensate is None or self.frame._halted:
            return
        entry = self.frame.compensation_method(compensate, call=call,
                                               crossing=label)
        self.labels[id(entry)] = label


def _scope_for(frame: "Frame") -> "Optional[_CallScope]":
    scope = _CALL_SCOPE.get()
    return scope if scope is not None and scope.frame is frame else None


#: issue #1902: one compensation per crossing. A site-spelled `compensate g()`
#: REPLACES the extern's declared one for that crossing; the declared one is
#: the default only when the site spells none. A decorated crossing (below)
#: registers its own compensation, so a site that spells one hands it to the
#: decorator through this variable (`site_compensation`) rather than
#: registering a second entry beside the declared one.
_SITE_COMPENSATION: contextvars.ContextVar = contextvars.ContextVar(
    "_revl_site_compensation", default=None)


class site_compensation:  # noqa: N801 - a runtime name the emitter imports
    """Around one fire of a decorated crossing: the site-spelled compensation
    that crossing registers in place of the one its extern declares
    (issue #1902)."""

    def __init__(self, compensate: Callable[[], Any], *, call: Optional[dict] = None):
        self._site = (compensate, call)
        self._token = None

    def __enter__(self):
        self._token = _SITE_COMPENSATION.set(self._site)
        return self

    def __exit__(self, *exc):
        _SITE_COMPENSATION.reset(self._token)
        return False


def _take_site_compensation():
    """The site-spelled compensation the current fire carries, cleared for the
    host body so a crossing nested inside it keeps its own declared one."""
    site = _SITE_COMPENSATION.get()
    if site is None:
        return None, None
    return site, _SITE_COMPENSATION.set(None)


def declared_crossing(label: str, compensate: Optional[Callable[[], Any]] = None,
                      *, ui: bool = False, call: Optional[dict] = None):
    """Decorator on an extern that declares `compensate`, a computer-use
    capability, or both.

    Outside a call scope, and while an activation step that started inside the
    scope runs, it is a pass-through. Inside a scope it notes the crossing, registers the declared
    `compensate` after the host body returns, and on a raise marks this crossing
    as the step the call failed at.

    A computer-use crossing (`ui=True`) that RAISES still registers its own
    compensation. That is 538 §10's rule for the failing step: a raise says the
    substrate could not confirm the effect, which is not knowing it did not
    land, and a declared inverse that clears a field is correct either way.
    Any other raising crossing registers nothing, item 247's rule: the
    compensation is owed for an emission that crossed.

    When the site spells its own `compensate` (`site_compensation`), that one
    is registered instead of the declared one, by the same rules (issue
    #1902)."""
    def _wrap(fn):
        def _enter():
            scope = _CALL_SCOPE.get()
            if scope is None or len(_ACTIVATING.get()) > scope._activating:
                return None   # no scope, or an activation body: it registers on cordis's stack
            scope.crossed.append(label)
            return scope

        def _owed(site):
            return site if site is not None else (compensate, call)

        def _failed(scope, site):
            if scope.failed_step is None:
                scope.failed_step = label
            if not ui:
                return
            try:
                scope._register(label, *_owed(site))
            except EstopRefused:
                pass   # a halt runs no compensation; the crossing's own raise propagates

        if inspect.iscoroutinefunction(fn):
            async def _declared_crossing_async(*args, **kwargs):
                site, token = _take_site_compensation()
                try:
                    scope = _enter()
                    if scope is None:
                        return await fn(*args, **kwargs)
                    try:
                        value = await fn(*args, **kwargs)
                    except BaseException:
                        _failed(scope, site)
                        raise
                    scope._register(label, *_owed(site))
                    return value
                finally:
                    if token is not None:
                        _SITE_COMPENSATION.reset(token)
            wrapped = _declared_crossing_async
        else:
            def _declared_crossing_sync(*args, **kwargs):
                site, token = _take_site_compensation()
                try:
                    scope = _enter()
                    if scope is None:
                        return fn(*args, **kwargs)
                    try:
                        value = fn(*args, **kwargs)
                    except BaseException:
                        _failed(scope, site)
                        raise
                    scope._register(label, *_owed(site))
                    return value
                finally:
                    if token is not None:
                        _SITE_COMPENSATION.reset(token)
            wrapped = _declared_crossing_sync
        wrapped.__name__ = fn.__name__
        wrapped.__qualname__ = fn.__qualname__
        wrapped.__doc__ = fn.__doc__
        return wrapped
    return _wrap


# ---------------------------------------------------------------------------
# item 245: the session commit protocol (docs/design/245-session-commit.md)
# ---------------------------------------------------------------------------
#
# A session is one driver lifetime = one WAL. The driver registers a
# `SessionOwner` around the session (`set_session_owner`), and every `Frame`
# built while one is registered joins its live-frame registry. The owner holds
# the three session-scoped structures the commit verb derives its GATE TARGET
# from — the deferral queue, the discharge escrow, the live-frame registry —
# never the runtime's per-call current frame (`_FRAME_BY_CTX`).
#
# The owner is context-local (issue #3380), exactly like the trace: the driver
# registers it on its own thread before it drives its loop, every task that
# loop runs copies it, and a second session on another thread has its own.
# When NO owner is registered (`session_owner()` is None), every `Frame`
# behaves byte-identically to the pre-245 world: a clean drain discharges at
# unload (implicit commit), the compatibility clause.

_SESSION_OWNER: "contextvars.ContextVar[Optional[SessionOwner]]" = (
    contextvars.ContextVar("_revl_session_owner", default=None))


def set_session_owner(owner: "SessionOwner") -> None:
    """Register the session's commit-state owner for the frames built next.

    The driver calls this once at session start, before loading the
    composition, so each activation `Frame.__init__` joins the owner's registry.
    Idempotent-ish: replacing an owner mid-session is a caller error, not
    guarded here (one driver owns one session). Registered in the calling
    context: a thread, or an asyncio task and the tasks started from it."""
    _SESSION_OWNER.set(owner)


def clear_session_owner() -> None:
    """Unregister the session owner (the driver calls this at commit/abort/unload
    end). Frames built afterwards in this context get the pre-245
    implicit-commit semantics; a task that copied the owner keeps it."""
    _SESSION_OWNER.set(None)


def session_owner() -> "Optional[SessionOwner]":
    return _SESSION_OWNER.get()


def _hold_for_session(entry: Any) -> bool:
    """Whether a transactional/compensation entry must be HELD now rather than
    discharged or replayed (item 245's escrow). It holds iff its frame has a
    session owner whose verdict is still pending AND the frame is not aborting —
    i.e. this is a MID-SESSION withdrawal (a swap/undo), whose entries wait for
    the session verdict rather than committing at the withdrawal. A held entry
    escrows itself once so the owner disposes it when the verdict settles.

    A terminal teardown (the owner's own commit/abort/unload) sets the verdict
    BEFORE disposing, so nothing holds there — the per-frame `_committed` /
    `_aborting` bits govern discharge-vs-replay exactly as before. An aborting
    frame never holds: its inverses replay immediately."""
    frame = entry.frame
    owner = frame._owner
    if owner is None or owner._verdict is not None or frame._aborting:
        return False
    # `_holding` is the discriminator between the two ways a frame's inverses
    # can run with the verdict still pending. It is set ONLY by `drain`'s
    # mid-session-withdrawal branch (the activation completed and is being torn
    # down while the session continues), never by a mid-ACTIVATION failure
    # (the body raised before `drain` — the classic 243 abort, whose inverses
    # replay immediately). Without this a failed activation under a session
    # owner would wrongly escrow its inverse instead of reverting.
    if not frame._holding:
        return False
    if not entry._escrowed:
        entry._escrowed = True
        owner.escrow(entry)
    return True


# ---------------------------------------------------------------------------
# item 443: the operator E-Stop (docs/design/443-estop.md)
# ---------------------------------------------------------------------------
#
# Every other stop revl has is COOPERATIVE: a teardown replays inverses LIFO
# under the activation's verdict (`commit`/`abort`), faults route through
# residue records, withdrawal propagates to dependents. That is right for a
# composition fault and wrong for an operator emergency: when a human hits the
# button during a runaway loop with irreversible effects in flight, unwinding
# two hundred brackets first is not a safe answer, it is a long one.
#
# So the E-Stop is a THIRD verdict, `halted` (`formal/RevL/Semantics.lean`,
# `Verdict.halted`), and its whole content is what it does NOT do:
#
#   * it replays no inverse             (`RevL.G7.estop_replays_nothing`)
#   * it discharges no entry            (`RevL.G7.estop_discharges_nothing`)
#   * it STRANDS every registered entry (`RevL.G7.estop_strands_everything`)
#
# Stranded is the third disposition: registered, not run, and NOT dropped —
# the inverse descriptor and the witness are KEPT, which is the exact opposite
# of a discharge, because `revl recover` is what reads them back. An E-Stop is
# deliberately shaped to look like a CRASH to the recovery path, since revl
# already has a proven answer for a crash.
#
# The halt violates G7's LIFO-completeness and R4's no-residue BY DESIGN, so
# the system records what it did not unwind instead of pretending it did.

_ESTOP_LATCH_ENV = "REVL_ESTOP_LATCH"

#: The ambient read-only latch (issue #2758): the drift control's narrowing
#: response. An explicit path may also be armed with `arm_read_only_latch`.
_READ_ONLY_LATCH_ENV = "REVL_READ_ONLY_LATCH"

#: The merged residue schema's two E-Stop `kind` discriminators (docs/design/
#: teardown-contract.md, "The merged residue schema"). `estop-stranded` is a
#: registered entry whose inverse or compensation was NEVER ATTEMPTED;
#: `estop-ambiguous` is the at-most-one crossing that was already dispatched
#: when the latch was read and whose outcome is therefore UNKNOWN — item 440's
#: ambiguous tier, reached deliberately rather than by accident.
_ESTOP_STRANDED = "estop-stranded"
_ESTOP_AMBIGUOUS = "estop-ambiguous"

#: The engaged halt, or None. Process-global by construction: an E-Stop that
#: only stopped one activation would not be a stop.
_ESTOP: Optional[dict] = None

#: An explicit cross-process latch path (`revl run --estop-latch`), or None to
#: fall back to `REVL_ESTOP_LATCH`. `revl estop` creates the file; every
#: crossing seam stats it, so an operator in another terminal can halt a
#: running composition without a control socket.
_ESTOP_LATCH: Optional[str] = None

#: An explicit read-only latch path (`arm_read_only_latch`), or None to fall
#: back to `REVL_READ_ONLY_LATCH`. The drift monitor writes the file when it
#: fires the `read-only` response; every EFFECTFUL crossing seam refuses while
#: it is present, while a pure read still proceeds (issue #2758).
_READ_ONLY_LATCH: Optional[str] = None

#: The crossings currently DISPATCHED and unconfirmed, innermost last. At most
#: one is unconfirmed per activation at any instant, which is what bounds the
#: halt's ambiguity to a single record (`RevL.G7.halt_ambiguity_is_at_most_one`).
_INFLIGHT: list = []

#: Every live activation frame, weakly held so a torn-down one falls out. The
#: halt walks this to build its inventory.
_LIVE_FRAMES: "weakref.WeakSet" = weakref.WeakSet()

#: Guards the halt's shared state (issue #1487): `_ESTOP`, `_INFLIGHT` and
#: every ADD to `_LIVE_FRAMES`. `estop` may be called from any thread (a
#: signal handler, a watchdog, a transport's request thread) while other
#: threads build frames and dispatch crossings. Without it, the walk of
#: `_LIVE_FRAMES` raised "Set changed size during iteration" when a frame was
#: added mid-walk, and two halts could both pass the `_ESTOP is None` check.
#: Re-entrant, because the walk calls into frames that may consult it. A weak
#: set's own removals (a frame collected mid-walk) are already deferred by the
#: set while it is being iterated; only an add can race the walk.
_ESTOP_LOCK = threading.RLock()


def _live_frames() -> list:
    """A snapshot of the live frames, taken under the halt lock."""
    with _ESTOP_LOCK:
        return list(_LIVE_FRAMES)


def fail_error(message) -> RuntimeError:
    """What a `fail` step raises (issue #2378): a plain RuntimeError, marked.

    The marker is what lets the lifecycle driver tell a `fail` the author wrote
    from any other RuntimeError an activation can raise (a host stub's refusal,
    a runtime guard, a host body's own `raise`). The error is an ordinary
    RuntimeError in every other respect: its type, its traceback line and its
    pickling are unchanged.

    The message is funnelled through `confidential.redact_text` before the
    exception is built (issue #3141). A `fail` step is a disclosure sink: its
    text is recorded on the FAILED fiber and read back by `revl_load` and
    `revl_state`, and the lifecycle driver prints it. A remembered `Secret[T]`
    value is replaced wherever it appears in the sentence, so `fail
    config.token` and `fail "x" + config.token` both carry the placeholder
    while the surrounding diagnostic survives. The check is exact-valued, so a
    `fail` that mentions no registered secret is byte-identical."""
    if isinstance(message, str):
        message = confidential.redact_text(message)
    err = RuntimeError(message)
    err._revl_activation_fail = True
    return err


class EstopRefused(RuntimeError):
    """`estop()` was called without operator authority.

    The whole point of the E-Stop is that a composition (or an agent driving
    one) may not invoke it on itself: it is held as an OPERATOR authority
    (item 55, `docs/operator-capabilities.md`, the `estop` verb). There is
    deliberately no in-language surface for it — no extern, no stdlib binding
    — and this refusal is the defensive twin for an embedding that reaches the
    module function directly."""


class EstopHalted(RuntimeError):
    """Raised at a boundary-crossing seam once an E-Stop is engaged.

    This is the "stop dispatching NEW crossings immediately" half. It is NOT a
    fault the composition may catch and route through the normal teardown: the
    halt is already engaged when this raises, so every disposer the unwind
    reaches is stranded rather than replayed."""

    def __init__(self, where: str) -> None:
        halt = _ESTOP or {}
        super().__init__(
            f"E-STOP engaged — `{where}` was refused. "
            f"reason: {halt.get('reason', 'operator halt')}; "
            f"operator: {halt.get('operator', 'unknown')}. "
            "The instance is dead: reconcile with `revl recover --wal <file>` "
            "(item 443); there is no resume.")
        self.where = where
        self.halt = dict(halt)


class ReadOnlyRefused(RuntimeError):
    """Raised at an effectful crossing seam while a drift control has narrowed
    the composition to read-only (issue #2758).

    Deliberately NOT an `EstopHalted`: the instance is alive, its reads still
    work, and nothing is stranded. Only a crossing that could change the world
    is refused. The refusal happens BEFORE the host body runs, the same seam
    `estop_gated` uses, so a read-only hold cannot leak one effect while the
    control is arming."""

    def __init__(self, where: str, record: Optional[dict] = None) -> None:
        hold = record or {}
        super().__init__(
            f"READ-ONLY engaged: `{where}` was refused. "
            f"reason: {hold.get('reason', 'drift control: read-only')}; "
            f"operator: {hold.get('operator', 'unknown')}. The composition may "
            "still read; a fresh admission or an operator clearing the latch is "
            "the way back (issue #2758).")
        self.where = where
        self.record = dict(hold)


def arm_estop_latch(path: Optional[str]) -> None:
    """Point the crossing seams at a cross-process E-Stop latch file.

    `revl run --estop-latch PATH` calls this; `REVL_ESTOP_LATCH` is the
    ambient equivalent for a host this flag does not reach (`revl mcp serve`,
    an embedder). Passing None disarms the explicit path and falls back to the
    environment."""
    global _ESTOP_LATCH
    _ESTOP_LATCH = path


def estop_latch_path() -> Optional[str]:
    """The latch file this process watches, or None."""
    return _ESTOP_LATCH or (os.environ.get(_ESTOP_LATCH_ENV) or None)


def arm_read_only_latch(path: Optional[str]) -> None:
    """Point the NEW effectful crossing seams at a cross-process read-only hold.

    The drift monitor (`revl.drift_monitor`) writes the file when it fires the
    `read-only` response; a host may also arm the path explicitly. Passing None
    disarms the explicit path and falls back to `REVL_READ_ONLY_LATCH`. No hold
    armed means no extra open at any crossing, so a run that never engages drift
    control is byte-identical."""
    global _READ_ONLY_LATCH
    _READ_ONLY_LATCH = path


def read_only_latch_path() -> Optional[str]:
    """The read-only latch file this process watches, or None."""
    return _READ_ONLY_LATCH or (os.environ.get(_READ_ONLY_LATCH_ENV) or None)


def _read_only_latch_record() -> Optional[dict]:
    """The read-only hold at the latch path, or None when no latch is armed.

    Same fail-closed rule as `_latch_record` and `revl.drift_monitor.
    read_read_only`: a latch that exists but does not parse, or cannot be read,
    still narrows authority. Only a genuinely absent latch (FileNotFoundError)
    reads as absent; a corrupted hold that could be read as "no hold" would let
    a drift response be switched off by damaging one file."""
    path = read_only_latch_path()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None
    except OSError:
        return {"readOnly": True, "reason": "read-only latch (unreadable)",
                "operator": "unknown"}
    except (ValueError, TypeError):
        return {"readOnly": True, "reason": "read-only latch (unreadable)",
                "operator": "unknown"}
    if not isinstance(record, dict):
        return {"readOnly": True, "reason": "read-only latch (unreadable)",
                "operator": "unknown"}
    return record


def read_only_engaged() -> bool:
    """Whether a drift control has narrowed this process to read-only."""
    return _read_only_latch_record() is not None


def _read_only_check(where: str) -> None:
    """The effectful seam: refuse a new crossing while the read-only hold is in
    force. Reads do not come through here, so the narrowing is exactly "no new
    world-changing crossing" rather than a second E-Stop."""
    record = _read_only_latch_record()
    if record is not None:
        raise ReadOnlyRefused(where, record)


def _latch_record() -> Optional[dict]:
    """The halt an operator wrote to the latch file, or None when the latch is
    absent. A latch that exists but does not parse still HALTS: a malformed
    emergency stop is still an emergency stop, and failing open here would be
    the one failure mode this feature exists to prevent. The same reasoning
    covers a latch we cannot READ (EACCES on changed permissions, EISDIR on a
    path turned into a directory): an existing-but-unreadable latch is not an
    absent one, so only a genuinely absent latch (FileNotFoundError) reads as
    not-halted — every other OSError fails CLOSED. Kept byte-for-byte in step
    with `revl.estop.read_latch`, which the CLI and conductor read through."""
    path = estop_latch_path()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None
    except OSError:
        return {"reason": "operator halt (unreadable latch file)",
                "operator": "unknown"}
    except (ValueError, TypeError):
        return {"reason": "operator halt (unreadable latch file)",
                "operator": "unknown"}
    if not isinstance(record, dict):
        return {"reason": "operator halt (unreadable latch file)",
                "operator": "unknown"}
    return record


def estop_engaged() -> bool:
    """Whether a halt is in force — in this process, or on the latch file an
    operator in another terminal just wrote."""
    if _ESTOP is not None:
        return True
    return _latch_record() is not None


def estop_state() -> Optional[dict]:
    """The engaged halt record, or None. The in-flight inventory lives here."""
    return None if _ESTOP is None else dict(_ESTOP)


def clear_estop() -> None:
    """Drop the halt. For test isolation and for a host that has finished
    reconciling and is starting a FRESH process-level session — never a
    resume: the halted instance stays dead (item 443, open question 3)."""
    global _ESTOP
    with _ESTOP_LOCK:
        _ESTOP = None
        _INFLIGHT.clear()


def _estop_check(where: str) -> None:
    """The crossing seam. Refuse to dispatch anything new once the halt is
    engaged, and engage it here when the latch file says an operator did.

    Cost is one `open()` on the latch path per crossing, and nothing at all
    when no latch is armed — which is the default, so a composition that never
    arms one is byte-identical to the pre-443 runtime."""
    if _estop_poll():
        raise EstopHalted(where)


def _estop_poll() -> bool:
    """Whether a halt is in force, engaging it first when the latch file says
    an operator armed one. The one read every crossing path makes before a host
    body runs: `_estop_check` raises on it, a teardown path strands on it."""
    if _ESTOP is None:
        record = _latch_record()
        if record is None:
            return False
        estop(record.get("reason") or "operator halt",
              operator=record.get("operator") or "unknown", _from_latch=True)
    return True


def estop_gated(name: str):
    """Decorator the emitter puts on every extern whose body crosses a boundary
    (class `emission`, `witnessed` or `acquire`), so the E-Stop is checked
    BEFORE the host body runs, whatever position the call is written in
    (issue #1504). Before this, a direct `emit extern(..)` never checked, and a
    witnessed effect was refused only after its body had run, at the
    registration of its inverse. An async extern is checked when its coroutine
    starts, before its first instruction."""
    def _wrap(fn):
        if inspect.iscoroutinefunction(fn):
            async def _gated_async(*args, **kwargs):
                _estop_check(name)
                _read_only_check(name)
                return await fn(*args, **kwargs)
            wrapped = _gated_async
        else:
            def _gated(*args, **kwargs):
                _estop_check(name)
                _read_only_check(name)
                return fn(*args, **kwargs)
            wrapped = _gated
        wrapped.__name__ = fn.__name__
        wrapped.__qualname__ = fn.__qualname__
        wrapped.__doc__ = fn.__doc__
        return wrapped
    return _wrap


class _InFlight:
    """Marks one dispatched, unconfirmed crossing for the duration of the call.

    If the halt lands inside the `with`, this descriptor becomes the halt's
    single `estop-ambiguous` record: the call MAY have landed and the runtime
    says so rather than guessing (item 440's ambiguous tier, item 309's spent
    at-most-once attempt). It never becomes a stranded record — stranding
    means "never attempted", and this one was."""

    __slots__ = ("descriptor",)

    def __init__(self, **descriptor: Any) -> None:
        self.descriptor = descriptor

    def __enter__(self) -> "_InFlight":
        with _ESTOP_LOCK:
            _INFLIGHT.append(self.descriptor)
        return self

    def __exit__(self, *_exc: Any) -> None:
        with _ESTOP_LOCK:
            try:
                _INFLIGHT.remove(self.descriptor)
            except ValueError:  # pragma: no cover — a halt already drained it
                pass


def _estop_record(kind: str, *, component: Optional[str], method: Optional[str],
                  seq: Any, reason: str, entry_kind: str,
                  referent: Optional[str] = None) -> dict:
    """One E-Stop residue fact, in the merged residue schema (docs/design/
    teardown-contract.md). `estop-stranded` is `not-attempted` with a null
    `attempted.call`; `estop-ambiguous` is attempted with outcome `unknown`."""
    ambiguous = kind == _ESTOP_AMBIGUOUS
    return {
        "kind": kind,
        "state": "unresolved",
        "component": component,
        "method": method,
        "seq": seq,
        "entry": entry_kind,
        "attemptedFlag": ambiguous,
        "attempted": {"call": method, "phase": 0} if ambiguous else None,
        "outcome": "unknown" if ambiguous else "not-attempted",
        "referent": referent,
        "error": {
            "type": "estop",
            "message": (f"operator halt: {reason} — this crossing was in "
                        "flight when the latch was read, so it MAY have landed")
            if ambiguous else
            (f"operator halt: {reason} — registered and never unwound, "
             "the obligation is still owed"),
        },
        "hint": ("re-issue only if the crossing declared an idempotency key "
                 "(item 309); otherwise finish it by hand — a second attempt "
                 "cannot be proven safe")
        if ambiguous else
        "replayed by `revl recover --wal <file>` from its WAL descriptor",
    }


def estop(reason: str = "operator halt", *, operator: Optional[str] = None,
          _from_latch: bool = False) -> dict:
    """Engage the E-Stop. Idempotent: a second call returns the first halt.

    What this DOES: flips the process-global latch (so every crossing seam
    refuses from the next instruction onward), marks every live frame halted
    (so every disposer the unwind reaches is stranded, not replayed), snapshots
    the crossings that were already dispatched as `estop-ambiguous`, and
    enumerates every entry it can name as `estop-stranded`.

    What this does NOT do, and must not: run an inverse, run a compensation,
    flush a deferred emission, write a discharge record, or tear anything down.
    Its cost is one latch flip plus the walk of the live frames — never the
    cost of a teardown, which is the entire reason the verb exists.

    Safe from any thread (issue #1487): the whole halt is one critical section
    under `_ESTOP_LOCK`, so concurrent callers get the SAME halt record, the
    walk never sees the frame set change under it, and a frame built while a
    halt is in progress either is walked or is born halted."""
    with _ESTOP_LOCK:
        return _estop_locked(reason, operator=operator, _from_latch=_from_latch)


def _estop_locked(reason: str, *, operator: Optional[str],
                  _from_latch: bool) -> dict:
    global _ESTOP
    if _ESTOP is not None:
        return dict(_ESTOP)
    if not _from_latch and not (isinstance(operator, str) and operator.strip()):
        raise EstopRefused(
            "an E-Stop is an operator authority: it needs an operator token "
            "(item 55's `estop` verb). A composition may not halt itself — "
            "that is the whole point (item 443)")
    now = time.time()
    reason = reason or "operator halt"
    # Snapshot BEFORE marking anything: these calls are already out.
    ambiguous = [
        _estop_record(_ESTOP_AMBIGUOUS, component=d.get("component"),
                      method=d.get("method"), seq=d.get("seq"), reason=reason,
                      entry_kind=d.get("entry") or "crossing",
                      referent=d.get("referent"))
        for d in list(_INFLIGHT)]
    stranded: list = []
    activations: list = []
    for frame in list(_LIVE_FRAMES):   # the caller holds `_ESTOP_LOCK`
        if getattr(frame, "_halted", False):
            continue
        frame._halted = True
        records = frame._strand_registered(reason)
        stranded.extend(records)
        activations.append({"component": frame.name, "stranded": len(records)})
    _ESTOP = {
        "halted": True,
        "verdict": "halted",
        "reason": reason,
        "operator": operator or "unknown",
        "at": now,
        "activations": activations,
        "inFlight": ambiguous,
        "stranded": stranded,
        # item 443, open question 3: the instance is DEAD. The body was cut
        # mid-step and the runtime cannot know whether the in-flight crossing
        # landed, so re-entering it would be exactly the "pretend it did not
        # happen" the honest semantics forbids.
        "resumable": False,
        "reconcile": "revl recover --wal <file>",
    }
    _record(f"estop {reason}")
    return dict(_ESTOP)


def estop_from_latch() -> Optional[dict]:
    """Engage the halt IF an operator has armed the latch; return the halt
    record, or None when no latch is armed.

    `_estop_check` engages the latch LAZILY, at the next crossing, which is
    exactly right for a busy process: it costs nothing until something is
    about to cross. But a process parked on its stop event crosses nothing, so
    it would notice the emergency stop only when work next arrived — which is
    the moment it is too late. A watcher (`revl._process_runner`) calls this on
    a timer so an idle process halts on the BUTTON rather than on its next
    request. It is the same halt either way: idempotent, and still refusing to
    run without the operator authority the latch carries."""
    if _ESTOP is not None:
        return dict(_ESTOP)
    record = _latch_record()
    if record is None:
        return None
    return estop(record.get("reason") or "operator halt",
                 operator=record.get("operator") or "unknown", _from_latch=True)


def estop_residue() -> list:
    """Every E-Stop residue record accumulated so far: the entries named at the
    halt, plus the ones the unwind stranded afterwards at `Frame._guard`.

    The two halves are both real. A witnessed mutation, a compensation and an
    acquired resource are NAMEABLE from the frame at halt time; an emitted
    bracket disposer is a bare `lambda: <undo>` living in the cordis disposable
    list, reachable only as the unwind hands it to the frame's guard. So the
    inventory is built at the halt and COMPLETED as the process unwinds, and
    this is the merged view."""
    if _ESTOP is None:
        return []
    out = list(_ESTOP["inFlight"]) + list(_ESTOP["stranded"])
    for frame in _live_frames():
        out.extend(getattr(frame, "estop_residue", []))
    return out


class Frame:
    """One component activation's effect accumulator.

    The emitted ``apply`` creates a fresh ``Frame`` per activation and
    installs the component body as a single ``ctx.effect`` generator.  The
    generator's final ``yield frame.drain`` places the drain at the *top* of
    the runtime's LIFO disposer stack, so inverses accumulated after
    activation (provide-method ``effect`` steps, adopted below) are undone
    first, newest first, before the activation-time inverses run — exact
    component-level LIFO on a runtime that is only per-effect LIFO.

    Every inverse still lives in a genuine ``ctx.effect``; disposal is the
    runtime's single-flight ``FiberEffect``, so drain and the fiber's own
    unload pass can both reach a wrapper without ever double-freeing it.

    Empirically the fiber's unload already starts disposals newest-first
    (``DisposableList.clear()`` reverses), so with synchronous undos the
    drain usually finds the adopted effects disposed and no-ops.  That
    ordering is an implementation detail the cordis README explicitly
    disclaims ("LIFO ordering is preserved only within a single effect's
    yielded disposers"); the drain turns R1 from a property of that detail
    into a property of the documented per-effect contract.  See REPORT.md.
    """

    def __init__(self, ctx: Any, name: str) -> None:
        self.ctx = ctx
        self.name = name
        # issue #2688: the declared-budget meters, one counter per capability
        # declaration spelling (the token the emitter passed with its canonical
        # ceilings), all scoped to this activation. Empty until a crossing
        # declares a budget, so a budget-free component allocates three dicts
        # and never touches them.
        self._ceiling_calls: dict = {}
        self._ceiling_bytes: dict = {}
        self._ceiling_started: dict = {}
        self._adopted: Any = _Adopted()
        # issue #3968: the tasks this activation's provide methods started
        # (`let t = start …`), in start order, and the ones that failed with
        # nobody reading the failure, collected when the frame is disposed.
        # The cancel-all disposer is adopted lazily, at the first `start`, so
        # a task-free program adopts nothing new.
        # A dict as an insertion-ordered set: a settled task removes itself.
        self._tasks: dict = {}
        self._tasks_adopted: bool = False
        # set once this activation is being torn down: nothing starts after
        self._closed: bool = False
        self.task_residue: list = []
        # item 243 (docs/design/243-witnessed-externs.md): the transactional
        # entries this activation registered, in registration order. A witnessed
        # effect is NOT a bracket — its inverse replays on ABORT ONLY and is
        # DISCHARGED (skipped, witness GC'd) on a clean successful unload, where
        # the mutation itself is the deliverable and must persist. `_committed`
        # is the abort-vs-commit discriminator: it flips True the moment `drain`
        # runs, and `drain` runs iff the body reached its final `yield` (a clean
        # unload). A mid-activation abort never yields `drain`, so cordis unwinds
        # the already-collected disposers with `_committed` still False and the
        # transactional inverse replays exactly like a bracket. Kept for
        # introspection (fault/residue proofs); the disposer reads `_committed`.
        self._transactional: list = []
        self._committed: bool = False
        # item 318 (docs/design/243-witnessed-externs.md): the transactional
        # entries a PROVIDE-METHOD registered (a per-tool-call witnessed fs
        # mutation), as opposed to the activation body's own. A method body has
        # no body generator to `yield` a disposer into, and adopting it as a
        # sibling `ctx.effect` is UNSOUND: cordis disposes an adopted effect
        # BEFORE the body effect's final `yield _revl_frame.drain` runs, so the
        # disposer would observe `_committed` still False on a CLEAN unload and
        # wrongly replay (revert) the deliverable. So a method-registered
        # transactional entry is NOT a cordis disposer; it is parked here and
        # disposed by `drain` itself, once `_committed`/`_aborting` are settled,
        # so it observes the correct commit-vs-abort bit by construction. Each
        # entry is also appended to `_transactional` above so the WAL discharge
        # record (`drain`) and fault/residue introspection cover it uniformly.
        self._deferred_transactional: list = []
        # item 318: the abort discriminator for a component that already
        # activated cleanly. `_committed` (flipped by `drain`) answers "did the
        # ACTIVATION body complete"; a per-tool-call mutation runs AFTER
        # activation, so on any later teardown `drain` runs and would always
        # commit it. A session-level reject (item 245's explicit commit/abort
        # UX drives this) sets `_aborting` BEFORE teardown; `drain` then leaves
        # `_committed` False, so both the activation-body transactional entries
        # (cordis disposers reading `_committed`) and the method-registered
        # deferred entries replay and the mutations revert, residue-free.
        self._aborting: bool = False
        # item 247 (docs/design/teardown-contract.md): the compensation
        # entries this activation registered, in registration order — kept
        # for introspection, same role as `_transactional` above. The actual
        # Phase-2 queue is `_pending_compensations`, populated as `_Compensation`
        # disposers are encountered during an abort's Phase-1 unwind (see
        # `_Compensation.__call__`) and drained by `_drain_phase2` after
        # `install`'s `ctx.effect(...)` call re-raises the body's failure.
        self._compensations: list = []
        # item 247 (method-body compensate remainder) (docs/design/teardown-contract.md): the compensation entries
        # a PROVIDE-METHOD registered (`emit ... compensate ...` in a method
        # body), the compensation analog of `_deferred_transactional` above. Like
        # a method-registered transactional inverse, a method-body compensation
        # has NO body generator to yield its `_Compensation` disposer into, and
        # adopting it as a sibling `ctx.effect` is UNSOUND: cordis disposes an
        # adopted effect BEFORE the body's `drain`, so the bare disposer would
        # run on a CLEAN unload — firing the offset after a successful commit and
        # destroying the deliverable the emission was (the item 247 bug this
        # closes, left in place for the method-body site). So the entry is parked
        # here and disposed by `drain` once `_committed`/`_aborting` is settled:
        # DISCHARGED on commit, ENQUEUED for Phase 2 on abort (drained after every
        # proof inverse, exactly as the activation-body compensation is). Each
        # entry also joins `_compensations` above so the WAL discharge record and
        # residue introspection cover it uniformly.
        self._deferred_compensations: list = []
        self._pending_compensations: list = []
        # item 522 slice 3 (issue #1369): one record per UI transaction unit
        # that failed on this activation, in the order they failed. Written by
        # `_unwind_ui_unit`; a unit that returned cleanly writes nothing.
        self.ui_transaction_runs: list = []
        # issue #1945: the journal stack from before the effect bracket now
        # running its forward write, until `_guard` takes it (None: none open),
        # and every (map, key) this frame's brackets touched, with the value
        # before the frame's first write to it.
        self._open_journal: Any = None
        self._journal: dict = {}
        # issue #3304: the (map, key) slots the open bracket's forward write
        # journaled, each with what the key was then (`_Write`; None: no
        # bracket opened since the last adopt), and the slots whose newest
        # adopted record is an absolute table inverse with only such records
        # adopted since, each with that record: (effect, its place in
        # `_adopted`, its `_Write`) (`adopt_bracket`, `adopt_remove`)
        self._bracket_slots: Optional[dict] = None
        self._coalesce: dict = {}
        # Phase-2 residue (teardown-contract.md's `compensation-residue`):
        # one record per compensation that raised or was skipped past the
        # budget. Best-effort introspection for this activation; the merged
        # G8 audit surface (246) is a separate, later consumer.
        self.compensation_residue: list = []
        # the Phase-2 bound, read ONCE here at activation (teardown-
        # contract.md's config surface: "read once at activation" so a
        # change mid-run cannot move an already-aborting activation's
        # deadline). `_compensation_budget_s` is `None` for "no bound".
        # `_compensation_per_call_ms` is read for config-surface parity
        # across tiers but UNUSED here: python has no in-call preemption of
        # a synchronous host call (teardown-contract.md's per-tier table),
        # so only the between-compensation check (`_compensation_budget_s`)
        # is enforceable on this tier.
        self._compensation_budget_s = _read_bound_seconds(
            _COMPENSATION_BUDGET_ENV, _COMPENSATION_BUDGET_DEFAULT_MS)
        self._compensation_per_call_ms = os.environ.get(_COMPENSATION_PER_CALL_ENV)
        # item 443: the operator E-Stop. `_halted` is the THIRD verdict
        # (`RevL.Semantics.Verdict.halted`), and unlike `_committed`/`_aborting`
        # it does not select which entries replay — it selects that NONE do.
        # Every disposer the unwind reaches while this is set is STRANDED:
        # skipped without running and WITHOUT discharging, so the inverse
        # descriptor and the witness survive for `revl recover` to read back.
        self._halted: bool = False
        # the E-Stop records this frame's unwind produced AFTER the halt, i.e.
        # the disposers that were not nameable at halt time (an emitted bracket
        # is a bare `lambda: <undo>` in the cordis disposable list). The
        # halt-time half lives on the halt record itself; `runtime.estop_residue()`
        # merges the two.
        self.estop_residue: list = []
        # stateful host resources this activation acquires (`Map.new()`, …), in
        # acquisition order — the instance's migratable state for a hot-swap
        # (see the state-migration section above). Populated by
        # `_register_resource` while `_body` runs, under `install`'s hook.
        self._resources: list = []
        # item 245: the session commit-state owner (docs/design/245-session-commit.md),
        # or None. When set (a driver registered one via `set_session_owner`)
        # this frame joins the owner's live-frame registry — the commit verb's
        # gate target — and its transactional/compensation discharge defers to
        # the session verdict instead of the activation's own clean unload. None
        # is the compatibility clause: drain discharges at unload, byte-identical
        # to the pre-245 world.
        self._owner: "Optional[SessionOwner]" = _SESSION_OWNER.get()
        if self._owner is not None:
            self._owner.register_frame(self)
        # item 245: set by `drain`'s mid-session-withdrawal branch, so the
        # activation-body inverses that unwind after `drain` escrow themselves
        # (see `_hold_for_session`). Never set by a mid-activation failure.
        self._holding = False
        _bind_frame(ctx, self)  # so a SpawnHandle can find this frame
        # item 334 (instance migration under recording): the emitted body is
        # handed a `_RecordingContext` wrapper when the WAL is on, but a
        # `SpawnHandle` holds the RAW fiber context and looks the frame up by
        # it, so a frame bound only under the wrapper made `capture_state`
        # report an empty resource vector and a hot-swap through
        # `Gate.propose` drop the live instance's state. `_bind_frame` stores
        # the frame on the RAW context, which both spellings resolve to.
        # An emitted `apply` resolves its config immediately before building
        # the Frame, so this is where the resolution finally learns which
        # component it belongs to (ConfigSchema itself is name-less in
        # emitted output, and emitted output must stay byte-identical).
        self.config = _flush_config_trace(name)
        # issue #1487: published to the halt LAST, once every attribute the
        # halt's walk reads exists, and under the halt lock, so a concurrent
        # halt either walks this frame whole or has already finished, in which
        # case the frame is born halted instead of escaping the inventory.
        # Registering it earlier let a halt on another thread walk a frame
        # whose `_resources` did not exist yet.
        with _ESTOP_LOCK:
            _LIVE_FRAMES.add(self)
            if _ESTOP is not None:
                self._halted = True

    def _meter_ceilings(self, declarations: tuple, payload: "Optional[int]") -> None:
        """Meter one host-extern crossing against the ceilings it declares.

        All-or-nothing: every declaration is CHECKED first and the counters are
        committed only when no ceiling is crossed, so a refused crossing neither
        spends a `calls` use nor charges its payload bytes. `payload` is the
        canonical payload-byte count, measured for every budgeted crossing so
        the audit record can report observed bytes alongside calls and elapsed.

        Semantics (named rather than implied, so the trace is readable):
        * `calls` counts crossings per capability declaration per activation;
          the crossing that would be number `limit + 1` is refused.
        * `size` accumulates the canonical payload bytes per activation; the
          crossing whose payload would take the total past `limit` is refused
          before the host body runs, so the over-budget payload is never used.
        * `time` is a deadline anchored at the capability's FIRST crossing in
          the activation, measured on `_ceiling_now()` (monotonic, ms limits).
          It is checked before every crossing, and again when the crossing
          returns (`_check_time_ceilings`): a synchronous host call cannot be
          preempted mid-call on this tier, so a call that itself overran faults
          on return rather than never."""
        now = _ceiling_now()
        planned = []
        for token, limits in declarations:
            calls_observed = self._ceiling_calls.get(token, 0) + 1
            limit = limits.get("calls")
            if limit is not None and calls_observed > limit:
                self._refuse_ceiling(token, "calls", limit, calls_observed)
            size_observed = self._ceiling_bytes.get(token, 0) + (payload or 0)
            limit = limits.get("size")
            if limit is not None and size_observed > limit:
                self._refuse_ceiling(token, "size", limit, size_observed)
            started = self._ceiling_started.get(token)
            if started is None:
                started = now
            limit = limits.get("time")
            if limit is not None and (now - started) * 1000.0 > limit:
                self._refuse_ceiling(token, "time", limit,
                                     int((now - started) * 1000.0))
            observed = {"calls": calls_observed, "size": size_observed,
                        "time": int((now - started) * 1000.0)}
            planned.append((token, limits, observed, started))
        for token, limits, observed, started in planned:
            self._ceiling_calls[token] = observed["calls"]
            self._ceiling_bytes[token] = observed["size"]
            self._ceiling_started.setdefault(token, started)
            parts = " ".join(f"{kind}={observed[kind]}/{int(limit)}"
                             for kind, limit in limits.items())
            _record(f"ceiling {token} {parts}")

    def _refuse_ceiling(self, token: str, kind: str, limit: int,
                        observed: int) -> None:
        """Record the crossing that spent the budget, then raise the named
        fault. The trace line is the refusal's own, so a trace shows the
        observed count that crossed rather than only the successes before it."""
        _record(f"ceiling {token} {kind}={observed}/{int(limit)} refused")
        raise CeilingExceeded(token, kind, int(limit), observed, self.name)

    def _check_time_ceilings(self, declarations: tuple) -> None:
        """The after-the-call half of a `time` ceiling.

        A synchronous host body cannot be preempted on this tier, so a call
        that ITSELF overran the deadline is caught when it returns rather than
        never: the crossing faults and the activation does not continue on a
        spent deadline. The before-the-crossing check in `_meter_ceilings`
        still refuses a crossing whose deadline is already spent, so the next
        crossing never starts."""
        now = _ceiling_now()
        for token, limits in declarations:
            limit = limits.get("time")
            if limit is None:
                continue
            started = self._ceiling_started.get(token)
            if started is None:
                continue
            elapsed = int((now - started) * 1000.0)
            if elapsed > limit:
                self._refuse_ceiling(token, "time", limit, elapsed)

    def _ceiling_observations(self, declarations: tuple) -> dict:
        """The observed counts behind this activation's metered declarations.

        Returned as `{token: {"calls": n, "bytes": n, "elapsed": ms}}`, the
        runtime half of the audit record: the static `revl audit --json`
        surface carries the DECLARED ceiling spelling, while this carries what
        the run actually counted, so a reviewer can tell "never reached" from
        "enforced within budget" from "refused". `bytes` is the canonical
        payload-byte total (the `size` ceiling's observed quantity) and
        `elapsed` is monotonic milliseconds since the token's first crossing,
        0 before it has one. Called only for a budgeted crossing, so an
        undeclared one allocates nothing extra."""
        now = _ceiling_now()
        observed = {}
        for token, _limits in declarations:
            started = self._ceiling_started.get(token)
            observed[token] = {
                "calls": self._ceiling_calls.get(token, 0),
                "bytes": self._ceiling_bytes.get(token, 0),
                "elapsed": (0 if started is None
                            else int((now - started) * 1000.0)),
            }
        return observed

    def install(self, body: Callable) -> Any:
        """Install the component body (a generator function) as one effect.

        The body is wrapped so this frame is the *current activation* while its
        steps run — that is how a `Map.new()` in the body attributes itself to
        this instance's migratable state. The wrapper re-yields every value
        untouched (including `frame.drain` and any probe-tagged disposer), so
        the LIFO/R1 contract and fault-probe instrumentation are unchanged; it
        only brackets each step with a push/pop of the activation stack.

        item 247: this is also the Phase-2 POST-UNWIND HOOK (teardown-
        contract.md's "the phase split ... by having the compensation disposer
        enqueue itself when invoked during an abort unwind and draining the
        queue in a post-unwind hook"). A synchronous mid-body failure runs the
        WHOLE Phase-1 pass — every bracket/transactional inverse AND every
        `_Compensation.__call__` Phase-1 encounter (which only enqueues, never
        invokes) — inside cordis's own `_fail_setup`, before it re-raises out
        of `self.ctx.effect(...)`. So catching here is exactly "after Phase 1
        has fully completed": `_drain_phase2` now runs every enqueued
        compensation, best-effort, before the original failure propagates.
        Known limitation, honestly not hidden: an ASYNC body's mid-activation
        failure unwinds through cordis's asynchronous single-flight dispose
        path instead of this synchronous one, so this hook does not fire for
        it and any compensations it registered stay enqueued, undrained — py
        preemption is "none" (teardown-contract.md's per-tier table); the
        sync activation path this hook covers is the one every existing
        witnessed/compensate test and the exit-test proof drive."""
        probe = _fault_probe
        if probe is not None and probe.component == self.name:
            body = probe.instrument(body, self)
        try:
            return self.ctx.effect(self._tracked(body), f"{self.name}/body")
        except BaseException:
            self._drain_phase2()
            raise

    def _drain_phase2(self) -> None:
        """Phase 2 of the abort algorithm (teardown-contract.md): run every
        compensation `_Compensation.__call__` enqueued during Phase 1, in the
        order they were enqueued — which is already Phase-2 LIFO (newest
        compensation first), because Phase 1 itself visited the stack newest-
        first and every compensation appended itself to
        `_pending_compensations` in that same encounter order.

        Bounded and best-effort: the deadline (`self._compensation_budget_s`,
        read once at activation from `REVL_COMPENSATION_BUDGET_MS`, `None`
        for no bound) is checked BEFORE each compensation — never mid-call,
        python cannot safely preempt a synchronous host call (teardown-
        contract.md's per-tier table) — and a failure never stops the
        remaining ones: continue-and-record, same rule as Phase 1's bracket/
        transactional failures, `compensation-residue` severity. Every skip
        or failure is recorded, never silently dropped."""
        pending, self._pending_compensations = self._pending_compensations, []
        self._run_compensations(pending)

    def _run_compensations(self, pending: list) -> None:
        """Run `pending` in the order given, under the Phase-2 rules: stranded
        under an E-Stop, bounded by the budget, continue-and-record. Shared by
        the activation's Phase 2 and a failed UI transaction unit."""
        if not pending:
            return
        _estop_poll()   # issue #1504: an armed latch halts this frame first
        # item 443: an E-Stop runs no compensation either. Phase 2 is the
        # best-effort offset pass; "best effort" under an operator halt is zero
        # effort, because every compensation is itself a boundary CROSSING and
        # the halt's first guarantee is that no new crossing is dispatched.
        # Each owed offset is stranded instead, so the report names it.
        if self._halted:
            reason = (_ESTOP or {}).get("reason", "operator halt")
            for entry in pending:
                if getattr(entry, "_estop_stranded", False):
                    continue
                entry._estop_stranded = True
                self.estop_residue.append(_estop_record(
                    _ESTOP_STRANDED,
                    component=getattr(entry, "component", self.name),
                    method=getattr(entry, "method", None),
                    seq=getattr(entry, "seq", None), reason=reason,
                    entry_kind="compensation"))
            return
        budget = self._compensation_budget_s
        deadline = None if budget is None else time.monotonic() + budget
        for entry in pending:
            if deadline is not None and time.monotonic() >= deadline:
                self.compensation_residue.append(_residue_record(
                    entry, outcome="not-attempted", attempted_flag=False,
                    attempted=None,
                    error={"type": "deadline-expired",
                           "message": "phase-2 budget exhausted before "
                                      "this compensation started"}))
                continue
            entry._run_phase2()
            if entry.failed:
                self.compensation_residue.append(_residue_record(
                    entry, outcome="failed", attempted_flag=True,
                    attempted={"phase": 2},
                    error=_error_record(entry.error)))

    def _record_phase1_residue(self, disposer: Any, error: BaseException) -> None:
        """Record ONE Phase-1 inverse that raised, into the merged residue
        schema (`compensation_residue`, the per-frame half of the audit
        surface `SessionOwner.collect_compensation_residue` merges).

        The severity is the entry's (`_phase1_kind`): contract-grade
        `bracket-fault` for a bracket inverse that claimed G5 infallibility
        and lied, `restore-residue` for the anticipated witnessed-restore
        failure. Same catch, same shape, different tag — teardown-contract.md,
        "Phase-1 failure: continue-and-record, uniform, two severities"."""
        self.compensation_residue.append(_residue_record(
            getattr(disposer, "_revl_entry", disposer),
            kind=_phase1_kind(disposer),
            component=self.name,
            method=_inverse_label(disposer),
            outcome="failed", attempted_flag=True,
            attempted={"phase": 1},
            error=_error_record(error)))

    def _strand_registered(self, reason: str) -> list:
        """Enumerate every entry this frame can NAME at halt time, as
        `estop-stranded` residue (item 443).

        Nameable means: the witnessed (`transactional`) entries, the
        `compensation` entries, and the stateful host resources this activation
        acquired. An emitted BRACKET inverse is a bare `lambda: <undo>` living
        in the cordis disposable list with no entry object behind it, so it is
        not reachable from here — it is stranded instead at `_guard`, as the
        unwind hands it over. Both halves carry the same `kind`, and
        `runtime.estop_residue()` is the merged view.

        Each entry is flagged so the later `_guard` pass does not record it
        twice."""
        records: list = []
        seen: list = []
        for entry, entry_kind in ([(e, "transactional") for e in self._transactional]
                                  + [(e, "compensation") for e in self._compensations]):
            if getattr(entry, "_estop_stranded", False):
                continue
            entry._estop_stranded = True
            seen.append(entry)
            records.append(_estop_record(
                _ESTOP_STRANDED, component=getattr(entry, "component", self.name),
                method=getattr(entry, "method", None),
                seq=getattr(entry, "seq", None), reason=reason,
                entry_kind=entry_kind))
        for resource in self._resources:
            # A host resource names itself through `_tag`, which every stateful
            # resource (`Pool`, `Timer`, `Map`) exposes as a *property* returning
            # a string (`"map#8"`), NOT a method — so read it as a value and only
            # fall back to the type name when a resource carries no `_tag` at all.
            tag = getattr(resource, "_tag", None)
            records.append(_estop_record(
                _ESTOP_STRANDED, component=self.name,
                method=tag if tag is not None else type(resource).__name__,
                seq=None, reason=reason, entry_kind="bracket",
                referent=repr(resource)))
        return records

    def _record_estop_stranded(self, disposer: Any) -> None:
        """Record ONE disposer the unwind reached while the halt was engaged.

        This is the `_guard` half of the inventory: the inverse is NOT run and
        NOT discharged, and the record says which. Deduplicated against the
        halt-time pass by the entry's own flag, so an entry named at the halt
        is not counted twice when cordis later hands its disposer over."""
        entry = getattr(disposer, "_revl_entry", disposer)
        if getattr(entry, "_estop_stranded", False):
            return
        try:
            entry._estop_stranded = True
        except AttributeError:  # pragma: no cover — a builtin/bound method
            pass
        halt = _ESTOP or {}
        self.estop_residue.append(_estop_record(
            _ESTOP_STRANDED, component=self.name,
            method=_inverse_label(disposer), seq=getattr(entry, "seq", None),
            reason=halt.get("reason", "operator halt"),
            entry_kind=("transactional" if isinstance(entry, _Transactional)
                        else "compensation" if isinstance(entry, _Compensation)
                        else "bracket")))

    def _journal_begin(self) -> None:
        """Open the write journal of the effect bracket about to run its
        forward write (issue #1945). `_guard` closes it when the bracket yields
        its `undo`, and reopens it while that `undo` runs."""
        if self._open_journal is not None:
            self._take_journal()      # a forward that raised left it open
        prev = _JOURNAL.get()
        self._open_journal = prev
        self._bracket_slots = {}
        _JOURNAL.set(prev + (self,))

    def _take_journal(self) -> bool:
        """Close the open write journal, if any; whether one was open."""
        prev, self._open_journal = self._open_journal, None
        if prev is None:
            return False
        _JOURNAL.set(prev)
        return True

    def _judge_frame(self) -> None:
        """At the end of this frame's teardown: every key its brackets touched,
        in a map still open, back to its value before the frame's first
        bracketed write to it (issue #1945)."""
        for store, key, prior, verb in self._journal.values():
            if store.closed:
                continue      # released: the map's own check judged it
            _not_reversed(self, store, key, prior, verb, "when it unloaded")
        self._journal.clear()

    def _guard(self, value: Any) -> Any:
        """Wrap one disposer the activation body yielded so a raise out of it
        is CAUGHT, RECORDED and does not abort the rest of Phase 1.

        This is the contract's uniform Phase-1 rule (docs/design/teardown-
        contract.md): "A failed inverse never skips the remaining Phase-1
        inverses. Skipping strictly increases residue ... catch, record into
        the merged residue schema, continue." cordis disposes the entries of
        one effect strictly sequentially, so an uncaught raise out of ONE
        disposer starves every earlier-registered (later-disposed) entry —
        G7 (LIFO completeness) and R4 (no unreported residue) both break, and
        the fiber still lands DISPOSED, silently.

        The guard lives HERE rather than in the emitted `lambda: <undo>`
        because `_tracked` is the single chokepoint every emitted shape
        already passes through — plain brackets, result-guarded CAS inverses,
        witnessed `_Transactional` entries, `_Compensation` entries, and any
        future one — so a later emitter change cannot forget it.

        ONLY an author's own inverse is wrapped — a plain function (the
        emitted `lambda: <undo>`, a timer's cancel closure, a method-body
        `acquire` inverse, the fault probe's tag around any of them) or a
        `_Transactional`/`_Compensation` entry. Everything else passes through
        BY IDENTITY, which is load-bearing, not cosmetic:

        * `yield _revl_ctx.provide(...)` yields a cordis `FiberEffect`, and
          cordis's own unwind branches on `isinstance(d, FiberEffect)` to join
          an in-flight cleanup (`d._join`) instead of re-entering it. Wrapping
          it in a plain function hides that type and silently changes the
          withdrawal ordering (R3: a dependent must fully deactivate before
          its provider's own inverses run).
        * the frame's sentinels (`begin`/`drain`) are runtime code, not an
          author's inverse; they guard their own internal per-entry loops
          (see `drain`).
        * a non-callable yield (an A1 iteration boundary) is not a disposer.
        """
        journal = self._take_journal()
        if getattr(value, "__self__", None) is self:
            return value
        if not (isinstance(value, types.FunctionType)
                or isinstance(value, (_Transactional, _Compensation))):
            return value
        frame = self

        def _guarded(_disposer=value):
            # item 443: under an E-Stop the inverse does NOT run. This is the
            # runtime half of `RevL.G7.estop_replays_nothing` — the halt's
            # replay set is empty by construction, at the one chokepoint every
            # emitted disposer shape already passes through — and the entry is
            # recorded as owed rather than dropped. The poll engages a halt an
            # operator armed through the latch file since (issue #1504).
            if frame._halted or _estop_poll():
                frame._record_estop_stranded(_disposer)
                return None
            with _InFlight(component=frame.name,
                           method=_inverse_label(_disposer),
                           seq=getattr(getattr(_disposer, "_revl_entry", _disposer),
                                       "seq", None),
                           entry="inverse"):
                # issue #1945: the undo of a journaled effect writes inside
                # the journal too, so a key only the undo touches is judged
                token = _JOURNAL.set(_JOURNAL.get() + (frame,)) if journal else None
                try:
                    return _disposer()
                except BaseException as error:  # noqa: BLE001 — recorded, never re-raised
                    frame._record_phase1_residue(_disposer, error)
                    return None
                finally:
                    if token is not None:
                        _JOURNAL.reset(token)

        _guarded._revl_entry = getattr(value, "_revl_entry", value)
        return _guarded

    def _tracked(self, body: Callable) -> Callable:
        """Wrap `body` so `self` is the top activation frame while its code
        runs between yields. Preserves sync-vs-async-generator identity, which
        cordis's effect dispatch switches on.

        Also the Phase-1 continue-and-record seam: every disposer the body
        yields is routed through `_guard` on its way to cordis (see there)."""
        frame = self

        if inspect.isasyncgenfunction(body):
            async def _async_tracked():
                iterator = body().__aiter__()
                while True:
                    token = _ACTIVATING.set(_ACTIVATING.get() + (frame,))
                    try:
                        value = await iterator.__anext__()
                    except StopAsyncIteration:
                        break
                    except BaseException:
                        frame._take_journal()   # a forward that raised (issue #1945)
                        raise
                    finally:
                        _ACTIVATING.reset(token)
                    yield frame._guard(value)
            return _async_tracked

        def _tracked_gen():
            iterator = iter(body())
            while True:
                token = _ACTIVATING.set(_ACTIVATING.get() + (frame,))
                try:
                    value = next(iterator)
                except StopIteration:
                    break
                except BaseException:
                    frame._take_journal()   # a forward that raised (issue #1945)
                    raise
                finally:
                    _ACTIVATING.reset(token)
                yield frame._guard(value)
        return _tracked_gen

    def adopt(self, effect: Any) -> Any:
        """Join an effect created while ACTIVE to this component's accumulator."""
        # issue #3304: a record that is not an absolute table inverse may read
        # or write any key when it replays, so no later record is coalesced
        # across it, and no bracket's slots carry over to a later adopt
        self._coalesce.clear()
        self._bracket_slots = None
        self._adopted.append(effect)
        return effect

    def adopt_bracket(self, effect: Any) -> Any:
        """`adopt` for a provide-method bracket whose `undo` the emitter proved
        an ABSOLUTE table inverse on a literal or named key (issue #3304):
        `insert -> remove`, or the #1980 restore `match prev { Some(v) =>
        m.insert(k, v), None => m.remove(k) }`. (The `insert_if_absent` CAS
        must be bound, `let ok = effect ...`, so it is a method `let-effect`
        adopted through `acquire` and plain `adopt`, never coalesced.) Such
        an inverse writes only its own `(map, key)`, reads nothing the frame
        changes, and sets the key to one fixed value.

        When the forward write journaled exactly one `(map, key)` and the frame
        already holds such a record for it, with only such records adopted
        since, the new record is released WITHOUT RUNNING. Inverses replay
        LIFO: the new record would run first and the kept one after it, with
        only records on other keys between them, so the key ends at the kept
        record's value either way. The world, the `NotReversed` verdict (it
        compares against the same value from before the frame's first write)
        and every other key are the same, and the frame holds one record per
        key instead of one per call.

        Not coalesced: a recorded timeline (its `step_back` replays its own
        per-step list, which may already have run the kept record), a forward
        that journaled more or fewer keys, and anything `adopt` adopted since
        the kept record."""
        slot, write = self._sole_write()
        if slot is None:
            return self.adopt(effect)
        if slot in self._coalesce:
            return effect if _release_unrun(effect) else self.adopt(effect)
        self._coalesce[slot] = (effect, self._adopted.append(effect), write)
        return effect

    def adopt_restore(self, was: Any, fixed: bool, effect: Any) -> Any:
        """`adopt_bracket` for the #1980 restore, whose undo puts back *was*, the
        value the method read before its `insert`.

        That read can be out of date by the time of the write: the method
        awaited in between, or it removed the key under another name. When the
        write found the key absent, putting *was* back is not its inverse. The
        frame may have withdrawn the older record that used to reset the key
        afterwards (`adopt_remove`), so the record is replaced by one that takes
        the key out again. When the key is computed (not *fixed*), the record is
        adopted plainly."""
        adopt = self.adopt_bracket if fixed else self.adopt
        slots = self._bracket_slots or {}
        write = next(iter(slots.values())) if len(slots) == 1 else None
        if was is None or write is None or not write.absent \
                or next(iter(slots)) in self._coalesce \
                or getattr(self.ctx, "_revl_timeline", None) is not None \
                or not _release_unrun(effect):
            return adopt(effect)
        store, (_store_id, key) = write.store, next(iter(slots))

        def _setup():
            self._journal_begin()      # the undo runs journaled, as it did
            yield self._guard(lambda: store.remove(key))

        effect = self.ctx.effect(_setup, effect._meta.get("label"))
        self._bracket_slots = slots
        return adopt(effect)

    def adopt_remove(self, store: Any, fixed: bool, effect: Any) -> Any:
        """`adopt_bracket` for `effect m.remove(k) undo m.insert(k, v)` on the
        frame's own host `Map` *store* (issue #3304). When the key is a literal
        or a name and `v` only names a value (*fixed*), its inverse is absolute
        too: it sets the one key to one fixed value. Otherwise a `remove` that
        took a value out is adopted plainly.

        So it joins the run `adopt_bracket` keeps, and it can end a key's part
        in it. When the key is absent again and was absent just before the
        kept record's `insert`, replaying the two would take the key from
        absent to absent, with only records on other keys between them. Both
        are released WITHOUT RUNNING, and the frame holds nothing for the key:
        not the removed value, not a record, and not a journal entry that the
        `insert` opened. A key that held a value before the `insert` keeps its
        record, which is what restores that value.

        A `remove` that found the key absent wrote nothing, so there is
        nothing to undo and its record is released as well. Running it would
        put a value where there was none.

        Anything `adopt` adopted between the two may read the map when it
        replays, so it ends the run and both records stay."""
        slot, write = self._sole_write()
        if slot is None or not isinstance(store, Map) or slot[0] != id(store) \
                or not (fixed or write.absent):
            return self.adopt(effect)
        kept = self._coalesce.get(slot)
        if kept is None and not write.absent:
            self._coalesce[slot] = (effect, self._adopted.append(effect), write)
            return effect
        if not _release_unrun(effect):
            return self.adopt(effect)
        if kept is None:
            self._forget(slot, write)
            return effect
        insert, place, write = kept
        if write.absent and slot[1] not in store.data and _release_unrun(insert):
            self._adopted.discard(place)
            del self._coalesce[slot]
            self._forget(slot, write)
        return effect

    def _sole_write(self) -> tuple:
        """`(slot, _Write)` of the one key the closing bracket's forward write
        journaled, or `(None, None)` when its record must be adopted plainly."""
        slots, self._bracket_slots = self._bracket_slots, None
        if slots is None or len(slots) != 1 \
                or getattr(self.ctx, "_revl_timeline", None) is not None:
            return None, None
        return next(iter(slots.items()))

    def _forget(self, slot: tuple, write: Any) -> None:
        """Drop the journal entries *write* opened, once the key is back to what
        it was then and this frame holds no record for it. Entries an earlier
        write opened stay: a record that is still held is judged against them.
        Another frame whose bracket ran around the write keeps its own entry."""
        if write.opened:
            self._journal.pop(slot, None)
        if write.opened_on_map:
            write.store._journaled.pop(slot[1], None)

    def claim(self, store: Any, key: Any, value: Any) -> bool:
        """`store.insert_if_absent(key, value)` as the forward write of the
        bracket `acquire` is opening. On a host `Map` it is journaled as any
        other bracketed write is (issue #1945), so a later bracket on the key is
        judged against the key being absent, not against the claimed value
        (issue #3304). `_guard` closes the journal. *key* and *value* are
        evaluated before it opens. A claim that lost wrote nothing and leaves no
        entry."""
        if not isinstance(store, Map):
            return store.insert_if_absent(key, value)
        self._journal_begin()
        try:
            won = store.insert_if_absent(key, value)
        except BaseException:
            self._take_journal()      # no `_guard` will run to close it
            raise
        if not won:
            for slot, write in self._bracket_slots.items():
                self._forget(slot, write)
        return won

    def acquire(self, label: str, get: Callable[[], Any], undo: Callable[[Any], Any]) -> Any:
        """A ``let-effect`` step inside a provide-method body: run the
        acquisition through the effect protocol, adopt it, return the value."""
        _estop_check(f"{self.name}.{label}")   # item 443
        _read_only_check(f"{self.name}.{label}")   # issue #2758
        holder: list = []

        frame = self

        def _setup():
            holder.append(get())

            def _inverse():
                return undo(holder[0])

            # the residue record names the effect this inverse belongs to;
            # the closure itself references only free variables, so there is
            # no callee name in its code object to recover.
            _inverse._revl_method = label
            # same Phase-1 continue-and-record guard the activation body's
            # yields get (`_guard`): a method-registered bracket inverse that
            # raises must not break `_dispose_adopted`'s sequential unwind and
            # starve every earlier-adopted effect.
            yield frame._guard(_inverse)

        self.adopt(self.ctx.effect(_setup, label))
        return holder[0]

    def start(self, awaitable: Any, label: str) -> "Task":
        """`let t = start <call>` inside a provide-method body (issue #3968):
        run `awaitable` as a task owned by this activation and return its
        handle. The first start adopts one effect whose disposer cancels every
        task still running, so a task cannot outlive its component: on unload,
        abort or swap the running ones are cancelled and each cancellation is
        recorded. A task that failed and was never read (`result()`, `await`)
        is recorded then too and joins `task_residue`, which the lifecycle
        harness reports under `assert no_residue`.

        A method still running after its activation was torn down gets a handle
        that is already cancelled: an async body never runs, and a job or a
        recorded crossing the call expression had opened is cancelled."""
        _estop_check(f"{self.name}.{label}")   # item 443
        if not self._tasks_adopted and not self._closed:
            frame = self

            def _setup():
                def _inverse():
                    frame._cancel_tasks()
                _inverse._revl_method = "tasks"
                yield frame._guard(_inverse)

            self.adopt(self.ctx.effect(_setup, "tasks"))
            self._tasks_adopted = True
        task = Task(awaitable, label, self)
        if self._closed:
            task.cancel()
            _record(f"task {label} cancelled on unload")
            return task
        self._tasks[task] = None
        return task

    def _cancel_tasks(self) -> None:
        """The tasks disposer: cancel what still runs, report what failed
        unread. Runs once, on the activation's teardown."""
        self._closed = True
        for task in list(self._tasks):
            if task._state == "running":
                task.cancel()
                _record(f"task {task.label} cancelled on unload")
            elif task._state == "failed" and not task._read:
                _record(f"task {task.label} failed unread: {task._error}")
                self.task_residue.append({
                    "kind": "task-residue", "component": self.name,
                    "method": task.label,
                    "error": {"type": "TaskFailed", "message": task._error},
                })
        self._tasks = {}

    def tracked_tasks(self) -> list:
        """The tasks the frame still holds: the running ones and the failures
        nobody has read (introspection for tests)."""
        return list(self._tasks)

    def running_tasks(self) -> list:
        """The started tasks still running: introspection for tests."""
        return [t for t in self._tasks if t._state == "running"]

    def _wal(self) -> Optional[Any]:
        """The active `WriteAheadLog` reachable through this frame's `ctx`, or
        `None` (bridge slice: wires the Slice-2a runtime to the WAL/recover
        foundation that `backends/python/replay.py`/`src/revl/recovery.py`
        already implement).

        Under `revl run --record`/`--wal`, `replay.Recorder._wrap_apply` calls
        the emitted `apply` with a `_RecordingContext` proxy as `ctx`, carrying
        a `_revl_timeline` attribute set through `object.__setattr__` — a
        genuine instance attribute, not one routed through the proxy's
        `__getattr__` — so a plain `getattr` finds it directly, with no
        threading needed through `emit.py`'s `Frame(_revl_ctx, name)` call
        site. A plain run's `ctx` is the real cordis context with no such
        attribute, so this is a no-op there — every WAL write below becomes a
        no-op too, exactly as an un-recorded run behaved before this slice."""
        timeline = getattr(self.ctx, "_revl_timeline", None)
        if timeline is None:
            return None
        return getattr(timeline, "_wal", None)

    def transactional(self, undo: Callable[[Any], Any], witness: Any, *,
                      undo_idempotent: bool = False,
                      register: Optional[str] = None,
                      idempotency: Optional[str] = None,
                      scope: Optional[dict] = None,
                      call: Optional[dict] = None) -> "_Transactional":
        """Register a witnessed effect's declared inverse as a TRANSACTIONAL
        entry, carrying its `witness` (item 243). Returns the disposer the
        emitted body yields into the accumulator, so it sits in the same LIFO
        disposer stack as every bracket inverse and unwinds in exact reverse
        order alongside them.

        The distinction from `acquire` lives entirely in the returned disposer
        (:class:`_Transactional`): on teardown it replays `undo(witness)` iff
        this activation did NOT commit (an abort — `drain` never ran), and on a
        clean committed unload it DISCHARGES — the inverse is skipped and the
        witness dropped, because the mutation is the deliverable and must
        persist. Registration itself is unconditional here; the emitted call
        site yields this only on the `Ok` branch (Ok-conditional), so a failed
        mutation that touched nothing schedules no rollback.

        item 443: registration IS the crossing here (the emitted call site
        yields this on the `Ok` branch, i.e. after the mutation landed), so an
        engaged E-Stop refuses before a new one is accepted.

        Bridge slice: when a WriteAheadLog is attached, this ALSO writes the
        WAL discharge-descriptor for the entry at registration time (docs/
        design/teardown-contract.md, "WAL descriptor") — durably ahead of
        whether this activation ever commits, so a crash before commit still
        lets `revl recover` reconstruct and replay the inverse. `entry.seq`
        carries the assigned seq so `drain` can name it in the discharge
        record on a clean commit; it is `None` when no WAL is active.

        item 872: `scope` is the extern's DECLARED `witnessed[caps]` capability
        set, carried on the entry so the recorder can write what the source
        declared down instead of leaving the durable record silent about it."""
        _estop_check(f"{self.name}.{_named_call_method(undo)}")   # item 443
        entry = _Transactional(self, undo, witness,
                               undo_idempotent=undo_idempotent, scope=scope)
        if isinstance(call, dict) and isinstance(call.get("method"), str):
            entry.method = call["method"]   # the named inverse, for residue records
        self._transactional.append(entry)
        wal = self._wal()
        if wal is not None:
            receiver, method, args = _descriptor_call(
                call, undo, self.name, [witness])
            record = wal.record_discharge_descriptor(
                "transactional",
                receiver=receiver,
                method=method,
                args=args,
                origin={"phase": "activation", "key": self.name},
                witness=witness,
                # item 309: carry the register into the WAL so a fresh-process
                # recover reads free-vs-fenced replay from the descriptor.
                undo_idempotent=undo_idempotent,
                register=register,
                idempotency=idempotency,
            )
            entry.seq = record["seq"]
        return entry

    def transactional_method(self, undo: Callable[[Any], Any], witness: Any, *,
                             undo_idempotent: bool = False,
                             scope: Optional[dict] = None,
                             call: Optional[dict] = None) -> "_Transactional":
        """Register the declared inverse of a witnessed effect that has NO body
        generator to yield its disposer into, as a transactional entry on THIS
        component's activation frame (item 318,
        docs/design/243-witnessed-externs.md). Two registrants reach it:

        * a PROVIDE-METHOD witnessed effect — the per-tool-call H1 seam: an
          agent's fs mutation fires from a provide-method (per request), and its
          inverse must outlive the method call. The method returns, but the
          mutation's rollback must survive until the component/session commits
          or aborts.
        * a HOST-BOUND witnessed effect — `revl.fs.write_witnessed`'s ambient
          bind (issue #623), where the mutation is performed by host Python
          against the live `SessionOwner`'s newest frame. The host call site is
          not an emitted step either, so nothing yields the returned disposer
          anywhere (issue #1071).

        The enclosing component's activation frame is the accumulator for both:
        it is component-long, and its commit/abort already drives
        `_Transactional` discharge/replay (Slice 2a).

        Unlike `transactional` (yielded by the activation body's generator into
        cordis's LIFO disposer stack), neither registrant has a generator to
        yield into. Adopting the entry as a sibling `ctx.effect` is unsound —
        cordis disposes an adopted effect BEFORE the body's `drain`, so on a
        clean unload the disposer would see `_committed` still False and wrongly
        revert the deliverable. So the entry is parked in
        `_deferred_transactional` and disposed by `drain` (commit) or the
        aborting `drain` pass (abort), where `_committed` is already settled.
        The entry still joins `_transactional` so the WAL discharge record and
        residue introspection cover it exactly like an activation-body one.

        `_deferred_transactional` is what makes the entry REACHABLE at teardown.
        `_transactional` alone is introspection: `drain` never walks it to run
        anything, and cordis cannot unwind a disposer nobody handed it. An entry
        registered through `transactional` but never yielded is therefore an
        effect with no inverse at abort time, and silently so — the forward
        mutation stays and no residue is reported (issue #1071).

        item 309: `undo_idempotent` carries the author's declaration through to
        the entry and the durable descriptor exactly as `transactional` carries
        it, so a declared-idempotent inverse registered here replays free of a
        WAL fence and `revl recover` reads the same bit off the record. The
        emitted provide-method call site does not pass it, so the default keeps
        that path byte-identical.

        Registration is unconditional here; the emitted call site calls this
        only on the `Ok` branch (Ok-conditional), so a failed mutation that
        touched nothing schedules no rollback. Bridge slice: the WAL
        discharge-descriptor is written at registration, durably ahead of the
        commit-vs-abort decision, so a crash before it lets `revl recover`
        reconstruct and replay the inverse (item 243 rule 4).

        item 872: `scope` is the extern's DECLARED `witnessed[caps]` capability
        set, carried on the entry exactly as `transactional` carries it."""
        _estop_check(f"{self.name}.{_named_call_method(undo)}")   # item 443
        entry = _Transactional(self, undo, witness,
                               undo_idempotent=undo_idempotent, scope=scope)
        if isinstance(call, dict) and isinstance(call.get("method"), str):
            entry.method = call["method"]   # the named inverse, for residue records
        self._transactional.append(entry)
        self._deferred_transactional.append(entry)
        scope = _scope_for(self)   # settled by a UI transaction unit on failure
        if scope is not None:
            scope.transactional.append(entry)
        wal = self._wal()
        if wal is not None:
            receiver, method, args = _descriptor_call(
                call, undo, self.name, [witness])
            record = wal.record_discharge_descriptor(
                "transactional",
                receiver=receiver,
                method=method,
                args=args,
                origin={"phase": "call", "key": self.name},
                witness=witness,
                undo_idempotent=undo_idempotent,
            )
            entry.seq = record["seq"]
        return entry

    def abort(self) -> None:
        """Mark this activation as ABORTING so its next teardown reverts rather
        than commits (item 318). A component that activated cleanly reaches its
        final `yield _revl_frame.drain`, so any later `fiber.dispose()` runs
        `drain` and would implicitly commit every accumulated transactional
        entry. A session-level reject of the work (item 245's explicit
        commit/abort UX is the eventual driver) calls this first: `drain` then
        leaves `_committed` False, so the activation-body transactional entries
        AND the per-tool-call deferred entries all replay their inverses and the
        mutations revert, residue-free. Idempotent."""
        self._aborting = True

    def compensation(self, fn: Callable[[], Any], *,
                     call: Optional[dict] = None,
                     crossing: Optional[str] = None) -> "_Compensation":
        """Register an `emit ... compensate ...` step's offsetting call as a
        COMPENSATION entry on the SAME per-activation LIFO disposer stack as
        every bracket and transactional entry (item 247, docs/design/
        teardown-contract.md). Returns the disposer the emitted body yields
        into the accumulator, so it unwinds in exact reverse-registration
        order alongside them.

        Distinct from both `acquire` and `transactional` (:class:`_Compensation`):
        on a clean committed unload it DISCHARGES — `fn` never runs, because the
        emission it offsets was already the deliverable. On an abort it does
        NOT run inline during Phase 1; it runs in PHASE 2, best-effort, only
        after every bracket/transactional inverse in this activation has
        completed (`Frame.install`'s post-unwind hook drives `_drain_phase2`).
        Registration is unconditional — the call site yields this right after
        the emission, unconditionally on whether the emission itself is
        checked-fallible, matching the existing `emit ... compensate ...`
        surface.

        Bridge slice: when a WriteAheadLog is attached, this ALSO writes the
        WAL discharge-descriptor for the entry at registration time — same
        mechanism as `transactional` (teardown-contract.md, "WAL descriptor"),
        `entry="compensation"` — so a crash before this activation's fate is
        decided still lets `revl recover` reconstruct and re-issue it through
        recovery.py's dedicated `apply_compensation` path (never the generic
        `apply_inverse`, whose `_REMOVE` verb match would wrongly pop the
        forward referent — teardown-contract.md's "WAL descriptor" section).
        `entry.seq` carries the assigned seq so `drain` can name it in the
        discharge record on a clean commit; it is `None` when no WAL is
        active."""
        receiver, method, args = _descriptor_call(call, fn, self.name, [])
        _estop_check(f"{self.name}.{method}")   # item 443
        entry = _Compensation(self, fn, method=method)
        timeline = getattr(self.ctx, "_revl_timeline", None)
        if timeline is not None:
            entry.emission_step = _emission_for(timeline, fn, crossing)
        self._compensations.append(entry)
        wal = self._wal()
        if wal is not None:
            record = wal.record_discharge_descriptor(
                "compensation",
                receiver=receiver,
                method=method,
                args=args,
                origin={"phase": "activation", "key": self.name},
                witness=None,
                offsets=getattr(entry.emission_step, "wal_seq", None),
            )
            entry.seq = record["seq"]
        return entry

    def compensation_method(self, fn: Callable[[], Any], *,
                            call: Optional[dict] = None,
                            crossing: Optional[str] = None) -> "_Compensation":
        """Register a PROVIDE-METHOD `emit ... compensate ...` step's offsetting
        call as a COMPENSATION entry on THIS component's activation frame (the
        item-247 method-body compensate remainder, docs/design/teardown-contract.md).
        This is the compensation analog
        of `transactional_method` (item 318): a per-tool-call emission fires from
        a provide-method, and its offset must outlive the method call — the method
        returns, but the offset is owed only if the component/session ABORTS, and
        must never fire on a clean commit (the emission was the deliverable).

        Unlike `compensation` (yielded by the activation body's generator into
        cordis's LIFO disposer stack), a method body has no generator to yield
        into. Adopting the `_Compensation` as a sibling `ctx.effect` is UNSOUND —
        cordis disposes an adopted effect BEFORE the body's `drain`, so the
        disposer would run on a CLEAN unload and fire the offset after a
        successful commit (the exact placeholder-lowering bug this closes). So
        the entry is parked in `_deferred_compensations` and disposed by `drain`
        (commit → discharge; abort → enqueue for Phase 2), where the commit-vs-
        abort bit is already settled. The entry still joins `_compensations` so
        the WAL discharge record and residue introspection cover it exactly like
        an activation-body one.

        Registration is unconditional here, matching the activation-body
        `compensation` and the existing `emit ... compensate ...` surface: the
        call site yields this right after the emission, unconditionally. Bridge
        slice: the WAL discharge-descriptor is written at registration, durably
        ahead of the fate decision, `entry="compensation"`, `origin.phase="call"`
        (a per-tool-call crossing, as opposed to the activation-body's
        `"activation"`), so `revl recover` reconstructs and re-issues it through
        recovery's `apply_compensation` path (teardown-contract.md's "WAL
        descriptor").

        Recorder seam: under `--record`, the offset must still surface as a
        `compensation` step in the step-back timeline. The pre-fix placeholder
        lowering got that for free — it `yield`ed the bare offset lambda into a
        recorded effect generator, where `Timeline.record_yield` classified it by
        SOURCE ADJACENCY to the just-recorded emission. Routing through the frame
        bypasses that generator, so this records the step explicitly (same
        classifier) and adopts the ONCE-wrapped disposer `record_yield` returns as
        the entry's `fn` — so a step-back run and the live Phase-2 drain share one
        guard and never double-fire the offset. A plain run carries no timeline
        (its `ctx` has no `_revl_timeline`), so this is a no-op there, byte-inert.
        The discharge-descriptor's `method` is read from the ORIGINAL `fn` before
        wrapping, so the WAL names the real offsetting call, not the wrapper."""
        receiver, method_name, args = _descriptor_call(call, fn, self.name, [])
        _estop_check(f"{self.name}.{method_name}")   # item 443
        timeline = getattr(self.ctx, "_revl_timeline", None)
        offsets = None
        if timeline is not None:
            # issue #1369: pair the compensation with the emission it offsets
            # BEFORE `record_yield` marks that emission paired
            emission = _emission_for(timeline, fn, crossing)
            offsets = getattr(emission, "wal_seq", None)
            _step, fn = timeline.record_yield(fn, f"{self.name}/compensate",
                                              emission=emission)
        entry = _Compensation(self, fn, method=method_name)
        self._compensations.append(entry)
        self._deferred_compensations.append(entry)
        scope = _scope_for(self)   # settled by a UI transaction unit on failure
        if scope is not None:
            scope.compensations.append(entry)
        wal = self._wal()
        if wal is not None:
            record = wal.record_discharge_descriptor(
                "compensation",
                receiver=receiver,
                method=method_name,
                args=args,
                origin={"phase": "call", "key": self.name},
                witness=None,
                offsets=offsets,
            )
            entry.seq = record["seq"]
        return entry

    def call_scope(self, name: str) -> "_CallScope":
        """The registration scope for one provide-method call that can reach an
        extern declaring `compensate`. It never settles anything itself: a
        failed call's entries stay parked for the activation's verdict. See
        `_CallScope` and `declared_crossing`."""
        return _CallScope(self, name, settles=False)

    def ui_transaction(self, name: str) -> "_CallScope":
        """The UI transaction unit for one provide-method call (item 522 slice
        3, issue #1369): a call scope that SETTLES its own entries when the call
        fails. The emitter wraps a method body that crosses a computer-use verb
        in `with _revl_frame.ui_transaction("key.method"):`."""
        return _CallScope(self, name, settles=True)

    def _unwind_ui_unit(self, unit: "_CallScope", error: BaseException) -> None:
        """Settle the entries a FAILED unit registered, and record the run.

        The teardown contract's abort, scoped to this call: Phase 1 replays the
        call's witnessed inverses newest first, Phase 2 runs its compensations
        newest first, each continue-and-record. The entries leave the frame's
        deferred lists first, so neither a later commit (which would discharge
        them) nor a later abort (which would run them again) reaches them. They
        stay in `_transactional` / `_compensations`, so introspection and the
        commit's WAL discharge record still name them.

        Under an E-Stop nothing runs: the entries stay where they are and the
        halt strands them, which is item 443's rule for every other unwind."""
        run: dict = {
            "unit": unit.name,
            "failedStep": unit.failed_step,
            "crossed": list(unit.crossed),
            "error": _error_record(error),
        }
        if self._halted:
            run.update(ran=[], replayed=[], residue=[], halted=True)
            self.ui_transaction_runs.append(run)
            return
        transactional = [e for e in unit.transactional
                         if any(e is d for d in self._deferred_transactional)]
        compensations = [e for e in unit.compensations
                         if any(e is d for d in self._deferred_compensations)]
        self._deferred_transactional = [
            d for d in self._deferred_transactional
            if not any(d is e for e in transactional)]
        self._deferred_compensations = [
            d for d in self._deferred_compensations
            if not any(d is e for e in compensations)]
        residue_before = len(self.compensation_residue)
        replayed: list = []
        for entry in reversed(transactional):
            try:
                entry._replay()
            except BaseException as failure:  # noqa: BLE001 — recorded, never re-raised
                self._record_phase1_residue(entry, failure)
            replayed.append(entry.method)
        lifo = list(reversed(compensations))
        self._run_compensations(lifo)
        run.update(
            ran=[{"step": unit.labels.get(id(entry)),
                  "compensation": entry.method,
                  "failed": entry.failed}
                 for entry in lifo if entry.ran],
            replayed=replayed,
            residue=self.compensation_residue[residue_before:],
            halted=False,
        )
        self.ui_transaction_runs.append(run)

    def enqueue_deferred(self, receiver: str, method: str, args: list,
                         fire: Callable[[], Any], *,
                         register: Optional[str] = None,
                         idempotency: Optional[Any] = None) -> None:
        """Enqueue a class-(b) deferred emission onto the session's deferral
        queue instead of firing it (item 245, docs/design/245-session-commit.md,
        Decision 3). The host body does NOT run here; it runs exactly once at the
        session commit's flush, or never (on abort). `fire` is the zero-arg thunk
        the flush invokes; `receiver`/`method`/`args` are the serializable
        named-call descriptor for the WAL and the commit manifest.

        Requires a session owner: the deferral queue, the escrow and the commit
        verb that flushes or drops it all live on the owner (the py driver). A
        deferred emission reaching a runtime with no owner is the exact failure
        the five ownerless tiers refuse at emit (Decision 2's tier gate); on py
        the driver is always the owner, so this refusal is a guard against a
        misconfigured embedding, never a normal path."""
        _estop_check(f"{receiver}.{method}")   # item 443
        _read_only_check(f"{receiver}.{method}")   # issue #2758
        if self._owner is None:
            raise RuntimeError(
                "a deferred emission needs a session owner runtime (the deferral "
                "queue and the commit verb), which this composition has none — "
                "load it under a driver that registers one (item 245)")
        self._owner.enqueue(receiver, method, list(args), fire,
                            register=register, idempotency=idempotency)

    def request_approval(self, capability: str, fields: dict) -> dict:
        """`let a = await approval[C] { fields }` at runtime (item 246). Resolve a
        standing `Approval[C]` for THIS component from the owner ledger and return
        a handle threaded to the crossing by `with`. Fails closed when the policy
        is enforced and no valid approval covers it (silence never approves). When
        the policy is off, or no owner is registered, returns a passthrough handle
        so a `with a` crossing fires normally (byte-identity)."""
        _estop_check(f"approval[{capability}]")   # item 443
        owner = self._owner
        if owner is None or not owner.approval_enforced:
            return {"capability": capability, "requestId": None,
                    "passthrough": True}
        entry = owner.find_approval(capability, self.name)
        if entry is None:
            raise ApprovalCrossingRefused(
                capability,
                f"no granted, unexpired, unconsumed Approval[{capability}] for "
                f"component `{self.name}` in this generation and session — a "
                f"human must grant it via revl_approve (item 246, "
                f"unreachable-without)")
        return {"capability": capability, "requestId": entry.get("requestId"),
                "passthrough": False}

    def acquire_lease(self, capability: str, ttl_ms: Any, uses: Any,
                      key: "str | None" = None, provider: Any = None) -> Any:
        """`let l = effect lease <cap> …` at runtime (item 294 Slice 2). The
        standing grant was already minted from the operator's approved ticket by
        the load-time lease gate; this resolves the live lease grant for THIS
        component and capability cone and returns the handle whose `.revoke()`
        retires it on teardown. Fails closed when no session owner backs the lease
        (an ungated raw run) — the load gate refuses that upstream, and this is the
        defensive twin so no self-mint ever happens with no ticket behind it.

        Item 442 (issue #2693): a lease over a wiring key registers the key and
        the provider it resolves to with the SESSION, not on the handle. The
        handle is a value a delegatee may read fields of, so it carries no
        authority: `delegate_call` asks the session's ledger for the provider by
        request id, after the grant has been checked and spent."""
        owner = self._owner
        acquire = getattr(owner, "lease_acquire", None) if owner is not None \
            else None
        if acquire is None:
            raise LeaseRefused(
                capability,
                "no session grant ledger backs this lease — an unenforceable "
                "lease is not a lease (item 294, honest sentence 2). A lease "
                "must be acquired under an approval policy that raised and "
                "approved its ticket")
        request_id = acquire(self.name, capability, ttl_ms, uses, key, provider)
        if request_id is None:
            raise LeaseRefused(
                capability,
                "no live standing grant was minted for this lease — the "
                "operator ticket for the lease was not approved (fail-closed: "
                "a lease never self-mints)")
        return LeaseHandle(capability, request_id, owner.lease_revoke,
                           key=key, holder=self.name)

    def delegate_call(self, handle: Any, service: str, method: str,
                      args: list) -> Any:
        """The delegatee's crossing through a received delegated reference
        (item 442, issue #2693): decide the crossing (which spends the grant and
        any other authority the provider method's reach needs), attribute the use
        to THIS component, then fire the provider.

        The handle is a lookup key, never a bearer token. The provider object
        lives in the session (`lease_provider`), so reading fields off the handle
        yields no authority; the session checks that the handle's key really
        exposes `service` before anything is spent, resolves the bound method
        before anything is spent, then runs the ordinary class-(c) decision for
        the provider operation. That decision is what keeps a provider method
        reaching a SECOND class-(c) capability from firing it under the lease's
        consent: it prompts for the uncovered capability instead.

        The E-Stop is checked before the spend, exactly as `approval_crossing`
        does, so a halted session leaves no consumed-but-unfired use."""
        owner = self._owner
        begin = getattr(owner, "delegate_begin", None) if owner is not None \
            else None
        lookup = getattr(owner, "lease_provider", None) if owner is not None \
            else None
        if begin is None or lookup is None:
            raise LeaseRefused(
                f"{service}.{method}",
                "no session grant ledger backs this delegated reference: a "
                "delegation is enforced by the receiver's own ledger and is "
                "never a bearer token (item 442, issue #2693)")
        request_id = getattr(handle, "request_id", None)
        key = getattr(handle, "key", None)
        if request_id is None or key is None:
            raise LeaseRefused(
                f"{service}.{method}",
                "this value is not a delegatable lease: it names no grant or "
                "wiring key, so there is nothing to look up and nothing to "
                "fire (item 442, issue #2693)")
        bound = lookup(request_id)
        if bound is None:
            raise LeaseRefused(
                f"{key}.{method}",
                "this lease registered no provider with the session, so it "
                "cannot be delegated (a lease over a bare capability has no "
                "provider; item 442, issue #2693)")
        provider, provider_service = bound
        if provider_service != service:
            raise LeaseRefused(
                f"{key}.{method}",
                f"the delegated reference exposes `{provider_service}`, not "
                f"the `{service}` the call was typed against: the handle and "
                f"the parameter disagree (item 442, issue #2693)")
        fn = getattr(provider, method, None)
        if not callable(fn):
            raise LeaseRefused(
                f"{key}.{method}",
                f"the provider behind this delegated reference has no "
                f"`{method}` to fire (item 442, issue #2693)")
        # item 443: before the spend, exactly as the approval crossing does.
        _estop_check(f"{key}.{method}")
        spends = begin(request_id, self.name, key, method, list(args),
                       getattr(handle, "holder", None))
        result = fn(*args)
        fired = getattr(owner, "delegate_fired", None)
        if spends and fired is not None:
            fired(spends)
        return result

    def approval_crossing(self, handle: Any, capability: str,
                          fire: Callable[[], Any]) -> Any:
        """`emit <call> with a` at runtime (item 246, Decision 3). The frame
        checks the token BEFORE the host body runs and consumes it DURABLY first
        (consume-before-fire): the `approval-consumed` WAL record is flushed, then
        the body fires, then the `approval-emission` record names the same
        `requestId`. A crash between spend and fire leaves consumed-but-unfired —
        an owed action needing a FRESH approval, fail-closed. When the policy is
        off (passthrough handle / no owner), the body fires unchanged."""
        # item 443: this is THE class-(c) crossing seam, and a class-(c) storm
        # is the scenario the E-Stop exists for. Refused before the token is
        # spent, so a halt never leaves an approval consumed-but-unfired.
        _estop_check(f"{self.name}.{capability}")
        _read_only_check(f"{self.name}.{capability}")   # issue #2758
        owner = self._owner
        if owner is None or not owner.approval_enforced \
                or (isinstance(handle, dict) and handle.get("passthrough")):
            return fire()
        # re-resolve at the crossing: the token must still be valid HERE (expiry
        # is checked at the crossing, not at mint — invariant 3), by requestId
        # when the handle names one, else by capability+component.
        rid = handle.get("requestId") if isinstance(handle, dict) else None
        entry = None
        if rid is not None:
            entry = next((e for e in owner.approval_ledger
                          if e.get("requestId") == rid and not e.get("consumed")),
                         None)
            if entry is not None and owner.find_approval(
                    capability, self.name) is None:
                entry = None  # named token is stale/expired/wrong-generation
        if entry is None:
            entry = owner.find_approval(capability, self.name)
        if entry is None:
            raise ApprovalCrossingRefused(
                capability,
                f"the Approval[{capability}] threaded here is absent, consumed, "
                f"expired, or bound to another component/generation/session "
                f"(item 246, invariants 1/3/4/5)")
        owner.consume_approval(entry)          # durable spend BEFORE the fire
        # item 443: between the durable spend and the completion record is
        # exactly the window an E-Stop lands in, and the crossing is then
        # AMBIGUOUS — it may or may not have landed. Marking it in flight is
        # what lets the halt say so instead of guessing (item 440's tier).
        with _InFlight(component=self.name, method=capability,
                       seq=entry.get("requestId"), entry="crossing"):
            result = fire()                     # the host body crosses now
        wal = self._wal()
        if wal is not None:
            wal.record_approval_emission(entry.get("requestId"), capability,
                                         self.name)
        return result

    def begin(self) -> None:
        """Yielded FIRST by the emitted body -> disposed LAST (cordis LIFO), so
        it sits at the BOTTOM of this activation's unwind stack.

        item 247 second-pass (F1, data loss): this is the Phase-2 POST-UNWIND
        hook for an activation whose body ran to completion and is aborted
        LATER — a session-level reject (`Frame.abort()` + unload, or
        `Session.abort()`), not a mid-body raise. In that case `drain` (yielded
        last, disposed FIRST) runs at the TOP of the stack, and the activation-
        body `_Compensation` disposers — yielded BEFORE `drain`, so disposed
        AFTER it — enqueue themselves onto `_pending_compensations` only once
        cordis reaches them, strictly BELOW `drain`. Draining Phase 2 in
        `drain`'s tail therefore runs before those compensations exist and
        silently loses the offset. `begin`, at the bottom of the stack, is the
        one disposer guaranteed to run AFTER every earlier entry has been
        disposed — Phase 1 complete, `_pending_compensations` fully populated —
        so it is the correct place to drain Phase 2 (mirrors the go
        `runCompensationPhase` / ts `begin` post-unwind hook).

        A no-op on a clean commit (`_committed` — nothing was enqueued, the
        offsets discharged), and idempotent with `install`'s except hook: both
        call `_drain_phase2`, which single-flights `_pending_compensations` by
        swapping it to `[]`, so whichever runs first drains and the other finds
        nothing."""
        try:
            if not self._committed:
                self._drain_phase2()
        finally:
            self._judge_frame()      # issue #1945: every undo of this frame has run

    def drain(self) -> Any:
        """Dispose every adopted effect, newest first (yielded last by the
        emitted body, so the runtime runs it first on unload).

        item 243: reaching `drain` at teardown is the proof that the body ran to
        its final `yield` — i.e. activation completed and this unload is a clean
        one, an implicit commit. Flip `_committed` first, synchronously, before
        disposing anything: `drain` is yielded last so cordis disposes it FIRST
        (LIFO), which means every transactional inverse collected earlier runs
        AFTER this line and observes the commit. An abort never yields `drain`,
        so this never runs and the transactional inverses replay.

        Bridge slice: because `_committed` is now fixed True, every entry
        already registered in `self._transactional` will discharge (not
        replay) regardless of whether its own `_Transactional.__call__` has
        run yet — so the WAL discharge record for all of them can be, and
        must be, written HERE, before this call returns and success is
        reported to the caller (docs/design/teardown-contract.md, "Commit
        path"). That is what closes the crash window: a process that commits
        and then dies before its `activation-complete` marker still leaves a
        durable discharge record on disk, so `revl recover` skips the
        already-committed mutation instead of wrongly rolling it back.

        item 247: every registered `_Compensation` entry discharges the same
        way (its `__call__` reads the same `_committed` flag) and is owed the
        same durable discharge record — a compensation is never owed on a
        clean unload (teardown-contract.md's "Commit path"), so its seq joins
        the transactional seqs in the one discharge record written here."""
        self._closed = True   # issue #3968: no task starts from here on
        _estop_poll()   # issue #1504: an armed latch halts this frame first
        # item 443: under an E-Stop, `drain` does NOTHING. It does not flip
        # `_committed` (the halt is a third verdict, not a commit), it writes no
        # discharge record (a discharge would DROP the very descriptors the
        # reconciliation path reads back), and it disposes no adopted effect
        # (that would be a graceful unwind, which is exactly what an emergency
        # stop is not). Every method-registered entry is stranded instead, and
        # the cordis unwind's own disposers are stranded at `_guard`. This is
        # `RevL.G7.estop_replays_nothing` and `estop_discharges_nothing`
        # together, at the commit path.
        if self._halted:
            self.estop_residue.extend(self._strand_registered(
                (_ESTOP or {}).get("reason", "operator halt")))
            self._deferred_transactional = []
            self._deferred_compensations = []
            self._pending_compensations = []
            return None
        # item 318: `_aborting` is the reject signal for an already-activated
        # component (a session-level abort of per-tool-call work). When set,
        # `drain` runs but does NOT commit: `_committed` stays False, so every
        # transactional entry — the activation body's cordis-yielded ones AND
        # the method-registered deferred ones below — replays its inverse and
        # the mutations revert. A plain unload does not set it, so this is
        # byte-identical to the previous unconditional commit for every
        # existing activation-body-only program.
        # item 245: a MID-SESSION withdrawal under a session owner whose verdict
        # is still pending (a swap/undo). This drain does NOT commit: the frame's
        # undischarged transactional/compensation entries are ESCROWED to await
        # the session verdict, and no discharge record is written. The
        # activation-body cordis disposers escrow themselves via `_hold_for_session`
        # when the fiber unwinds; the method-registered entries are escrowed here.
        # The frame leaves the live registry (it is being torn down), but its
        # entries live on in the escrow until the session commits or aborts. The
        # bracket (adopted) effects still run — releasing a handle is always right.
        if self._owner is not None and self._owner._verdict is None \
                and not self._aborting:
            self._holding = True
            self._owner.withdraw_frame(self)
            for entry in self._deferred_transactional:
                self._owner.escrow(entry)
                entry._escrowed = True
            self._deferred_transactional = []
            # item 247 (method-body compensate remainder): the method-registered compensations escrow the same way;
            # `finalize_abort` runs their Phase-2 offset (after the escrowed
            # transactional inverses), and a session commit discharges them by
            # omission — byte-for-byte the `_deferred_transactional` discipline.
            for entry in self._deferred_compensations:
                self._owner.escrow(entry)
                entry._escrowed = True
            self._deferred_compensations = []
            return self._dispose_adopted()

        if not self._aborting:
            self._committed = True
        wal = self._wal()
        # The discharge record is the COMMIT proof; it must not be written for
        # an aborting teardown, where the inverses are being replayed, not
        # committed (item 318). Under a session owner the consolidated discharge
        # record is written ONCE by the owner over (escrow + every live frame),
        # so each frame SUPPRESSES its own — otherwise the same seqs would be
        # named twice and the one-record-per-session-commit shape (Decision 1)
        # would not hold.
        if self._committed and wal is not None and self._owner is None:
            seqs = [entry.seq for entry in self._transactional if entry.seq is not None]
            seqs += [entry.seq for entry in self._compensations if entry.seq is not None]
            if seqs:
                wal.record_discharge(seqs)
        # Dispose the method-registered transactional entries HERE, now that the
        # commit-vs-abort bit is settled (item 318): on a commit each discharges
        # (mutation persists, witness GC'd); on an abort each replays (reverts).
        # They are not cordis disposers, so this is their sole disposal — no
        # double-free with the fiber's own unwind.
        #
        # item 369: replay in reverse INVOCATION order (LIFO), NOT registration
        # order. `_deferred_transactional` is appended newest-last as each
        # provide-method fires (`transactional_method`), so it must be drained
        # newest-FIRST — exactly like the activation-body path, where cordis
        # unwinds its disposer stack LIFO, and like `_dispose_adopted` below
        # (`reversed(adopted)`). On a COMMIT order is immaterial (every entry
        # no-op discharges), but on an ABORT two inverses whose paths OVERLAP
        # must undo newest-first or the guarantee 243/246 sell is violated:
        # every stdlib/fs.rvl inverse is idempotent-and-total, so a FIFO replay
        # runs the oldest inverse first, finds nothing, silently no-ops, and the
        # newer inverse then undoes into the hole — residue or DESTROYED
        # pre-session data with `noResidue: true` still reported (G7, 243 §2).
        # continue-and-record, same Phase-1 rule the cordis-yielded entries get
        # through `_guard`: a raising restore here must not skip the remaining
        # deferred entries (nor `_dispose_adopted` below).
        deferred, self._deferred_transactional = self._deferred_transactional, []
        for entry in reversed(deferred):
            try:
                entry()
            except BaseException as error:  # noqa: BLE001 — recorded, never re-raised
                self._record_phase1_residue(entry, error)
        # item 247 (method-body compensate remainder): dispose the method-registered COMPENSATION entries, now that
        # the commit-vs-abort bit is settled — the compensation analog of the
        # `_deferred_transactional` disposal above, and the method-body analog of
        # the activation-body `emit ... compensate ...` (item 247). On a COMMIT
        # each `__call__` DISCHARGES (the offset never runs — the emission was the
        # deliverable, best-effort cleanup on success would be wrong); on an ABORT
        # each ENQUEUES onto `_pending_compensations` (never fired inline during
        # Phase 1, so a raising offset can never interrupt a proof inverse).
        # Newest-first, so Phase 2 runs the newest compensation first, matching
        # the activation-body path (cordis unwinds its disposer stack LIFO).
        deferred_comp, self._deferred_compensations = self._deferred_compensations, []
        for entry in reversed(deferred_comp):
            try:
                entry()
            except BaseException as error:  # noqa: BLE001 — recorded, never re-raised
                self._record_phase1_residue(entry, error)
        # item 247 second-pass (F1): Phase 2 is NOT drained here. This `drain`
        # is disposed FIRST (yielded last), at the TOP of the unwind stack; the
        # activation-body `_Compensation` disposers are yielded BEFORE it, so
        # they are disposed AFTER it and enqueue onto `_pending_compensations`
        # only once cordis reaches them — draining here would run before they
        # exist and lose the offset (the F1 data-loss hole). The method-body
        # deferred compensations enqueued just above are in the same queue.
        # `begin` — yielded FIRST, disposed LAST, at the BOTTOM of the stack —
        # is the post-unwind hook that drains the whole queue as Phase 2,
        # strictly after every Phase-1 inverse in this activation, including the
        # async adopted disposal cordis awaits from the coroutine returned here.
        return self._dispose_adopted()

    def _dispose_adopted(self) -> Any:
        adopted, self._adopted = self._adopted, _Adopted()
        self._coalesce.clear()
        if not adopted:
            return None

        async def run() -> None:
            # continue-and-record: one adopted effect whose disposal raises
            # must not starve the effects adopted BEFORE it (which unwind
            # after it — `reversed`). The inverses themselves are already
            # guarded (`acquire`/`_guard`), so anything reaching here is a
            # failure of the effect machinery, recorded at the same severity
            # rather than silently truncating the unwind.
            for effect in reversed(adopted):
                try:
                    result = effect()
                    if inspect.isawaitable(result):
                        await result
                except BaseException as error:  # noqa: BLE001 — recorded, never re-raised
                    self._record_phase1_residue(effect, error)

        return run()


# ---------------------------------------------------------------------------
# Re-issuing WAL discharge descriptors in a fresh process (issue #1369)
# ---------------------------------------------------------------------------
#
# Every transactional and compensation entry writes a discharge descriptor at
# registration whose `call` is the named call the emitter derived at the site
# (`{"receiver", "method", "args"}`, arguments evaluated at registration). A
# process that dies before its verdict leaves those descriptors open. This is
# the ONE entry point that re-issues them: it rebuilds the same `_Transactional`
# and `_Compensation` entries under their original `seq` and runs them through
# the frame's own abort path (`Frame.drain`, then `Frame._drain_phase2`), so the
# fences, the E-Stop, the budget, the error capture and the residue records are
# the ones an in-process abort gets. There is no second executor.


class _ReplayTimeline:
    """The one attribute `Frame._wal` reads off a recording context."""

    def __init__(self, wal: Any) -> None:
        self._wal = wal


class _ReplayContext:
    """A context for the replay frame: it carries the WAL and nothing else. A
    plain class so the frame registry can hold a weak reference to it."""

    def __init__(self, wal: Any) -> None:
        self._revl_timeline = _ReplayTimeline(wal)


def _replay_wal_module():
    try:
        import replay as module  # noqa: PLC0415 - sibling, on the path runtime came from
    except ModuleNotFoundError:  # pragma: no cover - path-loaded copy of this module
        import importlib.util as _util  # noqa: PLC0415
        spec = _util.spec_from_file_location(
            "revl_replay_for_descriptors",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "replay.py"))
        module = _util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def _settled_seqs(wal_path: str) -> tuple:
    """`(settled, fenced)` seqs already on disk: a discharge record or an
    `aborted` record settles a seq, a `replay-fence` fences one."""
    settled: set = set()
    fenced: set = set()
    if not os.path.exists(wal_path):
        return settled, fenced
    with open(wal_path, encoding="utf-8") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue   # a torn tail; the WAL seals it on open
            kind = record.get("record")
            if kind == "discharge":
                settled.update(record.get("discharged") or [])
            elif kind == "aborted":
                settled.update(record.get("replayed") or [])
            elif kind == "replay-fence":
                fenced.add(record.get("seq"))
    return settled, fenced


#: Runtime host builtins a WAL call may name as its receiver: a durable-cursor
#: subscription's inverse is `Stream.close(cursor)` (item 130 §4.9).
_HOST_RECEIVERS = ("Stream",)


_EMIT_FOR_NAMES = None


def _emit_for_names():
    """This backend's `emit` module for the identifier rename, or None.

    Every backend ships its own `emit.py`, so the bare name is trusted only
    when its file is this directory's; otherwise the sibling is loaded by
    path under a private name — registered in `sys.modules` before exec —
    and cached. Recover replays in whatever process it runs, so the rename
    must not depend on which backend won the bare name there (the
    roadmap-419a hazard `backends/python/tests/conftest.py` pins against).
    Mirrors the `confidential.py` sibling fallback at the top of this file.
    """
    global _EMIT_FOR_NAMES
    if _EMIT_FOR_NAMES is not None:
        return _EMIT_FOR_NAMES
    import sys as _sys  # noqa: PLC0415
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "emit.py")
    mod = _sys.modules.get("emit")
    if mod is None or os.path.abspath(getattr(mod, "__file__", "") or "") != path:
        try:
            import importlib.util as _importlib_util  # noqa: PLC0415
            spec = _importlib_util.spec_from_file_location(
                "_revl_py_emit_for_names", path)
            mod = _importlib_util.module_from_spec(spec)
            _sys.modules["_revl_py_emit_for_names"] = mod
            spec.loader.exec_module(mod)
        except Exception:
            mod = None
    _EMIT_FOR_NAMES = mod
    return mod


def _emitted_binding_name(name: str) -> str:
    """The module-level binding name the py emitter gives the revl identifier
    `name` — `_ident(name, "extern name")` at the def site — or `name` itself
    when the emitter cannot be loaded. The rename is injective, so it is
    applied exactly once: a naive "try `name + "_"`" fallback would resolve a
    revl `del_` call to the `del` body when both exist — the wrong host body.
    """
    emit = _emit_for_names()
    if emit is None:
        return name
    try:
        return emit._ident(name, "extern name")
    except Exception:
        return name


def _resolve_call(module: Any, services: dict, call: dict) -> Optional[Callable]:
    """The host body a WAL call names, in a fresh process.

    * a required-service key the caller supplied a live provider for: `method`
      on that provider;
    * `receiver` `None`, or equal to `method` (a deferred extern emission names
      itself as its receiver): the emitted module's own binding of `method`;
    * a runtime host builtin (`Stream`): its classmethod `method`.

    None when nothing here answers to the call."""
    method = call.get("method")
    if not isinstance(method, str):
        return None
    receiver = call.get("receiver")
    if receiver is not None and receiver in services:
        owner = services[receiver]
    elif receiver is None or receiver == method:
        owner = module
    elif receiver in _HOST_RECEIVERS:
        owner = globals().get(receiver)
    else:
        owner = None
    if owner is module:
        # issue #4292: the WAL records the revl spelling of the method, but
        # the emitter binds every module-level user name under its injective
        # append-`_` rename (`del` -> `del_`, `del_` -> `del__`), so the raw
        # lookup both misses keyword-named externs (recover reports the call
        # as residue on every run) AND can capture the wrong body (a revl
        # `del_` call raw-looked-up finds the `del` binding when both exist).
        # The def site always applies the rename, so the mangled spelling is
        # the lookup for module owners unconditionally — identical to the raw
        # spelling for every name that collides with nothing. Service
        # providers are not affected: a provided method keeps its contract
        # name as an alias.
        target = getattr(owner, _emitted_binding_name(method), None)
    else:
        target = getattr(owner, method, None) if owner is not None else None
    return target if callable(target) else None


def replay_descriptors(module: Any, wal_path: str, descriptors: list, *,
                       services: Optional[dict] = None) -> dict:
    """Re-issue open WAL discharge descriptors in a fresh process.

    `module` is the composition's emitted module, loaded without activating it;
    `services` maps a required-service key to a live provider, for descriptors
    whose `call` goes through one. Each descriptor is rebuilt as the entry it was
    registered as, under its original `seq`, and every entry runs through the
    frame's own abort path: witnessed inverses newest first with their replay
    fences written to `wal_path`, then compensations newest first under the
    Phase-2 budget. An `aborted` record naming what ran is appended at the end.

    Returns `{seq: outcome}`, where outcome is one of `ran`, `failed`, `fenced`
    (a non-idempotent inverse a previous attempt had already fenced), `settled`
    (a discharge or `aborted` record already names it), `unresolved` (the call
    names no host body here, or its arguments were not captured at
    registration), or `stranded` (an E-Stop is in force, so nothing runs)."""
    services = dict(services or {})
    settled, fenced = _settled_seqs(wal_path)
    wal = _replay_wal_module().WriteAheadLog(wal_path).open()
    outcome: dict = {}
    try:
        frame = Frame(_ReplayContext(wal), "replay")
        # The replay frame belongs to no session: a live owner in this process
        # (a provider loaded to serve service-call descriptors) must neither
        # escrow its entries nor count them in its commit manifest.
        if frame._owner is not None:
            frame._owner.withdraw_frame(frame)
            frame._owner = None
        frame._aborting = True   # this drain is an abort: nothing commits
        if estop_engaged():
            frame._halted = True
        transactional: list = []
        compensations: list = []
        for descriptor in sorted(descriptors, key=lambda d: d.get("seq") or 0):
            seq = descriptor.get("seq")
            call = descriptor.get("call") or {}
            if seq in settled:
                outcome[seq] = "settled"
                continue
            idempotent = bool(descriptor.get("undo_idempotent"))
            if descriptor.get("entry") == "transactional" and seq in fenced \
                    and not idempotent:
                outcome[seq] = "fenced"
                continue
            target = _resolve_call(module, services, call)
            if target is None or not isinstance(call.get("args"), list):
                outcome[seq] = "unresolved"
                continue
            args = list(call["args"])
            if descriptor.get("entry") == "transactional":
                entry = _Transactional(
                    frame, lambda _witness, _t=target, _a=args: _t(*_a), None,
                    undo_idempotent=idempotent)
                entry.method = call["method"]
                transactional.append(entry)
            else:
                entry = _Compensation(frame, lambda _t=target, _a=args: _t(*_a),
                                      method=call["method"])
                compensations.append(entry)
            entry.seq = seq
        frame._transactional = transactional
        frame._deferred_transactional = list(transactional)
        frame._compensations = compensations
        frame._deferred_compensations = list(compensations)
        frame.drain()           # Phase 1, and the compensations enqueue
        frame._drain_phase2()   # Phase 2
        failed = {r.get("seq") for r in frame.compensation_residue}
        for entry in transactional:
            outcome[entry.seq] = ("stranded" if frame._halted
                                  else "failed" if entry.seq in failed
                                  else "ran" if entry.replayed else "unresolved")
        for entry in compensations:
            outcome[entry.seq] = ("stranded" if frame._halted
                                  else "failed" if entry.failed or entry.seq in failed
                                  else "ran" if entry.ran else "unresolved")
        ran = sorted(seq for seq, state in outcome.items() if state == "ran")
        if ran:
            wal.record_aborted(ran)
    finally:
        wal.close()
    return outcome


def _halted_now(where: str) -> bool:
    """Whether an E-Stop is in force, engaging one an operator armed through
    the latch file: the crossing seam's own check, asked without raising."""
    try:
        _estop_check(where)
    except EstopHalted:
        return True
    return False


def _wal_records(wal_path: str) -> list:
    records: list = []
    if not os.path.exists(wal_path):
        return records
    with open(wal_path, encoding="utf-8") as handle:
        for line in handle:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue   # a torn tail; the WAL seals it on open
    return records


def reissue_deferred(module: Any, wal_path: str, descriptors: list, *,
                     services: Optional[dict] = None) -> dict:
    """Fire owed deferred emissions in a fresh process (issue #1477).

    `descriptors` are the WAL's `deferred-emission` records whose flush a
    crashed session never reached. Each is rebuilt as the `_Deferred` entry it
    was, under its original `seq`, and they fire through the session's own
    flush (`SessionOwner._flush`), in program order: the same E-Stop check
    before each host body, the same continue-and-record, and the same
    `flushed` or `flush-residue` record after each fire. The recover side keeps
    the tier policy and its `reissue-fence`; this only performs.

    Returns `{seq: outcome}`: `ran` (fired, `flushed` written), `failed` (the
    host body raised, `flush-residue` written), `settled` (a `flushed` or
    `flush-residue` record already names it, so it is not fired again),
    `unresolved` (the call names no host body here, or its arguments are not a
    list), or `stranded` (an E-Stop is in force, nothing fires)."""
    services = dict(services or {})
    settled = {r.get("seq") for r in _wal_records(wal_path)
               if r.get("record") in ("flushed", "flush-residue")
               and type(r.get("seq")) is int}
    outcome: dict = {}
    queue: list = []
    for descriptor in sorted(descriptors, key=lambda d: d.get("seq") or 0):
        seq = descriptor.get("seq")
        call = descriptor.get("call") or {}
        if seq in settled:
            outcome[seq] = "settled"
            continue
        target = _resolve_call(module, services, call)
        if target is None or not isinstance(call.get("args"), list):
            outcome[seq] = "unresolved"
            continue
        args = list(call["args"])
        entry = _Deferred(call.get("receiver") or call["method"], call["method"],
                          args, lambda _t=target, _a=args: _t(*_a))
        entry.seq = seq
        queue.append(entry)
    if not queue:
        return outcome
    if _halted_now("reissue_deferred"):
        outcome.update({entry.seq: "stranded" for entry in queue})
        return outcome
    wal = _replay_wal_module().WriteAheadLog(wal_path).open()
    try:
        owner = SessionOwner(wal_getter=lambda: wal)
        owner._queue = queue
        owner._flush()
    finally:
        wal.close()
    for entry in queue:
        outcome[entry.seq] = ("stranded" if isinstance(entry.error, EstopHalted)
                              else "failed" if entry.error is not None
                              else "ran")
    return outcome


def reclaim_shared(module: Any, wal_path: str, grants: list, *,
                   services: Optional[dict] = None) -> dict:
    """Re-fire the declared inverse of every `shared` grant a crash left
    counted, in a fresh process, exactly once (item 308 S1, issue #1477).

    `grants` are the WAL's `shared-grant` records; the latest per handle wins,
    as it does for `revl recover`. The records the runtime's shared book
    writes are honoured: a handle with `shared-complete` is `settled`, one with
    `shared-reclaim-fence` is `fenced` (an earlier attempt's outcome is unknown,
    so it is not re-fired), and one whose latest count is empty is `settled`. A
    handle still counted is fenced durably BEFORE its inverse runs, and
    `shared-complete` is written only after the inverse returns, so a raise or
    a crash in between leaves the fence a later run reads as outcome unknown.

    Returns `{handle: outcome}`: `ran`, `failed`, `fenced`, `settled`,
    `unresolved` (the inverse names no host body here, or its arguments are not
    a list), or `stranded` (an E-Stop is in force, nothing is fenced or run)."""
    services = dict(services or {})
    records = _wal_records(wal_path)
    completed = {r.get("handle") for r in records if r.get("record") == "shared-complete"}
    fenced = {r.get("handle") for r in records if r.get("record") == "shared-reclaim-fence"}
    latest: dict = {}
    for grant in grants:
        latest[grant.get("handle")] = grant
    outcome: dict = {}
    owed: list = []
    for handle, grant in sorted(latest.items(), key=lambda kv: str(kv[0])):
        if handle in completed or not (grant.get("holders") or []) and handle not in fenced:
            outcome[handle] = "settled"
            continue
        if handle in fenced:
            outcome[handle] = "fenced"
            continue
        call = grant.get("inverse") or {}
        target = _resolve_call(module, services, call)
        if target is None or not isinstance(call.get("args"), list):
            outcome[handle] = "unresolved"
            continue
        owed.append((handle, target, list(call["args"]), call))
    if not owed:
        return outcome
    if _halted_now("reclaim_shared"):
        outcome.update({handle: "stranded" for handle, *_ in owed})
        return outcome
    wal = _replay_wal_module().WriteAheadLog(wal_path).open()
    try:
        for handle, target, args, call in owed:
            wal._write({"record": "shared-reclaim-fence", "handle": handle})
            try:
                _estop_check(f"shared {handle}")
                with _InFlight(component="shared", method=call.get("method"),
                               seq=None, entry="reclaim"):
                    target(*args)
            except EstopHalted:
                outcome[handle] = "stranded"
                continue
            except BaseException:  # noqa: BLE001 — the fence records it as unknown
                outcome[handle] = "failed"
                continue
            wal._write({"record": "shared-complete", "handle": handle})
            outcome[handle] = "ran"
    finally:
        wal.close()
    return outcome


# ---------------------------------------------------------------------------
# item 245: the session owner, the deferral queue, the commit/abort verbs
# ---------------------------------------------------------------------------


class SessionCommitError(RuntimeError):
    """A session commit could not proceed as asked — most often a stale manifest
    hash (the queue or the live composition changed since enumeration), which is
    refused rather than flushing a superset of what the human approved."""


class ApprovalCrossingRefused(RuntimeError):
    """A typed-approval crossing (`emit … with a`) that no valid `Approval[C]`
    covers (item 246, invariant 1 runtime half). Raised at the crossing BEFORE
    the host body runs, so a hand-built IR or a backend bug cannot cross a
    sensitive boundary silently. Carries the capability and the binding that
    failed for the why-trace."""

    def __init__(self, capability: str, reason: str) -> None:
        super().__init__(
            f"approval crossing refused for capability `{capability}`: {reason}")
        self.capability = capability
        self.reason = reason


class LeaseRefused(RuntimeError):
    """A capability lease (`effect lease …`, item 294 Slice 2) that cannot be
    acquired at runtime because no session driver / grant ledger backs it. The
    load-time gate (`Session._enforce_lease_gate`) already refuses an ungated
    lease before boot; this is the defensive twin, so a hand-built IR or a raw
    backend run cannot silently self-mint a grant with no operator ticket behind
    it (the self-mint consent bypass the design closes)."""

    def __init__(self, capability: str, reason: str) -> None:
        super().__init__(
            f"lease refused for capability `{capability}`: {reason}")
        self.capability = capability
        self.reason = reason


class LeaseHandle:
    """The value bound by `let l = effect lease …`. It names the standing grant
    the session minted from the approved ticket (by `requestId`) and carries the
    single scoped revoke exemption: `l.revoke()` retires THAT grant (its own,
    always-safe: revoking your own authority only narrows), riding the LIFO
    teardown. It names no other grant.

    Item 442 (issue #2693): a lease minted on a WIRING KEY also carries that key
    and the component that acquired it, so the same value is a delegated
    reference when it is handed to another component. It deliberately carries NO
    provider object: a delegatee may read fields off a value, so the thing that
    can fire the host body lives in the session's ledger, looked up by request id
    only AFTER the grant has been checked and spent. The handle is a lookup key,
    never a bearer token."""

    __slots__ = ("capability", "request_id", "_revoke_cb", "key", "holder")

    def __init__(self, capability: str, request_id: str,
                 revoke_cb: "Callable[[str], Any]", key: "str | None" = None,
                 holder: "str | None" = None) -> None:
        self.capability = capability
        self.request_id = request_id
        self._revoke_cb = revoke_cb
        self.key = key
        self.holder = holder

    def revoke(self) -> Any:
        return self._revoke_cb(self.request_id)


_CLOCK_ANCHOR: list = []


def _default_now_ms() -> int:
    """Epoch-ms for approval expiry, MONOTONIC-ANCHORED (roadmap 427 F8).

    The wall clock is sampled once; every later reading is that sample plus the
    elapsed `time.monotonic_ns()`. A settimeofday, an NTP step or a DST change
    therefore cannot move this backwards, and an `expiresAt` computed from one
    reading cannot be un-passed by a later one. The MCP session overrides
    `SessionOwner.now_ms` with its own ratcheted clock; this is the standalone-run
    default, which must not be weaker."""
    import time  # noqa: PLC0415 — stdlib
    if not _CLOCK_ANCHOR:
        _CLOCK_ANCHOR.append((int(time.time() * 1000), time.monotonic_ns()))
    wall_ms, mono_ns = _CLOCK_ANCHOR[0]
    return wall_ms + (time.monotonic_ns() - mono_ns) // 1_000_000


def _approval_scope_covers(scope: Optional[str], token: str) -> bool:
    """Whether an `Approval[scope]` covers a crossing of capability `token`
    (Decision 3, `C within C'`'s scope). Exact match or a glob scope."""
    if scope is None:
        return False
    if scope == token:
        return True
    from fnmatch import fnmatchcase  # noqa: PLC0415 — stdlib, only on a crossing
    return fnmatchcase(token, scope)


def _hash_manifest(target: dict) -> str:
    """The manifest hash binding the gate target (item 245, Decision 4). Over the
    canonical JSON of the target-defining state — the deferral queue descriptors,
    the escrowed/live witnessed seqs, and the live registry's components — so any
    drift (another enqueue, a swap) recomputes to a different hash and the confirm
    is refused. Deterministic: sorted keys, no whitespace variance."""
    payload = json.dumps(target, sort_keys=True, separators=(",", ":"))
    import hashlib  # noqa: PLC0415 — stdlib, only needed on a commit
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# item 485: the public bounded witness-inspection snapshot (and the item 483
# exact-state review token derived from it). docs/design/245-session-commit.md.
#
# The harness discovers live filesystem witnesses by reaching through
# `session._owner`, a frame `_registry`, and `_transactional` — runtime
# internals with no stability contract. `SessionOwner.witness_snapshot`
# replaces that reach-through with a supported, read-only surface: an
# IMMUTABLE (frozen dataclasses + tuples), BOUNDED (a documented cap on the
# enumerated entries) copy of the outstanding witnessed effects, each carrying
# a stable identity and a revision digest of its witness preimage — never the
# preimage itself, unless the caller is a trusted host.
# ---------------------------------------------------------------------------

#: The maximum number of witnessed entries the snapshot materializes into its
#: `effects` tuple. A pathological session cannot force an unbounded copy on the
#: inspecting host; past the cap the tuple is truncated and `truncated` is True.
#: The review TOKEN is still computed over the FULL outstanding set (below), so
#: a bounded display never weakens the exact-state binding.
_WITNESS_SNAPSHOT_BOUND = 4096


def _digest_witness(witness: Any) -> str:
    """A stable, non-reversible revision digest of a witness preimage (item
    483). Two entries with byte-equal witnesses digest alike; any change to the
    preimage changes the digest, so a review token bound to it refuses a
    confirm after the witness moved. Canonical JSON when the witness is
    JSON-shaped (the common case — a `{path, bak}`-style record), else its
    `repr`; never the preimage itself crosses the boundary."""
    try:
        payload = json.dumps(witness, sort_keys=True, separators=(",", ":"),
                             default=repr)
    except (TypeError, ValueError):
        payload = repr(witness)
    return "rev:sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _bound_receipt(witness: Any):
    """The ORIGINAL held-target receipt a guarded witnessed write bound onto its
    witness (issue #623), or None for a legacy witness that carries none. Read
    from `entry.witness` — the same place the discharge descriptor and the review
    token read — so the verdict/inspection surface consumes the original facts
    instead of reconstructing a parallel inventory from the path. Purely
    structural: the sensitive `preimage` stays out of it (that lives on the
    trusted `witness` field), only the original identity/size/digest crosses."""
    if isinstance(witness, dict):
        r = witness.get("receipt")
        if isinstance(r, dict):
            # identity + content facts of the original inode; never the preimage
            # sidecar path, which stays on the trusted `witness`.
            return {k: r.get(k) for k in
                    ("dev", "ino", "size", "digest", "created")}
    return None


def _bound_outcome(witness: Any):
    """The call outcome recorded on a witness (issue #623): success / failed /
    unknown / unattempted, or None for a witness that records none."""
    if isinstance(witness, dict):
        return witness.get("outcome")
    return None


@dataclasses.dataclass(frozen=True)
class WitnessEffect:
    """One outstanding (or already-settled) witnessed effect in a
    :class:`WitnessSnapshot` (item 485). Frozen: an inspecting host cannot
    mutate the live session by writing back to a snapshot entry.

    `status` distinguishes **live** (held on a live registry frame, undecided),
    **escrowed** (a mid-session-withdrawn frame's entry, awaiting the verdict),
    and **settled** (already discharged on commit or replayed on abort). `id`
    is stable across snapshots of the same live entry; `revision` is the digest
    of the witness preimage. `witness` is None unless the snapshot was taken by
    a trusted host — sensitive preimage details stay off the untrusted
    surface."""

    id: str
    status: str          # "live" | "escrowed" | "settled"
    kind: str            # "transactional" | "compensation"
    component: Optional[str]
    method: Optional[str]
    seq: Optional[int]
    revision: str
    witness: Any = None
    #: issue #623: the ORIGINAL held-target receipt (dev/ino/size/digest/created)
    #: this effect's witnessed write bound at registration, or None for a legacy
    #: witness. Unlike `witness`, the receipt identity is NOT gated on `trusted`:
    #: it is the non-sensitive original-inode fact the verdict/inspection APIs
    #: are meant to consume; the sensitive preimage stays on `witness`.
    receipt: Any = None
    #: issue #623: the recorded call outcome (success/failed/unknown/
    #: unattempted), or None for a witness that records none.
    outcome: Optional[str] = None

    def to_dict(self) -> dict:
        return {"id": self.id, "status": self.status, "kind": self.kind,
                "component": self.component, "method": self.method,
                "seq": self.seq, "revision": self.revision,
                "witness": self.witness,
                "receipt": self.receipt, "outcome": self.outcome}


@dataclasses.dataclass(frozen=True)
class WitnessSnapshot:
    """An immutable, bounded, read-only view of a session's witnessed effects
    (item 485). Replaces the harness reaching through `session._owner` /
    `frame._registry` / `_transactional`.

    Carries a stable `session`/`generation` identity, the ordered `effects`
    (program order: live registry frames first, then the escrow), and an opaque
    `token` binding the session, the generation and the ORDERED OUTSTANDING
    witness identities + revisions. `verdict` is the owner's settled verdict
    (None while pending). `truncated` is True when there were more than
    `bound` entries to enumerate — the token still covers the full outstanding
    set regardless."""

    session: Optional[str]
    generation: int
    verdict: Optional[str]
    token: str
    effects: tuple
    bound: int
    truncated: bool
    trusted: bool

    def to_dict(self) -> dict:
        return {"session": self.session, "generation": self.generation,
                "verdict": self.verdict, "token": self.token,
                "effects": [e.to_dict() for e in self.effects],
                "bound": self.bound, "truncated": self.truncated,
                "trusted": self.trusted}


class _Deferred:
    """One class-(b) descriptor on the deferral queue (item 245, Decision 3).
    Holds a serializable named-call descriptor for the WAL/manifest and a zero-arg
    thunk that fires the real host body at flush. The host body runs once, at
    flush, or never (on abort)."""

    __slots__ = ("receiver", "method", "args", "_fire", "seq", "fired", "error")

    def __init__(self, receiver: str, method: str, args: list,
                 fire: Callable[[], Any]) -> None:
        self.receiver = receiver
        self.method = method
        self.args = args
        self._fire = fire
        self.seq: Optional[int] = None
        self.fired = False
        self.error: Optional[BaseException] = None

    def descriptor(self) -> dict:
        return {"receiver": self.receiver, "method": self.method,
                "args": list(self.args)}

    def group(self) -> str:
        return f"{self.receiver}.{self.method}"

    def fire(self) -> None:
        """Invoke the host body once (flush). Best-effort — a raise is caught by
        the caller (continue-and-record), never here."""
        # item 443: a deferred emission is a boundary crossing that has not yet
        # happened, so an engaged E-Stop refuses it outright — nothing new
        # crosses after the button. The queue entry is left owed and enumerated,
        # never quietly dropped.
        _estop_check(f"{self.receiver}.{self.method}")
        _read_only_check(f"{self.receiver}.{self.method}")   # issue #2758
        self.fired = True
        fire, self._fire = self._fire, None
        if fire is not None:
            with _InFlight(component=self.receiver, method=self.method,
                           seq=self.seq, entry="deferred"):
                fire()


class SessionOwner:
    """The session's commit-state owner (item 245, docs/design/245-session-commit.md).

    One per driver lifetime. Owns the three session-scoped structures the commit
    verb derives its GATE TARGET from — never the runtime's per-call current
    frame (`_FRAME_BY_CTX`):

      * the DEFERRAL QUEUE — a FIFO of class-(b) descriptors, WAL-logged at
        enqueue, flushed (fired once, in program order) on commit, dropped on
        abort;
      * the DISCHARGE ESCROW — already-registered transactional/compensation
        entries of a mid-session withdrawal (a swap/undo), awaiting the verdict;
      * the LIVE-FRAME REGISTRY — every activation frame currently live.

    A session with three live components commits all three or none: the verdict
    is session-scoped, the accumulator is still the activation frame (Decision 1).
    The driver drives the two-phase commit (`enumerate` then `approve`) and the
    abort; this class holds the state and the durable WAL bookkeeping.
    """

    def __init__(self, wal_getter: Optional[Callable[[], Any]] = None) -> None:
        self._queue: list = []       # _Deferred, FIFO
        self._escrow: list = []      # _Transactional/_Compensation of withdrawn frames
        self._registry: list = []    # live Frames, registration order
        self._wal_getter = wal_getter
        self._verdict: Optional[str] = None    # None (pending) | "commit" | "abort"
        self.prompts = {"commit": 0, "perCall": 0, "residue": 0}
        # item 246 (docs/design/246-auto-approve.md, Decision 6): boundary calls
        # counted by posture at decision time. `silent` = class (a),
        # auto-approved on a checked inverse; `atCommit` = class (b), auto-approved
        # and enumerated at commit; `prompted` = class (c), a ticket surfaced to a
        # human. Class none is not a boundary call and stays out of all three
        # (and out of the percent-auto-approved denominator). The auto-approve
        # policy (Session) increments these; they are 0 for a session with no
        # policy configured, so the manifest is byte-identical there.
        self.approvals = {"silent": 0, "atCommit": 0, "prompted": 0}
        self.flush_residue: list = []
        # item 247 gap 2: the compensation residue from ESCROWED entries — the
        # entries of a mid-session-withdrawn frame whose Phase-2 offset runs in
        # `finalize_abort`, after the frame has already left `_registry`. A live
        # frame's residue stays on `frame.compensation_residue` and is merged with
        # this by `collect_compensation_residue` at the session boundary; without
        # this, an escrowed offset's failure was run but never recorded (dropped).
        self.compensation_residue: list = []
        # item 246, Decision 3: the typed-approval ledger, owned here beside the
        # deferral queue and the escrow. Each granted `Approval[C]` is one entry
        # bound to its capability, component, reach-closure candidate hash,
        # session, ttl and single-use `consumed` bit. The language-level frame
        # check (`Frame.approval_crossing`) and the operator-layer ticket path
        # (`Session.approve_ticket`) share THIS ledger — one consent mechanism,
        # two entry points. Empty and inert unless the approval policy is enabled.
        self.approval_ledger: list = []
        # whether the language-level frame check enforces: True only when the
        # session enabled the approval policy. Off = a `with a` crossing fires
        # normally (byte-identity — the edge only exists in new programs).
        self.approval_enforced: bool = False
        # the live generation's reach-closure candidate hash per component,
        # pushed by the session at load/swap. The frame check binds a token to it
        # (invariant 4, candidate-invalidates): a swap changes the hash and every
        # standing token whose closure moved fails the crossing.
        self.approval_candidates: dict = {}
        # the session identity a token is bound to (invariant 5, non-replayable):
        # a token minted in one session is refused in a later one, even over the
        # same workspace and WAL. None until the session sets it.
        self.session_id: Optional[str] = None
        # an injectable clock (ms since epoch) so expiry (invariant 3) is testable
        # without sleeping; defaults to the wall clock.
        self.now_ms: Callable[[], int] = _default_now_ms
        # item 294 Slice 2: the session's lease acquire/revoke bridge. A lease
        # `effect lease …` acquisition resolves the already-minted standing grant
        # through `lease_acquire`, and its disposer's own-requestId revoke rides
        # `lease_revoke`. Both are set by the session at owner install; None (and
        # inert) for a session with no lease-bearing program, so byte-identity
        # holds for every existing composition.
        self.lease_acquire: Optional[Callable[..., Any]] = None
        self.lease_revoke: Optional[Callable[[str], Any]] = None
        # item 442 (issue #2693): the delegated-crossing seam. `lease_provider`
        # resolves the provider a lease registered (by grant request id), never
        # from the handle; `delegate_begin` validates and decides the crossing,
        # spending the lease grant and any other authority the provider method's
        # reach needs, and attributes the use to the subject; `delegate_fired`
        # pairs the spends with their emission records after the provider
        # returns. All three are None (and inert) unless the session installs
        # them.
        self.lease_provider: Optional[Callable[[str], Any]] = None
        self.delegate_begin: Optional[Callable[..., Any]] = None
        self.delegate_fired: Optional[Callable[[list], Any]] = None

    def _wal(self) -> Optional[Any]:
        return self._wal_getter() if self._wal_getter is not None else None

    # -- item 246: the typed-approval ledger -------------------------------

    def grant_approval(self, entry: dict) -> None:
        """Record a granted `Approval[C]` (item 246). Called by the session's
        `approve_ticket`/`await approval` grant; the frame check reads it back at
        the crossing. Idempotent on `requestId`."""
        rid = entry.get("requestId")
        if any(e.get("requestId") == rid for e in self.approval_ledger):
            return
        self.approval_ledger.append(dict(entry))

    def find_approval(self, capability: str, component: str,
                      candidate_hash: Optional[str] = None) -> Optional[dict]:
        """The first VALID standing approval covering this crossing (all five
        bindings, invariants 2-5): unconsumed, unexpired, same capability scope,
        same component, same reach-closure candidate hash against the live
        generation, same session. None when nothing covers it — the crossing then
        fails closed (invariant 1, runtime half)."""
        want_hash = (candidate_hash if candidate_hash is not None
                     else self.approval_candidates.get(component))
        now = self.now_ms()
        for entry in self.approval_ledger:
            if entry.get("consumed"):
                continue
            if entry.get("component") != component:
                continue                                   # invariant 5: deputy
            if not _approval_scope_covers(entry.get("capability"), capability):
                continue                                   # wrong capability
            # roadmap 427 F8: expiry LATCHES. Once this ledger entry has been
            # seen past its deadline it stays dead, so no later clock reading —
            # a stepped wall clock, an injected `now_ms` — can hand it back.
            if entry.get("expiredAt") is not None:
                continue                                   # invariant 3: expired
            exp = entry.get("expiresAt")
            if exp is not None and now > exp:
                entry["expiredAt"] = now
                continue                                   # invariant 3: expired
            if want_hash is not None and entry.get("candidateHash") != want_hash:
                continue                                   # invariant 4: swapped
            if self.session_id is not None \
                    and entry.get("session") not in (None, self.session_id):
                continue                                   # invariant 5: session
            return entry
        return None

    def consume_approval(self, entry: dict) -> None:
        """Spend the token durably BEFORE the crossing fires (Decision 3,
        consume-before-fire). The `approval-consumed` WAL record is written and
        flushed here; a crash between it and the fire leaves consumed-but-unfired
        — fail-closed, a fresh approval is demanded on recover."""
        entry["consumed"] = True
        wal = self._wal()
        if wal is not None:
            wal.record_approval_consumed(entry.get("requestId"))

    # -- registry / escrow -------------------------------------------------

    def register_frame(self, frame: "Frame") -> None:
        if frame not in self._registry:
            self._registry.append(frame)

    def withdraw_frame(self, frame: "Frame") -> None:
        try:
            self._registry.remove(frame)
        except ValueError:
            pass

    def escrow(self, entry: Any) -> None:
        if entry not in self._escrow:
            self._escrow.append(entry)

    # -- deferral queue ----------------------------------------------------

    def enqueue(self, receiver: str, method: str, args: list,
                fire: Callable[[], Any], *,
                register: Optional[str] = None,
                idempotency: Optional[Any] = None) -> "_Deferred":
        """Append a class-(b) descriptor and WAL-log it at enqueue (Decision 3).
        The intent is durable here; the outcome is a later `flushed` record.

        item 440 §(b): `register`/`idempotency` ride the descriptor into the WAL
        so a FRESH-process recover can decide whether an OWED emission is safe to
        re-issue. Both default to absent, which reads as "not re-issuable" — the
        fail-closed direction and the pre-440 behaviour."""
        descriptor = _Deferred(receiver, method, list(args), fire)
        self._queue.append(descriptor)
        wal = self._wal()
        if wal is not None:
            record = wal.record_deferred_emission(
                receiver=receiver, method=method, args=list(args),
                register=register,
                idempotency=None if idempotency is None else str(idempotency))
            descriptor.seq = record["seq"]
        return descriptor

    # -- gate target + manifest (Decision 4) -------------------------------

    def _live_entries(self) -> list:
        """Every undischarged transactional/compensation entry the commit will
        discharge — from every live registry frame plus the whole escrow. This is
        the derivation the design insists on: owner-held state, never a current
        frame."""
        entries: list = []
        for frame in self._registry:
            entries += frame._transactional
            entries += frame._compensations
        entries += self._escrow
        return entries

    def _witnessed_seqs(self) -> list:
        """The WAL seqs of every undischarged witnessed/compensation entry — the
        set the consolidated discharge record names on commit. Empty when no WAL
        is attached (seq is None); the count for the manifest uses
        :meth:`_witnessed_count` instead, which is WAL-independent."""
        return sorted({e.seq for e in self._live_entries() if e.seq is not None})

    def _witnessed_count(self) -> int:
        # `_live_entries` mixes `_Transactional` (has `.replayed`) and
        # `_Compensation` (item 247: has no `.replayed` — a compensation offsets,
        # it never replays an inverse). Read `replayed` defensively so a live
        # compensation entry counts toward the commit gate target (it discharges
        # at commit, joining the discharge record) instead of crashing the
        # manifest — the two-step commit of a session holding a compensation.
        # A compensation that already RAN (a failed UI transaction unit settled
        # it, item 522 slice 3) is settled, exactly as `_entry_status` reads
        # it, so it is not live and must not move the hash the operator confirms.
        return sum(1 for e in self._live_entries()
                   if not e.discharged and not getattr(e, "replayed", False)
                   and not getattr(e, "ran", False))

    def _target(self) -> dict:
        """The gate target, hash-bound: (queue, live witnessed count, registry
        composition). Any drift — another enqueue, another witnessed call, a swap
        — changes the hash and refuses confirm. Uses a COUNT, not seqs, so the
        binding holds with or without a WAL attached."""
        return {
            "queue": [d.descriptor() for d in self._queue],
            "witnessed": self._witnessed_count(),
            "registry": sorted(f.name for f in self._registry),
        }

    # -- item 485/483: bounded witness inspection + exact-state review ------

    def _entry_kind(self, entry: Any) -> str:
        return "compensation" if isinstance(entry, _Compensation) else "transactional"

    def _entry_status(self, entry: Any, *, escrowed: bool) -> str:
        """live | escrowed | settled. Settled = the entry's fate is decided: a
        transactional discharged (commit) or replayed (abort), or a compensation
        discharged or already run in Phase 2. Read defensively — a compensation
        has no `replayed`, a transactional no `ran` (mirrors `_witnessed_count`
        reading `replayed` with getattr)."""
        if getattr(entry, "discharged", False) \
                or getattr(entry, "replayed", False) \
                or getattr(entry, "ran", False):
            return "settled"
        return "escrowed" if escrowed else "live"

    def _entry_identity(self, entry: Any) -> str:
        """A stable identity for one witnessed entry (item 483): the crossing it
        names plus its unique registration key — the WAL `seq` when a log is
        attached, else the process-monotonic `stamp`. Stable across repeated
        snapshots of the same live entry; distinct for every entry."""
        component = getattr(entry, "component", None) or "?"
        method = getattr(entry, "method", None) or "?"
        seq = getattr(entry, "seq", None)
        key = f"seq{seq}" if seq is not None else f"stamp{getattr(entry, 'stamp', id(entry))}"
        return f"{component}.{method}#{key}"

    def _ordered_entries(self) -> list:
        """Every witnessed entry in a deterministic PROGRAM order: each live
        registry frame's transactional then compensation entries (registration
        order), then the escrow. Each item is `(entry, escrowed)`."""
        ordered: list = []
        for frame in self._registry:
            for entry in list(frame._transactional) + list(frame._compensations):
                ordered.append((entry, False))
        for entry in self._escrow:
            ordered.append((entry, True))
        return ordered

    def _outstanding_identity(self, generation: int) -> list:
        """The ordered `(id, revision)` pairs of every OUTSTANDING entry (live or
        escrowed, not yet settled) — the exact-state material the review token
        and the snapshot token both bind. Excludes settled entries: a discharged
        or replayed effect is no longer outstanding."""
        pairs: list = []
        for entry, escrowed in self._ordered_entries():
            if self._entry_status(entry, escrowed=escrowed) == "settled":
                continue
            pairs.append([self._entry_identity(entry),
                          _digest_witness(getattr(entry, "witness", None))])
        return pairs

    def _outstanding_token(self, generation: int,
                           verdict: Optional[str]) -> str:
        """The opaque token binding session + generation + ordered outstanding
        witness identities/revisions (+ an optional intended `verdict`). Any
        drift — a new witnessed call, a swap, a changed witness preimage, a new
        generation — recomputes to a different token. Deterministic canonical
        JSON, like `_hash_manifest`."""
        payload = {
            "session": self.session_id,
            "generation": generation,
            "verdict": verdict,
            "outstanding": self._outstanding_identity(generation),
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def witness_snapshot(self, generation: int, *,
                         trusted: bool = False) -> "WitnessSnapshot":
        """A supported, read-only, IMMUTABLE, BOUNDED snapshot of the session's
        witnessed effects (item 485). This is the surface the harness uses
        instead of reaching through `_owner` / `_registry` / `_transactional`.

        `trusted` gates the witness PREIMAGE: an untrusted caller sees each
        effect's stable id, status and revision digest, but never the preimage
        itself. The `effects` tuple is capped at `_WITNESS_SNAPSHOT_BOUND`
        (`truncated` flags an overflow); the token binds the FULL outstanding
        set regardless, so a bounded display never weakens the binding."""
        effects: list = []
        truncated = False
        for entry, escrowed in self._ordered_entries():
            if len(effects) >= _WITNESS_SNAPSHOT_BOUND:
                truncated = True
                break
            _w = getattr(entry, "witness", None)
            effects.append(WitnessEffect(
                id=self._entry_identity(entry),
                status=self._entry_status(entry, escrowed=escrowed),
                kind=self._entry_kind(entry),
                component=getattr(entry, "component", None),
                method=getattr(entry, "method", None),
                seq=getattr(entry, "seq", None),
                revision=_digest_witness(_w),
                witness=(_w if trusted else None),
                receipt=_bound_receipt(_w),
                outcome=_bound_outcome(_w),
            ))
        return WitnessSnapshot(
            session=self.session_id,
            generation=generation,
            verdict=self._verdict,
            token=self._outstanding_token(generation, None),
            effects=tuple(effects),
            bound=_WITNESS_SNAPSHOT_BOUND,
            truncated=truncated,
            trusted=trusted,
        )

    def verdict_review_token(self, generation: int, verdict: str) -> str:
        """The exact-state review token for a `prepare_verdict` (item 483). Binds
        the intended `verdict` alongside the generation and outstanding witness
        identities, so a commit review and an abort review of the same state
        differ, and confirm can recompute for the right verdict. Self-describing:
        the verdict is carried in plaintext so `confirm_verdict` knows which
        verdict to recompute and enact."""
        core = self._outstanding_token(generation, verdict)
        return f"revl-verdict:{verdict}:{core}"

    def manifest(self) -> dict:
        """The commit manifest (Decision 4) — the one schema item 246 freezes
        against. `summary` is the prompt's one line; everything else is the
        evidence behind it. The hash binds the gate target."""
        summary: dict = {}
        for d in self._queue:
            summary[d.group()] = summary.get(d.group(), 0) + 1
        target = self._target()
        return {
            "deferred": [dict(d.descriptor(), site=None, group=d.group())
                         for d in self._queue],
            "summary": [{"group": g, "count": n}
                        for g, n in sorted(summary.items())],
            "fired": [],   # class-(c) crossings are logged at fire; 246 fills this
            "witnessed": {"count": target["witnessed"]},
            "residue": {"clean": True, "outstanding": []},
            "prompts": dict(self.prompts),
            # item 246: the posture tally and the headline percent, so the commit
            # manifest carries the auto-approve metrics beside the prompt counts.
            "approvals": dict(self.approvals),
            "percentAutoApproved": self.percent_auto_approved(),
            "hash": _hash_manifest(target),
        }

    def percent_auto_approved(self) -> Optional[float]:
        """`(silent + atCommit) / (silent + atCommit + prompted)` over calls that
        reached at least one crossing (item 246, Decision 6). None when no
        boundary call has been decided, so the ratio never divides by zero."""
        a = self.approvals
        denom = a["silent"] + a["atCommit"] + a["prompted"]
        if denom == 0:
            return None
        return round(100.0 * (a["silent"] + a["atCommit"]) / denom, 2)

    # -- commit (two-step, hash-bound) -------------------------------------

    def approve(self, manifest_hash: str) -> dict:
        """Confirm the commit against the approved hash (Decision 4). Recomputes
        the target hash; any drift since enumeration refuses. On match: writes
        `commit-approved` durably BEFORE the first fire, sets the verdict, and
        FLUSHES the queue FIFO. Returns a flush report. The caller then unloads
        the frames (which discharge) and calls `finalize_commit`."""
        current = _hash_manifest(self._target())
        if manifest_hash != current:
            raise SessionCommitError(
                "stale manifest hash — the deferral queue or the live "
                "composition changed since enumeration, so the confirm is "
                "refused. Re-enumerate: what fires must be exactly what was "
                "approved (item 245, Decision 4)")
        wal = self._wal()
        if wal is not None:
            wal.record_commit_approved(manifest_hash)
        self._verdict = "commit"
        self.prompts["commit"] += 1
        return self._flush()

    def _flush(self) -> dict:
        """Fire the deferral queue FIFO (program order), the causal order the
        intents were formed in. Each completed fire appends `flushed`; a raise is
        continue-and-record (`flush-residue`), so the remaining queue still
        flushes and the commit still completes."""
        wal = self._wal()
        fired, residue = [], []
        queue, self._queue = self._queue, []
        for d in queue:
            try:
                d.fire()
                fired.append(d.descriptor())
                if wal is not None and d.seq is not None:
                    wal.record_flushed(d.seq)
            except BaseException as error:  # noqa: BLE001 — best-effort, recorded
                d.error = error
                info = _error_record(error)
                residue.append({"seq": d.seq, **info})
                self.flush_residue.append({"seq": d.seq, "error": info})
                self.prompts["residue"] += 1
                if wal is not None and d.seq is not None:
                    wal.record_flush_residue(d.seq, info)
        return {"fired": fired, "flushResidue": residue}

    def finalize_commit(self) -> list:
        """Write the ONE consolidated discharge record over every committed
        transactional/compensation seq (escrow + live frames), after the flush and
        the frame unload, before `activation-complete` (Decision 1/3). Returns the
        discharged seqs."""
        seqs = self._witnessed_seqs()
        wal = self._wal()
        if wal is not None and seqs:
            wal.record_discharge(seqs)
        return seqs

    # -- abort -------------------------------------------------------------

    def begin_abort(self) -> None:
        """Mark every live registry frame aborting BEFORE any teardown starts
        (Decision 5: the `_aborting` bit must be set before a frame's drain, or
        that drain implicitly commits it), then drop the deferral queue. Zero
        cost, zero crossings — nothing fired, so nothing to invert or offset."""
        self._verdict = "abort"
        for frame in self._registry:
            frame.abort()
        # escrowed frames' entries also revert: they were withdrawn but never
        # committed, so the session abort replays them too. Mark their frames.
        for entry in self._escrow:
            entry.frame.abort()
        self._queue = []   # DROP: no host body runs

    def finalize_abort(self) -> dict:
        """Replay the escrowed entries (reverse-seq, after the live cascade), then
        write the `aborted` completion record naming every seq whose inverse
        actually ran (Decision 5). The absence of `commit-approved` is the
        verdict; this record only lets recover tell a completed abort from a
        crashed one.

        An inverse that RAISED did not run to completion: it is recorded as
        `restore-residue` (continue-and-record, issue #1473) and is not named in
        the `aborted` record, so recover does not read it as done. Every older
        entry still replays."""
        replayed: list = []
        # escrow replays reverse-seq, in its own two phases (transactional
        # inverses, then owed compensations) — the contract's phase rules.
        # item 247 second-pass (F5): the sort key carries the process-monotonic
        # `stamp` as a tiebreaker AFTER `seq`, so LIFO holds even in a NON-
        # recorded session where every `seq` is None: without it the key
        # collapsed to a constant 0, the stable sort kept insertion order
        # (oldest-first), and a FIFO replay of overlapping idempotent-total
        # inverses destroyed pre-session data while reporting `noResidue: true`
        # (the item-369 hazard). With a WAL, `seq` still dominates (it is
        # monotonic with registration too), so the recorded ordering is
        # unchanged.
        escrow = sorted(self._escrow,
                        key=lambda e: (e.seq if e.seq is not None else 0, e.stamp),
                        reverse=True)
        transactional = [e for e in escrow if isinstance(e, _Transactional)]
        compensations = [e for e in escrow if isinstance(e, _Compensation)]
        # issue #1473: continue-and-record, the teardown contract's Phase-1 rule
        # (teardown-contract.md, "Phase-1 failure"), exactly as a live frame's
        # `drain` applies it. A raising restore is recorded as `restore-residue`
        # and the older escrowed entries still replay. Before this the first
        # raise escaped `Session.abort`: every older undo was skipped and the
        # session was left loaded, with its owner half settled.
        failed: set = set()
        for entry in transactional:
            try:
                entry()   # verdict is settled (abort), so this replays
            except BaseException as error:  # noqa: BLE001 — recorded, never re-raised
                failed.add(id(entry))
                self.compensation_residue.append(_residue_record(
                    entry, kind=_RESTORE_RESIDUE, outcome="failed",
                    attempted_flag=True, attempted={"phase": 1},
                    error=_error_record(error)))
            # a restore that raised did not run to completion, so the `aborted`
            # record does not name it as replayed
            if entry.replayed and entry.seq is not None \
                    and id(entry) not in failed:
                replayed.append(entry.seq)
        for entry in compensations:
            entry._run_phase2()
            # item 247 gap 2: an escrowed offset that raised is residue too —
            # record it (previously run-and-dropped), same shape and severity as
            # the live-frame Phase-2 residue, so the session boundary sees it.
            if entry.failed:
                self.compensation_residue.append(_residue_record(
                    entry, outcome="failed", attempted_flag=True,
                    attempted={"phase": 2},
                    error=_error_record(entry.error)))
        self._escrow = []
        # collect the seqs the live frames replayed too (their inverses ran
        # during the driver's unload)
        for frame in self._registry:
            raised = {r.get("seq") for r in frame.compensation_residue
                      if r.get("kind") == _RESTORE_RESIDUE}
            for entry in frame._transactional:
                if entry.replayed and entry.seq is not None \
                        and entry.seq not in raised:
                    replayed.append(entry.seq)
        replayed = sorted(set(replayed))
        wal = self._wal()
        if wal is not None:
            wal.record_aborted(replayed)
        return {"replayed": replayed}

    # -- compensation residue (item 247 gap 2) -----------------------------

    def collect_compensation_residue(self) -> list:
        """Every `unresolved` compensation-residue fact this session produced —
        the merge of each live registry frame's `compensation_residue` and the
        escrow residue this owner captured in `finalize_abort` (item 247 gap 2,
        design Decision 2). This is the owner-held enumeration the 246 session
        boundary reads: a session that ends with an offset it could not land
        surfaces it here, never a silently growing in-memory list.

        Deduplicated by identity, so a frame that appears in both the registry
        and (transiently) elsewhere is not double-counted."""
        records: list = []
        seen: set = set()
        for frame in self._registry:
            for rec in getattr(frame, "compensation_residue", ()):  # noqa: B009
                key = id(rec)
                if key not in seen:
                    seen.add(key)
                    records.append(rec)
        for rec in self.compensation_residue:
            key = id(rec)
            if key not in seen:
                seen.add(key)
                records.append(rec)
        return records


# ---------------------------------------------------------------------------
# config resolution
# ---------------------------------------------------------------------------


class ConfigError(TypeError):
    pass


_TYPES = {"Str": str, "Int": int, "Bool": bool}

#: component name -> the configuration it last actually ran with, *after*
#: defaults were applied.  A demo can read this to show what a component
#: really got, not what the host passed in.
RESOLVED_CONFIG: dict = {}

# ConfigSchema is constructed name-less in emitted output; the resolution is
# parked here until the component's Frame (built on the very next line of the
# emitted `apply`) names it. The third element is the set of field names the
# author declared `Secret[T]` — carried alongside the values so the trace line
# can be built without the secrets and the real values still reach the
# component (item 256 Slice 3, §7b).
_pending_config: Optional[tuple] = None


def resolved_config(name: Optional[str] = None):
    """The resolved configuration of ``name`` (or every component's, as a
    dict) — the values a component actually ran with, defaults included."""
    if name is None:
        return {key: dict(value) for key, value in RESOLVED_CONFIG.items()}
    value = RESOLVED_CONFIG.get(name)
    return dict(value) if value is not None else None


def _flush_config_trace(name: str) -> Optional[dict]:
    """Attribute the parked resolution to ``name``, record it, return it.

    The trace line is an externalisation: `revl run` prints it to stdout and the
    MCP session captures it into the `revl_load` response, where it lands in a
    model's context. A field the author declared `Secret[T]` is therefore
    rendered as the redaction placeholder — the field is still named, still in
    the same position, so the line keeps saying which fields resolved and which
    defaulted; only the confidential bytes are gone (item 256 Slice 3, §7b).

    `RESOLVED_CONFIG` and the dict handed to the component keep the real value:
    the component was granted it, the log and the agent were not."""
    global _pending_config
    if _pending_config is None:
        return None
    resolved, defaulted, secret_fields = _pending_config
    _pending_config = None
    RESOLVED_CONFIG[name] = resolved
    def _dump(value):
        try:
            return json.dumps(value)
        except TypeError:
            # issue #3595: a variant config value is a native case instance at
            # runtime; the trace line carries its wire form instead.
            import bridge  # noqa: PLC0415 — same backend dir as runtime
            return json.dumps(bridge._encode_value(value))

    body = ", ".join(
        f"{key}=" + (f'"{confidential.REDACTED}"' if key in secret_fields
                     else _dump(resolved[key]))
        for key in sorted(resolved))
    tail = f" [defaults: {', '.join(defaulted)}]" if defaulted else ""
    _record(f"{name}.config {{{body}}}{tail}")
    return resolved


class ConfigSchema:
    """Config fields as ``(name, type, default)`` triples; ``default=None``
    means required (IR ``"default": null``).

    The emitted plugin dict carries the schema as ``'Config'``, and
    cordis-py's ``resolve_config`` validates/resolves before ``apply`` runs
    (dict plugins read ``Config`` via ``dict.get`` since fork commit
    ``1c5e6f1`` — see REPORT.md F2). ``validate`` speaks cordis-py's Config
    protocol (``{issues, value}`` result); ``resolve`` is kept for
    hand-written host code that validates eagerly and wants a plain dict.
    """

    def __init__(self, fields: list, name: Optional[str] = None,
                 secret: Optional[list] = None) -> None:
        self.fields = [tuple(field) for field in fields]
        # Optional: emitted output constructs schemas positionally and
        # name-less, but a hand-written host may name one and get the
        # `<name>.config` trace event without a Frame.
        self.name = name
        # item 256 Slice 3: the fields the author declared `Secret[T]`. The
        # qualifier is stripped off the declared type before lowering, so the
        # emitter passes the names here explicitly; a hand-written host that
        # spells the qualifier in the type is honoured too. Empty for every
        # schema that declares none, which is the byte-identical path.
        self.secret_fields = frozenset(secret or ()) | frozenset(
            field[0] for field in self.fields
            if len(field) > 1 and confidential.is_secret_type(field[1]))

    def _resolve(self, config: Any) -> tuple[dict, list, list]:
        value = dict(config or {})
        defaulted: list = []
        issues = []
        for name, type_name, default in self.fields:
            if name not in value:
                if default is None:
                    issues.append(f'missing required config field "{name}"')
                    continue
                value[name] = default
                defaulted.append(name)
            expected = _TYPES.get(type_name)
            if expected is None:
                continue
            ok = isinstance(value[name], expected)
            if expected is int and isinstance(value[name], bool):
                ok = False  # bool is an int subclass; keep Int honest
            if not ok:
                issues.append(f'config field "{name}" expects {type_name}')
        return value, defaulted, issues

    def _park(self, value: dict, defaulted: list) -> None:
        global _pending_config
        # Remember the resolved value of every `Secret[T]` field, so the SAME
        # bytes are scrubbed if they surface at a capture point that carries no
        # marking of its own — a credential threaded from config into a witness,
        # say. Exact-value matching, so nothing else is affected.
        for field in self.secret_fields:
            if field in value:
                confidential.register_secret_value(value[field])
        _pending_config = (dict(value), defaulted, self.secret_fields)
        if self.name is not None:
            _flush_config_trace(self.name)

    def resolve(self, config: Any) -> dict:
        value, defaulted, issues = self._resolve(config)
        if issues:
            raise ConfigError("invalid config:\n" + "\n".join(f"  - {issue}" for issue in issues))
        self._park(value, defaulted)
        return value

    def validate(self, config: Any) -> "_ConfigResult":
        """cordis-py ``Config.validate`` protocol: return ``{issues, value}``
        instead of raising (fiber.resolve_config turns a truthy ``issues``
        into a ValidationError and the fiber lands FAILED). A valid
        resolution is parked exactly like ``resolve`` so the component's
        Frame — built next in the emitted ``apply`` — still attributes the
        ``<name>.config`` trace event and R4 ``resolved_config`` state."""
        value, defaulted, issues = self._resolve(config)
        if not issues:
            self._park(value, defaulted)
        return _ConfigResult(issues, value)


class _ConfigResult:
    """The ``{issues, value}`` object cordis-py's ``resolve_config`` expects."""

    __slots__ = ("issues", "value")

    def __init__(self, issues: list, value: dict) -> None:
        self.issues = issues
        self.value = value


# ---------------------------------------------------------------------------
# string interpolation (`format` expressions)
# ---------------------------------------------------------------------------


def fmt(template: str, *args: Any) -> str:
    """Substitute ``$0``, ``$1``… placeholders; ``$$`` is a literal dollar
    (IR v1/A4: split on placeholders first, then unescape)."""
    parts = re.split(r"(\$\$|\$\d+)", template)
    out = []
    for part in parts:
        if part == "$$":
            out.append("$")
        elif part.startswith("$") and part[1:].isdigit():
            out.append(str(args[int(part[1:])]))
        else:
            out.append(part)
    return "".join(out)


# ---------------------------------------------------------------------------
# stub stdlib: host builtins
# ---------------------------------------------------------------------------


class _Closable:
    _serial = 0

    def __init__(self) -> None:
        cls = type(self)
        cls._serial += 1
        self.serial = cls._serial
        self.closed = False
        # attribute this resource to the activation acquiring it, so a hot-swap
        # of the owning instance can capture and migrate its state. Inert
        # outside a component body (a bare `Map.new()` in a test tracks nothing).
        _register_resource(self)

    @property
    def _tag(self) -> str:
        return f"{type(self).__name__.lower()}#{self.serial}"

    def _check_open(self, op: str) -> None:
        if self.closed:
            raise RuntimeError(f"{self._tag}.{op} after close/drop — use-after-free")


# .. _pool-job-semantics:
#
# Pool and Job — the cross-tier semantics
# =======================================
#
# `Pool` and `Job` used to be no-ops ("functional placeholders" in
# docs/v2.0-roadmap.md).  They are now real state machines.  This block is
# the single normative definition; backends/typescript/runtime.ts,
# backends/rust/emit.py::_emit_host_stubs and
# backends/java/emit.py::_emit_pool_runtime/_emit_job_runtime implement
# exactly this and reference it by name.  Divergence between tiers is this
# project's recurring bug class, so the rule is: change this text first,
# then change all four implementations.
#
# Both are dependency-free and deterministic — no driver, no wall-clock, no
# threads, no timers.  Every "wait" is an explicit, bounded number of
# cooperative scheduler turns.
#
# Pool — a bounded connection pool
# --------------------------------
#   Pool.open(url, size)   `size` must be an integer >= 1, else PoolError.
#                          A url starting with "boom://" refuses (the A8
#                          test hook).  Opens with `size` idle connections
#                          numbered 1..size.  Records "<tag>.open <url>".
#   acquire() -> Int       Checks out the lowest-numbered idle connection
#                          (determinism).  PoolError if the pool is closed or
#                          exhausted.  Records
#                          "<tag>.acquire conn=<k> <in_use>/<size>".
#   release(conn)          Returns `conn`.  PoolError if the pool is closed or
#                          `conn` is not currently checked out.  Records
#                          "<tag>.release conn=<k> <in_use>/<size>".
#   query(sql) -> []       Borrows a connection for the duration of the call
#                          (so it fails when the pool is exhausted), records
#                          "<tag>.query <sql>", returns no rows.
#   execute(sql) -> 1      Same borrow, records "<tag>.execute <sql>",
#                          returns 1 (rows affected).
#   close()                PoolError if already closed.  Force-releases every
#                          checked-out connection, then capacity is 0 and
#                          EVERY later operation (including close) raises.
#                          Records "<tag>.close <url>".
#   capacity()/in_use()/available()   accounting, for assertions.
#
#   Invariant: while open, in_use() + available() == capacity() == size;
#   after close(), capacity() == in_use() == available() == 0.
#
#   The borrow inside query/execute is deliberately *silent* (no trace event)
#   so existing trace expectations stay byte-identical; only an explicit
#   acquire/release is traced.
#
# Job — a cancellable asynchronous unit of work
# ---------------------------------------------
#   Job.TICKS = 5          scheduler turns of simulated work.
#   Job.run(name)          -> a handle in state "pending"; records
#                          "job.run <name> start" at *call* time.
#   await handle           Suspends the caller, yielding to the scheduler once
#                          per remaining tick, then state becomes "done",
#                          records "job.run <name> done", and the awaited
#                          value is `name`.  Awaiting a job that is (or
#                          becomes) cancelled raises JobCancelled.  Awaiting a
#                          done job again returns `name` without re-recording.
#   handle.cancel() -> Bool  pending -> "cancelled" (True) and records
#                          "job.run <name> cancelled"; on a done or already
#                          cancelled job it is a no-op returning False.
#                          A divert/teardown that cancels the awaiting task
#                          cancels the job — that is the A1 boundary made
#                          observable.
#   handle.state()         "pending" | "done" | "cancelled"
#   Job.pending()          how many handles are still "pending" — a component
#                          torn down mid-await leaves this > 0 unless the
#                          teardown cancelled.
#   Job.reset()            test helper: forget every handle.
#
# Naming per tier follows that tier's conventions (py `in_use()`, TS
# `inUse()`, rust `in_use()`, java `inUse()`); the state machines, the error
# conditions and the trace strings are identical.  One documented entry-point
# difference: rust splits `Job.run` into `Job::spawn(name) -> JobHandle` (the
# handle, as on the other tiers) and `pub async fn Job::run(name) -> String`
# (the async shorthand the emitted `await Job.run(name)` call site uses), so
# that emitted rust stays a plain `.await`.  Same state machine either way.
# Java has no coroutines, so its handle is driven by `handle.await()` rather
# than by the language's `await`.


class PoolError(RuntimeError):
    """A pool used past its capacity or past its close."""


class Pool(_Closable):
    """A bounded connection pool over a deterministic in-memory database.

    Real pool accounting (see :ref:`pool-job-semantics`): a finite set of
    connections, acquire/release bookkeeping, an exhaustion error, and a
    close that actually releases.  The *database* behind it is still a
    deterministic fake — no driver dependency — so `query` returns no rows
    and `execute` reports one affected row.
    """

    _serial = 0

    def __init__(self, url: str, size: int) -> None:
        super().__init__()
        self.url = url
        self.size = size
        self._idle: list = list(range(1, size + 1))
        self._in_use: list = []
        self.queries: list = []
        self.executed: list = []

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def open(cls, url: str, size: int) -> "Pool":
        if isinstance(url, str) and url.startswith("boom://"):
            # deliberate test hook: a refusing acquisition, so suites can
            # exercise mid-body failure semantics (IR v1/A8, paper L-Raise)
            _record(f"pool.open refused {url}")
            raise RuntimeError(f"refused to open {url}")
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise PoolError(f"pool size must be an integer >= 1 (got {size!r})")
        pool = cls(url, size)
        _record(f"{pool._tag}.open {url}")
        return pool

    def close(self) -> None:
        self._check_open("close")
        self._in_use.clear()  # a close releases what is still checked out
        self._idle.clear()
        self.closed = True
        _record(f"{self._tag}.close {self.url}")

    # -- accounting --------------------------------------------------------

    def capacity(self) -> int:
        return 0 if self.closed else self.size

    def in_use(self) -> int:
        return len(self._in_use)

    def available(self) -> int:
        return len(self._idle)

    def _check_open(self, op: str) -> None:
        if self.closed:
            raise PoolError(f"{self._tag}.{op} after close/drop — use-after-free")

    def _borrow(self, op: str) -> int:
        self._check_open(op)
        if not self._idle:
            raise PoolError(
                f"{self._tag}.{op} exhausted (size={self.size}, in_use={len(self._in_use)})"
            )
        conn = self._idle.pop(0)
        self._in_use.append(conn)
        return conn

    def _give_back(self, conn: int) -> None:
        self._in_use.remove(conn)
        self._idle.append(conn)
        self._idle.sort()

    # -- explicit acquire/release (traced) ---------------------------------

    def acquire(self) -> int:
        conn = self._borrow("acquire")
        _record(f"{self._tag}.acquire conn={conn} {len(self._in_use)}/{self.size}")
        return conn

    def release(self, conn: int) -> None:
        self._check_open("release")
        if conn not in self._in_use:
            raise PoolError(f"{self._tag}.release conn={conn} is not checked out")
        self._give_back(conn)
        _record(f"{self._tag}.release conn={conn} {len(self._in_use)}/{self.size}")

    # -- statements (borrow a connection for the call) ---------------------

    def query(self, sql: str) -> list:
        conn = self._borrow("query")
        try:
            self.queries.append(sql)
            _record(f"{self._tag}.query {sql}")
            return []
        finally:
            self._give_back(conn)

    def execute(self, sql: str) -> int:
        conn = self._borrow("execute")
        try:
            self.executed.append(sql)
            _record(f"{self._tag}.execute {sql}")
            return 1
        finally:
            self._give_back(conn)


class JobCancelled(RuntimeError):
    """Raised when a cancelled job is awaited."""


class JobHandle:
    """One asynchronous unit of work (see :ref:`pool-job-semantics`).

    Awaitable, cancellable, and observable while in flight — `await
    Job.run(...)` therefore exercises the A1 divert boundary against real
    async state instead of a no-op.  Determinism: the work is exactly
    ``Job.TICKS`` cooperative scheduler turns, never a timer.
    """

    __slots__ = ("name", "serial", "_state", "_remaining")

    def __init__(self, name: str) -> None:
        Job._serial += 1
        self.serial = Job._serial
        self.name = name
        self._state = "pending"
        self._remaining = Job.TICKS
        Job._handles.append(self)
        _record(f"job.run {name} start")

    def state(self) -> str:
        return self._state

    @property
    def remaining(self) -> int:
        return self._remaining

    def cancel(self) -> bool:
        """pending -> cancelled (True); a no-op returning False otherwise."""
        if self._state != "pending":
            return False
        self._state = "cancelled"
        _record(f"job.run {self.name} cancelled")
        return True

    async def _drive(self) -> str:
        import asyncio  # noqa: PLC0415 — only needed when a job is awaited

        if self._state == "done":
            return self.name
        if self._state == "cancelled":
            raise JobCancelled(f'job "{self.name}" cancelled')
        try:
            while self._remaining > 0:
                await asyncio.sleep(0)
                if self._state == "cancelled":
                    raise JobCancelled(f'job "{self.name}" cancelled')
                self._remaining -= 1
        except asyncio.CancelledError:
            # a divert (or any teardown) during the await cancels the job
            self.cancel()
            raise
        self._state = "done"
        Job.runs.append(self.name)
        _record(f"job.run {self.name} done")
        return self.name

    def __await__(self):
        return self._drive().__await__()

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<job#{self.serial} {self.name} {self._state}>"


class TaskFailed(RuntimeError):
    """Awaiting a `Task[T]` whose call failed or was cancelled (issue #3968)."""


class Task:
    """The handle of a started call (`let t = start …`, issue #3968,
    docs/stdlib-2.0.md §Task): `done()`, the non-blocking `result()`,
    `cancel()`, and `await t`. The call runs on the event loop from the
    moment it is started; the frame that started it cancels it on teardown.

    `result()` is `None` while running (revl's `Opt` is host-None/value), an
    `Ok(value)` once the call returned, an `Err(cause)` once it failed or was
    cancelled. Reading the result, or awaiting the handle, marks the failure
    as read; a failure nobody reads is reported when the frame is disposed."""

    __slots__ = ("label", "_frame", "_state", "_value", "_error", "_read",
                 "_future", "_settled", "_awaitable")

    def __init__(self, awaitable: Any, label: str, frame: Any) -> None:
        import asyncio  # noqa: PLC0415

        self.label = label
        self._frame = frame
        self._awaitable = awaitable
        self._state = "running"
        self._value: Any = None
        self._error: Optional[str] = None
        self._read = False
        self._settled = asyncio.Event()
        _record(f"task {label} start")
        self._future = asyncio.ensure_future(self._drive(awaitable))
        self._future.add_done_callback(lambda _: self._release())

    def _release(self) -> None:
        """Leave the frame's bookkeeping once nothing is left to cancel or to
        report: the call is over, and a failure has been read. A long-running
        component starts tasks for as long as it lives."""
        if self._future.done() and (self._state != "failed" or self._read):
            self._frame._tasks.pop(self, None)

    async def _drive(self, awaitable: Any) -> None:
        import asyncio  # noqa: PLC0415

        try:
            value = await awaitable
        except asyncio.CancelledError:
            self._settle("cancelled", error="cancelled")
            return
        except Exception as exc:  # noqa: BLE001: the cause is the report
            self._settle("failed", error=f"{type(exc).__name__}: {exc}")
            return
        self._settle("done", value=value)

    def _settle(self, state: str, value: Any = None,
                error: Optional[str] = None) -> None:
        if self._state != "running":
            return
        self._state = state
        self._value = value
        self._error = error
        self._settled.set()
        _record(f"task {self.label} {state}"
                + (f": {error}" if state == "failed" else ""))

    def state(self) -> str:
        return self._state

    def done(self) -> bool:
        return self._state != "running"

    def result(self) -> Any:
        if self._state == "running":
            return None
        self._read = True
        self._release()
        if self._state == "done":
            return Ok(self._value)
        return Err(self._error)

    def cancel(self) -> bool:
        """running -> cancelled (True); a no-op returning False otherwise."""
        if self._state != "running":
            return False
        import inspect  # noqa: PLC0415

        self._settle("cancelled", error="cancelled")
        self._future.cancel()
        if inspect.iscoroutine(self._awaitable) \
                and inspect.getcoroutinestate(self._awaitable) == inspect.CORO_CREATED:
            # cancelled before its first tick: the call never ran, close it
            # so the host does not warn about a coroutine never awaited
            self._awaitable.close()
        else:
            # a handle with its own `cancel()` (a `Job.run` handle, a Future)
            # is told directly: cancelled before the first tick, `_drive` has
            # not awaited it yet, so no CancelledError would ever reach it
            own_cancel = getattr(self._awaitable, "cancel", None)
            if callable(own_cancel):
                own_cancel()
        return True

    async def _wait(self) -> Any:
        self._read = True
        await self._settled.wait()
        self._release()
        if self._state == "done":
            return self._value
        raise TaskFailed(f"task {self.label} {self._state}: {self._error}")

    def __await__(self):
        return self._wait().__await__()

    def __repr__(self) -> str:  # pragma: no cover: debugging aid
        return f"<task {self.label} {self._state}>"


class Job:
    """Async host builtin (IR v1): `Job.run(name)` schedules a cancellable
    unit of work and returns an awaitable handle — see
    :ref:`pool-job-semantics`."""

    TICKS = 5

    runs: list = []          # names of jobs that completed (back-compatible)
    _handles: list = []
    _serial = 0

    @classmethod
    def run(cls, name: str) -> JobHandle:
        return JobHandle(name)

    @classmethod
    def pending(cls) -> int:
        """Handles still in flight — teardown residue, made countable."""
        return sum(1 for handle in cls._handles if handle.state() == "pending")

    @classmethod
    def handles(cls) -> list:
        return list(cls._handles)

    @classmethod
    def reset(cls) -> None:
        cls._handles.clear()
        cls.runs.clear()
        cls._serial = 0


# ---------------------------------------------------------------------------
# Stream[T] reactive types (roadmap item 130, docs/design/130-stream-reactive-types.md)
# ---------------------------------------------------------------------------
#
# This is the REFERENCE definition of the subscribe / next / close protocol
# (design §4.6). A `Stream[T]` is a capability to acquire a single-consumer
# subscription; the subscription is an acquire/undo BRACKET whose inverse
# `close` runs on the owner's teardown, so unloading the owner CLOSES the
# stream before the owner disappears (the core guarantee, §0). Two review-
# critical properties live here and nowhere else:
#
#   * cancellation-first `next` (§9 Part A). `next` parks on a fresh future
#     woken by an item, a terminal, OR `close`; the loop checks the tripped
#     cancel flag BEFORE a buffered item, so `close` during a parked `next`
#     resolves it as terminal `Closed` and the bracket inverse is reachable off
#     the teardown path — an outstanding `next` on a dead provider can neither
#     deadlock nor leak.
#   * provider death is a terminal, never silence (§9 Part B). A source's
#     `close()`/`fault()` delivers `Closed`/`Faulted` to every live
#     subscription's outstanding `next`, so a `next` is always terminated by
#     exactly one of owner-teardown or a provider terminal.
#
# Slice 2 adds the rest of §4.4's declared policies and the §1 pure combinators
# without touching either property. Every subscription's buffer is BOUNDED —
# there are no unbounded buffers — and the overflow policy is declared at
# `subscribe`:
#
#   error (default)  terminal `Faulted(overflow)`; the subscription closes
#   drop_newest      discard the incoming item, RECORDED (never silent)
#   drop_oldest      evict the buffer head, RECORDED (never silent)
#   block            refuse the delivery and PAUSE the provider (the `Paused`
#                    state index) until the consumer drains
#
# `block`'s resume is the item's one time-windowed behavior, and it fires on the
# deterministic test clock (§8): a `drain <n><unit>` window arms an `after`
# schedule whose firing re-checks the buffer, so a paused provider resumes on
# `Clock.advance(ms)` — a step in the timeline, never a wall-clock sleep. With no
# window declared the resume is eager, at the `next` that drains the buffer.
#
# The combinators (`map`/`filter`/`take`) are DERIVED STREAMS: `StreamStage`
# links sit between the source and the subscription, and a link's `close` closes
# its upstream link, so the chain rides the ONE bracket the `subscribe`
# registers. Both review-critical properties survive the chain by construction —
# cancellation is the consumer-end `_closed` flag plus the owner-withdrawal poll
# (neither of which a stage can intercept), and a terminal pushed at the source
# propagates through every link to the consumer's outstanding `next`.


class StreamFaulted(RuntimeError):
    """A subscription's `next` observed a terminal `Faulted(reason)` — a
    provider abort (§4.3) or a bounded-buffer overflow under the `error` policy
    (§4.4). Carries the reason so a consumer/teardown can attribute it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _StreamClosed:
    """The terminal value a `next` returns on an orderly close — the `Closed`
    event (design §4.3). A singleton so a consumer can identity-test it."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return "<stream Closed>"


STREAM_CLOSED = _StreamClosed()


class StreamSource:
    """The provider side of a `Stream[T]` (design §1). A test provider `emit`s
    items explicitly; `close()` is the terminal-delivering inverse the
    subscription's core guarantee rests on (§0), and `fault(reason)` models a
    provider abort. Registered on `Stream._sources` so a harness can drive it,
    exactly as `Job._handles` exposes in-flight jobs.

    Slice 3 makes the SAME object the derived stream behind `subscribe
    merge(a, b)` (design §1): a merged stream is a provider whose items come
    from its upstreams instead of a host, so a merge composes — it can be
    subscribed, or merged again — with no second class of stream."""

    DEFAULT_CAPACITY = 8
    #: How many items a `replay(from: "<name>")` provider holds behind its
    #: durable cursor (item 130 §4.5). BOUNDED, like every other stream buffer:
    #: a cursor further back than this is a replay GAP, which the subscription
    #: faults on rather than silently resuming from the wrong place.
    DEFAULT_REPLAY_CAPACITY = 64

    def __init__(self, kind: str = "source", up: "list | None" = None,
                 replay: "dict | None" = None) -> None:
        self._subs: list = []
        self._state = "open"          # open | closed | faulted
        self._kind = kind             # source | merge
        self._up: list = list(up or [])       # sources feeding a merged stream
        self._down: list = []                 # merged streams fed by this one
        self._pending = len(self._up)         # upstreams not yet terminal
        self._reason: Optional[str] = None
        # item 130 §4.5: the DECLARED replay claim, `{"count": n}` or
        # `{"cursor": name}`, or None for the default (no backlog — a consumer
        # sees only items emitted after `subscribe` returns). The backlog is
        # held here, on the PROVIDER, because that is exactly what the
        # declaration claims: replay is a durability claim only a provider can
        # make, and a consumer that asks for one the provider did not declare is
        # a compile error, never an empty backlog at runtime.
        self._replay = dict(replay) if replay else None
        self._backlog: list = []      # [(seq, item)], bounded by the claim
        self._next_seq = 0
        Stream._sources.append(self)
        _record(f"stream.{kind} open")

    @property
    def _replay_capacity(self) -> int:
        """How many items this provider holds, 0 when it declared no replay."""
        if not self._replay:
            return 0
        if "count" in self._replay:
            return int(self._replay["count"])
        return self.DEFAULT_REPLAY_CAPACITY

    def _hold(self, item: Any) -> None:
        """Record one emitted item in the declared backlog (item 130 §4.5).

        Runs on every emission, subscriber or not — the whole point of replay is
        that a consumer subscribing LATER still sees what was emitted before it
        arrived. The backlog is bounded by the declaration, so a provider that
        declared `replay(8)` costs 8 items and nothing more."""
        cap = self._replay_capacity
        if cap <= 0:
            return
        self._backlog.append((self._next_seq, item))
        self._next_seq += 1
        while len(self._backlog) > cap:
            self._backlog.pop(0)

    @property
    def state(self) -> str:
        return self._state

    @property
    def _derived(self) -> bool:
        """Whether this stream is OWNED by the subscription below it rather than
        by a bracket of its own (item 130). A `Stream.source()` provider is not:
        it has its own `effect … undo …`. A `merge(a, b)` fan-in is, exactly as a
        Slice 2 combinator link is, so one bracket inverse unwinds the whole
        derived chain and stops at the providers."""
        return self._kind != "source"

    def emit(self, item: Any) -> bool:
        """Deliver one item to the single consumer. A no-op once terminal.

        Returns whether the item was ACCEPTED. A `False` is backpressure the
        provider can see (a `block`-policy pause, an `error`-policy overflow, an
        exhausted `take`) — the provider is told, so a refusal is never a silent
        loss (§4.4). The `drop_*` policies accept the delivery and record the
        discard instead."""
        if self._state != "open":
            return False
        # §4.5: the declared backlog is recorded BEFORE delivery, and whether or
        # not anyone is listening — a replay claim is about items a consumer
        # subscribing later still gets, so an emission with no subscriber is
        # exactly the case it exists for. A no-op on a provider that declared no
        # replay, so the default path is untouched.
        self._hold(item)
        accepted = self._forward(item)
        _record(f"stream.emit {item}" if accepted
                else f"stream.emit {item} refused")
        return accepted

    def _forward(self, item: Any) -> bool:
        """Carry one item to this stream's consumer, and into any merged stream
        fed by it (the Slice 3 fan-in path; identical for a source and a merge).

        Returns downstream ACCEPTANCE, exactly as a combinator link does: a
        `block` pause or an `error` overflow anywhere below reaches the provider
        through the fan-in rather than being swallowed by it, so a refusal is
        never a silent loss (§4.4)."""
        if self._state != "open":
            return False
        accepted = True
        for sub in list(self._subs):
            if not sub._deliver(item):
                accepted = False
        for down in list(self._down):
            if not down._forward(item):
                accepted = False
        return accepted

    def close(self) -> bool:
        """Orderly provider teardown: deliver `Closed` to every subscription and
        release. The terminal that rule 3.6 requires (§9 Part B).

        For a merged stream this is also the DETACH from both upstreams, so no
        source keeps feeding — or holding a reference to — a fan-in whose owner
        is gone. Multi-source teardown is then plain LIFO on one stack."""
        first = self._state == "open"
        if first:
            self._state = "closed"
            for sub in list(self._subs):
                sub._terminate("closed", None)
            for down in list(self._down):
                down._upstream_terminal("closed", None)
        ups, self._up = list(self._up), []
        # A merged stream leaves its upstreams on the way out. A DERIVED
        # upstream (a nested `merge`) is owned by this one, so it closes with
        # it; a plain source is left to its own bracket.
        for up in ups:
            up._detach_down(self)
            if up._derived:
                up.close()
        if first:
            _record(f"stream.{self._kind} close")
        return first

    def fault(self, reason: str = "provider fault") -> bool:
        """Provider abort: deliver `Faulted(reason)` to every subscription's
        outstanding `next` (never a silent pending, §4.3)."""
        if self._state != "open":
            return False
        self._state = "faulted"
        self._reason = reason
        _record(f"stream.{self._kind} fault {reason}")
        for sub in list(self._subs):
            sub._terminate("faulted", reason)
        for down in list(self._down):
            down._upstream_terminal("faulted", reason)
        return True

    def _detach(self, sub: "Subscription") -> None:
        if sub in self._subs:
            self._subs.remove(sub)

    def _attach_down(self, merged: "StreamSource") -> None:
        if self._state != "open":
            merged._upstream_terminal(self._state, self._reason)
            return
        self._down.append(merged)

    def _detach_down(self, merged: "StreamSource") -> None:
        if merged in self._down:
            self._down.remove(merged)

    def _upstream_terminal(self, kind: str, reason: Optional[str]) -> None:
        """How a merged stream learns one of its sources is done (item 130
        Slice 3). A FAULT propagates at once — no silent loss. An orderly CLOSE
        only counts down: the fan-in stays live while any source is, so one
        source's death never strands a consumer the other can still feed, and
        when the LAST source closes the merged stream delivers its own `Closed`
        — so a parked `next` is terminated, never left on a dead fan-in."""
        if self._state != "open":
            return
        if kind == "faulted":
            self._state = "faulted"
            self._reason = reason
        else:
            self._pending -= 1
            if self._pending > 0:
                return
            self._state = "closed"
            kind = "closed"
        for sub in list(self._subs):
            sub._terminate(kind, reason)
        for down in list(self._down):
            down._upstream_terminal(kind, reason)


class StreamStage:
    """One link of a derived-stream combinator chain — `map(f)`, `filter(p)` or
    `take(n)` (design §1, Slice 2).

    A stage is BOTH a subscriber of its upstream (it exposes `_deliver` /
    `_terminate` / `_detach`) and an upstream of the next link (it exposes
    `_subs`), so a chain is `StreamSource -> stage -> … -> Subscription` and
    nothing in the source or the subscription needs to know the chain exists.

    Teardown stays ONE LIFO stack: `close` detaches this link from its upstream
    and then closes that upstream when it is itself a stage, so the consumer's
    single bracket inverse unwinds the whole chain down to (but not including)
    the provider — the provider is closed by its OWN bracket, which is what keeps
    the Slice 1 close-order proof intact.

    The transforms are G6-pure (rule 3.5), enforced at admission, so a stage
    never introduces an effect, a suspension, or a failure path of its own."""

    __slots__ = ("_upstream", "_kind", "_arg", "_subs", "_state", "_remaining")

    # a combinator link is always owned by the subscription below it, never by a
    # bracket of its own (see `StreamSource._derived`)
    _derived = True

    def __init__(self, upstream: Any, kind: str, arg: Any) -> None:
        if kind not in ("map", "filter", "take"):  # pragma: no cover — emitter invariant
            raise ValueError(f"unknown stream combinator {kind!r}")
        self._upstream = upstream
        self._kind = kind
        self._arg = arg
        self._subs: list = []
        self._state = "open"          # open | closed
        self._remaining = int(arg) if kind == "take" else None
        upstream._subs.append(self)
        Stream._stages.append(self)
        _record(f"stream.stage {kind}")

    @property
    def state(self) -> str:
        return self._state

    # upstream -> this link -> downstream ---------------------------------------
    def _deliver(self, item: Any) -> bool:
        """Transform and forward one item. Returns downstream acceptance, so
        `block` backpressure at the consumer end reaches the provider THROUGH the
        chain rather than being swallowed by a link."""
        if self._state != "open":
            return False
        if self._kind == "map":
            item = self._arg(item)
        elif self._kind == "filter":
            if not self._arg(item):
                # a predicate rejection is not backpressure: the provider's emit
                # succeeded, this derived stream simply has nothing to forward.
                return True
        else:  # take
            if self._remaining <= 0:
                return False
        accepted = True
        for sub in list(self._subs):
            if not sub._deliver(item):
                accepted = False
        if self._kind == "take" and accepted:
            self._remaining -= 1
            if self._remaining == 0:
                # `take(n)` is exhausted: the derived stream ends with a `Closed`
                # TERMINAL pushed downstream (never silence, §4.3), and this link
                # detaches from its upstream so the provider stops feeding it.
                _record("stream.take exhausted")
                self._upstream._detach(self)
                for sub in list(self._subs):
                    sub._terminate("closed", None)
        return accepted

    def _terminate(self, kind: str, reason: Optional[str]) -> None:
        """Forward a provider terminal downstream. This is what makes §9 Part B
        hold END TO END through a chain: a `Closed`/`Faulted` pushed at the
        source reaches the consumer's outstanding `next` through every link."""
        for sub in list(self._subs):
            sub._terminate(kind, reason)

    def _detach(self, sub: Any) -> None:
        if sub in self._subs:
            self._subs.remove(sub)

    def close(self) -> bool:
        """The chained inverse: release this link and its upstream chain.
        Idempotent and infallible (G5) — teardown never suspends."""
        if self._state != "open":
            return False
        self._state = "closed"
        self._upstream._detach(self)
        _record(f"stream.stage close {self._kind}")
        # the upstream closes with this link when it is DERIVED — another
        # combinator link, or a Slice 3 `merge(a, b)` fan-in. A provider is left
        # to its own bracket.
        if self._upstream._derived:
            self._upstream.close()
        return True

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<stream stage {self._kind} {self._state}>"


def _fiber_withdrawn(ctx: Any) -> bool:
    """True once the owning activation is no longer live (its fiber left the
    ACTIVE/LOADING states — UNLOADING / FAILED / DISPOSED / PENDING).

    This is the cancellation-first signal §9 Part A needs on the event-loop
    tier. cordis disposal AWAITS the body's in-flight `await` before it runs the
    collected inverses (the divert-inertia contract, item 131: an in-flight
    acquisition LANDS, it is never cancelled), so a `next` parked forever would
    DEADLOCK teardown behind an await that never lands. The fiber's state flips
    to UNLOADING *synchronously* when withdrawal begins — before that await — so
    a `next` that observes it resolves as terminal `Closed`, the body lands, and
    the bracket inverse `close` is reachable off the teardown path. Duck-typed so
    the runtime keeps no hard import of the cordis `FiberState` enum."""
    if ctx is None:
        return False
    try:
        state = ctx.fiber.state
    except Exception:  # pragma: no cover — a non-cordis owner never withdraws
        return False
    name = getattr(state, "name", str(state))
    return name not in ("ACTIVE", "LOADING")


# item 416b: the parked-`next` withdrawal sweep.
#
# Three of the four conditions a parked `next` waits on are owned by the
# `Subscription` itself (a delivered item, a provider terminal, the cancel
# token), so each of those can WAKE the consumer directly. The fourth, owner
# withdrawal, is not: `ctx.fiber.state` flips synchronously inside cordis with
# no callback out, and a `next` that never observes it DEADLOCKS teardown
# behind an await that never lands (see `_fiber_withdrawn`). That is why `next`
# was a per-turn poll.
#
# It stays a per-turn poll, but ONE poll for the whole process instead of one
# per parked consumer: parked owner-bearing subscriptions register here, a
# single sweeper task re-checks each DISTINCT owning context once per scheduler
# turn, and wakes the ones whose owner has withdrawn. Turn granularity and the
# cancellation-first ladder are unchanged (the sweeper only sets the wake event;
# `next` still re-reads every condition in order), so this is a scheduling fix,
# not a semantics change. Per-turn work is now O(distinct owners) — one, in the
# shape that matters, where a component parks many consumers in one activation.
_STREAM_PARKED: "list" = []
_STREAM_SWEEPER: Any = None


def _stream_park_register(sub: "Subscription") -> None:
    import asyncio  # noqa: PLC0415

    global _STREAM_SWEEPER
    _STREAM_PARKED.append(sub)
    task = _STREAM_SWEEPER
    live = task is not None and not task.done()
    if live:
        try:
            live = task.get_loop() is asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover — always inside a running loop
            live = False
    if not live:
        _STREAM_SWEEPER = asyncio.ensure_future(_stream_withdrawal_sweep())


def _stream_park_unregister(sub: "Subscription") -> None:
    try:
        _STREAM_PARKED.remove(sub)
    except ValueError:  # pragma: no cover — reset() cleared it underneath us
        pass


async def _stream_withdrawal_sweep() -> None:
    """The single per-turn owner-withdrawal poll, shared by every parked `next`.

    Exits as soon as nothing is parked, so an idle process runs no task at all;
    the next park starts a fresh one."""
    import asyncio  # noqa: PLC0415

    global _STREAM_SWEEPER
    try:
        while _STREAM_PARKED:
            seen: dict = {}
            for sub in list(_STREAM_PARKED):
                ctx = sub._ctx
                key = id(ctx)
                withdrawn = seen.get(key)
                if withdrawn is None:
                    withdrawn = seen[key] = _fiber_withdrawn(ctx)
                if withdrawn:
                    sub._signal()
            await asyncio.sleep(0)
    except asyncio.CancelledError:  # pragma: no cover — loop teardown
        pass
    finally:
        _STREAM_SWEEPER = None


class _DurableClose:
    """A subscription's bracket inverse that can DESCRIBE itself (item 130 §4.9).

    Calling it is the author's `sub.close()` and nothing else, so a durable
    subscription's in-process teardown is the path every other bracket takes and
    §0 is not re-argued for it. What it adds is :meth:`descriptor`: the durable
    cursor as a WAL-serializable `{resource, op}` pair, which is what lets
    `revl recover` re-issue a crashed subscription instead of reporting
    closure-only residue.

    A CLASS rather than a closure carrying attributes. The recorder reads this
    across a module boundary, and the two halves of a stringly-named attribute
    pair can drift apart with no error — a rename on either side would just
    quietly stop the §4.9 claim from being made, which is the exact fail-silent
    shape issue #292 is about. Keeping the fields on a type the runtime owns
    means the only thing crossing the boundary is the single declared seam
    `revl_durable_inverse`, whose existence and arity
    `tools/check_runtime_seams.py` gates."""

    __slots__ = ("_sub", "_cursor")

    def __init__(self, sub: "Subscription", cursor: str) -> None:
        self._sub = sub
        self._cursor = cursor

    def __call__(self) -> bool:
        return self._sub.close()

    def descriptor(self) -> dict:
        """The durable inverse as a re-issuable description.

        `resource` classifies the referent (a cursor is a position a provider
        holds, so it OUTLIVES the process); `op` is the call a fresh process
        makes to close the subscription the cursor names."""
        return {
            "resource": f"cursor:{self._cursor}",
            "op": {"receiver": "Stream", "method": "close",
                   "args": [self._cursor]},
        }


def revl_durable_inverse(disposer: Any) -> Optional[dict]:
    """The fail-silent seam `backends/python/replay.py` reads to ask whether a
    registered inverse describes itself (item 130 §4.9).

    Answers `{"resource": ..., "op": ...}` for a durable-cursor subscription's
    bracket inverse and None for every other disposer — a closure, a lambda, a
    provision withdrawal — which is the honest default: those are closure-only
    and their WAL records say so.

    A module-level `def`, read by name through `getattr`, because that is what
    `tools/check_runtime_seams.py` can check: the gate asserts this is defined
    exactly once and takes the one argument its caller passes. It is the whole
    surface the recorder sees, so the attribute names behind it never cross a
    module boundary and cannot drift from their reader (issue #292)."""
    if isinstance(disposer, _DurableClose):
        return disposer.descriptor()
    return None


class Subscription:
    """A single-consumer subscription (design §1, §4.6). `next()` awaits the
    next item raced against the cancel token; `close()` trips that token
    synchronously and releases the listener (the bracket inverse).

    `next` re-reads the same ladder it always did — cancellation-first, the
    cancel token, then owner withdrawal, then a buffered item, then a provider
    terminal — so `close`, a withdrawn owner, or a provider `close`/`fault` all
    resolve a parked `next` at the next scheduler turn, without ever waiting for
    the provider. Determinism, not wall-clock. What changed in item 416b is only
    HOW the parked consumer is woken to re-read it: the three conditions this
    object owns set a wake event directly, and owner withdrawal rides the one
    shared `_stream_withdrawal_sweep` poll rather than a poll per consumer."""

    POLICIES = ("error", "drop_newest", "drop_oldest", "block")

    def __init__(self, source: Any, policy: str = "error",
                 ctx: Any = None,
                 capacity: int = StreamSource.DEFAULT_CAPACITY,
                 drain_ms: Optional[int] = None,
                 cursor: Optional[str] = None,
                 cursor_pos: int = -1) -> None:
        if policy not in self.POLICIES:  # pragma: no cover — checker invariant
            raise ValueError(f"unknown backpressure policy {policy!r}")
        # the IMMEDIATE upstream: the provider, or the last link of a combinator
        # chain (Slice 2). Closing this subscription unwinds the chain.
        self._source = source
        self._policy = policy
        self._capacity = capacity
        self._ctx = ctx                  # the owning activation's context, or None
        self._buffer: list = []
        self._terminal: Optional[tuple] = None   # ("closed", None) | ("faulted", reason)
        self._closed = False             # the cancel token, tripped by close()
        # `block`-policy backpressure (§4.4): `_paused` IS the `Paused` state
        # index, and `_drain_ms`/`_drain` are the clock-driven drain window (§8).
        self._paused = False
        self._drain_ms = drain_ms
        self._drain: Any = None
        # item 130 §4.5/§4.9: the DURABLE cursor this subscription resumes from
        # and advances, or None. `_cursor_pos` is the seq of the last item the
        # consumer actually took — the position a fresh process would re-issue
        # this subscription from, which is what makes the bracket reconstructible
        # (§4.9) rather than the closure-only residue a live listener is.
        self._cursor = cursor
        self._cursor_pos = cursor_pos
        # item 416b: the wake event a parked `next` blocks on, created lazily
        # because a subscription may be constructed with no running loop.
        self._wake: Any = None
        source._subs.append(self)
        Stream._subs.append(self)
        _record("stream.subscribe")

    @property
    def state(self) -> str:
        """The design's state index (§1) as the runtime sees it: `Closed` once
        the cancel token is tripped or a terminal is drained, `Paused` while a
        `block`-policy buffer is full, `Active` otherwise."""
        if self._closed:
            return "closed"
        if self._paused:
            return "paused"
        return "active"

    # provider -> subscription -------------------------------------------------
    def _deliver(self, item: Any) -> bool:
        """Buffer one item under the declared overflow policy (§4.4). Returns
        whether the delivery was ACCEPTED — a `False` is backpressure the
        provider sees, never a silent drop."""
        if self._closed or self._terminal is not None:
            return False
        if self._paused:
            # `block`: the provider is SUSPENDED, and stays suspended until the
            # subscription resumes — draining alone does not un-block it when a
            # drain window is declared (§8). Refusing here rather than at the
            # capacity check is what makes the window observable at all.
            return False
        if len(self._buffer) < self._capacity:
            self._buffer.append(item)
            self._signal()
            return True
        if self._policy == "drop_newest":
            # lossy-tolerant telemetry: discard the incoming item. Explicitly
            # opted into at `subscribe`, and RECORDED — loss is never silent.
            _record(f"stream.drop_newest {item}")
            return True
        if self._policy == "drop_oldest":
            # latest-wins gauges: evict the buffer head, keep the newest item.
            evicted = self._buffer.pop(0)
            self._buffer.append(item)
            self._signal()
            _record(f"stream.drop_oldest {evicted}")
            return True
        if self._policy == "block":
            # the provider suspends until the consumer drains: the delivery is
            # REFUSED (so `emit` returns False and the provider knows) and the
            # subscription enters the reserved `Paused` state. No implicit retry —
            # the provider re-emits once the subscription is Active again.
            self._pause()
            return False
        # backpressure `error` (default, §4.4): a full buffer is a terminal
        # `Faulted(overflow)` — deterministic, no silent loss.
        self._terminal = ("faulted", "overflow")
        self._signal()
        _record("stream.overflow")
        return False

    # `block` backpressure: pause / drain window / resume (§4.4, §8) ------------
    def _pause(self) -> None:
        if self._paused or self._closed:
            return
        self._paused = True
        _record("stream.paused")
        if self._drain_ms is not None:
            self._arm_drain()

    def _arm_drain(self) -> None:
        """Arm the drain window against the deterministic test clock. The window
        is a revertible schedule like any timer, so it has an inverse (`close`
        cancels it) and leaves no residue (§8)."""
        if self._drain is None:
            self._drain = schedule_after(self._drain_ms, self._drain_fire)

    def _drain_fire(self) -> None:
        """One drain-window firing, driven by `Clock.advance` — a step in the
        timeline, not a wall-clock wake-up. Resumes the provider if the consumer
        has made room; otherwise re-arms for the next window."""
        self._drain = None
        if self._closed or not self._paused:
            return
        if len(self._buffer) < self._capacity:
            self._resume()
        else:
            self._arm_drain()

    def _cancel_drain(self) -> None:
        if self._drain is not None:
            self._drain.cancel()
            self._drain = None

    def _resume(self) -> None:
        self._paused = False
        self._cancel_drain()
        _record("stream.resume")

    def _maybe_resume(self) -> None:
        """Called when the consumer drains an item. With no drain window the
        resume is eager; with one, only a clock `advance` past the window may
        resume the provider (§8)."""
        if not self._paused or self._closed:
            return
        if len(self._buffer) >= self._capacity:
            return
        if self._drain_ms is None:
            self._resume()

    def _terminate(self, kind: str, reason: Optional[str]) -> None:
        if self._closed or self._terminal is not None:
            return
        self._terminal = (kind, reason)
        self._signal()

    # item 416b: waking a parked `next` -----------------------------------------
    def _signal(self) -> None:
        """Wake a parked `next` so it re-reads the ladder. Never decides anything
        itself: a spurious signal costs one re-read and re-park, and a missed one
        is impossible because the event is cleared BEFORE the ladder runs, with
        no await in between."""
        wake = self._wake
        if wake is not None and not wake.is_set():
            wake.set()

    async def _park(self) -> None:
        """Suspend until something the ladder reads may have changed."""
        if self._wake is None:
            import asyncio  # noqa: PLC0415 - only a parked consumer needs it

            self._wake = asyncio.Event()
        if self._ctx is None:
            # no owner means withdrawal cannot happen, so nothing needs polling:
            # this consumer costs the loop nothing while it waits.
            await self._wake.wait()
            self._wake.clear()
            return
        _stream_park_register(self)
        try:
            await self._wake.wait()
        finally:
            _stream_park_unregister(self)
        self._wake.clear()

    async def next(self) -> Any:
        """Await the next item or a terminal event — a suspension point raced
        against the cancel token. Returns the item, returns `STREAM_CLOSED` on a
        `Closed` terminal (orderly close or owner withdrawal), or raises
        `StreamFaulted` on a `Faulted` terminal (provider abort / overflow)."""
        while True:
            # cancellation-first (§9 Part A): the tripped token — or a withdrawn
            # owner — wins over a buffered item, so `close`/withdrawal resolves a
            # parked `next` as `Closed` and the bracket inverse stays reachable.
            if self._closed or _fiber_withdrawn(self._ctx):
                return STREAM_CLOSED
            if self._buffer:
                item = self._buffer.pop(0)
                # §4.5: a durable cursor advances on CONSUMPTION, not delivery —
                # the position a restart resumes from must not claim an item the
                # consumer never saw. Exact by construction: a cursor
                # subscription carries no combinator chain and no lossy policy
                # (both refused at compile time), so every item the provider
                # forwarded reaches this pop, in order.
                if self._cursor is not None:
                    self._cursor_pos += 1
                    Stream._cursors[self._cursor] = self._cursor_pos
                # draining may release a `block`-paused provider (§4.4)
                self._maybe_resume()
                return item
            if self._terminal is not None:
                kind, reason = self._terminal
                if kind == "faulted":
                    raise StreamFaulted(reason or "faulted")
                return STREAM_CLOSED
            await self._park()

    def durable_undo(self) -> "_DurableClose":
        """The bracket inverse of a DURABLE-CURSOR subscription, as a disposer
        that describes itself (item 130 §4.9).

        §4.9's default is honest and bleak: a subscription's inverse is a live
        host listener, closure-only, so a crashed one is `unreconstructible`
        residue and `revl recover` never claims it closed. A provider that
        declared `replay(from: "<name>")` opts OUT of that, and this is the whole
        mechanism: the disposer still calls exactly `close()`, but it can state
        the cursor name — a WAL-serializable descriptor — so the recorder writes
        a re-issuable `Stream.close(<cursor>)` instead of "closure over
        in-process memory", and a fresh process can pick the subscription up
        where it stopped. No new teardown path: the same callable, described."""
        return _DurableClose(self, self._cursor)

    def close(self) -> bool:
        """The bracket inverse: trip the cancel token synchronously, release the
        host listener, and resolve any parked `next` as `Closed`. Infallible and
        idempotent (a no-op once closed) — teardown never suspends (G5).

        The inverse cascades through every DERIVED upstream — a Slice 2
        combinator link, or a Slice 3 `merge(a, b)` fan-in. A derived stream is
        owned by this subscription rather than by a bracket of its own, so
        closing here closes it, each link closes the one above, and closing a
        merge is what detaches it from both sources. The PROVIDERS are untouched:
        each is closed by its own bracket, which keeps the LIFO close order the
        core guarantee is pinned on.

        Items still buffered here are DISCARDED with the subscription: the
        consumer is gone, so there is nobody left to take them. That drop is
        recorded (`stream.discard N`), not silent, because the provider was
        told each of them was accepted (issue #2711)."""
        if self._closed:
            return False
        discarded = len(self._buffer)
        self._closed = True
        self._signal()   # item 416b: resolve a parked `next` as `Closed`
        self._cancel_drain()
        self._source._detach(self)
        _record("stream.close")
        if discarded:
            _record(f"stream.discard {discarded}")
            self._buffer.clear()
        if self._source._derived:
            self._source.close()
        return True


class EventContract:
    """The contract half of a typed event (item 130 Slice 5,
    docs/design/130-stream-reactive-types.md §6).

    An event is a `Stream[T]` element with a contract, so this object holds
    exactly the two things events add on top of the stream protocol and nothing
    else: the SCHEMA every delivered item is checked against before the handler
    body runs, and the bounded window of recently admitted KEYS that collapses a
    redelivery. Everything else about an `on … as` handler — the subscription
    bracket, the cancellation-first `next`, the terminal handling, the LIFO
    teardown — is the Slice 1/4 machinery, untouched.

    A schema violation raises `StreamFaulted`, which is not a new failure mode:
    it is the same terminal a provider abort delivers, so it takes the same path
    the iteration form already defines — uncaught out of the loop, the activation
    fails, the accumulated prefix reverts LIFO, and the subscription bracket on
    that prefix CLOSES the subscription. That is §6's "a failed handler does not
    leave a subscription active", reached here without a line of new teardown.

    The dedup memory is a fixed-size LRU of key values, CONSTANT per handler, so
    it is not the per-item accumulation §4.7 refuses. Being bounded also bounds
    what it claims: a redelivery further apart than the window runs the handler
    again. This collapses redeliveries; it is not a durable exactly-once claim,
    which needs the §4.5 durable cursor (a later slice). Every decision is
    traced (`event.<name> admit` / `event.<name> duplicate`), so a collapsed
    duplicate is observable rather than silent."""

    def __init__(self, name: str, schema: dict, key: str, window: int) -> None:
        self.name = name
        self.schema = schema
        self.key = key
        self.window = max(1, int(window))
        self._seen: "OrderedDict[Any, bool]" = OrderedDict()

    def admit(self, item: Any, where: str = "") -> bool:
        """Check one delivered item against the contract; True to run the body.

        Validation comes FIRST: the key read below is only sound because the
        schema already proved the item is an object carrying that field at a
        scalar type, so there is no path where a malformed item reaches the
        dedup table (or the body) at all."""
        err = _json_schema_error(item, self.schema, "$")
        if err is not None:
            raise StreamFaulted(
                f"{where}: event {self.name} item failed its schema: {err}"
                if where else
                f"event {self.name} item failed its schema: {err}")
        key = item[self.key]
        if key in self._seen:
            self._seen.move_to_end(key)
            _record(f"event.{self.name} duplicate")
            return False
        self._seen[key] = True
        while len(self._seen) > self.window:
            self._seen.popitem(last=False)
        _record(f"event.{self.name} admit")
        return True


class Stream:
    """Host builtin (item 130): `Stream.source()` opens a provider; `subscribe`
    lowers to `Stream.subscribe(source, policy)`. `pending()` is the residue
    probe — open sources plus un-closed subscriptions — so a test can assert the
    core guarantee left no listener behind (mirrors `Job.pending`)."""

    _sources: list = []
    _subs: list = []
    _stages: list = []
    #: item 130 §4.5/§4.9: durable cursor name -> the seq of the last item a
    #: consumer took. This is the WAL-serializable half of a replay claim: a
    #: name and an integer, which is exactly why a cursor subscription is
    #: RECONSTRUCTIBLE after a crash while a plain one is closure-only residue.
    _cursors: dict = {}

    @classmethod
    def source(cls, replay: Optional[dict] = None) -> StreamSource:
        """Open a provider. `replay` is its §4.5 declaration — `{"count": n}` or
        `{"cursor": name}` — threaded from the frontend, or None for the default
        (no backlog). Emitted only when DECLARED, so a replay-free program still
        emits the exact zero-argument call."""
        return StreamSource(replay=replay)

    @classmethod
    def close(cls, cursor: str) -> bool:
        """Close every live subscription that resumes from the durable cursor
        `cursor`: the re-issuable inverse a durable subscription's WAL record
        names (`Stream.close(<cursor>)`, item 130 §4.9), callable in a fresh
        process (issue #1477). The recorded position is kept, which is the point
        of a durable cursor: a later subscription resumes from it.

        Returns whether it closed anything. In a fresh process after a crash the
        listener died with the process that held it, so there is nothing live
        to close and the answer is False, which is the inverse having nothing
        left to do, not a failure. Idempotent."""
        closed = False
        for sub in list(cls._subs):
            if getattr(sub, "_cursor", None) == cursor and not sub._closed:
                closed = sub.close() or closed
        return closed

    @classmethod
    def cursor_at(cls, name: str) -> int:
        """The durable position recorded under `name`, or -1 if it has none.
        The residue/recovery probe: a fresh process reads this to re-issue the
        subscription where the crashed one stopped (§4.9)."""
        return cls._cursors.get(name, -1)

    @classmethod
    def is_closed(cls, value: Any) -> bool:
        """True for the `Closed` terminal a `next` returned (item 130 Slice 4).

        The consumer-side terminal test the `every … in` iteration form ends on:
        an orderly provider close, the owner's own `close` tripping the cancel
        token, or a spent `take(n)` all resolve `next` to `STREAM_CLOSED`, and
        the loop exits. `Faulted` is deliberately NOT a value here — it RAISES
        out of `next`, so a fault aborts the iteration and the activation rather
        than reading as an ordinary end of stream (§4.3, A8). Mirrors the go
        tier's `IsStreamClosed` so the two tiers spell one predicate."""
        return value is STREAM_CLOSED

    @classmethod
    def contract(cls, name: str, schema: dict, key: str,
                 window: int) -> EventContract:
        """The per-handler contract an `on <Event> as … in <sub>` opens (item
        130 Slice 5). One per handler, built once before the loop — never per
        delivered item, which is what keeps the dedup memory constant in the
        length of the stream."""
        return EventContract(name, schema, key, window)

    @classmethod
    def merge(cls, a: StreamSource, b: StreamSource) -> StreamSource:
        """The fan-in behind `subscribe merge(a, b)` — one derived stream from
        two (item 130 Slice 3, design §1).

        Not a bracket of its own: the merged stream is OWNED by the subscription
        the emitter opens on it, so multi-source teardown rides the ONE bracket
        the `subscribe` registers. `sub.close()` closes the merge, closing the
        merge detaches it from both sources, and each source is left to its own
        bracket — one LIFO stack, no orphaned fan-in, no source left feeding a
        stream whose owner is gone."""
        merged = StreamSource("merge", up=[a, b])
        a._attach_down(merged)
        b._attach_down(merged)
        return merged

    @classmethod
    def subscribe(cls, source: StreamSource, policy: str = "error",
                  ctx: Any = None, *, stages: Optional[list] = None,
                  capacity: int = StreamSource.DEFAULT_CAPACITY,
                  drain_ms: Optional[int] = None,
                  replay: Optional[dict] = None) -> Subscription:
        """Open a single-consumer subscription, optionally through a derived
        combinator chain (Slice 2). `stages` is the emitted `[(kind, arg), …]`
        list — `('map', fn)`, `('filter', pred)`, `('take', n)` — applied
        left to right, so the LAST link is the subscription's immediate
        upstream and the chain closes downstream-first on the bracket inverse.

        `replay` is the §4.5 backlog this consumer asked for and the provider
        declared: `{"count": k}` (the last k items) or `{"cursor": name}` (resume
        the durable cursor). The backlog is delivered through the PROVIDER's own
        forward path before any live item, so it takes the declared buffer and
        policy exactly as a live item does — a backlog bigger than the buffer is
        ordinary backpressure, not a special case, and there is no second
        delivery path for a replayed item to diverge on.

        `source` is normally a local `Stream.source()` acquisition, but under
        item 130's required-`Stream[T]` coeffect it is whatever the WIRING
        injected for the requirement key. That is the one place rule 3.6 cannot
        be discharged statically — the frontend has no acquisition to read an
        inverse off — so the shape is checked HERE rather than assumed. A value
        that is not a stream has no terminal to deliver, which is exactly the
        silent-vanish state §9 Part B forbids, so it is refused by name at the
        injection point instead of failing later inside a parked `next`. The
        check runs BEFORE the replay bookkeeping below, which reads the source's
        own backlog: a non-stream would otherwise reach that read and answer an
        empty backlog, which is a vacuous replay rather than a refusal."""
        if not isinstance(source, (StreamSource, StreamStage)):
            raise TypeError(
                "subscribe expected a stream, got %s. A required `Stream[T]` is "
                "satisfied by a stream the wiring provides; a value that is not "
                "one delivers no terminal, so an outstanding `next` on it could "
                "never be resolved (item 130 rule 3.6, design §9 Part B)"
                % type(source).__name__)
        if replay:
            # §4.5's rule at the INJECTION POINT. For a locally acquired source
            # the frontend already compared this request to that source's own
            # declaration; for a required `Stream[T]` coeffect it compared it to
            # the REQUIREMENT's declaration, and nothing yet checked that the
            # stream the wiring actually supplied backs it. Unchecked, a resume
            # against a provider holding no such backlog would answer an empty
            # one and read as "nothing happened while we were down" — a vacuous
            # durability claim, which is the single thing §4.5 exists to keep off
            # the wire. Refused by name here instead.
            declared = getattr(source, "_replay", None) or {}
            want_cursor = replay.get("cursor")
            if want_cursor is not None:
                if declared.get("cursor") != want_cursor:
                    raise TypeError(
                        "subscribe asked to resume the durable cursor %r, and "
                        "the provided stream declares %r. A required "
                        "`Stream[T] replay(from: …)` obliges the WIRING to "
                        "supply a provider holding that cursor; one that does "
                        "not would answer an empty backlog and read as an "
                        "uneventful gap (item 130 §4.5, §4.9)"
                        % (want_cursor, declared.get("cursor")))
            elif "count" not in declared:
                raise TypeError(
                    "subscribe asked for a last-n backlog and the provided "
                    "stream declares none. A `replay(<n>)` requirement obliges "
                    "the wiring to supply a provider that holds one "
                    "(item 130 §4.5)")
        upstream: Any = source
        for kind, arg in stages or []:
            upstream = StreamStage(upstream, kind, arg)
        cursor = (replay or {}).get("cursor")
        cursor_pos = -1
        backlog: list = []
        if replay:
            held = list(getattr(source, "_backlog", ()) or ())
            if cursor is not None:
                recorded = cls._cursors.get(cursor)
                if recorded is None:
                    # A cursor with no recorded position resumes at the OLDEST
                    # item the provider still holds, and says so. The buffer is
                    # bounded (§4.4), so "from the beginning of time" is a claim
                    # no provider can back; the honest start is what it has.
                    cursor_pos = (held[0][0] - 1) if held else -1
                    _record(f"stream.replay cursor {cursor} fresh")
                else:
                    cursor_pos = recorded
                    oldest = held[0][0] if held else cursor_pos + 1
                    if oldest > cursor_pos + 1:
                        # A GAP: the provider trimmed past where this cursor
                        # stopped. Resuming anyway would silently skip items,
                        # which is the one thing §4.4's default forbids, so this
                        # is a `Faulted` terminal like any other.
                        sub = Subscription(upstream, policy, ctx, capacity,
                                           drain_ms, cursor, cursor_pos)
                        _record(f"stream.replay gap {cursor}")
                        sub._terminate("faulted", f"replay gap on cursor {cursor}")
                        return sub
                backlog = [item for seq, item in held if seq > cursor_pos]
            else:
                want = int(replay.get("count") or 0)
                backlog = [item for _seq, item in held[-want:]] if want else []
        sub = Subscription(upstream, policy, ctx, capacity, drain_ms,
                           cursor, cursor_pos)
        for item in backlog:
            _record(f"stream.replay {item}")
            source._forward(item)
        return sub

    @classmethod
    def pending(cls) -> int:
        """Residue: open sources + live (un-closed) subscriptions + live
        combinator links. Zero after a clean unload proves the bracket inverse
        ran and unwound the WHOLE chain (no dangling listener, no orphaned
        derived stream)."""
        return (sum(1 for s in cls._sources if s._state == "open")
                + sum(1 for s in cls._subs if not s._closed)
                + sum(1 for s in cls._stages if s._state == "open"))

    @classmethod
    def sources(cls) -> list:
        return list(cls._sources)

    @classmethod
    def last_source(cls) -> Optional[StreamSource]:
        return cls._sources[-1] if cls._sources else None

    @classmethod
    def stages(cls) -> list:
        return list(cls._stages)

    @classmethod
    def reset(cls) -> None:
        cls._sources.clear()
        cls._subs.clear()
        cls._stages.clear()
        cls._cursors.clear()
        # item 416b: a reset between runs drops the park registry too, so the
        # sweeper from a finished loop cannot hold a dead subscription alive.
        _STREAM_PARKED.clear()


# ---------------------------------------------------------------------------
# Time as a coeffect (roadmap item 57, docs/time-coeffect.md)
# ---------------------------------------------------------------------------
#
# A timer (`every 30s { … }` / `after 5m { … }`) is a *revertible schedule*:
# arming it registers a firing with the clock, and its inverse is cancellation,
# so the emitted body yields `lambda: handle.cancel()` and the component's own
# teardown drains it like any other effect (no orphaned interval — the R1/R4
# residue proof catches a leak through the same `schedule`/`cancel` acquire
# pair Pool.open/close uses).
#
# Determinism is the whole point: the clock is a *coeffect the harness
# provides*, not wall-clock. `Clock.now()` only moves when something calls
# `Clock.advance(ms)` — `revl test`/replay drives it — so a firing is a
# deterministic step in the timeline (`fires on the 3rd tick`), never a race,
# and the fault sweep (item 30) can inject "fail at the third firing". A
# production driver pumps `advance` from a real monotonic source (issue #3440:
# `pump_clock_from_wall` under `revl run`, `WallClockPump` under `revl serve`);
# `revl test`/replay keeps the explicit harness-driven clock so tests are
# reproducible.


class TimerHandle:
    """One armed timer. Live until it is cancelled (`every`, and an `after`
    before it fires) or has fired to completion (`after`). Cancellation is the
    schedule's inverse: idempotent, and a no-op once the timer is spent.

    Issue #3377: the clock holds a handle only while it is live. Cancelling
    it, or an `after` firing, releases it from ``Clock._timers`` and drops its
    body, so a host that swaps for hours neither scans dead handles on every
    ``advance`` nor keeps the generation that armed them alive."""

    __slots__ = ("serial", "mode", "interval_ms", "_body", "state", "next_at", "fired")

    def __init__(self, mode: str, interval_ms: int, body: Callable[[], Any]) -> None:
        if mode not in ("every", "after"):  # pragma: no cover — emitter invariant
            raise ValueError(f"timer mode must be 'every' or 'after', got {mode!r}")
        if not isinstance(interval_ms, int) or interval_ms <= 0:  # pragma: no cover
            raise ValueError(f"timer interval must be a positive int (ms), got {interval_ms!r}")
        Clock._serial += 1
        self.serial = Clock._serial
        self.mode = mode
        self.interval_ms = interval_ms
        self._body = body
        self.state = "live"
        self.next_at = Clock._now_ms + interval_ms
        self.fired = 0
        Clock._timers.append(self)
        _record(f"{self._tag}.schedule {mode} {interval_ms}ms")

    @property
    def _tag(self) -> str:
        return f"timer#{self.serial}"

    def cancel(self) -> bool:
        """live -> cancelled (True); a no-op returning False once spent. The
        derived inverse the emitted body yields — running it on teardown proves
        the schedule leaves no residue."""
        if self.state != "live":
            return False
        self.state = "cancelled"
        self._release()
        _record(f"{self._tag}.cancel")
        return True

    def _release(self) -> None:
        """Leave the clock's live list and drop the body (issue #3377)."""
        try:
            Clock._timers.remove(self)
        except ValueError:
            pass  # already released (an `after` body that cancelled itself)
        self._body = None

    def _fire(self) -> None:
        self.fired += 1
        Clock._firings.append((self.serial, Clock._now_ms))
        _record(f"{self._tag}.fire #{self.fired} at {Clock._now_ms}ms")
        self._body()
        if self.mode == "after":
            # a one-shot's schedule is spent once it fires; release it through
            # the same `cancel` verb so the residue trace stays balanced and the
            # teardown's own `handle.cancel()` is a clean no-op.
            self.state = "done"
            self._release()
            _record(f"{self._tag}.cancel")

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<timer#{self.serial} {self.mode} {self.interval_ms}ms {self.state}>"


class Clock:
    """The clock coeffect (item 57). Time advances only when the harness calls
    :meth:`advance`; timer firings are deterministic timeline steps, not
    wall-clock races (docs/time-coeffect.md)."""

    #: How many of the most recent firings :meth:`firings` keeps (issue
    #: #3377). The log is a test aid; a host that runs for hours never reads it.
    FIRINGS_CAP = 1024

    _now_ms = 0
    _serial = 0
    _timers: list = []      # the live TimerHandles, registration order
    _firings: deque = deque(maxlen=FIRINGS_CAP)  # (timer serial, now_ms), fire order

    @classmethod
    def now(cls) -> int:
        return cls._now_ms

    @classmethod
    def advance(cls, ms: int) -> int:
        """Advance logical time by ``ms``, firing every timer that comes due —
        earliest first, ties broken by arm order — and re-arming `every`
        timers across the whole span. Returns the number of firings, so a test
        can assert exactly how many steps an advance produced."""
        if not isinstance(ms, int) or ms < 0:
            raise ValueError(f"clock advance must be a non-negative int (ms), got {ms!r}")
        target = cls._now_ms + ms
        count = 0
        # An event loop rather than a per-timer pass: an `every` re-arms and may
        # fire again within the same advance, and firings must interleave across
        # timers in true time order. Bounded because each iteration consumes one
        # firing and every `next_at` strictly increases (interval_ms > 0).
        while True:
            due = [t for t in cls._timers
                   if t.state == "live" and t.next_at <= target]
            if not due:
                break
            timer = min(due, key=lambda t: (t.next_at, t.serial))
            cls._now_ms = timer.next_at
            if timer.mode == "every":
                timer.next_at += timer.interval_ms
            timer._fire()
            count += 1
        cls._now_ms = target
        return count

    @classmethod
    def pending(cls) -> int:
        """Live timers — a teardown that abandons one leaves this > 0 (mirrors
        ``Job.pending``); the countable form of the no-orphaned-interval proof."""
        return len(cls._timers)

    @classmethod
    def next_due(cls) -> int | None:
        """Milliseconds from :meth:`now` until the earliest live timer is due,
        or ``None`` with no live timer. A host pumping :meth:`advance` from a
        real monotonic source sleeps this long, then advances by it, so a
        timer fires on its tick rather than on a fixed slice (issue #3377)."""
        if not cls._timers:
            return None
        return min(t.next_at for t in cls._timers) - cls._now_ms

    @classmethod
    def firings(cls) -> list:
        """The recorded firing log: ``(timer serial, fired-at ms)`` in order,
        the most recent :attr:`FIRINGS_CAP` firings only."""
        return list(cls._firings)

    @classmethod
    def reset(cls) -> None:
        cls._now_ms = 0
        cls._serial = 0
        cls._timers = []
        cls._firings = deque(maxlen=cls.FIRINGS_CAP)


def schedule_every(interval_ms: int, body: Callable[[], Any]) -> TimerHandle:
    """Arm a periodic timer against the clock coeffect (`every`). The returned
    handle's :meth:`~TimerHandle.cancel` is the schedule's inverse."""
    return TimerHandle("every", interval_ms, body)


def schedule_after(interval_ms: int, body: Callable[[], Any]) -> TimerHandle:
    """Arm a one-shot delayed timer against the clock coeffect (`after`)."""
    return TimerHandle("after", interval_ms, body)


def _wall_elapsed_ms(anchor: float) -> int:
    """Wall-clock milliseconds since `anchor`, mapped onto the logical clock's
    unit (issue #3440)."""
    return int((time.monotonic() - anchor) * 1000)


async def pump_clock_from_wall(stop: "asyncio.Event", poll_s: float = 0.02) -> None:
    """Drive :meth:`Clock.advance` from a real monotonic source (issue #3440).

    Runs as a task on the composition's OWN event loop (`revl run`), so a
    firing — sync inline, async spawned — happens on that loop exactly as a
    test-driven `advance` does; the virtual clock of `revl test`/replay is
    untouched because nothing here runs unless a host starts this task. Wall
    time is mapped onto the logical clock by an anchor: each pass advances by
    the wall-ms elapsed since the anchor minus what the clock already holds,
    so a timer fires on its tick (`next_due`), not on a fixed slice.
    """
    import asyncio  # noqa: PLC0415 - only the pump needs it

    anchor = time.monotonic()
    while not stop.is_set():
        elapsed_ms = _wall_elapsed_ms(anchor)
        now = Clock.now()
        if elapsed_ms > now:
            Clock.advance(elapsed_ms - now)
        due = Clock.next_due()
        wait = poll_s if due is None else min(due / 1000.0, poll_s)
        try:
            await asyncio.wait_for(stop.wait(), wait)
        except asyncio.TimeoutError:
            pass


class WallClockPump:
    """Thread-based wall-clock driver for hosts whose event loop does not run
    continuously (issue #3440, `revl serve`): a daemon thread maps
    `time.monotonic()` onto :meth:`Clock.advance` until :meth:`stop`."""

    def __init__(self, poll_s: float = 0.02) -> None:
        self._poll_s = poll_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._anchor = 0.0

    def start(self) -> "WallClockPump":
        if self._thread is not None:
            return self
        self._anchor = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="revl-wall-clock",
                                        daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.wait(self._poll_s):
            elapsed_ms = _wall_elapsed_ms(self._anchor)
            now = Clock.now()
            if elapsed_ms > now:
                Clock.advance(elapsed_ms - now)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


# ---------------------------------------------------------------------------
# issue #1945: did a frame's bracketed writes into a host Map get reversed?
# ---------------------------------------------------------------------------
#
# Every effect bracket, in an activation body (`effect kv.set(..) undo ..`) or
# a provide method (`effect store.insert(k, v) undo store.remove(k)`), opens a
# journal around its forward write (`Frame._journal_begin`, the first line the
# emitter writes for it), and `Frame._guard` reopens it around the bracket's
# `undo`. The journal is a STACK of the frames whose brackets are running, so a
# write a provider makes while serving a consumer's bracket belongs to both
# frames. Each frame notes, per (map, key), the value the key held before that
# frame's first bracketed write to it.
#
# Two judgments, both net (two brackets of one frame that together restore a
# key are clean):
#
# * per frame, when the frame's teardown completes (`Frame.begin`, disposed
#   last): every key the frame's brackets touched, in a map still open, must
#   hold its value from before the frame's first bracketed write. This is the
#   one that sees a consumer unloaded while the provider's map lives on: the
#   consumer's `undo` wrote `""` where the key was absent, and nothing else
#   would ever release it;
# * per map, when the map is released (`drop`): every bracketed key must hold
#   its value from before the first bracketed write to it at all.
#
# A miss is `bracket-fault` residue, `NotReversed`, naming the map and the key.
# A write no bracket journals (an operator call into a provider that writes
# its own handle, decision D6; an `emit`) is never noted and never judged.

_ABSENT = object()

#: The frames whose brackets are writing right now, innermost last.
_JOURNAL: contextvars.ContextVar = contextvars.ContextVar("_revl_journal", default=())


def _journal_note(store: Any, key: Any, verb: str) -> None:
    """Note `key`'s value before each journaling frame's first write to it."""
    stack = _JOURNAL.get()
    if not stack:
        return
    prior = store.data.get(key, _ABSENT)
    slot = (id(store), key)
    for frame in stack:
        # issue #3304: the keys an open bracket's forward write touched (an
        # `undo` replaying under the journal has no bracket open)
        if frame._open_journal is not None and frame._bracket_slots is not None:
            frame._bracket_slots.setdefault(slot, _Write(
                store, prior is _ABSENT, slot not in frame._journal,
                key not in store._journaled))
        frame._journal.setdefault(slot, (store, key, prior, verb))
    if key not in store._journaled:
        store._journaled[key] = (prior, stack[0], verb)


class _Write(NamedTuple):
    """What one key of *store* was when a bracket first wrote it (issue #3304):
    absent or not, and whether that write opened the key's entry in the frame's
    journal and in the map's."""

    store: Any
    absent: bool
    opened: bool
    opened_on_map: bool


class _Adopted:
    """A frame's adopted records, oldest first. `append` returns the record's
    place, and `discard` takes it out by place without a search, so a record
    withdrawn from among many costs what one among few does (issue #3304)."""

    def __init__(self) -> None:
        self._records: dict = {}
        self._next = 0

    def append(self, effect: Any) -> int:
        place, self._next = self._next, self._next + 1
        self._records[place] = effect
        return place

    def discard(self, place: int) -> None:
        self._records.pop(place, None)

    def __len__(self) -> int:
        return len(self._records)

    def __iter__(self) -> Any:
        return iter(self._records.values())

    def __reversed__(self) -> Any:
        return reversed(self._records.values())


def _release_unrun(effect: Any) -> bool:
    """Take a cordis effect off its fiber without running its disposers
    (issue #3304, `Frame.adopt_bracket`); whether it was one. Anything else (a
    simulated context's `None`) is left alone and adopted as before."""
    fiber = getattr(getattr(effect, "_ctx", None), "fiber", None)
    disposables = getattr(fiber, "_disposables", None)
    runner = getattr(effect, "_runner", None)
    if disposables is None or runner is None or not disposables.delete(effect):
        return False
    effect._remove = None
    runner.epoch = False      # a stray call is a no-op, never the inverse
    return True


def _not_reversed(frame: Any, store: Any, key: Any, prior: Any, verb: str,
                  when: str) -> None:
    now = store.data.get(key, _ABSENT)
    if _same_value(prior, now):
        return
    store._reported.add(key)
    frame.compensation_residue.append(_residue_record(
        None, kind=_BRACKET_FAULT, component=frame.name, method=verb,
        outcome="failed", attempted_flag=True, attempted={"phase": 1},
        error={"type": "NotReversed",
               "message": f"{store._tag} key {key!r} held {_shown(prior)} "
                          f"before the first bracketed `{verb}` of it and "
                          f"{_shown(now)} {when}: an undo did not reverse "
                          f"its write"}))


def _judge_journal(store: Any) -> None:
    """At release: every bracketed key back to its value before the first
    bracketed write to it, or residue on the frame that acquired the map."""
    for key, (prior, frame, verb) in store._journaled.items():
        if key in store._reported:
            continue
        owner = getattr(store, "_owner", None) or frame
        _not_reversed(owner, store, key, prior, verb, "when the map was released")
    store._journaled.clear()


def _shown(value: Any) -> str:
    return "absent" if value is _ABSENT else repr(value)


def _same_value(a: Any, b: Any) -> bool:
    if a is _ABSENT or b is _ABSENT:
        return a is b
    return a == b


class Map(_Closable):
    """In-memory key/value store with an explicit drop."""

    _serial = 0

    def __init__(self) -> None:
        super().__init__()
        self.data: dict = {}
        # issue #1945: key -> (value before the first bracketed write, the
        # frame that made it, its verb); judged when the map is released
        self._journaled: dict = {}
        # the keys a frame's own judgment already reported, so the release
        # check does not report the same key twice
        self._reported: set = set()
        # the activation that acquired this map: a reversal failure found at
        # release is recorded on it, because its teardown releases the map
        activating = _ACTIVATING.get()
        self._owner = activating[-1] if activating else None

    @classmethod
    def new(cls) -> "Map":
        instance = cls()
        _record(f"{instance._tag}.new")
        return instance

    def drop(self) -> None:
        self._check_open("drop")
        _judge_journal(self)
        self.closed = True
        self.data.clear()
        _record(f"{self._tag}.drop")

    def get(self, key: Any) -> Any:
        self._check_open("get")
        return self.data.get(key)

    # -- iteration surface (docs/stdlib-2.0.md §Map) -----------------------
    # `size()`/`keys()` are the value-Map iteration builtins, and the checker
    # promises them on a host `Map.new()` receiver too (the emitter lowers
    # both as plain method calls on this object). They mirror the value-Map
    # semantics exactly: `keys()` yields the keys in ascending canonical Str
    # order (python str comparison IS code-point order, so sorted() is exact),
    # `size()` is the entry count. Read-only, like `get` — no trace record.

    def keys(self) -> list:
        self._check_open("keys")
        return sorted(self.data)

    def size(self) -> int:
        self._check_open("size")
        return len(self.data)

    def insert(self, key: Any, value: Any) -> None:
        self._check_open("insert")
        _journal_note(self, key, "insert")
        self.data[key] = value
        _record(f"{self._tag}.insert {key}")

    def insert_if_absent(self, key: Any, value: Any) -> bool:
        # item 397: the atomic compare-and-set. On this tier the whole method
        # is one synchronous, suspension-free step (no await), so it is atomic
        # by construction under the reference runtime's run-to-completion model
        # (backends/python/runtime.py `.. _pool-job-semantics:`): no task can
        # interleave between the membership test and the insert. Returns whether
        # it inserted; a `false` (key already present) leaves the existing value
        # untouched. The trace records the outcome so the residue prover can
        # fold it into the outstanding-key fingerprint (a `true` counts the key
        # as set, a `false` counts nothing).
        self._check_open("insert_if_absent")
        _journal_note(self, key, "insert_if_absent")
        if key in self.data:
            _record(f"{self._tag}.insert_if_absent {key} -> false")
            return False
        self.data[key] = value
        _record(f"{self._tag}.insert_if_absent {key} -> true")
        return True

    def remove(self, key: Any) -> None:
        self._check_open("remove")
        _journal_note(self, key, "remove")
        self.data.pop(key, None)
        _record(f"{self._tag}.remove {key}")

    # -- migratable state (hot-swap with live instances) -------------------
    # A Map *is* an instance's state: its entries. `__revl_state__` snapshots
    # them and `__revl_restore__` writes them into a fresh Map under the
    # successor template, so a hot-swap of the owning instance preserves the
    # store rather than starting cold. A resource without this pair (e.g. a
    # `Pool`, whose checkouts are transient) migrates as a fresh equivalent.

    def __revl_state__(self) -> dict:
        self._check_open("__revl_state__")
        return dict(self.data)

    def __revl_restore__(self, state: dict) -> None:
        self._check_open("__revl_restore__")
        self.data = dict(state)
