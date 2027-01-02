"""The confidentiality choke point: what a `Secret[T]` value may look like once
it leaves the process (roadmap item 256 Slice 3, §7b).

A `Secret[T]` declaration authorises disclosure **to the declared receiver**. It
does not authorise the recorder to keep a copy: an argument that legitimately
crosses at a declared `Secret[T]` receiver was still being written verbatim into
the durable write-ahead log, replayed out of `revl_timeline` / `revl_fork`, and
printed by `:bisect` — and a `Secret[Str]` config field was echoed into the run
log and into the `revl_load` MCP response. Those sinks are exactly the ones §7b
fences: a plaintext file at rest, and a model's context window.

The fix is placed **at capture, not at each printer**. `Timeline.record_emission`
and the `WriteAheadLog.record_*` builders put :data:`REDACTED` into the record
they construct, so the raw value never enters a `Step`, never reaches the WAL
writer, and is not there for any downstream renderer to find. A new externalis-
ation point added tomorrow reads the same already-redacted record and therefore
cannot leak; no printer has to remember to redact.

Two independent markings drive it, because the runtime cannot re-derive
confidentiality from a value:

1. **Declared position** — `taint.extract_and_normalize` strips `Secret[T]` off
   the declared types before lowering, so the compiler stamps the surviving
   index set into the IR (`params[i]["secret"]`). :class:`SecretIndex` reads it
   back and answers "is argument `i` of this crossing a declared disclosure
   receiver".
2. **Declared config field** — a config field's declared type reaches the
   emitted `ConfigSchema` intact, so `Secret[...]` is read straight off it.

Whenever either marking fires, the value is also remembered in a process-wide
set (:func:`register_secret_value`) and scrubbed by `_describe` wherever it turns
up again — belt and braces for a capture point that has no positional marking of
its own (a witness on a discharge descriptor, say). That is an exact-value match,
never a heuristic, so a non-secret argument is still recorded verbatim.

This module deliberately imports nothing: an emitted program runs against the
backend tree with no `revl` package on the path, and `replay.py` must stay
cordis-free.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

# Must equal `revl.taint.REDACTED_SECRET` — the placeholder is part of the WAL's
# on-disk contract and `revl recover` reads it back to refuse a replay it cannot
# honestly perform. `tests/test_secret_externalization.py` pins the two.
REDACTED = "<redacted:secret>"

# What a value-graph walk renders AT a cycle back-edge. Not a placeholder for a
# confidential value and not an encoding of one: it says the position it sits in
# points back at a node the walk is already inside, so there is no finite
# spelling of that node to put here. Never fall back to `repr(value)` at that
# point — a container's repr carries its leaves verbatim, which is exactly the
# text a walk that has not reached them yet must not emit.
RECURSIVE = "<recursive>"

_QUALIFIER = "Secret["

# A remembered confidential value has to be long enough that an exact match means
# something. Below this a value is a coin flip against ordinary timeline data
# ("", "1", "ok"), and blanket-erasing those would gut the timeline for no
# confidentiality gain — the positional marking still covers the declared
# receiver, which is where a short secret actually crosses.
_MIN_MARKABLE = 4

# The placeholder a CALLER'S OWN ARGUMENT is rendered as when it turns up inside
# free-form host text that is about to cross a trust boundary (item 421 F5). It
# is distinct from `REDACTED` on purpose: `REDACTED` says "a declared `Secret[T]`
# was here", this says "a value the caller passed in was here", and a reader of a
# seam error reply should be able to tell the two apart.
REDACTED_ARG = "<redacted:arg>"

# An argument value has to be this long before it is matched as a substring of
# host text. Below it, a match is a coin flip against ordinary English ("id",
# "on", "a") and blanket-replacing it would shred the diagnostic for no
# confidentiality gain. Deliberately lower than `_MIN_MARKABLE`: an argument is
# the caller's data by construction, whereas a remembered secret value is matched
# everywhere and needs the wider margin.
_MIN_MATCHABLE_ARG = 3

_secret_values: set = set()

#: PERF-13 (issue #4363): redaction re-derived the needle set from every
#: registered secret on EVERY call — `_needles` walks each secret and renders
#: every escaped face, then `_replace_all` re-sorted — and the funnel runs on
#: every trace event and every recorded error message (~285 µs a call with 51
#: secrets registered, measured). The derived list changes only when a secret
#: is registered or forgotten, so it is cached here under a generation counter
#: bumped at those two points. A derivation that races a registration stores
#: the generation it READ, so the next call re-derives rather than serving a
#: list that misses a just-registered secret; the counter is bumped AFTER the
#: value is added, so a derivation that read the new generation has already
#: seen the value. Redaction must never lag a registration.
_NEEDLES_GEN = 0
_NEEDLES_CACHE: tuple | None = None  # (generation, longest-first needle list)


def _bump_needles_gen() -> None:
    global _NEEDLES_GEN
    _NEEDLES_GEN += 1


def _registered_needles() -> list:
    """The longest-first needle list every registered secret renders."""
    global _NEEDLES_CACHE
    gen = _NEEDLES_GEN
    cached = _NEEDLES_CACHE
    if cached is not None and cached[0] == gen:
        return cached[1]
    needles: set = set()
    for secret in _secret_values:
        _needles(secret, needles, _MIN_MARKABLE)
    ordered = sorted(needles, key=len, reverse=True)
    _NEEDLES_CACHE = (gen, ordered)
    return ordered

# The declared field types of the record types a declared `Secret[T]` reaches,
# filled by :func:`declare_secret_types`. Empty for a module that declares no
# secret record, which is why the walk below treats an absent entry as "not a
# record" and falls back to the values-only rule.
_declared_types: dict = {}


# ---------------------------------------------------------------------------
# declared markings
# ---------------------------------------------------------------------------


def is_secret_type(type_name: Any) -> bool:
    """Whether a declared type carries the `Secret[...]` qualifier.

    Used for config fields, whose declared type reaches the runtime unstripped."""
    return isinstance(type_name, str) and type_name.lstrip().startswith(_QUALIFIER)


class SecretIndex:
    """Which argument positions and config fields a composition declared secret.

    Built once from the IR document the recorder already holds, so it costs one
    pass over `services` / `externs` / `components` and nothing per crossing.
    An IR with no `Secret[T]` anywhere yields an index that answers "nothing is
    secret" to every question, and the recorder behaves exactly as before.
    """

    __slots__ = ("_by_service", "_by_method", "_by_extern", "_config", "_requires")

    def __init__(self, ir: Optional[dict] = None) -> None:
        self._by_service: dict = {}    # (service, method) -> frozenset[int]
        self._by_method: dict = {}     # method            -> frozenset[int]
        self._by_extern: dict = {}     # extern name       -> frozenset[int]
        self._config: dict = {}        # component         -> frozenset[str]
        self._requires: dict = {}      # component -> {key: service}
        self._build(ir or {})

    # -- construction ------------------------------------------------------

    @staticmethod
    def _secret_indices(params: Any) -> frozenset:
        if not isinstance(params, (list, tuple)):
            return frozenset()
        return frozenset(
            index for index, param in enumerate(params)
            if isinstance(param, dict) and param.get("secret"))

    def _build(self, ir: dict) -> None:
        for service, spec in (ir.get("services") or {}).items():
            for method, method_spec in ((spec or {}).get("methods") or {}).items():
                indices = self._secret_indices((method_spec or {}).get("params"))
                if not indices:
                    continue
                self._by_service[(service, method)] = indices
                # The checker keys `secret_receivers` by OPERATION NAME alone, so
                # the fallback used when a capture point knows only the method
                # keeps exactly the checker's own granularity.
                self._by_method[method] = self._by_method.get(
                    method, frozenset()) | indices
        for ext in (ir.get("externs") or []):
            indices = self._secret_indices((ext or {}).get("params"))
            if indices:
                name = (ext or {}).get("name")
                self._by_extern[name] = indices
                self._by_method[name] = self._by_method.get(
                    name, frozenset()) | indices
        for comp in (ir.get("components") or []):
            name = (comp or {}).get("name")
            requires = (comp or {}).get("requires") or {}
            if isinstance(requires, dict) and requires:
                self._requires[name] = dict(requires)
            fields = frozenset(
                field.get("name") for field in ((comp or {}).get("config") or [])
                if isinstance(field, dict) and is_secret_type(field.get("type")))
            if fields:
                self._config[name] = fields

    # -- queries -----------------------------------------------------------

    @property
    def engaged(self) -> bool:
        """Whether this composition declares any `Secret[T]` surface at all."""
        return bool(self._by_method or self._by_extern or self._config)

    def crossing(self, *, service: Optional[str] = None,
                 method: Optional[str] = None,
                 key: Optional[str] = None,
                 component: Optional[str] = None) -> frozenset:
        """The argument indices of one boundary crossing that are declared
        `Secret[T]`.

        Resolution is most-specific-first: the exact `(service, method)` pair
        when the service is known, else the service the component requires under
        `key`, else the operation name on its own. The last is the checker's own
        keying, so it can only over-redact (two services sharing an operation
        name where one declares the receiver), never under-redact."""
        if method is None:
            return frozenset()
        if service is not None:
            found = self._by_service.get((service, method))
            if found is not None:
                return found
        if service is None and key is not None:
            resolved = (self._requires.get(component) or {}).get(key)
            if resolved is not None:
                found = self._by_service.get((resolved, method))
                if found is not None:
                    return found
        return self._by_method.get(method, frozenset())

    def config_fields(self, component: Optional[str]) -> frozenset:
        """The config field names `component` declared `Secret[T]`."""
        return self._config.get(component, frozenset())


# ---------------------------------------------------------------------------
# value marking
# ---------------------------------------------------------------------------


def register_secret_value(value: Any) -> None:
    """Remember a value a declared marking just identified as confidential.

    Exact-value membership, never a pattern: this scrubs the SAME value turning
    up at a capture point that carries no positional marking of its own. It
    cannot promote an unrelated value, and it is per-process — nothing is
    written down."""
    if isinstance(value, (str, bytes)) and len(value) >= _MIN_MARKABLE:
        if value not in _secret_values:
            _secret_values.add(value)
            _bump_needles_gen()


def _key_texts(key: Any) -> tuple:
    """The texts of a number that is a declared `Map`'s key: python's own and, for a
    float, the others a host or another tier writes (`1000`, `4.5e30`). There are
    none for a Bool, for the reason :func:`_needles` gives, nor for a number that is
    not finite: `inf` is a part of ordinary words."""
    text = str(key)
    if type(key) is int:
        return (text,)
    if type(key) is not float or text.lstrip("-") in ("inf", "nan"):
        return ()
    whole = (str(int(key)),) if key.is_integer() else ()
    return (text, text.replace("e+", "e"), text.replace("e-0", "e-"), *whole)


def _members(value: Any) -> Optional[list]:
    """The member VALUES of a wrapper object, or None if it is not one.

    A revl value does not always reach the runtime as a builtin container. The
    emitted `Ok`/`Err` classes carry their payload in `__slots__ = ("value",)`
    and so have no `__dict__` at all; a declared record emits as a dataclass and
    has one. Both are containers as far as confidentiality goes — the payload is
    the value the author declared — so both have to be walked, and `__slots__`
    is exactly the case a plain `__dict__` probe misses.

    Deliberately narrow: strings and bytes are LEAVES (walking a str's members
    would recurse forever on nothing), and an object with neither `__dict__` nor
    `__slots__` is left to the caller as a scalar."""
    if value is None or isinstance(value, (str, bytes, bool, int, float)):
        return None
    members = getattr(value, "__dict__", None)
    if isinstance(members, dict):
        return list(members.values())
    slots = getattr(type(value), "__slots__", None)
    if isinstance(slots, str):
        slots = (slots,)
    if slots:
        return [getattr(value, name) for name in slots if hasattr(value, name)]
    return None


def _entered(value: Any, path: set) -> bool:
    """Whether this container is already on the walk — a cycle back-edge.

    A revl value graph is not a tree. A `@py` body is verbatim python and can
    hand back a container that contains itself, directly or through another
    container, and a record's members are reached through `__dict__`, so no part
    of the shape rules a back-edge out. Every value walk in this module is
    therefore bounded by the PATH it is on rather than by a depth: a node already
    on the path is skipped. That terminates on a cycle and — unlike a depth cap —
    still reaches every leaf, because a back-edge can only lead to a node the
    walk is already inside; a depth cap would instead drop the leaves of any
    legal value deeper than the cap, which is a confidentiality regression.

    `id()` and not the value: a container is unhashable, two equal dicts are two
    distinct nodes, and the graph being walked holds the object alive, so its id
    cannot be recycled underneath the walk. A caller that BUILDS a structure
    (:func:`redact_value`) discards the marker once the node is done, so a DAG
    two siblings share is rendered in full at both; a caller that only
    accumulates into a set (:func:`register_secret_tree`, :func:`_needles`) may
    leave it, since revisiting a node it has already finished adds nothing."""
    marker = id(value)
    if marker in path:
        return True
    path.add(marker)
    return False


def _type_split(name: Optional[str]) -> tuple:
    """`"Map[Str, Map[Str, Str]]"` -> `("Map", ["Str", "Map[Str, Str]"])`.

    The head name and its TOP-LEVEL arguments, splitting only on commas at
    bracket depth zero. A name with no argument list is its own head with no
    arguments, so a scalar and an unknown head are indistinguishable here — both
    simply have no arguments, which is all the walk below needs.

    Deliberately local: this module ships with the emitted program and is
    imported by generated code, so it cannot reach the frontend's
    `revl.typecheck.parse_type`. It re-implements only the head/argument split,
    never the unification the checker does."""
    if not name:
        return None, []
    name = name.strip()
    if "[" not in name or not name.endswith("]"):
        return name, []
    head, _, rest = name.partition("[")
    rest = rest[:-1]
    args: list = []
    depth = 0
    current = ""
    for char in rest:
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        if char == "," and depth == 0:
            args.append(current.strip())
            current = ""
            continue
        current += char
    if current.strip():
        args.append(current.strip())
    return head.strip(), args


def declare_secret_types(table: Any) -> None:
    """Record the field types of the record types a declared `Secret[T]` can
    reach, so the walk below can tell a record's fields from a `Map`'s entries.

    Emitted once per module, and only for the record types a declared secret
    type actually reaches — a module that declares no secret record emits
    nothing and this stays empty. The table is a plain
    `{record: {field: type}}` map and holds only type NAMES, so it carries no
    program data and is safe to keep for the process lifetime."""
    if isinstance(table, dict):
        _declared_types.update(table)


def register_secret_tree(
    value: Any, _path: Optional[set] = None, _type: Optional[str] = None
) -> None:
    """Remember every string leaf of a value a declared marking identified as
    confidential, containers included.

    A `Secret[T]` where T is a record or a list is confidential WHOLE, so each
    leaf that could later be interpolated into a trace line or a host error is
    registered. Scalars go straight to :func:`register_secret_value`, which keeps
    the same minimum-length rule; nothing else changes. `_path` is the cycle
    guard :func:`_entered` explains: without it a self-referential value raised
    `RecursionError` out of this funnel and registered NOTHING, so a container
    the runtime had just been handed as confidential crossed every later sink
    verbatim.

    `_type` is the type the declaration gave THIS node, when the emitter knows
    it. It exists because a `Map` and a record are both a `dict` on this tier, so
    the value alone cannot say which of the two the author declared, and the two
    differ in exactly one respect: a `Map`'s keys are the CALLER's data and a
    record's keys are the author's field names. Without the type the walk had to
    pick one rule for both, and it picked the record rule — so a declared
    `Secret[Map[K, V]]` registered every value and no key, and a key reached a
    trace line verbatim. `None` (every caller that does not know its declared
    type, and every nested node whose type was not threaded) keeps the previous
    values-only behavior exactly."""
    if _path is None:
        _path = set()
    head, args = _type_split(_type)
    if isinstance(value, (list, tuple)):
        if _entered(value, _path):
            return
        item_type = args[0] if args else None
        for item in value:
            register_secret_tree(item, _path, item_type)
        return
    if isinstance(value, dict):
        if _entered(value, _path):
            return
        if head == "Map" and len(args) == 2:
            # A `Map`'s keys are the caller's data, so they are remembered
            # beside its values. This is the half the values-only rule below
            # used to drop: it cited the record rule, but a record does not
            # take this branch — the emitted record read is
            # `r['k'] if isinstance(r, dict) else getattr(r, 'k')`, and the
            # field NAMES are skipped here only when the declared type says the
            # node is not a `Map`. A number is remembered as text, like any key,
            # and never as itself: an equal number that is no key keeps its value.
            for key, item in value.items():
                for text in _key_texts(key):
                    register_secret_value(text)
                register_secret_tree(key, _path, args[0])
                register_secret_tree(item, _path, args[1])
            return
        fields = _declared_types.get(head) if head else None
        if isinstance(fields, dict):
            # A declared record: its KEYS are field names the author wrote, so
            # they are skipped and only the field VALUES are walked — but each
            # field is walked with its DECLARED type, so a `Map` in a field is
            # reached as a `Map` rather than as another record.
            for field, field_type in fields.items():
                if field in value:
                    register_secret_tree(value[field], _path, field_type)
            return
        for item in value.values():
            register_secret_tree(item, _path)
        return
    members = _members(value)
    if members is not None:
        # An emitted `Ok`/`Err` wrapper, or a declared record rendered as a
        # class: the payload is the confidential value and the wrapper is only
        # how the declaration spelled it. Without this a crossing that can FAIL —
        # `Result[Secret[Str], Str]`, the shape a fallible lease has to use —
        # registered the WRAPPER, which is not a string, and so registered
        # nothing at all. Attribute NAMES are skipped for the same reason a
        # record's keys are: they are the author's field names, not the value.
        if _entered(value, _path):
            return
        for item in members:
            register_secret_tree(item, _path)
        return
    register_secret_value(value)


def is_secret_value(value: Any) -> bool:
    """Whether `value` is a value some declared marking already redacted."""
    if not _secret_values or not isinstance(value, (str, bytes)):
        return False
    return value in _secret_values


def forget_secret_values() -> None:
    """Drop every remembered value. For tests, and for a host that wants the
    marking not to outlive one composition."""
    _secret_values.clear()
    _bump_needles_gen()


# ---------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------


def redact_args(args: Iterable, secret_indices=frozenset(), describe=None) -> list:
    """Render a crossing's arguments for a record, with the declared
    `Secret[T]` positions replaced by :data:`REDACTED`.

    The record keeps its shape — same list, same arity, same position — so
    replay, the timeline and every consumer of `detail.args` keep working; only
    the confidential bytes are gone. Each redacted value is registered, so the
    same value is scrubbed if it surfaces again somewhere with no marking."""
    describe = describe or (lambda value: value)
    out = []
    for index, value in enumerate(args):
        if index in secret_indices:
            register_secret_value(value)
            out.append(REDACTED)
        else:
            out.append(describe(value))
    return out


def is_redacted(value: Any) -> bool:
    """Whether a value read back out of a record is the placeholder rather than
    the thing itself — what `revl recover` checks before it tries to re-issue a
    call from a durable descriptor."""
    return value == REDACTED


def redact_value(value: Any, _path: Optional[set] = None) -> Any:
    """Render one value with every already-registered secret scrubbed, nested
    containers included — the single funnel a capture point with no positional
    marking of its own (item 256 Slice 3, §7b) passes a value through before it
    is kept anywhere durable or handed back to a caller: a WAL record's `repr`
    detail, a discharge descriptor's witness, and — item 416c — a validation
    fault raised over an untrusted model response, which may carry a secret the
    program fed into the prompt back out verbatim.

    Exact-value match against :func:`is_secret_value`, never a heuristic: an
    ordinary value, including one nested deep in a container, is still rendered
    verbatim. A value this funnel has never seen registered is not redacted —
    this is belt-and-braces on top of the positional marking, not a substitute
    for it.

    A dict KEY is scrubbed the same way (issue #3120): a model can echo a secret
    the program fed into its prompt back out as an object key, and a capture
    point that keeps the read-back structure would otherwise carry it in the
    clear. An ordinary key still renders as its own string, exactly as before.

    A back-edge is rendered as :data:`RECURSIVE` rather than recursed into: this
    funnel runs inside a capture point, so a `RecursionError` raised here did not
    lose a redaction, it aborted the caller — a record that was about to be
    written, or a discharge descriptor that was about to be handed back. `_path`
    carries the nodes the walk is inside; a node is released once it is done so a
    DAG shared by two siblings is still rendered in full at both."""
    if is_secret_value(value):
        return REDACTED
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if _path is None:
        _path = set()
    if isinstance(value, (list, tuple)):
        if _entered(value, _path):
            return RECURSIVE
        rendered = [redact_value(v, _path) for v in value]
        _path.discard(id(value))
        return rendered
    if isinstance(value, dict):
        if _entered(value, _path):
            return RECURSIVE
        rendered = {
            (REDACTED if is_secret_value(str(k) if type(k) in (int, float) else k)
             else str(k)): redact_value(v, _path)
            for k, v in value.items()
        }
        _path.discard(id(value))
        return rendered
    return repr(value)


# ---------------------------------------------------------------------------
# redaction of ALREADY-RENDERED text (item 421 F5/F6)
# ---------------------------------------------------------------------------
#
# `redact_value` funnels a value before it is rendered. Two sinks cannot use it,
# because by the time revl sees them the value is already inside a string it did
# not build:
#
#   * the host trace (`runtime.py` `_record`), whose events are f-strings the
#     runtime interpolates a key / sql / item into. Redacting at each `_record`
#     call site would be "at each printer", the discipline this module exists to
#     avoid, and would miss the next site added;
#   * a host exception's message crossing the seam (`bridge.py`), which is free
#     text produced by code revl did not write. A plain `data[key]` lookup raises
#     `KeyError: '<the key>'` with no author interpolation at all.
#
# So both go through a text funnel instead, and the match stays EXACT: a
# registered secret value, or one of this call's own argument values. Nothing is
# pattern-matched, so ordinary trace and ordinary diagnostics are untouched.


# The escapes a TEXT encoder writes for one character. Kept as a pair of small
# tables rather than a call into `json`/`repr`, because this module imports
# nothing (see the header) and because the point is to reproduce exactly the
# encoders that render host text here, not to approximate "escaping".
_SHORT_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


def _escape_form(value: str, quote: str, control: str, ascii_only: bool) -> str:
    """One encoder's body for `value`, without the surrounding quotes.

    `quote` is the delimiter that encoder escapes, `control` the format it uses
    for a control character (`\\uXXXX` for json, `\\xXX` for `repr`), and
    `ascii_only` whether it escapes everything above the ASCII range."""
    out = []
    for char in value:
        if char == "\\":
            out.append("\\\\")
        elif char == quote:
            out.append("\\" + char)
        elif char in _SHORT_ESCAPES:
            out.append(_SHORT_ESCAPES[char])
        elif char < " " or char == "\x7f" or (ascii_only and char > "~"):
            out.append(control % ord(char))
        else:
            out.append(char)
    return "".join(out)


def _renderings(value: str) -> set:
    """Every face one string value wears inside host text.

    The match in `_replace_all` is exact, and that is the property that keeps
    ordinary trace byte-identical — but the text it runs over is already
    RENDERED. A value that contains a quote, a backslash or a control character
    comes back ESCAPED from any encoder that renders it: `str(exception)` and
    `repr` of a container carry the value inside a `'...'` literal, and
    `json.dumps` writes a `"..."` one on the way to the WAL, the conductor
    inventory or the seam wire. The raw bytes then match nothing, and a
    `Secret[Str]` holding such a value — an ordinary password or DSN with a `"`
    in it, say — crossed every sink verbatim while the identical value without
    the quote was scrubbed. Registering the encoders' bodies closes that: three
    faces of one value, longest first like every other needle.

    A value that cleared `minimum` also clears it in every escaped face — an
    escape only ever expands — so one bound covers all three."""
    if value.isascii() and value.replace(".", "").isalnum():  # nothing to escape
        return {value}
    return {
        value,
        _escape_form(value, '"', "\\u%04x", True),  # json.dumps(value)[1:-1]
        _escape_form(value, "'", "\\x%02x", False),  # repr(value)[1:-1]
    }

def _needles(value: Any, into: set, minimum: int,
             _path: Optional[set] = None) -> None:
    """Collect the string forms `value` can take inside host text.

    Bools and None are skipped: their renderings ("True", "None") are ordinary
    English in a diagnostic, and replacing them would corrupt messages that have
    nothing to do with the caller's data. `_path` is the cycle guard
    :func:`_entered` explains, for the same reason it exists on the two walks
    above: a self-referential value raised `RecursionError` here instead of
    contributing its needles, so a sink this funnel was the only cover for
    printed the value verbatim."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if len(value) >= minimum:
            # Every face, not just the raw bytes, so a registered value is
            # scrubbed whichever encoder rendered it. The escaped faces are
            # registered only for a value that cleared the bound itself.
            into.update(_renderings(value))
        return
    if isinstance(value, bytes):
        # Every face, exactly as the `str` branch above — and bytes wear MORE
        # of them, not fewer. `repr(bytes)` escapes every non-printable and
        # every non-ASCII byte as `\xNN`, so the two forms below are already
        # RENDERINGS; the text a sink scrubs is rendered once more, and an
        # encoder escapes a backslash. Registering the raw forms alone left
        # both of their encoded faces unmatched, so a `Secret[Bytes]` holding a
        # quote, a backslash or any non-ASCII byte crossed a sink that encodes
        # before it scrubs (the runner's `HALTED <json>` inventory line, a host
        # error message quoting a json body) verbatim in escaped form.
        for form in (value.decode("utf-8", "replace"), repr(value)):
            if len(form) >= minimum:
                into.update(_renderings(form))
        return
    if isinstance(value, (int, float)):
        form = str(value)
        if len(form) >= minimum:
            into.add(form)
        return
    if isinstance(value, (list, tuple)):
        if _path is None:
            _path = set()
        if _entered(value, _path):
            return
        for item in value:
            _needles(item, into, minimum, _path)
        return
    if isinstance(value, dict):
        # Values only. A record's KEYS are field names the author wrote, not the
        # caller's data, and redacting them would erase the diagnostic's shape.
        if _path is None:
            _path = set()
        if _entered(value, _path):
            return
        for item in value.values():
            _needles(item, into, minimum, _path)
        return
    members = _members(value)
    if members is not None:
        # `_members`, not a bare `__dict__` probe: an emitted `Ok`/`Err` wrapper
        # keeps its payload in `__slots__` and has no `__dict__`, so a fallible
        # crossing's value used to contribute no needles at all.
        if _path is None:
            _path = set()
        if _entered(value, _path):
            return
        for item in members:
            _needles(item, into, minimum, _path)


def _replace_all(text: str, needles: Iterable, placeholder: str,
                 presorted: bool = False) -> str:
    """Replace each needle with `placeholder`, LONGEST FIRST so a needle that
    contains another does not leave the shorter one's tail behind.

    `presorted` takes a longest-first list that is already deduplicated (the
    registered-secret cache hands one over) and skips the re-sort."""
    ordered = needles if presorted else sorted(set(needles), key=len, reverse=True)
    for needle in ordered:
        if needle and needle in text:
            text = text.replace(needle, placeholder)
    return text


def redact_text(text: Any) -> Any:
    """Scrub every already-registered secret value out of a rendered string.

    The funnel for a sink that receives TEXT rather than a value: the host
    trace the operator console prints (item 421 F6). Costs nothing when the
    composition registered no secret: the common case returns immediately."""
    if not _secret_values or not isinstance(text, str) or not text:
        return text
    return _replace_all(text, _registered_needles(), REDACTED, presorted=True)


def redact_call_text(text: Any, args: Any = ()) -> Any:
    """Scrub one call's own argument values, then every registered secret, out of
    free-form host text (item 421 F5).

    A failure crossing a seam must not hand the consumer back the values it was
    called with: the consumer is on the other side of a trust boundary, and the
    forward crossing into a declared `Secret[T]` receiver authorises disclosure
    TO THE RECEIVER, never a reverse crossing on the error channel. The message's
    SHAPE survives (the exception type, the sentence, the surrounding text), so
    the reply is still worth reading; only the caller's own bytes are gone.

    Bounded honestly: a value shorter than `_MIN_MATCHABLE_ARG` is left alone
    (see the constant), and a value the host reformats before printing it (a
    truncation, a case fold, a `%.2f`) is not matched, because the match is exact
    rather than a pattern."""
    if not isinstance(text, str) or not text:
        return text
    needles: set = set()
    _needles(list(args) if isinstance(args, (list, tuple)) else args,
             needles, _MIN_MATCHABLE_ARG)
    if needles:
        text = _replace_all(text, needles, REDACTED_ARG)
    return redact_text(text)
