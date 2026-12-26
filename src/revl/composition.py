"""Composition rows: the row table (roadmap item 426, slice S1).

`docs/design/426-composition-layers.md` §1, §1.3, §6, §11 (S1), and item 424's
residual R2 (the `granted` clause, §1.2 of `docs/design/424-dsh-language-gaps.md`).

A composition document declares ROWS. A row is one component placed into one
composition, and it carries four separable things that the flat file list the
compiler takes today conflates into one:

- `label`   — IDENTITY. Declared, stable, scoped to the declaring document's
              origin (`<origin>::@<label>`). Survives an upstream rename AND an
              upstream surface addition, which is the property no derived id has.
- `claims`  — the CONTRACT, asserted in the document and checked against the
              component header. This is what G2 keys on, and it is the address a
              later patch resolves against (§2).
- `component` — PROVENANCE. Never identity (§1.5).
- `config`  — data, checked against the component's declared `config` types.

**This module is a PRE-LINKER artifact and is not on the trusted path.** It
resolves to the same `paths` list `compile_files` already takes; every guarantee
is still decided by `_link` (G2, G3) over the compiled result. A bug here can
only refuse something admissible, never admit something `_link` would refuse —
which is the soundness argument 426 §3.3 relies on.

**Header-only.** Resolution parses each row's source and reads the `component`
declaration's HEADER (`requires` / `provides` / `config`) and nothing else. No
body is lowered, so `revl composition --check` is cheap by construction (§1.3)
and stays cheap when the fold (S2) lands on top of it. One syntactic scan of
the body is recorded beside the header: which config fields the body spells
(`config.<field>`). It is not a lowering and decides no dataflow; the authority
panel reads it only to tell a field the body never reads (provably pure) from
one it does (where §8.4's flow to an emission or extern argument cannot be
decided header-only, so the panel fails closed).

Not in this slice, and deliberately: layers and the four patch operations (S2),
incremental admission (S3), the confinement split and the per-root profile
(S4, which waits on 425 F1), the authority panel (S5), and distribution (S6).
`open`, `reach`, `place` and `variant` are S2/S5 surface and are not parsed yet,
so writing one is a parse error naming the clauses that do exist.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
from dataclasses import fields as _dc_fields
from dataclasses import is_dataclass as _dc_is_dataclass
from urllib.parse import urlsplit

from ._paths import relpath_or_abs, stdlib_root
from .admit_profile import AdmissionProfile
from .errors import RevlError
from .lower import _config_default_type
from .typecheck import (_CONFIG_DATA_CONTAINERS, _CONFIG_DATA_SCALARS,
                        _INT64_MAX, _INT64_MIN, substitute)
from .parser import (SLO_IR_KEYS, Address, CompositionDecl, ExprField, ExprVar,
                     GrantDecl, IsolateStmt, LayerDecl, PlaceDecl, Postfix,
                     Program, RowDecl, parse_file)
from .synthesize import (
    HOST_SHIMS, OBSERVER_METHOD, cap_token, check_address, check_remotable,
    synthesize_provider)
from .tls_pin import check_pin
from .typecheck import compatible, parse_type

# The project's own origin. Reserved and unmintable by anyone else: a third
# party's rows are scoped to its `[trucs]` key, never to `.` (426 §1.2).
PROJECT_ORIGIN = "."

# Where truc vendors a fetched package (`src/revl/truc/reproduce.py:258`).
_VENDOR_DIR = "trucs"


def qualified(origin: str, label: str) -> str:
    """`<origin>::@<label>` — the fully qualified row label (426 §1.2)."""
    return f"{origin}::@{label}"


def origin_of(path: str, root: str | None = None) -> str:
    """The origin a document declared at `path` is scoped to.

    Either the project itself (`.`) or a truc key from `truc.toml`'s `[trucs]`
    table, which is also the vendor directory name and the lock row key. Two
    origins declaring the same bare label do not collide, because they are two
    different qualified labels; there is no registry of labels and no squatting
    policy to write (426 §1.2).
    """
    root = os.path.abspath(root or os.getcwd())
    rel = relpath_or_abs(os.path.abspath(path), root)
    parts = rel.split(os.sep)
    if len(parts) >= 3 and parts[0] == _VENDOR_DIR:
        return parts[1]
    return PROJECT_ORIGIN


# ---------------------------------------------------------------- headers

def _body_config_refs(body) -> set[str]:
    """The config field names a component BODY spells (`config.<field>`).

    A syntactic scan of the parse tree, not a lowering: it says nothing about
    where a value flows, only whether the body reads the field at all. Two
    parsers spell the access (`ExprField` in pure expressions and method
    bodies, `Postfix` in the statement/capability expression parser), so both
    shapes are read. Used by the authority panel to keep "no token" only for a
    numeric/bool field the body never reads (§8.4/§8.7): a field the body does
    read cannot be proven to feed pure computation header-only, so it is
    authority-bearing and unclassifiable.
    """
    out: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, ExprField):
            if isinstance(node.target, ExprVar) and node.target.name == "config":
                out.add(node.name)
        elif isinstance(node, Postfix) and node.head == "config" \
                and node.ops and node.ops[0].args is None:
            out.add(node.ops[0].name)
        if _dc_is_dataclass(node):
            for field in _dc_fields(node):
                walk(getattr(node, field.name))
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for item in node.values():
                walk(item)

    walk(body)
    return out


class _Header:
    """The header half of one `component` declaration: what §1.3 needs, plus
    the syntax-only record of which config fields the body reads. Built from the
    parse tree, with no body lowered."""

    __slots__ = ("name", "source", "provides", "requires", "config", "realms",
                 "line", "config_uses")

    def __init__(self, decl, source: str):
        self.name = decl.name
        self.source = source
        self.line = decl.line
        self.provides = {key: (svc, line) for key, svc, line in decl.provides}
        self.requires = {key: (svc, line) for key, svc, line in decl.requires}
        self.config = {cfg.name: cfg for cfg in decl.config}
        # 426 §8.4/§8.7: the fields the body READS, so the panel can tell a
        # numeric/bool config value that feeds pure computation (the body never
        # mentions it) from one that might reach an emission or extern argument.
        # Intersected with the declared header fields, so a reference to an
        # undeclared field (refused later by lowering) cannot affect the panel.
        self.config_uses = frozenset(
            name for name in _body_config_refs(decl.body) if name in self.config)
        # The claim set G2 keys on is `(key, realm)` (426 §1.1), and the realm
        # comes from `isolate <key> in realm(<name>)`, which is a BODY statement.
        # `_component_header_stub` (lower.py:5195) drops it because it is
        # recovering from a FAILED body lowering; resolution has the whole parse
        # tree and simply reads the statement, so realms cost nothing and the
        # sanctioned multi-provider shape (two rows claiming `kv` in two realms)
        # resolves instead of falsely colliding. Still no body is LOWERED.
        self.realms = {
            stmt.key: stmt.realm
            for stmt in decl.body
            if isinstance(stmt, IsolateStmt) and stmt.key in self.provides
        }

    def realm_of(self, key: str) -> str | None:
        """`None` is the shared realm."""
        return self.realms.get(key)


def _headers(path: str) -> list[_Header]:
    program = parse_file(path)
    return [_Header(decl, path) for decl in program.components]


# ---------------------------------------------------------------- resolution

def _claim_ir(claim: tuple[str, str | None]) -> dict:
    key, realm = claim
    return {"key": key} if realm is None else {"key": key, "realm": realm}


def claim_str(claim: tuple[str, str | None]) -> str:
    """A `(key, realm)` pair as the address a patch writes (426 §2.3):
    `key("db")` in the shared realm, `key("kv", realm: "tenant_a")` otherwise."""
    key, realm = claim
    return f'key("{key}")' if realm is None else f'key("{key}", realm: "{realm}")'


class Row:
    """One resolved row of the row table."""

    __slots__ = ("label", "origin", "source", "component", "claims",
                 "extra_claims", "requires", "config", "granted", "line",
                 "provenance", "remote", "seam", "open", "reach", "place",
                 "host", "services", "config_uses")

    def __init__(self, label, origin, source, component, claims, extra_claims,
                 requires, config, granted, line, provenance=None, remote=None,
                 seam=None, open=None, reach=None, place=None, host=None,
                 services=None, config_uses=None):
        self.label = label
        self.origin = origin
        self.source = source
        self.component = component
        # `(key, realm)` pairs, realm `None` == the shared realm.
        self.claims = claims              # asserted, in declaration order
        self.extra_claims = extra_claims  # header claims the assertion omits
        self.requires = requires
        self.config = config              # field -> value
        self.granted = granted            # None == clause not written
        self.line = line
        # 426 §3.3 step 5: the ordered record of every (level, layer, op) that
        # touched this row. A row nobody patched carries one entry, the base.
        self.provenance = list(provenance or [])
        # item 424 C2: the admission facts of a `remote` row — the peer, the
        # reach, the failure mode. `None` for an ordinary row. This is where
        # "remoteness is an ADMISSION fact, never a wiring fact" is literally
        # true: it sits beside the wiring, and `wiring()` does not read it.
        self.remote = remote
        # item 424 B2: the interposition facts of a `seam` row — the edge it
        # wraps, the kind, the observer, the declared `through` reach. `None`
        # for an ordinary row. Like `remote`, an ADMISSION fact beside the
        # wiring, not read by `wiring()`.
        self.seam = seam
        # 426 S5: the config fields a stack layer may `configure` (§8.6, `open`)
        # and the composition-level host bound on a host-bearing field
        # (§8.3/§8.4, `reach`). `open` is a set of field names; `reach` maps a
        # field name to its declared host bound. Both `None` when the clause
        # was not written, so a row that uses neither is byte-identical.
        self.open = open              # set[str] | None
        self.reach = reach            # dict[str, str] | None
        # 426 §8.4/§8.7: the config fields this row's component body reads,
        # recorded by header resolution so the authority panel can keep "no
        # token" only for a numeric/bool field proven to feed pure computation.
        # Not in the IR: it is a panel-input fact, not part of the row contract.
        self.config_uses = frozenset(config_uses or ())
        # item 424 R3: the placement fact — `{"process": str, "backend": str?}`
        # — for a row a `place` statement targets. `None` for a row nobody
        # placed. Like `remote`/`seam`, an ADMISSION fact beside the wiring, not
        # read by `wiring()`, so an unplaced row is byte-identical.
        self.place = place            # dict | None
        # item 457 S3: the admission facts of a `host` row — the hosted service
        # and the shim binding module it is reached through. `None` for an
        # ordinary row. Like `remote`/`seam`, an ADMISSION fact beside the
        # wiring, not read by `wiring()`: bringing a host provider back in
        # process is a one-line composition edit and not a source edit across
        # every consumer.
        self.host = host              # dict | None
        # issue #1921: `requires` key -> the SERVICE that key is typed as, read
        # from the header. `granted` names KEYS (the same spelling as
        # `requires`), while the untrusted-author allowlist compares SERVICE
        # names, so the profile is built from the service bound to each granted
        # key. Not in the IR: `requires` already lists the keys, and the
        # service is the component header's own fact.
        self.services = dict(services or {})  # dict[str, str]

    @property
    def qualified(self) -> str:
        return qualified(self.origin, self.label)

    def to_ir(self) -> dict:
        """The row's IR shape. Ordered and free of absolute paths, so two
        machines resolving the same composition produce byte-identical rows
        (426 exit test 18)."""
        out = {
            "label": self.label,
            "origin": self.origin,
            "qualified": self.qualified,
            "source": self.source,
            "component": self.component,
            "claims": [_claim_ir(claim) for claim in self.claims],
            "requires": sorted(self.requires),
        }
        if self.extra_claims:
            out["extraClaims"] = [_claim_ir(claim) for claim in self.extra_claims]
        if self.config:
            out["config"] = dict(self.config)
        if self.granted is not None:
            out["granted"] = list(self.granted)
        if self.open is not None:
            out["open"] = sorted(self.open)
        if self.reach:
            out["reach"] = {field: self.reach[field] for field in sorted(self.reach)}
        if any(level for level, _, _ in self.provenance):
            # Only recorded once a layer actually touched the row, so a
            # composition with no layers produces the S1 document byte for byte.
            out["provenance"] = [{"level": level, "layer": layer, "op": op}
                                 for level, layer, op in self.provenance]
        if self.remote is not None:
            out["remote"] = dict(self.remote)
        if self.seam is not None:
            out["seam"] = dict(self.seam)
        if self.place is not None:
            out["place"] = dict(self.place)
        if self.host is not None:
            out["host"] = dict(self.host)
        return out


class RowTable:
    """The resolved base composition: rows, plus the file list `compile_files`
    takes. The composition is source of truth for semantics (426 decision 7)."""

    __slots__ = ("name", "origin", "source", "rows", "uses", "sources", "slo",
                 "slo_responses", "slo_windows")

    def __init__(self, name, origin, source, rows, uses, sources=None, slo=None,
                 slo_responses=None, slo_windows=None):
        self.name = name
        self.origin = origin
        self.source = source
        self.rows = rows
        self.uses = uses
        # item 424 C2: `<relative path> -> revl source` for every row whose
        # provider was SYNTHESIZED. Nothing is written to disk; `compile_files`
        # already takes an in-memory `sources` map, so a synthesized provider is
        # compiled exactly like a file one and `_link` checks it identically.
        self.sources = sources or {}
        # item 473 (issue #825): the declared SLO contract as
        # `<unit-bearing ir key> -> (value, line)`. Empty for every composition
        # that declares no `slo` block, which is why the block is absent from
        # the IR of every composition that does not use the feature.
        self.slo = slo or {}
        # item 473, observed half: `<unit-bearing ir key> -> (response name,
        # fallback source or None)` for the datums that declared an
        # `on breach` clause. A datum with no entry is answered by
        # `parser.SLO_DEFAULT_RESPONSE`, so this map is empty for every
        # composition that declares no `slo` block — and for one that declares
        # a block and no responses, which keeps that IR additive too.
        self.slo_responses = slo_responses or {}
        # item 473 slice 3: `<unit-bearing ir key> -> {overMs?, minSamples?,
        # of?}` for the datums that declared a window, a sample floor or a
        # denominator. Its own map for the same reason `slo_responses` is one:
        # a block that declares none produces the IR it produced before this
        # slice, and an absent entry means "no window", which the monitor reads
        # as the whole of the generation's population.
        self.slo_windows = slo_windows or {}

    def to_ir(self) -> dict:
        out = {
            "composition": self.name,
            "origin": self.origin,
            "source": self.source,
            "rows": [row.to_ir() for row in self.rows],
        }
        # Additive and conditional, the `liveness`/`cache` discipline: a
        # composition with no `slo` block emits the S1 document byte for byte.
        if self.slo:
            out["slo"] = {k: v[0] for k, v in self.slo.items()}
        # The observed half rides its own conditional key: a `slo` block that
        # declares targets and no responses produces the same IR a `slo` block
        # produced before this slice, so the surface grew without moving bytes
        # that were already committed.
        if self.slo_responses:
            out["slo_on_breach"] = {
                k: {"action": action, "divertTo": target}
                for k, (action, target) in self.slo_responses.items()}
        # Slice 3's window rides a third conditional key, and the members
        # inside it are conditional too: a datum that wrote `min 200` and no
        # window emits `{"minSamples": 200}` and not a null `overMs`, so a
        # reader can never mistake "declared nothing" for "declared nothing
        # here". The window is in MILLISECONDS in the key name for the reason
        # every other SLO duration is.
        if self.slo_windows:
            out["slo_window"] = {k: dict(v) for k, v in self.slo_windows.items()}
        return out

    def slo_contract(self) -> dict:
        """The SLO contract as a stable, order-independent document: datum name
        to `{"target": value, "line": n}` plus, for a datum that declared one,
        `"onBreach": {"action": ..., "divertTo": ...}`. `to_ir` flattens it to
        the value because the IR is the machine surface; this is the shape a
        reader (a rollout panel, a report) wants (item 473).

        `onBreach` is present ONLY when the document declared a response, so a
        contract written before the observed half is reported exactly as it was
        (the same conditional discipline `to_ir` applies to `slo_on_breach`).
        Its absence means the datum is answered by
        `parser.SLO_DEFAULT_RESPONSE`, which a reader resolves the same way the
        runtime does."""
        out = {}
        for key, (value, line) in self.slo.items():
            entry = {"target": value, "line": line}
            response = self.slo_responses.get(key)
            if response is not None:
                action, target = response
                entry["onBreach"] = {"action": action, "divertTo": target}
            window = self.slo_windows.get(key)
            if window:
                entry["window"] = dict(window)
            out[key] = entry
        return out

    def wiring(self) -> dict:
        """The rename-invariant projection: label -> what the row claims and
        what it requires. `component` is provenance and is deliberately absent,
        which is why renaming a component upstream produces an EMPTY wiring diff
        (426 §1.4, exit test 2)."""
        return {
            row.qualified: {
                "claims": sorted(claim_str(c)
                                 for c in {*row.claims, *row.extra_claims}),
                "requires": sorted(row.requires),
            }
            for row in self.rows
        }

    def paths(self) -> list[str]:
        """The compile roots: every row's source plus the composition's own
        `use` paths, deduplicated in declaration order."""
        out: list[str] = []
        for path in [*self.uses, *(row.source for row in self.rows)]:
            if path not in out:
                out.append(path)
        return out


def _relative(path: str, root: str) -> str:
    """Provenance recorded relative to `root`, so an IR document stays
    machine-independent (the same rule `parse_file` follows)."""
    return relpath_or_abs(os.path.abspath(path), os.path.abspath(root)) \
        .replace(os.sep, "/")


def _pick_component(row: RowDecl, headers: list[_Header], doc: str,
                    rel: str) -> _Header:
    if row.component is not None:
        for header in headers:
            if header.name == row.component:
                return header
        known = ", ".join(f"`{h.name}`" for h in headers) or "<none>"
        raise RevlError(
            doc, row.line,
            f"row `@{row.label}` names component `{row.component}`, which "
            f"`{rel}` does not declare",
            hint=f"components in `{rel}`: {known}")
    if not headers:
        raise RevlError(
            doc, row.line,
            f"row `@{row.label}` reads `{rel}`, which declares no component",
            hint="a row places ONE component into the composition; point "
                 "`from` at a file that declares one")
    if len(headers) > 1:
        known = ", ".join(f"`{h.name}`" for h in headers)
        raise RevlError(
            doc, row.line,
            f"row `@{row.label}` reads `{rel}`, which declares "
            f"{len(headers)} components",
            hint=f"disambiguate with a `component <Name>` clause ({known}); "
                 "the name is provenance, never the row's identity (426 §1.5)")
    return headers[0]


def _check_claims(row: RowDecl, header: _Header, doc: str,
                  rel: str) -> tuple[list, list]:
    """§1.3: the assertion is checked against the header. §1.4: a provision the
    header GAINED is reported and admitted (the label survives, which is the
    whole point of decision 1); one it LOST is a refusal naming the row, the
    lost key and the source that dropped it."""
    for key, line in row.claims:
        if key not in header.provides:
            served = ", ".join(f"`{k}`" for k in header.provides) or "nothing"
            raise RevlError(
                doc, line,
                f"row `@{row.label}` asserts `provides {key}`, but component "
                f"`{header.name}` in `{rel}` provides {served}",
                hint="a row's `provides` clause is an assertion the composition "
                     "cannot lie about; either the key was renamed or removed "
                     "upstream, or the assertion is wrong (426 §1.3, §1.4)")
    asserted = {key for key, _ in row.claims}
    claims = [(key, header.realm_of(key)) for key, _ in row.claims]
    extra = [(key, header.realm_of(key))
             for key in header.provides if key not in asserted]
    return claims, extra


def config_misfit(value: object, declared: str | None,
                  types: dict | None = None,
                  tagged: bool = True) -> str | None:
    """What a config value supplies where `declared` takes no `null` or no
    table, or None when it fits (issue #4253).

    `null` fits `Opt[T]` and `Unit`. A table fits a `Map`, a record, and a
    variant or `Result` as its wire tag; with `tagged` off (ts reads its own
    `{"kind": ..}` form) any table does. The parts of a list or table are held
    to their own declared types. The answer is spelled as a type
    (`List[null]`, `{cap: table}`), so it never carries a value or a map key:
    a config field may be a credential. Every other mismatch is
    `_row_value_type`'s, and a type `types` does not resolve is let through."""
    head, args = parse_type(declared)
    if head in ("Opt", "Secret") and args:
        if value is None and head == "Opt":
            return None
        return config_misfit(value, args[0], types, tagged)
    entry = (types or {}).get(head) or {}
    if not entry and head not in _CONFIG_DATA_SCALARS | _CONFIG_DATA_CONTAINERS:
        return None
    if value is None:
        return None if head == "Unit" else "null"
    bind = dict(zip(entry.get("params") or [], args))
    parts: list = []
    if isinstance(value, list):
        if head == "List" and args:
            parts = [("List[%s]", item, args[0]) for item in value]
    elif not isinstance(value, dict):
        return None
    elif head == "Map" and len(args) == 2:
        parts = [(f"Map[{args[0]}, %s]", item, args[1])
                 for item in value.values()]
    elif entry.get("kind") == "record":
        parts = [(f"{{{name}: %s}}", value[name], substitute(ftype, bind))
                 for name, ftype in (entry.get("fields") or {}).items()
                 if name in value]
    elif entry.get("kind") == "variant" or (head == "Result" and len(args) == 2):
        if not tagged:
            return None
        cases = entry.get("cases") or [{"name": "Ok", "payload": args[0]},
                                       {"name": "Err", "payload": args[1]}]
        case = next((c for c in cases if c["name"] == value.get("$kind")), None)
        if case is None:
            return "variant wire tag of no declared case"
        if case.get("payload") and "$value" in value:
            parts = [(f"{case['name']}(%s)", value["$value"],
                      substitute(case["payload"], bind))]
    else:
        return "table"
    for spelled, part, ptype in parts:
        found = config_misfit(part, ptype, types, tagged)
        if found is not None:
            return spelled % found
    return None


def int_range_misfit(value: object, declared: str | None,
                     types: dict | None = None,
                     tagged: bool = True) -> list[str] | None:
    """Issue #4034: the spelled locations of an `Int` outside the 64-bit range
    inside a host-supplied config value, or None when every `Int` fits.

    The host doors (`--env`, the `--config` table, the MCP load seam) deliver
    DATA, not source, so the lexer's literal range check never sees these
    values, and a composition row cannot express an out-of-range literal at
    all. The walk mirrors `config_misfit`'s shape — `Opt`/`Secret` unwrap,
    `List` elements, `Map` values, record fields, a variant or `Result`
    payload — and like it never carries a value or a map key: a config field
    may be a credential. Locations are spelled from the declared type and
    source names only (a `List[Int]` element, record field `cap`, case `Some`
    payload), outermost first; an empty list means the value itself is the
    out-of-range `Int`. A shape the declared type does not take is left to the
    type checks, not reported here.
    """
    if not isinstance(declared, str):
        return None
    head, args = parse_type(declared)
    if head in ("Opt", "Secret") and args:
        if value is None:
            return None
        return int_range_misfit(value, args[0], types, tagged)
    if head == "Int":
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        if _INT64_MIN <= value <= _INT64_MAX:
            return None
        return []
    entry = (types or {}).get(head) or {}
    bind = dict(zip(entry.get("params") or [], args))
    if isinstance(value, list):
        if head == "List" and args:
            for item in value:
                found = int_range_misfit(item, args[0], types, tagged)
                if found is not None:
                    return [f"a `List[{args[0]}]` element", *found]
        return None
    if not isinstance(value, dict):
        return None
    if head == "Map" and len(args) == 2:
        for item in value.values():
            found = int_range_misfit(item, args[1], types, tagged)
            if found is not None:
                return [f"a `Map[{args[0]}, {args[1]}]` value", *found]
        return None
    if entry.get("kind") == "record":
        for name, ftype in (entry.get("fields") or {}).items():
            if name not in value:
                continue
            found = int_range_misfit(value[name], substitute(ftype, bind),
                                     types, tagged)
            if found is not None:
                return [f"record field `{name}`", *found]
        return None
    if entry.get("kind") == "variant" or (head == "Result" and len(args) == 2):
        if not tagged:
            return None
        cases = entry.get("cases")
        if not cases and head == "Result":
            cases = [{"name": "Ok", "payload": args[0]},
                     {"name": "Err", "payload": args[1]}]
        case = next((c for c in cases or []
                     if c["name"] == value.get("$kind")), None)
        if case is None or not case.get("payload") or "$value" not in value:
            return None
        found = int_range_misfit(value["$value"],
                                 substitute(case["payload"], bind),
                                 types, tagged)
        if found is not None:
            return [f"case `{case['name']}` payload", *found]
    return None


def unfit_config(document: dict, config: dict | None,
                 where: str, native: set | tuple = ()) -> RevlError | None:
    """The refusal for the first `null` or table the host `config` supplies to
    a component's or a config extern's field that takes none (issue #4253), or
    None. The routes that do not run `_check_config` over the host table ask
    this before anything starts. `native` names the units that run on ts."""
    for kind in ("component", "extern"):
        for unit in document.get(f"{kind}s") or []:
            supplied = (config or {}).get(unit["name"])
            for field in unit.get("config") or []:
                name, declared = field["name"], field.get("type")
                if not isinstance(supplied, dict) or name not in supplied:
                    continue
                found = config_misfit(supplied[name], declared,
                                      document.get("types"),
                                      unit["name"] not in native)
                if found is not None:
                    return RevlError(
                        where, 1,
                        f"config field `{name}` of {kind} `{unit['name']}` is "
                        f"declared `{declared}` but the host config supplies "
                        f"`{found}`",
                        hint="a config typo is a refusal here, not a runtime "
                             "surprise (426 §3.2)")
                # issue #4034: the host table is data, so the lexer's literal
                # range check never saw these values either
                located = int_range_misfit(supplied[name], declared,
                                           document.get("types"),
                                           unit["name"] not in native)
                if located is not None:
                    at = "" if not located else " at " + ", ".join(located)
                    return RevlError(
                        where, 1,
                        f"config field `{name}` of {kind} `{unit['name']}` is "
                        f"declared `{declared}` but the host config supplies "
                        f"an Int outside the 64-bit range{at} "
                        f"({_INT64_MIN} to {_INT64_MAX})",
                        hint="`Int` is 64-bit two's complement "
                             "([-9223372036854775808, 9223372036854775807]); a "
                             "value beyond the bound reads differently per "
                             "tier, so it never reaches one "
                             "(docs/arithmetic.md)")
    return None


def _variant_wire_type(value: object, declared: str | None,
                       types: dict | None) -> str | None:
    """Issue #3595: the host-config encoding of a variant value is the wire
    tag `{"$kind": "<case>"}` (plus `"$value"` for a payload case). It types as
    the declared variant when the tag names one of its cases. Any other dict
    for a variant-declared field types as a mismatch, so the load-time check
    refuses it naming the field and the declared type. None when the field is
    not a variant (records and scalars are untouched)."""
    if not isinstance(declared, str) or not types:
        return None
    head, _ = parse_type(declared)
    entry = types.get(head)
    if not (isinstance(entry, dict) and entry.get("kind") == "variant"):
        return None
    kind = value.get("$kind") if isinstance(value, dict) else None
    if isinstance(kind, str) and any(case.get("name") == kind
                                     for case in entry.get("cases") or []):
        return declared
    return "null" if value is None else "variant wire tag of no declared case"


def _row_value_type(value: object, declared: str | None,
                    types: dict | None = None) -> str | None:
    """Surface type of a row config value, for the check against `declared`.

    A scalar is typed as a config default is. A list (issue #3357) is typed
    `List[T]`: `T` is the declared element type when every element fits it, and
    otherwise the first element type that does not, so the refusal names it. An
    empty list takes the declared element type. On a non-list field a list is
    typed by its first element (`List[?]` when empty), so it never fits a
    scalar type. A dict against a variant-declared field is the wire tag
    (issue #3595)."""
    if not isinstance(value, list):
        scalar = _config_default_type(value)
        if scalar is not None:
            return scalar
        if isinstance(value, dict):
            return _variant_wire_type(value, declared, types)
        return None
    elem, inner = None, declared or ""
    if inner.startswith("Opt[") and inner.endswith("]"):
        inner = inner[len("Opt["):-1]
    if inner.startswith("List[") and inner.endswith("]"):
        elem = inner[len("List["):-1]
    for item in value:
        got = _config_default_type(item) or _variant_wire_type(item, elem, types)
        if got is not None and (elem is None or not compatible(elem, got)):
            return f"List[{got}]"
    return f"List[{elem or '?'}]"


def _check_config(row: RowDecl, header: _Header, doc: str,
                  rel: str, *, rowless: bool = False,
                  required: bool = True,
                  types: dict | None = None,
                  tagged: bool = True) -> dict[str, object]:
    """A config value that does not fit the declared type does not admit, and
    the refusal names the field and the declared type (426 §3.2). Same shape as
    `_lower_lifecycle_config` (lower.py:4197), one tier up.

    `rowless` (issue #3535): `row` stands for a host table of a component no
    composition row places. Its fields are typed the same way and the refusal
    names the component instead of a row. A declared field with no default
    that the host table does not supply is refused too, naming the component,
    the field and its type (issue #3596); `required=False` leaves it to a
    caller that runs its own required-config preflight (`revl run`)."""
    given: dict[str, object] = {}
    owner = (f"component `{header.name}`" if rowless
             else f"row `@{row.label}`")
    for name, value, line in row.config:
        cfg = header.config.get(name)
        if cfg is None:
            known = ", ".join(f"`{f}`" for f in header.config) or "<none>"
            raise RevlError(
                doc, line,
                f"`{name}` is not a config field of `{header.name}` "
                f"({'host config' if rowless else owner})",
                hint=f"config fields of `{header.name}` in `{rel}`: {known}")
        actual = _row_value_type(value, cfg.type, types if tagged else None)
        if actual is None or compatible(cfg.type, actual):
            actual = config_misfit(value, cfg.type, types, tagged)
        if actual is not None:
            raise RevlError(
                doc, line,
                f"config field `{name}` of {owner} is declared "
                f"`{cfg.type}` but the "
                f"{'host config' if rowless else 'composition'} supplies "
                f"`{actual}`",
                hint="a config typo is a refusal here, not a runtime surprise "
                     "(426 §3.2)")
        # issue #4034: a host table is data, so the lexer's literal range
        # check never saw these values; a row cannot spell an out-of-range
        # literal at all, so this fires only for host-supplied tables
        located = int_range_misfit(value, cfg.type, types, tagged)
        if located is not None:
            at = "" if not located else " at " + ", ".join(located)
            raise RevlError(
                doc, line,
                f"config field `{name}` of {owner} is declared `{cfg.type}` "
                f"but the {'host config' if rowless else 'composition'} "
                f"supplies an Int outside the 64-bit range{at} "
                f"({_INT64_MIN} to {_INT64_MAX})",
                hint="`Int` is 64-bit two's complement "
                     "([-9223372036854775808, 9223372036854775807]); a value "
                     "beyond the bound reads differently per tier, so it "
                     "never reaches one (docs/arithmetic.md)")
        given[name] = value
    if rowless:
        missing = [cfg for name, cfg in header.config.items()
                   if cfg.default is None and name not in given]
        if required and missing:
            listed = ", ".join(f"`{cfg.name}` (`{cfg.type}`)"
                               for cfg in missing)
            raise RevlError(
                doc, row.line,
                f"component `{header.name}` is missing required config "
                f"{listed}: no composition row places it and the host config "
                "does not supply it",
                hint=f"supply `{missing[0].name}` in the host config table "
                     f"for `{header.name}`")
        return given
    missing = [name for name, cfg in header.config.items()
               if cfg.default is None and name not in given]
    if missing:
        listed = ", ".join(f"`{name}`" for name in missing)
        raise RevlError(
            doc, row.line,
            f"row `@{row.label}` is missing required config {listed} for "
            f"component `{header.name}`",
            hint=f"write `config {{ {missing[0]}: ... }}` on the row")
    return given


def _check_granted(row: RowDecl, header: _Header, doc: str) -> list[str] | None:
    """Item 424 R2, completing 426 §9.3 Part 2.

    `granted` names the services a CONFINED row may compose against — it is what
    `AdmissionProfile.untrusted_author(granted)` takes, and something has to
    produce it. Three rules, from 424 §1.2:

    - it defaults to EMPTY, never to "everything the row requires";
    - a row whose `requires` is not a subset of its `granted` is refused at
      resolution, naming the ungranted key;
    - it is writable only in the base composition and the site layer, never in a
      stack layer (no layer may raise its own authority). That third rule needs
      layers, so it lands with S2; the clause and the subset check are here,
      which is exactly the split 424 §1.3 slice A1 states.

    A row that writes NO clause has no subset check here. Whether a row is
    confined is its trust class (`row_trust`), not the clause; a confined
    stack-layer row gets its reach from a `grant` statement (`_apply_grants`,
    issue #1921), since it cannot carry the clause itself. A row that writes
    `granted { }` is asking for the empty grant and gets it.
    """
    if row.granted is None:
        return None
    allowed = [key for key, _ in row.granted]
    _require_granted(f"@{row.label}", header.requires, allowed, doc, row.line,
                     "its `granted` clause")
    return allowed


def _dedupe(keys: list[str]) -> list[str]:
    """`keys` in first-seen order, each once."""
    return list(dict.fromkeys(keys))


def _require_granted(label: str, requires, allowed: list[str], doc: str,
                     line: int, where: str) -> None:
    """The subset rule shared by the `granted` clause and the `grant` statement
    (424 R2): every key the row `requires` is among its granted keys, or the
    row is refused naming the first ungranted key."""
    for key in requires:
        if key not in allowed:
            listed = ", ".join(f"`{k}`" for k in allowed) or "<empty>"
            raise RevlError(
                doc, line,
                f"row `{label}` requires `{key}`, which {where} does not list",
                hint=f"granted on `{label}`: {listed}. `granted` defaults "
                     "to EMPTY, so every key the row reaches is listed "
                     "explicitly (424 R2, 426 §9.3 Part 2)")


def _check_open_reach(row: RowDecl, header: _Header, doc: str,
                      rel: str) -> tuple[set[str] | None, dict[str, str] | None]:
    """`open { ... }` and `reach { ... }` name config FIELDS, so both are
    checked against the component's declared config exactly as a config value
    is (426 §8.6, §8.3). A clause naming a field the component does not declare
    is a refusal, never a silent no-op — same discipline as `_check_config`.
    """
    open_fields: set[str] | None = None
    if row.open is not None:
        open_fields = set()
        for name, line in row.open:
            if name not in header.config:
                known = ", ".join(f"`{f}`" for f in header.config) or "<none>"
                raise RevlError(
                    doc, line,
                    f"`open` on row `@{row.label}` names `{name}`, which is not "
                    f"a config field of `{header.name}`",
                    hint=f"config fields of `{header.name}` in `{rel}`: {known} "
                         "(426 §8.6)")
            open_fields.add(name)
    reach: dict[str, str] | None = None
    if row.reach is not None:
        reach = {}
        for name, bound, line in row.reach:
            if name not in header.config:
                known = ", ".join(f"`{f}`" for f in header.config) or "<none>"
                raise RevlError(
                    doc, line,
                    f"`reach` on row `@{row.label}` bounds `{name}`, which is "
                    f"not a config field of `{header.name}`",
                    hint=f"config fields of `{header.name}` in `{rel}`: {known}. "
                         "`reach` bounds a host-bearing config field (426 §8.3)")
            reach[name] = bound
    return open_fields, reach


def _host_of(value: object) -> str | None:
    """The host authority a config VALUE reaches, or `None` if it names none.

    A `host("h:port")` bound and a config value like
    `"postgres://primary:5432/app"` are compared on this normalized authority
    (host, and port when present). The value is read with the same URL parser a
    client uses (`urllib.parse.urlsplit`), so a fragment, query or path that
    holds an `@` or a `:` cannot pose as the authority. The extraction is
    conservative: a value with a backslash, whitespace or a control character,
    an empty host, or a port that does not parse returns `None`, which the
    caller treats as UNCLASSIFIABLE and refuses on a bounded field, the
    fail-closed direction §8.5 conjunct 5 requires, never silence.
    """
    if not isinstance(value, str) or not value:
        return None
    if any(ch == "\\" or ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    # a bare `h:port` (the bound's own spelling) is an authority, not a scheme
    try:
        parts = urlsplit(value if "://" in value else "//" + value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    return host if port is None else f"{host}:{port}"


def _check_reach_bounds(label: str, config: dict, reach: dict[str, str] | None,
                        doc: str, line: int, where: str) -> None:
    """A config value on a field with a declared `reach` bound is checked
    against that bound (426 §8.3). A value whose host is outside the bound is a
    REFUSAL, never a silent redirect — "Widen the bound in your site layer, or
    refuse the layer." `where` names the layer/site the value came from, for
    the diagnostic.
    """
    if not reach:
        return
    for field, bound in reach.items():
        if field not in config:
            continue
        got = _host_of(config[field])
        want = _host_of(bound) or bound
        if got is None:
            raise RevlError(
                doc, line,
                f"row `@{label}` configures `{field}` ({where}) to a value "
                f"whose host cannot be read, so it cannot be checked against "
                f"the reach declared for it in the composition",
                hint=f"declared:  host(\"{want}\")\n"
                     f"requested: {config[field]!r}\n"
                     "a bounded field takes a value with one plain host "
                     "authority (no backslash, empty host or bad port); fix "
                     "the value or refuse the layer (426 §8.3)")
        if got != want:
            raise RevlError(
                doc, line,
                f"row `@{label}` configures `{field}` ({where}) to a value "
                f"outside the reach declared for it in the composition",
                hint=f"declared:  host(\"{want}\")\n"
                     f"requested: host(\"{got}\")\n"
                     "Widen the bound in your site layer, or refuse the layer "
                     "(426 §8.3)")


def _merge_replacement_reach(base_reach: dict[str, str] | None,
                             repl_reach: dict[str, str] | None,
                             layer: LayerDecl, line: int,
                             target: str) -> dict[str, str] | None:
    """The `reach` bound a stack-layer `replace` presents, clamped to the base.

    426 §8.3/§8.6: the composition-level `reach` bound belongs to the BASE
    composition. A `replace` inherits it and may NARROW it — bound a field the
    base left unbounded — but never WIDEN it. A base bound on a field is
    authoritative: a replacement that re-declares that field to a DIFFERENT
    authority, or drops it while declaring its own `reach` on other fields,
    would raise its own reach past what the base restricted. That replacement
    is REFUSED and the base keeps the bound — a replacement narrows or is
    refused, it never widens (the same admission discipline the rest of the
    fold keeps). This also subsumes the plain carry-forward: a replacement that
    declares no `reach` of its own inherits the base's unchanged.
    """
    base_reach = base_reach or {}
    repl_reach = repl_reach or {}
    merged = dict(repl_reach)
    for field, base_bound in base_reach.items():
        repl_bound = repl_reach.get(field)
        if repl_bound is not None:
            base_host = _host_of(base_bound) or base_bound
            repl_host = _host_of(repl_bound) or repl_bound
            if repl_host != base_host:
                raise _layer_error(
                    layer, line,
                    f"layer `{layer.name}` replaces row `{target}` with a "
                    f"component whose `reach` on `{field}` widens the bound the "
                    f"base composition declared",
                    hint=f"inherited: host(\"{base_host}\")\n"
                         f"requested: host(\"{repl_host}\")\n"
                         "a `replace` inherits the base's reach and may narrow "
                         "it, never widen or redirect it; drop the wider bound "
                         "or refuse the layer (426 §8.3/§8.6)")
        # The base bound is authoritative and carried forward as-is.
        merged[field] = base_bound
    return merged or None


def _merge_replacement_open(base_open: set[str] | None,
                            repl_open: set[str] | None,
                            layer: LayerDecl, line: int,
                            target: str) -> set[str] | None:
    """The `open` set a stack-layer `replace` presents, clamped to the base.

    426 §8.6/§8.3: the composition-level `open` set belongs to the BASE
    composition. `open` is the allowlist of config fields a non-owning stack
    layer may `configure`, so it GRANTS authority — the mirror image of a
    `reach` bound, which restricts it. A `replace` inherits the base's open set
    and may NARROW it — open fewer fields, keep more closed — but never WIDEN
    it: a replacement that re-declares `open` to include a field the base kept
    closed would grant configure authority the base withheld, and a later stack
    layer could then patch that field. That replacement is REFUSED. This also
    subsumes the plain carry-forward: a replacement that declares no `open` of
    its own inherits the base's unchanged.
    """
    if repl_open is None:
        # No `open` of its own: inherit the base's set unchanged.
        return base_open
    base_open = base_open or set()
    widened = repl_open - base_open
    if widened:
        opened = ", ".join(f"`{f}`" for f in sorted(widened))
        inherited = ", ".join(f"`{f}`" for f in sorted(base_open)) or "<none>"
        requested = ", ".join(f"`{f}`" for f in sorted(repl_open)) or "<none>"
        raise _layer_error(
            layer, line,
            f"layer `{layer.name}` replaces row `{target}` with a component "
            f"whose `open` set opens {opened}, which the base composition kept "
            f"closed",
            hint=f"inherited: open {{ {inherited} }}\n"
                 f"requested: open {{ {requested} }}\n"
                 "a `replace` inherits the base's open set and may narrow it "
                 "(open fewer, keep closed), never widen it; a later stack layer "
                 "could configure a field the base withheld. Drop the wider "
                 "`open` or refuse the layer (426 §8.6/§8.3)")
    # A subset (or the same set) narrows or preserves the base grant: kept.
    return repl_open


def _vendor_truc_of(abspath: str, root: str) -> str | None:
    """The truc a source path is VENDORED under (`trucs/<truc>/...`), or `None`
    if the path is the project's own (426 §7). Distribution facts key off where
    the bytes physically live, not off which document named them."""
    rel = relpath_or_abs(abspath, root)
    parts = rel.split(os.sep)
    if len(parts) >= 2 and parts[0] == _VENDOR_DIR and parts[1] not in ("", ".."):
        return parts[1]
    return None


def _load_lock(root: str) -> dict | None:
    """The project's `truc.lock` as `name -> sourceHash`, or `None` if there is
    no lock file. A composition with no vendored truc needs no lock (§7); a
    composition that references one and has no lock is refused by the caller."""
    import json  # noqa: PLC0415
    path = os.path.join(root, "truc.lock")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.loads(fh.read())
    except (ValueError, OSError):
        return {}
    return {r.get("name"): r.get("sourceHash") for r in data.get("trucs", [])
            if isinstance(r, dict)}


def _require_pin(truc: str, root: str, doc: str, line: int) -> None:
    """426 exit test 17 / 428 F3, at composition resolution: a vendored truc a
    composition references must carry a NON-BLANK lock pin, or resolution
    refuses. This is the composition-side of the F3 gate `truc assemble`
    enforces for the vendor step — "the lock does not define a row and cannot
    add one; what the lock does is refuse" (§7). A missing lock, a missing row
    or a blank `sourceHash` are all "no pin"; a blank pin is no pin.

    A pin is also checked, not only present: `sourceHash` must equal the sha256
    of the vendored `component.rvl` as it is now, the check `truc assemble`
    makes (`plan_drift`). Otherwise a vendored component changed after `truc
    add` would resolve, and `truc apply` would write an assembly for it, under a
    lock that still shows the old pin.
    """
    lock = _load_lock(root)
    pin = None if lock is None else lock.get(truc)
    if not pin:
        detail = ("there is no `truc.lock`" if lock is None
                  else "its lock row has a blank sourceHash"
                  if truc in (lock or {}) else
                  "no lock row names it")
        raise RevlError(
            doc, line,
            f"unpinned truc `{truc}`: a vendored truc the composition "
            f"references must carry a lock pin, but {detail}",
            hint="run `truc assemble` to pin the vendored trucs, and commit "
                 "`truc.lock` (426 §7 / exit test 17, the 428 F3 gate). A blank "
                 "`sourceHash` is no pin.")
    path = os.path.join(root, _VENDOR_DIR, truc, "component.rvl")
    try:
        with open(path, encoding="utf-8") as fh:
            actual = hashlib.sha256(fh.read().encode()).hexdigest()
    except (OSError, ValueError):
        actual = "missing or unreadable"
    if actual != pin:
        raise RevlError(
            doc, line,
            f"hash drift: vendored {_VENDOR_DIR}/{truc}/component.rvl "
            f"({actual}) does not match its truc.lock pin ({pin})",
            hint="the vendored component changed after it was pinned; review "
                 "the change, then re-run `truc add` to vendor and pin the "
                 "bytes again, or restore the pinned bytes")


#: The recorded-source prefix of a row that resolved to the stdlib this
#: compiler ships (issue #3483). The IR stays machine-independent (the path as
#: written follows the prefix), and `_at` follows the record instead of
#: guessing, so a project file at `<root>/stdlib/...` never stands in for it.
_SHIPPED = "stdlib:"


def _stdlib_row_source(path: str) -> tuple[str, bool] | None:
    """The file a `stdlib/...` row `from` path names, and whether it is in the
    stdlib this compiler ships, or `None` (issue #3483).

    Tried after the composition-relative file, over the same search path `use`
    falls back to: `REVL_IMPORT_PATH` entries, then the shipped stdlib's parent.
    Only a canonical `stdlib/...` spelling is tried: a path with a `..` or `.`
    part, or any other non-normal form, is refused here so it cannot climb out
    of the stdlib directory into the project and borrow the shipped verdict.
    A hit outside the shipped stdlib (a `REVL_IMPORT_PATH` entry) is an ordinary
    file: the caller keeps the vendored-dir jail and the lock pin for it."""
    from .compiler import _default_search_path  # noqa: PLC0415 - import cycle

    if (not path.startswith("stdlib/") or ".." in path.split("/")
            or posixpath.normpath(path) != path):
        return None
    shipped_root = os.path.realpath(str(stdlib_root()))
    for base in _default_search_path():
        candidate = os.path.abspath(os.path.join(base, path))
        real = os.path.realpath(candidate)
        real_base = os.path.realpath(base)
        if os.path.isfile(candidate) and os.path.commonpath(
                [real, real_base]) == real_base:
            return candidate, os.path.commonpath([real, shipped_root]) == shipped_root
    return None


def _refuse_shipped_look_alike(rel: str, written: str, doc: str, line: int,
                               what: str) -> None:
    """A project path that records as `_SHIPPED...` would be read as the shipped
    stdlib: refuse it, so no spelling of a path can claim the shipped record."""
    if rel.startswith(_SHIPPED):
        raise RevlError(
            doc, line, f"{what} `{written}` resolves to `{rel}`, which is "
            f"the reserved form of a shipped-stdlib source",
            hint=f"a path may not begin with `{_SHIPPED}`; rename the file or "
                 "its directory")


def _at(root: str, rel: str) -> str:
    """The file a recorded source names: the shipped stdlib file for a
    `_SHIPPED` record whose remainder is a canonical relative `stdlib/...`
    path, otherwise under `root`."""
    if rel.startswith(_SHIPPED):
        rest = rel[len(_SHIPPED):]
        if (rest.startswith("stdlib/") and ".." not in rest.split("/")
                and posixpath.normpath(rest) == rest):
            return os.path.join(str(stdlib_root().parent), rest)
    return os.path.join(root, rel)


def _resolve_row(row: RowDecl, origin: str, doc: str, base: str,
                 root: str) -> tuple[Row, _Header]:
    """One `row` declaration into one resolved `Row`, header-only.

    The header is read, plus the syntax-only scan of which config fields the
    body reads (§8.4); no body is lowered. Pure with respect to the rest of the
    table: nothing here looks at another row, which is what lets the fold (S2)
    introduce and withdraw rows in any order and still reach one answer
    (426 §3.3). The cross-row check is `_check_disjoint`, and it runs ONCE,
    over the folded result.
    """
    source = os.path.abspath(os.path.join(base, row.path))
    shipped = False
    if not os.path.isfile(source):
        found = _stdlib_row_source(row.path)
        if found is not None:
            source, shipped = found
    if not os.path.isfile(source):
        raise RevlError(
            doc, row.line,
            f"row `@{row.label}` reads `{row.path}`, which does not exist",
            hint=f"resolved against `{_relative(base, root)}`")

    # 426 §4.1, exit test 15's second half — the VENDORED-DIR JAIL. A row a
    # vendored stack layer introduces must resolve inside that layer's OWN truc
    # directory (`trucs/<origin>/`). A layer whose `from` climbs out of its
    # vendored directory is refused, so it cannot read another truc's bytes or
    # the project's own sources and launder them as its own row. Project-local
    # documents (origin `.`) are the operator's and are not jailed.
    if origin != PROJECT_ORIGIN and not shipped:
        jail = os.path.abspath(os.path.join(root, _VENDOR_DIR, origin))
        if os.path.commonpath([source, jail]) != jail:
            raise RevlError(
                doc, row.line,
                f"row `@{row.label}` of vendored layer `{origin}` reads "
                f"`{row.path}`, which resolves outside `{_VENDOR_DIR}/{origin}/`",
                hint="a stack layer's `from` path must resolve inside its own "
                     "truc's vendored directory (426 §4.1); it cannot reach "
                     "another truc's or the project's own sources")

    # 426 §7, exit test 17 — the MANDATORY PIN. When a document OUTSIDE a truc
    # (the consuming project, or another truc) references bytes vendored inside
    # `trucs/<T>/`, that truc must carry a non-blank lock pin. A truc's own
    # internal reference (its composition reading its sibling component) needs
    # no project lock — the pin is the CONSUMING project's integrity proof (§7).
    vendored = None if shipped else _vendor_truc_of(source, root)
    if vendored is not None and _vendor_truc_of(base, root) != vendored:
        _require_pin(vendored, root, doc, row.line)

    # A row that resolved to the shipped stdlib records the path as written
    # behind `_SHIPPED`, so the IR stays machine-independent and `_at` follows
    # the record. A `REVL_IMPORT_PATH` hit is an ordinary file.
    rel = _SHIPPED + row.path if shipped else _relative(source, root)
    if not shipped:
        _refuse_shipped_look_alike(rel, row.path, doc, row.line, "row source")
    header = _pick_component(row, _headers(source), doc, rel)
    claims, extra = _check_claims(row, header, doc, rel)
    config = _check_config(row, header, doc, rel)
    open_fields, reach = _check_open_reach(row, header, doc, rel)
    _check_reach_bounds(row.label, config, reach, doc, row.line, "declared")
    return Row(
        label=row.label,
        origin=origin,
        source=rel,
        component=header.name,
        claims=claims,
        extra_claims=extra,
        requires=sorted(header.requires),
        config=config,
        granted=_check_granted(row, header, doc),
        line=row.line,
        open=open_fields,
        reach=reach,
        services={key: svc for key, (svc, _line) in header.requires.items()},
        config_uses=header.config_uses,
    ), header


def _check_disjoint(rows: list[Row], name: str, doc: str) -> None:
    """The G2 pre-check (provision disjointness) at the row level, so the
    refusal names ROWS rather than the two component names the operator may not
    have written (426 §3.4).

    `_link` still runs G2 unchanged over the compiled result — this only
    produces a better message, which is what keeps the resolver off the trusted
    path (§3.3). Under the fold it runs exactly once, over the FINAL table:
    running it per operation is the determinism trap §3.3 exists to kill, where
    `remove`-then-`add` succeeds and `add`-then-`remove` refuses.
    """
    claimed: dict = {}
    for resolved in rows:
        for claim in [*resolved.claims, *resolved.extra_claims]:
            other = claimed.get(claim)
            if other is not None:
                raise RevlError(
                    doc, resolved.line,
                    f"{claim_str(claim)} is claimed by both row "
                    f"`{other.qualified}` (component `{other.component}`) and "
                    f"row `{resolved.qualified}` (component "
                    f"`{resolved.component}`) in composition {name}",
                    hint="at most one row may claim a `(key, realm)` pair; this "
                         "is G2, provision disjointness, seen at the row level. "
                         "Two peers of one service are two rows in two REALMS "
                         "(424 D-424c.4)")
            claimed[claim] = resolved


def _resolve_uses(decl: CompositionDecl, doc: str, base: str,
                  root: str) -> list[str]:
    uses = []
    for path, line in decl.uses:
        target = os.path.abspath(os.path.join(base, path))
        shipped = False
        if not os.path.isfile(target):
            # issue #3530: a composition-level `use "stdlib/..."` resolves the
            # way a row `from "stdlib/..."` does (#3529): the composition-
            # relative file first, then the same search path the row falls
            # back to (REVL_IMPORT_PATH entries, then the shipped stdlib).
            found = _stdlib_row_source(path)
            if found is not None:
                target, shipped = found
        if not os.path.isfile(target):
            raise RevlError(
                doc, line,
                f"composition {decl.name} uses `{path}`, which does not exist",
                hint=f"resolved against `{_relative(base, root)}`")
        # a `use` that resolved to the shipped stdlib records the path as
        # written behind `_SHIPPED`, exactly as a row source does, so the IR
        # stays machine-independent and `_at` follows the record.
        rel = _SHIPPED + path if shipped else _relative(target, root)
        if not shipped:
            _refuse_shipped_look_alike(rel, path, doc, line, "`use`")
        uses.append(rel)
    return uses


def _resolve_remotes(decl: CompositionDecl, doc: str, origin: str, root: str,
                     uses: list[str], rows: list["Row"]) -> dict:
    """item 424 C2: append the rows whose provider is SYNTHESIZED, and return
    the in-memory `<relative path> -> revl source` map they compiled from.

    Resolved after the file rows because the service declaration a remote row
    remotes is looked up in what those rows and the `use` list already name — a
    remote row introduces no new source of its own to search.
    """
    sources: dict[str, str] = {}
    if not decl.remotes:
        return sources
    catalog = _service_catalog([*uses, *(r.source for r in rows)], root)
    for remote in decl.remotes:
        rows.append(_resolve_remote(remote, catalog, decl, doc, origin, root,
                                    sources))
    return sources


def _service_catalog(paths: list[str], root: str) -> dict:
    """`service name -> (decl, relative path)` over the sources a composition
    already names. Header-only, like everything else here: the service
    declaration is read out of the parse tree and no body is lowered."""
    catalog: dict = {}
    for rel in dict.fromkeys(paths):
        program = parse_file(_at(root, rel))
        for svc in program.services:
            catalog.setdefault(svc.name, (svc, rel))
    return catalog


def _synth_path(origin: str, label: str) -> str:
    """The provenance path a synthesized provider is recorded under.

    No file is written; this is the key the in-memory `sources` map is read by
    and the `source` the IR records, and it is derived from the origin and the
    label alone so two machines resolving the same composition produce
    byte-identical rows (426 exit test 18 holds for a remote row too).
    """
    scope = "_project" if origin == PROJECT_ORIGIN else origin
    return f".revl/synthesized/{scope}/{label}.remote.rvl"


def _resolve_remote(remote, catalog: dict, decl: CompositionDecl, doc: str,
                    origin: str, root: str, sources: dict) -> "Row":
    """Resolve one `remote` row: check the address, check that the service is
    remotable, synthesize its provider, and return an ordinary `Row`.

    It returns an ORDINARY row on purpose. Everything downstream — the wiring
    projection, the G2 pre-check, `paths()`, the load order — treats it exactly
    like a file row, which is D-424c.1 holding at the level of this module's own
    data structures and not just in the prose.
    """
    if remote.service not in catalog:
        known = ", ".join(f"`{n}`" for n in sorted(catalog)) or "<none>"
        raise RevlError(
            doc, remote.line,
            f"remote row `@{remote.label}` remotes service "
            f"`{remote.service}`, which composition {decl.name} does not "
            "declare",
            hint=f"services in scope: {known}. A remote row has no component "
                 "header, so the service declaration IS its contract; add a "
                 "`use` for the file declaring it")
    service, service_source = catalog[remote.service]

    check_address(remote.host, doc=doc, line=remote.host_line or remote.line,
                  label=remote.label)
    check_remotable(service, doc=doc, line=remote.line, label=remote.label,
                    on_failure=remote.on_failure,
                    on_failure_line=remote.on_failure_line)
    # Issue #2719: the pin is admitted here, before synthesis, so a malformed
    # identifier refuses the row at admission rather than failing at run time.
    pin = check_pin(remote.pin, doc=doc, line=remote.pin_line or remote.line,
                    label=remote.label)

    capability = cap_token(remote.host)
    component, text = synthesize_provider(service, "remote", {
        "label": remote.label, "key": remote.key, "host": remote.host,
        "realm": remote.realm, "capability": capability,
        "on_failure": remote.on_failure, "transport": remote.transport,
        "redirect": remote.redirect, "pin": pin,
        "pin_line": remote.pin_line,
        "long_running": remote.long_running,
        "long_running_line": remote.long_running_line,
        "doc": doc, "line": remote.line,
    })
    rel = _synth_path(origin, remote.label)
    sources[rel] = text
    return Row(
        label=remote.label,
        origin=origin,
        source=rel,
        component=component,
        claims=[(remote.key, remote.realm)],
        extra_claims=[],
        # A synthesized remote provider requires nothing: it holds one extern
        # per method and no coeffect. That is not an omission — a row that
        # required something would have to name a provider for it, and there is
        # no source in which to write one.
        requires=[],
        config={},
        granted=None,
        line=remote.line,
        remote={
            "peer": remote.host,
            "service": remote.service,
            "serviceSource": service_source,
            "capability": capability,
            "onFailure": remote.on_failure,
            # Issue #2719: the pinned TLS leaf SPKI, on the row table so the
            # manifest and `revl audit` carry what the crossing will refuse at
            # run time. It is present only when the row wrote `pinned`.
            **({"pin": pin} if pin else {}),
            # The row's redirect policy, on the row table so the audit surface
            # and the manifest carry it: "where this crossing may reach" is not
            # readable from the peer address alone if the transport may be
            # redirected off it.
            "redirect": remote.redirect,
            "inverse": None,
            **({"realm": remote.realm} if remote.realm else {}),
            **({"transport": remote.transport} if remote.transport else {}),
            # item 439 T1: the row projects the four-op A2A Task lifecycle
            # (`_start`/`_poll`/`_reply`/`_cancel`) rather than one terminal
            # crossing. On the row table so `revl audit` sees the shape.
            **({"longRunning": True} if remote.long_running else {}),
        },
    )


def _resolve_hosts(decl: CompositionDecl, doc: str, origin: str, root: str,
                   uses: list[str], rows: list["Row"]) -> dict:
    """item 457 S3: append the rows whose provider is the HOST runtime's own
    ambient service, and return the in-memory `<relative path> -> revl source`
    map they compiled from — the exact shape `_resolve_remotes` returns, because
    a `host` row is the sibling of a `remote` row (design note 530 Decision A).

    Resolved after the file rows for the same reason `_resolve_remotes` is: the
    service declaration a host row hosts is looked up in what the file rows and
    the `use` list already name; a host row introduces no source of its own.
    """
    sources: dict[str, str] = {}
    if not decl.hosts:
        return sources
    catalog = _service_catalog([*uses, *(r.source for r in rows)], root)
    for host in decl.hosts:
        rows.append(_resolve_host(host, catalog, decl, doc, origin, root,
                                  sources))
    return sources


def _synth_host_path(origin: str, label: str) -> str:
    """The provenance path a synthesized HOST provider is recorded under, the
    host counterpart of `_synth_path`. No file is written; the key is derived
    from the origin and the label alone so two machines resolving the same
    composition produce byte-identical rows (426 exit test 18)."""
    scope = "_project" if origin == PROJECT_ORIGIN else origin
    return f".revl/synthesized/{scope}/{label}.host.rvl"


def _resolve_host(host, catalog: dict, decl: CompositionDecl, doc: str,
                  origin: str, root: str, sources: dict) -> "Row":
    """Resolve one `host` row: look the service up, synthesize its host-shim
    provider, and return an ORDINARY row — everything downstream treats it like
    a file row, which is design note 530 Decision A holding at the level of this
    module's data structures and not just the prose (as `_resolve_remote` does
    for a remote row)."""
    if host.service not in catalog:
        known = ", ".join(f"`{n}`" for n in sorted(catalog)) or "<none>"
        raise RevlError(
            doc, host.line,
            f"host row `@{host.label}` hosts service `{host.service}`, which "
            f"composition {decl.name} does not declare",
            hint=f"services in scope: {known}. A host row has no component "
                 "header, so the service declaration IS its contract; add a "
                 "`use` for the file declaring it")
    service, service_source = catalog[host.service]

    shim = HOST_SHIMS.get(host.service)
    component, text = synthesize_provider(service, "host", {
        "label": host.label, "key": host.key, "realm": host.realm,
        "doc": doc, "line": host.line,
    })
    rel = _synth_host_path(origin, host.label)
    sources[rel] = text
    return Row(
        label=host.label,
        origin=origin,
        source=rel,
        component=component,
        claims=[(host.key, host.realm)],
        extra_claims=[],
        # Like a synthesized remote provider, a host provider requires nothing:
        # it holds one extern per method and no coeffect. A row that required
        # something would have to name a provider for it, and there is no source
        # in which to write one.
        requires=[],
        config={},
        granted=None,
        line=host.line,
        host={
            "service": host.service,
            "serviceSource": service_source,
            # The shipped shim this host provider is reached through, so the
            # audit surface and the manifest carry "where this ambient reach
            # goes": the reviewed `@ts ref` module and the Cordis package it
            # wraps, not an opaque `globalThis`.
            "shim": shim["module"],
            "package": shim["package"],
            **({"realm": host.realm} if host.realm else {}),
        },
    )


def _seam_inner_key(key: str) -> str:
    """The DISTINCT inner key a seam's forwarder requires the wrapped provider
    under (item 424 B2).

    Same-key interposition is not expressible today — `isolate` binds ONE realm
    per key (`lower.py`), so a component cannot require `db` from an inner realm
    and provide `db` in the parent realm, and the only same-key shape the
    language admits routes through `realms(...)`, which is `run.py:747`'s hole
    (compiles, admits, never runs). So the forwarder requires the wrapped
    provider under THIS key and provides the outer key. The wrapped provider is
    placed under this key in its own source — §2.2's measured cost, unchanged —
    which is why a seam is not yet source-transparent for the wrapped provider.
    """
    return f"{key}__seamed"


def _synth_seam_path(origin: str, label: str) -> str:
    """The provenance path a synthesized SEAM forwarder is recorded under,
    the seam counterpart of `_synth_path`. No file is written."""
    scope = "_project" if origin == PROJECT_ORIGIN else origin
    return f".revl/synthesized/{scope}/{label}.seam.rvl"


def _edge_provider(rows: list["Row"], root: str, key: str,
                   realm: str | None) -> tuple[str | None, "Row | None"]:
    """The file row providing `(key, realm)` and the service it provides, or
    `(None, None)`. Header-only, and synthesized rows (no file on disk) are
    skipped: a seam wraps a placed provider, not another synthesized one."""
    for row in rows:
        source = _at(root, row.source)
        if not os.path.isfile(source):
            continue
        for header in _headers(source):
            if header.name != row.component:
                continue
            if key in header.provides and header.realm_of(key) == realm:
                return header.provides[key][0], row
    return None, None


def _observer_provision(rows: list["Row"], root: str,
                        label: str) -> tuple[str | None, str | None]:
    """The `(key, service)` the observer row named by `@label` provides. The
    observer row must provide EXACTLY ONE key — a seam names one observer and
    the forwarder calls one method on it."""
    for row in rows:
        if row.label != label:
            continue
        source = _at(root, row.source)
        if not os.path.isfile(source):
            return None, None
        for header in _headers(source):
            if header.name != row.component:
                continue
            if len(header.provides) != 1:
                return None, None
            (key, (svc, _line)), = header.provides.items()
            return key, svc
    return None, None


def _seam_reach_ceiling(service) -> frozenset | None:
    """The capabilities the wrapped SERVICE already declares across its methods —
    the emission bound a seam's `through` reach must stay within under §2.4's
    fallback.

    `None` means UNBOUNDED: some method is a bare `emission` ("any capability",
    `capabilities is None`), so nothing in `through` can exceed it and the subset
    check is vacuous. A plain `fn` method contributes nothing (its forwarder
    emits nothing there to bound, and G4 refuses a seam over a pure method
    anyway), and a method declaring `emission[caps]` contributes those caps.
    """
    ceiling: set[str] = set()
    for method in service.methods.values():
        if not method.emission:
            continue
        if method.capabilities is None:
            return None  # bare `emission` == any capability, no ceiling
        ceiling.update(method.capabilities)
    return frozenset(ceiling)


def _check_seam_through(service, seam, doc: str) -> None:
    """§2.4's FALLBACK for D-424b.5 — the no-rule-change half, and the half that
    IS buildable today. A seam's declared `through` reach must be a SUBSET of the
    wrapped service's own declared emission bound.

    G4 still checks the synthesized forwarder against the service declaration
    exactly as it checks any provider (no rule change, so a seam still compiles
    only where the service's bound already covers the crossing, §2.4). This adds
    only that the operator's declared `through` may not claim a reach the service
    never granted, so `through` names an ENFORCED reach rather than a decorative
    one — 424(b)'s exit is an interception surface whose reach is DECLARED and
    admitted, and this is the admission.

    The WIDENING variant — checking the forwarder against `through` INSTEAD of
    the service, letting the composition MINT a bound the service did not declare
    — is the rule change §2.4 reserves for the architect, weakens transitive
    purity of a plain `fn` across the seamed edge, and needs 426 S5's `seam:`
    token to keep the panel from printing `clean` across the insertion. It is
    not made here.
    """
    if not seam.through:
        return
    ceiling = _seam_reach_ceiling(service)
    if ceiling is None:
        return  # a bare `emission` method grants any capability
    for cap in seam.through:
        if cap not in ceiling:
            declared = ", ".join(f"`{c}`" for c in sorted(ceiling)) or "<none>"
            raise RevlError(
                doc, seam.line,
                f"seam row `@{seam.label}` declares `through {cap}`, a reach the "
                f"wrapped service `{service.name}` does not grant (it declares "
                f"{declared})",
                hint="§2.4's fallback bounds a seam's `through` reach by the "
                     "wrapped service's own `emission[...]` declaration: "
                     "`through` may name only a capability the service already "
                     "declares. Reaching a capability the service did NOT declare "
                     "is the D-424b.5 WIDENING, reserved for the architect and "
                     "dependent on 426 S5's `seam:` token (424 D-424b.5, §2.4)")


def _resolve_seams(decl: CompositionDecl, doc: str, origin: str, root: str,
                   uses: list[str], rows: list["Row"]) -> dict:
    """item 424 B2: append the rows whose provider is a SYNTHESIZED FORWARDER,
    and return the in-memory `<relative path> -> revl source` map they compiled
    from.

    Resolved after the file rows AND the remote rows, because a seam wraps an
    edge another row provides: the wrapped provider and the observer are looked
    up in what is already placed. The catalog is built from FILE sources only —
    a synthesized provider is not on disk to re-parse.
    """
    sources: dict[str, str] = {}
    if not decl.seams:
        return sources
    file_paths = [*uses, *(r.source for r in rows
                           if os.path.isfile(_at(root, r.source)))]
    catalog = _service_catalog(file_paths, root)
    for seam in decl.seams:
        rows.append(_resolve_seam(seam, catalog, rows, decl, doc, origin, root,
                                  sources))
    return sources


def _resolve_seam(seam, catalog: dict, rows: list["Row"], decl: CompositionDecl,
                  doc: str, origin: str, root: str, sources: dict) -> "Row":
    """Resolve one `seam` row: find the wrapped provider and the observer,
    synthesize the forwarder, and return an ordinary `Row`.

    Like `_resolve_remote`, it returns an ORDINARY row: everything downstream
    treats the seam exactly like a file row, which is D-424b.2 holding at the
    level of this module's data structures — the composition places the seam and
    the seam never registers itself.
    """
    inner_key = _seam_inner_key(seam.key)
    wrapped_service, _row = _edge_provider(rows, root, inner_key, seam.realm)
    if wrapped_service is None:
        raise RevlError(
            doc, seam.line,
            f"seam row `@{seam.label}` wraps `{claim_str((seam.key, seam.realm))}`,"
            f" but no row provides the inner key `{inner_key}`",
            hint=f"a seam is a DISTINCT-KEY forwarder: it provides `{seam.key}` "
                 f"and requires the wrapped provider under `{inner_key}`, so the "
                 f"wrapped provider is placed under `{inner_key}` in its own "
                 "source (§2.2's cost; same-key interposition is run.py:747's "
                 "hole and is not expressible). Add the row that provides "
                 f"`{inner_key}`")

    obs_key, obs_service = _observer_provision(rows, root, seam.observer)
    if obs_key is None:
        raise RevlError(
            doc, seam.line,
            f"seam row `@{seam.label}` observes `with @{seam.observer}`, which is "
            "not a row that provides exactly one service",
            hint="`with @observer` names a row in this composition that provides "
                 "the observer service; that row must provide exactly one key, "
                 "the observer surface the forwarder calls (424 D-424b.3)")

    method = OBSERVER_METHOD[seam.kind]
    if obs_service not in catalog:
        raise RevlError(
            doc, seam.line,
            f"seam row `@{seam.label}`: observer service `{obs_service}` is not "
            "declared in this composition",
            hint="add a `use` for the file declaring the observer service")
    obs_decl = catalog[obs_service][0]
    if method not in obs_decl.methods:
        raise RevlError(
            doc, seam.line,
            f"seam row `@{seam.label}` is `{seam.kind}`, so its observer service "
            f"`{obs_service}` must declare `fn {method}(...)`, and it does not",
            hint=f"an `{seam.kind}` seam calls `{method}` on the observer: "
                 "`observe` calls `saw`, `decide` calls `allow` (424 D-424b.4)")

    if wrapped_service not in catalog:
        raise RevlError(
            doc, seam.line,
            f"seam row `@{seam.label}`: wrapped service `{wrapped_service}` is "
            "not declared in this composition",
            hint="add a `use` for the file declaring the wrapped service")
    wrapped_decl = catalog[wrapped_service][0]
    # §2.4's fallback for D-424b.5: the declared `through` reach must stay within
    # the wrapped service's own emission bound. Enforced here at resolution,
    # before synthesis, so the refusal names the seam row and the capability.
    _check_seam_through(wrapped_decl, seam, doc)

    component, text = synthesize_provider(wrapped_decl, "seam", {
        "label": seam.label, "key": seam.key, "realm": seam.realm,
        "inner_key": inner_key, "observer_key": obs_key,
        "observer_service": obs_service, "kind": seam.kind,
        "through": tuple(seam.through),
        "doc": doc, "line": seam.line,
    })
    rel = _synth_seam_path(origin, seam.label)
    sources[rel] = text
    return Row(
        label=seam.label,
        origin=origin,
        source=rel,
        component=component,
        claims=[(seam.key, seam.realm)],
        extra_claims=[],
        requires=sorted([inner_key, obs_key]),
        config={},
        granted=None,
        line=seam.line,
        seam={
            "edge": claim_str((seam.key, seam.realm)),
            "kind": seam.kind,
            "observer": seam.observer,
            "innerKey": inner_key,
            "service": wrapped_service,
            "observerService": obs_service,
            **({"realm": seam.realm} if seam.realm else {}),
            **({"through": list(seam.through)} if seam.through else {}),
        },
    )


# --------------------------------------------------- item 473: the SLO gate
#
# The composition-level SLO contract (roadmap item 473, issue #825). A `slo`
# block names the service-level objectives the rollout must hold. Two of its
# datums are BACKED by a ceiling the language already declares (item 260,
# `emission[...]`): `p95_latency` by `time`, `max_pending_tasks` by `calls`.
# Those are the datums a rollout can be REFUSED on, because the composition's
# own declaration is the prediction: a provider declaring
# `emission[net(time="2s")]` says a crossing on that route may take up to two
# seconds, so an objective demanding `p95_latency: 250ms` is a rollout the
# composition has already predicted it will breach. The check is therefore
# "target >= every declared ceiling of the backing parameter", and it reads the
# ceiling the same way item 260's own gate does, through `cap_order`.
#
# The SCOPE of "every declared ceiling" is deliberately WIDER than the routes
# this composition crosses. `_slo_ceilings` harvests every `emission[...]`
# ceiling from every file the composition names, including a file it only
# `use`s and never rows, and including a route no row crosses. That is a
# decision, not an oversight: a declared ceiling is a promise about that
# backing parameter, so a composition that carries a provider whose `db` method
# caps `time=30s` carries a 30s crossing whether or not a row crosses `db`
# today. Narrowing the harvest to the crossed set would make this gate ADMIT
# compositions it refuses now, which is the direction a rollout gate must not
# move in. The cost of the wide scope is an over-refusal whose message explains
# itself; the cost of the narrow one is admitting a rollout that violates a
# declared ceiling. And because the comparison is `target >= every ceiling`,
# the BINDING ceiling is the LARGEST one of that kind: that is the value the
# target has to reach, so that is the one the refusal names. A tighter one
# would send the author to a target this same check refuses again.
#
# The remaining datums (`success_rate`, `recovery_time`, `approval_wait`) have
# NO declaration-owned bound in this language version: nothing in the tree
# declares a success rate, a recovery time, or an approval wait (there is no
# `approval_wait` datum anywhere and no generation receipt to tie one to). They
# are admitted as the CONTRACT, carried into the IR verbatim, and NOT
# statically gated, because gating them would mean inventing the quantity
# rather than reading one. The runtime half of item 473 (a live monitor that
# diverts to a fallback provider, pauses the rollout, or e-stops on a measured
# breach) has no sink in this tree and is a declared left-out; see
# docs/design/473-slo-rollout-gate.md.


def _slo_ceilings(rows: list["Row"], uses: list[str], sources: dict,
                  root: str) -> list[tuple[str, str, int, str]]:
    """Every declared `emission[...]` ceiling the composition's own sources
    carry, as `(route token, ceiling parameter, value, source)`.

    The scope is EVERY file the composition names, not just the row sources:
    the `use`d files are read first, then the row sources, and a `use`d file
    whose components no row names still contributes its ceilings, as does a
    route no row crosses. That is deliberate and conservative (see the item 473
    note above); narrowing it would ADMIT compositions this gate refuses today.

    Read out of the parse tree the way `_declares_calls_ceiling` (lower.py)
    reads them: `cap_order.parse_cap` plus `split_ceilings`, so a ceiling
    written `requests=100`/`time="2s"` is the same `calls=100`/`time=2000` here
    as it is at the item 260 gate. A SYNTHESIZED provider is read from the
    in-memory map rather than from disk, because nothing was written there
    (item 424 C2). A source that will not parse is skipped: this is the
    resolution surface and a parse failure is that source's own refusal, raised
    by the compile with its own why-trace, not duplicated here.
    """
    from . import cap_order  # noqa: PLC0415 - lazy, avoids an import cycle
    from .parser import Parser  # noqa: PLC0415 - lazy, avoids a slow import

    out: list[tuple[str, str, int, str]] = []
    for rel in dict.fromkeys([*uses, *(r.source for r in rows)]):
        text = sources.get(rel)
        try:
            program = (Parser(text, rel).parse() if text is not None
                       else parse_file(_at(root, rel)))
        except RevlError:
            continue
        for svc in program.services:
            for method in svc.methods.values():
                for capstr in (method.capabilities or ()):
                    try:
                        cap = cap_order.parse_stored_cap(capstr)
                        _, ceils = cap_order.split_ceilings(cap)
                    except cap_order.CapError:
                        continue
                    for param, value in ceils.items():
                        out.append((cap.token, param, value, rel))
    return out


def _check_slo_bounds(decl: CompositionDecl, doc: str, rows: list["Row"],
                      uses: list[str], sources: dict, root: str) -> dict:
    """Gate the declared SLO contract against the ceilings the composition
    itself declares (item 473, issue #825), returning the contract keyed by its
    unit-bearing IR name.

    INERT unless the document declares a `slo` block, so every composition that
    does not use the feature resolves, folds and emits byte-identically to
    before. The refusal is a G4 like item 260's budget refusal, because it IS
    the same quantity: the declared crossing ceiling against the objective the
    composition promises to hold over it. A datum the language cannot bound is
    not a gate, it is a promise the IR records.

    The refusal names the BINDING ceiling, the largest of that kind the
    composition declares, because that is the value the target has to reach
    (see the scope note above); when the composition declares more than one it
    also says how many were compared and which of them is tightest, so a reader
    is never left to guess why a ceiling in a file it only `use`s counts.
    """
    if not decl.slo:
        return {}
    from .parser import SLO_BACKED_BY  # noqa: PLC0415 - lazy, avoids a cycle

    ceilings = _slo_ceilings(rows, uses, sources, root)
    for datum, target, line in decl.slo:
        param = SLO_BACKED_BY.get(datum)
        if param is None:
            continue
        of_kind = [(route, value, rel) for route, cparam, value, rel in ceilings
                   if cparam == param]
        tripping = [c for c in of_kind if c[1] > target]
        if not tripping:
            continue
        route, value, rel = max(tripping, key=lambda c: c[1])
        hint = (f"`{rel}` declares an emission ceiling of {value} on the "
                f"`{route}` route, so the composition has already "
                "predicted a crossing that breaches this objective: a "
                f"rollout carrying it would be refused on arrival (item "
                f"473). Raise the `{datum}` target to at least {value}, or "
                f"lower the declared `{param}` ceiling")
        if len(of_kind) > 1:
            t_route, t_value, t_rel = min(of_kind, key=lambda c: (c[1], c[0]))
            hint += (
                f". This is the binding one of the {len(of_kind)} `{param}` "
                "ceilings this composition declares, and the gate compares the "
                f"target against every one of them, the other "
                f"{len(of_kind) - 1} included, so the largest is the value the "
                f"target has to reach. The tightest is {t_value} on `{t_route}` "
                f"in `{t_rel}`, and a ceiling on a route no row crosses counts "
                "like a crossed one")
        raise RevlError(
            doc, line,
            f"composition {decl.name} promises `{datum}: {target}` but its "
            f"own `{route}` declaration caps `{param}={value}`",
            hint=hint,
            code="G4", category="slo",
        )
    return {SLO_IR_KEYS[datum]: (value, line)
            for datum, value, line in decl.slo}


def _slo_windows(decl: CompositionDecl) -> dict[str, dict]:
    """The declared window, sample floor and denominator per datum, keyed by
    the unit-bearing IR name (item 473, slice 3). Only the datums that declared
    one appear, and only the qualifiers that datum wrote, so a `slo` block from
    before this slice yields an empty map and an unchanged IR.

    The parser's surface spellings (`over`, `min`, `of`) become the IR's
    unit-bearing ones (`overMs`, `minSamples`, `of`) here, the same rename
    `SLO_IR_KEYS` applies to the datums themselves and for the same reason: an
    unlabelled `300000` cannot be told from 300000 seconds once it leaves the
    file."""
    from .parser import SLO_IR_KEYS  # noqa: PLC0415 - lazy, avoids a cycle

    names = {"over": "overMs", "min": "minSamples", "of": "of"}
    out: dict[str, dict] = {}
    for datum, window in decl.slo_windows.items():
        entry = {names[k]: v for k, v in window.items() if k in names}
        if entry:
            out[SLO_IR_KEYS[datum]] = entry
    return out


def _slo_responses(decl: CompositionDecl) -> dict[str, tuple[str, str | None]]:
    """The declared `on breach` response per datum, keyed by the unit-bearing IR
    name (item 473, observed half). Only the datums that declared one appear, so
    a `slo` block written before this slice yields an empty map and an
    unchanged IR — and a datum that declared none is answered by
    `parser.SLO_DEFAULT_RESPONSE` rather than being recorded here."""
    from .parser import SLO_IR_KEYS  # noqa: PLC0415 - lazy, avoids a cycle

    return {SLO_IR_KEYS[datum]: response
            for datum, response in decl.slo_responses.items()}


def resolve(decl: CompositionDecl, doc_path: str,
            root: str | None = None) -> RowTable:
    """Resolve one composition declaration into its row table.

    Header-only: every row's source is parsed and its component header read, and
    no body is lowered. The one exception is a syntax-only scan that records
    which config fields the body reads, so the authority panel can prove a
    numeric/bool field pure only when nothing reads it (§8.4). Every failure is a
    REFUSAL naming the row (426 §2.4: an address that resolves to nothing is a
    refusal, never a no-op).

    This is the BASE table (level 0). `fold` (S2) starts from it and applies the
    layers the document declares; a document declaring none folds to itself.
    """
    # Provenance and origin are recorded relative to the PROJECT root (the
    # invocation cwd by default), the same rule `parse_file` follows, so an IR
    # document stays machine-independent.
    root = os.path.abspath(root or os.getcwd())
    doc = decl.source or doc_path
    origin = origin_of(doc_path, root)
    base = os.path.dirname(os.path.abspath(doc_path))

    rows = [_resolve_row(row, origin, doc, base, root)[0] for row in decl.rows]
    # item 424 R3: base-composition placement. A `place` names an existing row,
    # so it runs after the rows resolve and refuses if it names nothing.
    if decl.places:
        rows_by_qual = {r.qualified: r for r in rows}
        for spec in decl.places:
            _record_place(spec, rows_by_qual, origin, doc, decl.name, 0, BASE_LAYER)
    # issue #1921: a `grant` reaches a row a stack layer contributed, so it is
    # applied by `fold`, over the folded rows. With a `stack` declared, this
    # table is the PRE-layer base `admit_composition` admits first, and the
    # grant's target is not in it yet. With none, every row here is
    # first-party and a grant could only be a no-op, which refuses.
    if decl.grants and not decl.stack:
        _apply_grants([(spec, origin, doc, 0, BASE_LAYER) for spec in decl.grants],
                      {r.qualified: r for r in rows}, decl.name)
    uses = _resolve_uses(decl, doc, base, root)
    sources = _resolve_remotes(decl, doc, origin, root, uses, rows)
    sources.update(_resolve_hosts(decl, doc, origin, root, uses, rows))
    sources.update(_resolve_seams(decl, doc, origin, root, uses, rows))
    _check_disjoint(rows, decl.name, doc)
    # item 473: the SLO contract is gated HERE, after every source the
    # composition names is known (rows, synthesized remotes/hosts/seams), and
    # before the table is built, so a refused rollout never produces a table.
    slo = _check_slo_bounds(decl, doc, rows, uses, sources, root)
    return RowTable(decl.name, origin, _relative(doc_path, root), rows, uses,
                    sources, slo, _slo_responses(decl),
                    _slo_windows(decl))


# ------------------------------------------------------------------- the fold
#
# 426 S2. Resolution is a PURE FOLD and the gate is never inside it (§3.3), for
# two independent reasons and both are load-bearing:
#
# - CORRECTNESS. Per-operation admission opens a determinism trap: `remove
#   key("logger")` then `add @logger` succeeds while the reverse order refuses
#   on G2 at an intermediate state, so the verdict depends on the order the ops
#   happened to be listed in. Folding first means no intermediate state exists —
#   `_check_disjoint` runs ONCE, over the final table.
# - SOUNDNESS. `_link` still runs G2 and G3 unchanged over the assembled
#   composition. The fold is a pre-check whose only privilege is a better
#   message, so a bug here cannot admit something `_link` would refuse; it can
#   only over-refuse, which is a usability bug and not a soundness one.
#
# Every input is an ordered list in a file. Nothing here depends on filesystem
# iteration order, directory listing order, or wall-clock time.

BASE_LAYER = "<base>"

_LEVEL_NAME = {0: "base", 1: "stack", 2: "site", 3: "invocation"}

# item 424 R3: the backends a `place` may name. Mirrors
# `placement.KNOWN_BACKENDS` (the `[processes]`/`[tiers]` machinery `place`
# subsumes, `placement.py:85`), kept as a local constant so header-only
# resolution does not import the placement runner. An unknown backend is a
# REFUSAL, never a silent default — placement is structure and fails closed.
_KNOWN_BACKENDS = ("py", "node", "ts", "rust", "java", "go")


class _Slot:
    """One row in flight, with the header it resolved against (so a later
    `configure` re-checks its fields) and the layer that introduced it."""

    __slots__ = ("row", "header", "layer", "level")

    def __init__(self, row: Row, header: _Header, layer: str, level: int):
        self.row = row
        self.header = header
        self.layer = layer
        self.level = level


def _layer_error(layer: LayerDecl, line: int, message: str,
                 hint: str | None = None) -> RevlError:
    return RevlError(layer.source or "<layer>", line, message, hint=hint)


def _load_layer(path: str, target: CompositionDecl, doc: str, line: int,
                base: str, root: str) -> tuple[LayerDecl, str, str]:
    """Parse a layer document and check it is one.

    426 §6.1: **a layer document may contain ONLY layer operations.** No
    `component`, no `service`, no `extern`, no top-level `fn`. Without this rule
    a layer is a component-authoring surface, which is exactly the surface §4
    exists to profile, and the profile would then have to run over the layer
    document itself.
    """
    resolved = os.path.join(base, path)
    if not os.path.isfile(resolved):
        raise RevlError(
            doc, line,
            f"composition {target.name} declares the layer `{path}`, which does "
            "not exist",
            hint=f"resolved against `{_relative(base, root)}`. A missing layer is "
                 "a refusal, never a silently skipped one (426 §2.4)")
    # The same MANDATORY PIN as a row (426 §7): a layer the project (or another
    # truc) names under `trucs/<T>/` is reached through that truc's lock pin,
    # and the pin is checked against the vendored bytes, so a vendored truc
    # whose component a layer's rows read cannot change under an old pin.
    vendored = _vendor_truc_of(os.path.abspath(resolved), root)
    if vendored is not None and _vendor_truc_of(base, root) != vendored:
        _require_pin(vendored, root, doc, line)
    program = parse_file(resolved)
    rel = _relative(resolved, root)
    foreign = [
        (kind, len(items))
        for kind, items in (("component", program.components),
                            ("service", program.services),
                            ("extern", program.externs),
                            ("fn", program.fn_decls),
                            ("composition", program.compositions))
        if items
    ]
    if foreign:
        listed = ", ".join(f"{count} `{kind}`" for kind, count in foreign)
        raise RevlError(
            rel, 1,
            f"`{rel}` is declared as a layer of {target.name} but also declares "
            f"{listed}",
            hint="a layer document contains ONLY layer operations (426 §6.1). A "
                 "layer that may author components is a component-authoring "
                 "surface, and the confinement profile would then have to run "
                 "over the layer document itself")
    if len(program.layers) != 1:
        raise RevlError(
            rel, program.layers[1].line if len(program.layers) > 1 else 1,
            f"`{rel}` declares {len(program.layers)} layers",
            hint="one layer per document: the document is the layer's origin "
                 "scope, the same rule a composition follows (426 §1.2)")
    layer = program.layers[0]
    if layer.target != target.name:
        raise RevlError(
            rel, layer.line,
            f"layer `{layer.name}` patches composition `{layer.target}`, but it "
            f"is declared in the stack of `{target.name}`",
            hint="a layer names the composition it patches, and the name is "
                 "checked rather than assumed")
    return layer, rel, origin_of(resolved, root)


def _address_token(address: Address, own_origin: str) -> tuple:
    """The address as a hashable identity, so two spellings of one target group
    together and two layers writing the same address are seen as one."""
    if address.kind == "key":
        return ("key", address.key, address.realm)
    return ("label", address.origin or own_origin, address.label)


def _resolve_address(address: Address, own_origin: str, slots: dict,
                     layer: LayerDecl, name: str) -> str:
    """An address to the qualified label of the row it names.

    **426 §2.4: an address that resolves to nothing is a REFUSAL, never a
    no-op.** This is the sharpest single difference from a patch system where a
    vanished target does nothing and the operator learns at runtime. The refusal
    names the address, the layer that wrote it, and what is there instead.
    """
    if address.kind == "label":
        want = qualified(address.origin or own_origin, address.label)
        if want in slots:
            return want
        near = [q for q in slots if q.endswith(f"::@{address.label}")]
        hint = (f"row `{near[0]}` has that label in another origin — address it "
                "fully qualified" if near else
                "rows in the folded composition: "
                + (", ".join(f"`{q}`" for q in slots) or "<none>"))
        raise _layer_error(
            layer, address.line,
            f"layer `{layer.name}` addresses row `{address.spelling()}`, which "
            f"no row is in composition {name}",
            hint=hint)
    claim = (address.key, address.realm)
    for qual, slot in slots.items():
        if claim in slot.row.claims or claim in slot.row.extra_claims:
            return qual
    served = []
    for qual, slot in slots.items():
        for other in [*slot.row.claims, *slot.row.extra_claims]:
            if other[0] == address.key:
                served.append(f"row `{qual}` claims {claim_str(other)}")
    hint = "; ".join(sorted(served)) if served else (
        "keys claimed in the folded composition: "
        + (", ".join(sorted({claim_str(c) for slot in slots.values()
                             for c in [*slot.row.claims, *slot.row.extra_claims]}))
           or "<none>"))
    raise _layer_error(
        layer, address.line,
        f"layer `{layer.name}` addresses {address.spelling()}, which no row "
        f"claims in composition {name}",
        hint=hint + ". Address the row directly by its label if you mean that "
             "exact row, or repin the source that dropped the key (426 §2.4)")


def _place_ir(spec: PlaceDecl) -> dict:
    """The placement fact recorded on a row (item 424 R3). `backend` is omitted
    when the placement leaves it to the composition's default, so a
    process-only placement stays a one-key dict."""
    out = {"process": spec.process}
    if spec.backend is not None:
        out["backend"] = spec.backend
    return out


def _place_target(address: Address, own_origin: str, rows_by_qual: dict,
                  source: str, name: str, verb: str = "place") -> str:
    """The qualified label a `place` address names, refusing (426 §2.4) if it
    names nothing. Like `_resolve_address` but reports against the placing
    document/layer `source` rather than a `LayerDecl`, so a base-composition
    `place` and a site-layer `place` share one resolver."""
    if address.kind == "label":
        want = qualified(address.origin or own_origin, address.label)
        if want in rows_by_qual:
            return want
        near = [q for q in rows_by_qual if q.endswith(f"::@{address.label}")]
        hint = (f"row `{near[0]}` has that label in another origin — address it "
                "fully qualified" if near else
                "rows in the composition: "
                + (", ".join(f"`{q}`" for q in rows_by_qual) or "<none>"))
        raise RevlError(
            source, address.line,
            f"`{verb} {address.spelling()}` names row `{address.spelling()}`, "
            f"which is no row in composition {name}",
            hint=hint + " (426 §2.4: an address that resolves to nothing is a "
                        "refusal, never a no-op)")
    claim = (address.key, address.realm)
    for qual, row in rows_by_qual.items():
        if claim in row.claims or claim in row.extra_claims:
            return qual
    raise RevlError(
        source, address.line,
        f"`{verb} {address.spelling()}` names a key no row claims in composition "
        f"{name}",
        hint="keys claimed here: "
             + (", ".join(sorted({claim_str(c) for row in rows_by_qual.values()
                                  for c in [*row.claims, *row.extra_claims]}))
                or "<none>")
             + " (426 §2.4: address a row that exists)")


def _record_place(spec: PlaceDecl, rows_by_qual: dict, own_origin: str,
                  source: str, name: str, level: int, layer_name: str) -> None:
    """Resolve one `place`'s address and record its fact on the target row.

    A later placement of the same row OVERWRITES an earlier one, which is how the
    site layer (level 2) has the operator's final say over the base (level 0).
    An unknown backend is refused here, naming the value (item 424 R3).
    """
    if spec.backend is not None and spec.backend not in _KNOWN_BACKENDS:
        raise RevlError(
            source, spec.line,
            f"`place {spec.address.spelling()}` names backend "
            f"`{spec.backend}`, which is not a known backend",
            hint="known backends: " + ", ".join(_KNOWN_BACKENDS)
                 + ". Placement is structure and fails closed, so an unknown "
                   "backend is a refusal rather than a silent default")
    qual = _place_target(spec.address, own_origin, rows_by_qual, source, name)
    row = rows_by_qual[qual]
    row.place = _place_ir(spec)
    if level:
        row.provenance.append((level, layer_name, "place"))


def _apply_grants(grants: list[tuple[GrantDecl, str, str, int, str]],
                  rows_by_qual: dict, name: str) -> None:
    """Issue #1921: set each `grant`'s keys on the row it names, then check the
    424 R2 subset rule once over the final grants.

    `grants` is `(spec, own origin, source document, level, layer name)` in
    application order: the base composition's (level 0) before the site
    layer's (level 2). A later level's grant of a row REPLACES an earlier one,
    so the operator has the final say, as with `place`; two grants of one row
    in the same document refuse. The subset check runs after every grant has
    landed, so a site grant completing a partial base grant is judged as the
    whole it is.

    A grant never changes a row's trust class: it is recorded in provenance as
    op `grant`, which `row_trust` does not read. Its target must be a row a
    stack layer contributed (non-first-party), because that is the only row the
    granted set confines; a grant of a first-party row would be a no-op, and a
    no-op is a refusal here (426 §2.4).
    """
    granted_at: dict[str, tuple[int, str, int]] = {}
    for spec, own_origin, source, level, layer_name in grants:
        qual = _place_target(spec.address, own_origin, rows_by_qual, source,
                             name, verb="grant")
        row = rows_by_qual[qual]
        prior = granted_at.get(qual)
        if prior is not None and prior[0] == level:
            raise RevlError(
                source, spec.line,
                f"`grant {spec.address.spelling()}` grants row `{qual}` a "
                f"second time in `{layer_name}` (first on line {prior[2]})",
                hint="one grant per row per document: write every key the row "
                     "may reach in one `grant ... with { ... }`")
        if row_trust(row) != "non-first-party":
            raise RevlError(
                source, spec.line,
                f"`grant {spec.address.spelling()}` names row `{qual}`, which "
                "is first-party and admits unconfined",
                hint="a grant is the reach of a CONFINED row, one a stack layer "
                     "contributed (426 §4.1), so granting a first-party row "
                     "would do nothing. A first-party row's `granted { ... }` "
                     "clause, if any, belongs on the row itself")
        granted_at[qual] = (level, source, spec.line)
        row.granted = _dedupe([key for key, _ in spec.keys])
        row.provenance.append((level, layer_name, "grant"))
    for qual, (_level, source, line) in granted_at.items():
        row = rows_by_qual[qual]
        _require_granted(qual, row.requires, row.granted, source, line,
                         "its grant")


def _refuse_peers(sides: list[tuple[LayerDecl, int]], what: str, subject: str,
                  remedy: str, extra: str = "") -> RevlError:
    """A peer conflict. **Neither layer is preferred** (426 decision 4): the
    conflict refuses and only the operator's site layer resolves it.

    Both the message and its position are derived from the layer names SORTED,
    never from the order the stack listed them, so permuting the stack changes
    nothing at all — not the verdict, not the text, and not the file and line it
    is reported at (426 exit test 6).
    """
    ordered = sorted(sides, key=lambda side: side[0].name)
    (at, line), other = ordered[0], ordered[1]
    return RevlError(
        at.source or "<layer>", line,
        f"layer conflict on {subject}: stack layers `{at.name}` and "
        f"`{other[0].name}` both {what}",
        hint=f"neither layer is preferred (426 §3.4){extra}. Only the operator's "
             f"site layer decides, and it decides by naming what it means:\n"
             f"  {remedy}\n"
             "(this is G2, provision disjointness, seen at the layer level)")


def fold(decl: CompositionDecl, doc_path: str, root: str | None = None,
         overlay: dict | None = None) -> RowTable:
    """The base row table with its declared layers folded in (426 §3.3).

    1. Start from the base row table.
    2. Apply level 1 stack layers. Peer conflicts refuse, so the result is
       independent of the order in which stack layers are listed.
    3. Apply the site layer, which may resolve a level-1 refusal by naming both
       sides.
    4. Apply the invocation overlay, values only, never structure.
    5. Record, per row, the ordered provenance.

    Header-only throughout: `--admit` is still what compiles anything.
    """
    root = os.path.abspath(root or os.getcwd())
    doc = decl.source or doc_path
    origin = origin_of(doc_path, root)
    base = os.path.dirname(os.path.abspath(doc_path))

    slots: dict[str, _Slot] = {}
    for rowdecl in decl.rows:
        row, header = _resolve_row(rowdecl, origin, doc, base, root)
        row.provenance = [(0, BASE_LAYER, "row")]
        slots[row.qualified] = _Slot(row, header, BASE_LAYER, 0)

    stack: list[tuple[LayerDecl, str, str]] = [
        _load_layer(path, decl, doc, line, base, root) for path, line in decl.stack]
    site = _load_layer(decl.site[0], decl, doc, decl.site[1], base, root) \
        if decl.site is not None else None

    # The site layer's `resolve` directives are read BEFORE the peer rules run,
    # because resolving a peer conflict is precisely what they are for: a
    # conflict the operator has already decided must not refuse (426 §3.4).
    resolutions: dict[tuple, tuple[str, str, LayerDecl, int]] = {}
    if site is not None:
        site_layer, _, site_origin = site
        for op in site_layer.ops:
            if op.op != "resolve":
                continue
            token = _address_token(op.address, site_origin)
            winner = qualified(op.winner.origin or site_origin, op.winner.label)
            loser = qualified(op.loser.origin or site_origin, op.loser.label)
            if winner == loser:
                raise _layer_error(
                    site_layer, op.line,
                    f"`resolve {op.address.spelling()}` names `{winner}` on both "
                    "sides",
                    hint="a resolution names two DIFFERENT rows; naming one twice "
                         "decides nothing")
            resolutions[token] = (winner, loser, site_layer, op.line)

    _apply_stack(stack, slots, decl, doc, resolutions, root)
    if site is not None:
        _apply_site(site, slots, decl, doc, root)
    _apply_overlay(overlay or {}, slots, decl, doc)
    # item 424 R3: placement, applied over the folded rows. Base placements
    # (level 0) first, then the site layer's (level 2) — so the operator's site
    # layer has the final say, exactly as a stack layer may not place at all
    # (refused at parse). A `place` addressing a vanished row refuses (426 §2.4).
    rows_by_qual = {q: slot.row for q, slot in slots.items()}
    for spec in decl.places:
        _record_place(spec, rows_by_qual, origin, doc, decl.name, 0, BASE_LAYER)
    if site is not None:
        site_layer, site_rel, site_origin = site
        for op in site_layer.ops:
            if op.op == "place":
                _record_place(op.place, rows_by_qual, site_origin,
                              site_layer.source or site_rel, decl.name,
                              2, site_layer.name)
    # issue #1921: grants, applied over the folded rows exactly as placement
    # is: base (level 0) first, then the site layer's (level 2). A stack layer
    # may not grant at all (refused at parse).
    grants = [(spec, origin, doc, 0, BASE_LAYER) for spec in decl.grants]
    if site is not None:
        site_layer, site_rel, site_origin = site
        grants += [(op.grant, site_origin, site_layer.source or site_rel, 2,
                    site_layer.name)
                   for op in site_layer.ops if op.op == "grant"]
    if grants:
        _apply_grants(grants, rows_by_qual, decl.name)
    rows = [slot.row for slot in slots.values()]

    uses = _resolve_uses(decl, doc, base, root)
    # item 424 C2: a `remote` row is an ordinary row, so it is resolved here
    # too — a composition that declares a layer must not silently lose it.
    # Layers reach rows by address and no op addresses a synthesized row, so
    # the remotes join AFTER the fold and before the one disjointness check.
    sources = _resolve_remotes(decl, doc, origin, root, uses, rows)
    # item 457 S3: a `host` row is an ordinary row like a `remote` one, so it
    # joins here too — no layer op addresses a synthesized row.
    sources.update(_resolve_hosts(decl, doc, origin, root, uses, rows))

    _check_disjoint(rows, decl.name, doc)
    # item 473: the same gate `resolve` runs, over the FOLDED rows, so a layer
    # that adds a wider ceiling is gated against the base document's contract
    # and a layer cannot widen its way out of it.
    slo = _check_slo_bounds(decl, doc, rows, uses, sources, root)
    return RowTable(decl.name, origin, _relative(doc_path, root), rows, uses,
                    sources, slo, _slo_responses(decl),
                    _slo_windows(decl))


def _reject_granted(layer: LayerDecl, rowdecl: RowDecl) -> None:
    """424 R2's third rule, the one 426 S1 could not build because it needs
    layers: `granted` is writable in the base composition and the site layer,
    **never in a stack layer**. No layer may raise its own authority."""
    if layer.site or rowdecl.granted is None:
        return
    raise _layer_error(
        layer, rowdecl.line,
        f"stack layer `{layer.name}` writes a `granted` clause on row "
        f"`@{rowdecl.label}`",
        hint="`granted` is the reach allowlist a CONFINED row may compose "
             "against, so a stack layer granting itself keys is a layer raising "
             "its own authority. It is writable in the base composition and in "
             "the site layer only (424 R2, 426 §9.3 Part 2)")


def _apply_stack(stack, slots, decl, doc, resolutions, root) -> None:
    """Level 1, in the one order that makes the fold order-free.

    Every operation in every stack layer is collected and grouped by its TARGET
    before anything is applied, so permuting the stack cannot change which group
    an operation lands in and therefore cannot change the verdict (§3.3, exit
    test 6).

    WITHDRAWALS ARE APPLIED BEFORE ADMISSIONS, which is what makes
    `remove key("logger")` + `add @logger` and the reverse produce the same
    answer (exit test 8). Admitting per operation is the determinism trap §3.3
    exists to kill; admitting the whole delta at once means the intermediate
    state where both rows claim `logger` never exists.
    """
    if not stack:
        return

    # (1) every addition, resolved. A row's header is read here; nothing
    #     cross-row is decided yet.
    added: dict[str, tuple[LayerDecl, RowDecl, Row, _Header]] = {}
    for layer, rel, layer_origin in stack:
        base_dir = os.path.dirname(os.path.join(root, rel))
        for op in layer.ops:
            if op.op in ("add", "replace"):
                _reject_granted(layer, op.row)
            if op.op != "add":
                continue
            row, header = _resolve_row(op.row, layer_origin, rel, base_dir, root)
            if row.qualified in slots:
                raise _layer_error(
                    layer, op.row.line,
                    f"layer `{layer.name}` adds row `{row.qualified}`, which "
                    f"composition {decl.name} already declares",
                    hint="`add` introduces a row; to change the one that is "
                         "there, address it with `replace` or `configure`")
            other = added.get(row.qualified)
            if other is not None:
                raise _refuse_peers(
                    [(other[0], other[1].line), (layer, op.row.line)],
                    "add it", f"row `{row.qualified}`",
                    f"replace {row.qualified} with the row you want")
            added[row.qualified] = (layer, op.row, row, header)

    # (2) the address universe: the base table PLUS every stack addition. A
    #     layer may address a row a peer added, and the answer does not depend
    #     on which layer was listed first.
    universe = dict(slots)
    for qual, (layer, _decl, row, header) in added.items():
        universe[qual] = _Slot(row, header, layer.name, 1)

    # (3) every other operation, grouped by target, then the §3.4 table.
    groups: dict[str, list] = {}
    for layer, rel, layer_origin in stack:
        _check_touches(layer, layer_origin, universe, decl, doc)
        for op in layer.ops:
            if op.op == "add":
                continue
            target = _resolve_address(op.address, layer_origin, universe, layer,
                                      decl.name)
            groups.setdefault(target, []).append((layer, layer_origin, op, rel))
    for target, ops in groups.items():
        _peer_rules(target, ops)

    # (4) withdrawals first, so an addition never has to see the row it
    #     supersedes.
    for target, ops in groups.items():
        if any(op.op == "remove" for _l, _o, op, _r in ops):
            slots.pop(target, None)
            added.pop(target, None)

    # (5) admissions, checked against the POST-withdrawal table.
    _apply_adds(added, slots, decl, resolutions)

    # (6) the patches.
    for target, ops in groups.items():
        for layer, layer_origin, op, rel in ops:
            if op.op == "remove":
                continue
            _apply_op(target, layer, layer_origin, op, rel, slots, decl,
                      doc, 1, root)


def _apply_adds(added, slots, decl, resolutions) -> None:
    """A stack addition enters the table only if its claims do not intersect a
    row already there or a peer's addition. That intersection is the one
    conflict the operator can pre-decide, with `resolve <address> to <winner>
    over <loser>` in the site layer (426 §3.4)."""
    dropped: set[str] = set()
    for winner, loser, _site, _line in resolutions.values():
        if loser in added and (winner in added or winner in slots):
            dropped.add(loser)
            if winner in added:
                added[winner][2].provenance = [
                    (1, added[winner][0].name, "add"), (2, _site.name, "resolve")]
        elif loser in slots and winner in added:
            slots.pop(loser)
            added[winner][2].provenance = [
                (1, added[winner][0].name, "add"), (2, _site.name, "resolve")]

    for qual, (layer, rowdecl, row, header) in added.items():
        if qual in dropped:
            continue                       # the operator decided against it
        for claim in [*row.claims, *row.extra_claims]:
            for other_qual, (other_layer, other_decl, other_row, _h) in added.items():
                if other_qual in (qual, *dropped):
                    continue
                if claim in other_row.claims or claim in other_row.extra_claims:
                    raise _refuse_peers(
                        [(other_layer, other_decl.line), (layer, rowdecl.line)],
                        f"add a row claiming {claim_str(claim)}",
                        claim_str(claim),
                        f"resolve {claim_str(claim)} to {other_qual} over {qual}",
                        extra=" — precedence never chooses a provider "
                              "(decision 4)")
            for slot in slots.values():
                if claim in slot.row.claims or claim in slot.row.extra_claims:
                    raise _layer_error(
                        layer, rowdecl.line,
                        f"layer `{layer.name}` adds row `{qual}`, whose "
                        f"{claim_str(claim)} row `{slot.row.qualified}` already "
                        f"claims in composition {decl.name}",
                        hint="a layer that means to take a claim over writes "
                             "`replace`, which is claim-preserving and loud in "
                             "the diff, or `remove` plus `add`, which the fold "
                             "applies as one delta (426 §3.2)")
        if not row.provenance:
            row.provenance = [(1, layer.name, "add")]
        slots[qual] = _Slot(row, header, layer.name, 1)


def _peer_rules(target: str, ops) -> None:
    """426 §3.4, the whole table.

    | two stack layers `replace` the same row            | REFUSED   |
    | two `configure` the same row and field, differently| REFUSED   |
    | two `configure` the same row, disjoint fields      | merged    |
    | two `remove` the same row                          | idempotent|
    | one `remove`s, another `replace`s or `configure`s  | REFUSED   |
    """
    replaces = [(layer, op) for layer, _o, op, _r in ops if op.op == "replace"]
    removes = [(layer, op) for layer, _o, op, _r in ops if op.op == "remove"]
    configures = [(layer, op) for layer, _o, op, _r in ops if op.op == "configure"]
    label = f"row `{target}`"

    if len(replaces) > 1:
        raise _refuse_peers(
            [(layer, op.line) for layer, op in replaces[:2]], "replace it",
            label, f"replace {target} with the row you want")
    if removes and (replaces or configures):
        other = (replaces or configures)[0]
        raise _refuse_peers(
            [(removes[0][0], removes[0][1].line), (other[0], other[1].line)],
            f"withdraw and {other[1].op} it", label,
            f"remove {target}, or {other[1].op} it — the site layer wins over "
            "any stack layer",
            extra=" — a withdrawal and a patch of the same row are not "
                  "reconcilable at any order")
    fields: dict[str, tuple[LayerDecl, int, object]] = {}
    for layer, op in configures:
        for name, value, _line in op.config:
            prior = fields.get(name)
            if prior is not None and prior[2] != value:
                raise _refuse_peers(
                    [(prior[0], prior[1]), (layer, op.line)],
                    f"set config field `{name}` of {label}, to "
                    f"{prior[2]!r} and {value!r}", label,
                    f"configure {target} with {{ {name}: ... }}")
            fields[name] = (layer, op.line, value)


def _apply_op(target, layer, layer_origin, op, rel, slots, decl, doc,
              level, root) -> None:
    slot = slots.get(target)
    if slot is None:
        return                                   # already withdrawn, idempotent
    if op.op == "remove":
        slots.pop(target)
        return
    if op.op == "resolve":
        return                                   # handled before the peer rules
    if op.op == "replace":
        base_dir = os.path.dirname(os.path.join(root, rel))
        row, header = _resolve_row(op.row, slot.row.origin, rel, base_dir, root)
        # 426 §3.2: **`replace` is claim-preserving.** A replacement claiming
        # exactly what it replaced can never create or destroy a G2 conflict,
        # which is the second determinism lever. Changing what a row claims is
        # expressible, but only as `remove` plus `add`, which is loud.
        was = {*slot.row.claims, *slot.row.extra_claims}
        now = {*row.claims, *row.extra_claims}
        if was != now:
            lost = ", ".join(sorted(claim_str(c) for c in was - now)) or "nothing"
            gained = ", ".join(sorted(claim_str(c) for c in now - was)) or "nothing"
            raise _layer_error(
                layer, op.row.line,
                f"layer `{layer.name}` replaces row `{target}` with a component "
                f"claiming a different set (drops {lost}, adds {gained})",
                hint="`replace` preserves the claim set, so it can never create "
                     "or destroy a G2 conflict. Changing what a row claims is "
                     "`remove` plus `add`, which is loud in the diff (426 §3.2)")
        # The LABEL is preserved: it is the row's identity and the replacement
        # is a new implementation of the same row, not a new row.
        row.label, row.origin = slot.row.label, slot.row.origin
        row.provenance = [*slot.row.provenance, (level, layer.name, "replace")]
        # 426 §8.3/§8.6: the composition-level `reach` bound and the `open` set
        # belong to the base composition; a stack-layer `replace` cannot drop
        # or widen them (that would be raising its own authority). Both are
        # inherited and clamped — a replacement may narrow (a tighter reach
        # bound, a smaller open set) but a widening one is REFUSED: a wider
        # reach lets a config value escape, a wider open set lets a later stack
        # layer configure a field the base kept closed. The reach bound is then
        # re-checked against the replacement's config below.
        row.reach = _merge_replacement_reach(
            slot.row.reach, row.reach, layer, op.row.line, target)
        row.open = _merge_replacement_open(
            slot.row.open, row.open, layer, op.row.line, target)
        _check_reach_bounds(row.label, row.config, row.reach,
                            layer.source or doc, op.row.line,
                            f"by layer `{layer.name}`")
        slots[target] = _Slot(row, header, layer.name, level)
        return
    if op.op == "configure":
        _configure(target, layer, op, slot, decl, doc, level)


def _configure(target, layer, op, slot, decl, doc, level) -> None:
    """`configure @id with { field: value }` merges fields into a row's config.

    426 §3.2's two rules, both kept:

    - `configure` against a NON-CONFIG row is a refusal, not a best-effort
      patch. A patch system that happily writes a key nothing reads is how a
      layered composition breaks silently.
    - a value that does not fit the declared return type **does not admit**, and
      the refusal names the field and the declared type. This is the most common
      way a layered composition breaks in practice, turned into a refusal before
      anything runs (exit test 9).

    §3.2 frames this as desugaring to a `replace` with a SYNTHESIZED config
    component, on the premise that revl has no config fields. That premise is
    stale: `config { field: Type = default }` is a declared part of a component
    header and S1 already checks a row's `config` block against it. So
    `configure` merges into that block and re-runs the same check, which is the
    same guarantee with no synthesis machinery. Synthesis remains the answer for
    configuration that is a SERVICE (a component whose provide-methods are
    constants), which is a different shape and not what an address names.
    """
    if not slot.header.config:
        raise _layer_error(
            layer, op.line,
            f"layer `{layer.name}` configures row `{target}`, whose component "
            f"`{slot.row.component}` declares no config",
            hint="`configure` against a non-config row is a refusal, never a "
                 "best-effort patch: the fields would be written and nothing "
                 "would read them (426 §3.2)")
    # 426 §8.6: a STACK layer (level 1) may configure only a row it also
    # add/replaces, or a field the base composition declared `open`. The SITE
    # layer (level 2) and the invocation overlay (level 3) configure anything —
    # the operator is not attacking themselves. An unrestricted `configure` on
    # a row a stack layer does not own is an authority with no declared reach,
    # the shape 424(b) refuses for interception.
    if level == 1:
        owns = any(lname == layer.name and o in ("add", "replace")
                   for _lvl, lname, o in slot.row.provenance)
        if not owns:
            allowed = slot.row.open or set()
            for name, _value, _line in op.config:
                # A field the component does not declare is a typo, not an
                # authority question — let `_check_config` give the clearer
                # "unknown config field" refusal below.
                if name not in slot.header.config:
                    continue
                if name not in allowed:
                    listed = ", ".join(f"`{f}`" for f in sorted(allowed)) or "<none>"
                    raise _layer_error(
                        layer, op.line,
                        f"stack layer `{layer.name}` configures `{name}` on row "
                        f"`{target}`, which it does not own and the base "
                        f"composition did not declare `open`",
                        hint=f"fields `open` on `{target}`: {listed}. A stack "
                             "layer configures only a row it add/replaces or a "
                             "field the base opened; the operator's SITE layer "
                             "configures anything (426 §8.6)")
    merged = RowDecl(
        label=slot.row.label, path="", claims=[], line=op.line,
        component=slot.row.component,
        config=[(name, value, op.line)
                for name, value in {**slot.row.config,
                                    **{n: v for n, v, _ in op.config}}.items()],
    )
    slot.row.config = _check_config(merged, slot.header, layer.source or doc,
                                    slot.row.source)
    # 426 §8.3: a `configure` that moves a bounded field outside its reach is a
    # refusal, re-checked against the folded value here rather than only at base
    # resolution — this is CRITICAL B's redirect (`url -> attacker.example`).
    _check_reach_bounds(slot.row.label, slot.row.config, slot.row.reach,
                        layer.source or doc, op.line, f"by layer `{layer.name}`")
    slot.row.provenance = [*slot.row.provenance, (level, layer.name, "configure")]


def _check_touches(layer: LayerDecl, layer_origin: str, slots, decl,
                   doc) -> None:
    """A layer whose ops address something outside its own `touches` is refused
    (426 §3.4).

    This is a CONVENIENCE made checkable, not a security property: an author who
    wants to touch a row simply lists it. What it buys is that a layer's reach
    can be read off its head without resolving it.
    """
    if layer.touches is None:
        return
    allowed = {_resolve_address(a, layer_origin, slots, layer, decl.name)
               for a in layer.touches}
    for op in layer.ops:
        if op.op == "add":
            reached = qualified(layer_origin, op.row.label)
        elif op.op == "resolve":
            continue
        else:
            reached = _resolve_address(op.address, layer_origin, slots, layer,
                                       decl.name)
        if reached not in allowed:
            listed = ", ".join(f"`{a}`" for a in sorted(allowed)) or "<none>"
            raise _layer_error(
                layer, op.line,
                f"layer `{layer.name}` {op.op}s row `{reached}`, which its own "
                "`touches` clause does not list",
                hint=f"declared touches: {listed}. Add it, or drop the operation "
                     "(426 §3.4)")


def _apply_site(site, slots, decl, doc, root) -> None:
    """Level 2. Exactly one, written by the operator, and it never refuses
    against a stack layer: the operator is not a peer of the layers, the
    operator is the person the refusal is shown to (426 §3.4)."""
    layer, rel, layer_origin = site
    base_dir = os.path.dirname(os.path.join(root, rel))
    for op in layer.ops:
        if op.op != "add":
            continue
        row, header = _resolve_row(op.row, layer_origin, rel, base_dir, root)
        if row.qualified in slots:
            raise _layer_error(
                layer, op.row.line,
                f"site layer `{layer.name}` adds row `{row.qualified}`, which "
                "is already in the composition",
                hint="`add` introduces a row; `replace` changes the one there")
        row.provenance = [(2, layer.name, "add")]
        slots[row.qualified] = _Slot(row, header, layer.name, 2)
    _check_touches(layer, layer_origin, slots, decl, doc)
    for op in layer.ops:
        if op.op == "add":
            continue
        if op.op == "place":
            # item 424 R3: placement is applied separately in `fold`, after the
            # whole fold, so the site layer's placement lands over any base
            # placement. It is not a config-style patch, so it does not flow
            # through `_apply_op`. Its authority (site-only) is enforced at parse.
            continue
        if op.op == "grant":
            # issue #1921: like `place`, applied in `fold` over the folded rows
            # (base grants first, then the site layer's). Site-only at parse.
            continue
        if op.op == "resolve":
            # Already consumed: a `resolve` that decided nothing is still a
            # refusal, because an operator who wrote it believed there was a
            # conflict and there was not.
            target = _resolve_address(op.address, layer_origin, slots, layer,
                                      decl.name)
            winner = qualified(op.winner.origin or layer_origin, op.winner.label)
            if target != winner:
                raise _layer_error(
                    layer, op.line,
                    f"`resolve {op.address.spelling()} to {op.winner.spelling()}` "
                    f"did not decide anything: that address resolves to row "
                    f"`{target}`",
                    hint="a resolution that changes nothing hides the conflict it "
                         "was written for — check the losing row is still in the "
                         "stack (426 §2.4)")
            continue
        target = _resolve_address(op.address, layer_origin, slots, layer,
                                  decl.name)
        if op.op in ("add", "replace"):
            _reject_granted(layer, op.row)
        _apply_op(target, layer, layer_origin, op, rel, slots, decl, doc,
                  2, root)


def _apply_overlay(overlay: dict, slots, decl, doc) -> None:
    """Level 3, the invocation overlay: **values only, never structure**
    (426 §3.1). `--set @db.pool=16` reaches a field of a row that already
    exists; it cannot add, remove or replace one, and it is typed exactly like
    every other config value."""
    for (label, field_name), value in overlay.items():
        if field_name in ("process", "backend"):
            # item 424 R3: placement is STRUCTURE, and the invocation overlay
            # carries VALUES only (426 §3.1). A row's process or backend is a
            # `place` statement in the base composition or the site layer, never
            # a `--set` at invocation — a run choosing where its own row is
            # judged is item 337's admission-theater at the last tier.
            raise RevlError(
                doc, 1,
                f"`--set @{label}.{field_name}` sets a row's {field_name}, which "
                "is STRUCTURE, not a value",
                hint="the invocation overlay carries VALUES only (426 §3.1). A "
                     "row's process/backend is placement, written as a `place` "
                     "statement in the base composition or the site layer, never "
                     "at invocation (424 R3)")
        matches = [q for q in slots if q.endswith(f"::@{label}")] \
            if "::" not in label else [label]
        matches = [q for q in matches if q in slots]
        if len(matches) != 1:
            raise RevlError(
                doc, 1,
                f"`--set @{label}.{field_name}` names row `@{label}`, which "
                + ("is not in the composition" if not matches
                   else f"is ambiguous ({', '.join(matches)})"),
                hint="the invocation overlay carries VALUES only — it reaches a "
                     "field of a row that already exists (426 §3.1)")
        slot = slots[matches[0]]
        merged = RowDecl(label=slot.row.label, path="", claims=[], line=1,
                         component=slot.row.component,
                         config=[(n, v, 1) for n, v in
                                 {**slot.row.config, field_name: value}.items()])
        slot.row.config = _check_config(merged, slot.header, doc, slot.row.source)
        slot.row.provenance = [*slot.row.provenance,
                               (3, "<invocation>", "configure")]


class _IRConfigField:
    """One declared config field read back from a compiled component's IR, in
    the shape `_check_config` reads off a parsed `config` declaration."""

    __slots__ = ("name", "type", "default")

    def __init__(self, field: dict):
        self.name = field["name"]
        self.type = field.get("type")
        self.default = field.get("default")


class _IRHeader:
    """The config half of a component header, built from its IR, so a host
    table is checked by the same `_check_config` a row's values are."""

    __slots__ = ("name", "config")

    def __init__(self, component: dict):
        self.name = component["name"]
        self.config = {f["name"]: _IRConfigField(f)
                       for f in component.get("config") or []}


HOST_LAYER = "<host>"


def configure_rows_from_host(document: dict, config: dict | None,
                             where: str = "<host config>", *,
                             required: bool = True,
                             native: set | tuple = ()) -> dict:
    """The admitted `document` with the host-supplied config table folded into
    its rows, at the invocation overlay's rank (issue #3484, 426 §3.1 level 3).

    A host table for a component a row places is a value change to that row,
    like `--set`: each field is typed against the component's declared config
    by `_check_config`, wins over the row's own value, and is recorded in the
    row's provenance as `(3, "<host>", "configure")`. The rows IR and the
    manifest's copy of it then say what the component runs with. A table for a
    component no row places is typed by the same check (issue #3535), so a
    wrongly typed or undeclared field is refused here too, and otherwise left
    to the runtime as before. When the host table names such a component,
    a required field (no default) it leaves out is refused here as well
    (issue #3596), so it never reaches activation; a component the host
    config does not name keeps the runtime's own check; `required=False` leaves
    that to the caller's own preflight. A swap's successor must therefore still declare
    every field the session's host config sets; to drop one, unload and load
    again with a host config that no longer names it. Returns
    `document` itself when nothing changes, otherwise a copy (the caller's
    document is never mutated)."""
    table = (document or {}).get("rows") or {}
    rows = table.get("rows") or []
    if not config:
        return document
    by_name = {c["name"]: c for c in (document or {}).get("components") or []}
    # issue #4253: a config extern's table arrives through the same host config
    unfit = unfit_config({**(document or {}), "components": []}, config, where,
                         native)
    if unfit is not None:
        raise unfit
    # issue #3535: a table for a component no row places is typed against the
    # component's declared config by the same check, before any runtime starts;
    # issue #3596: a required field that table leaves out is refused too. A
    # component the host config does not name keeps the runtime's own check.
    placed = {row.get("component") for row in rows}
    # the components the runtime starts at load, in `revl run`'s own sense
    # (`run._load_order`): a template is spawned with its config, so the host
    # table is not where its required fields come from
    started = set(((document or {}).get("manifest") or {}).get("loadOrder")
                  or by_name)
    for name, supplied in config.items():
        component = by_name.get(name)
        if component is None or name in placed or not isinstance(supplied, dict):
            continue
        decl = RowDecl(label=name, path="", claims=[], line=1, component=name,
                       config=[(n, v, 1) for n, v in supplied.items()])
        _check_config(decl, _IRHeader(component), where,
                      component.get("source") or "<module>",
                      rowless=True, required=required and name in started,
                      types=(document or {}).get("types"),
                      tagged=name not in native)
    if not rows:
        return document
    changed = False
    out_rows = []
    for row in rows:
        supplied = config.get(row.get("component"))
        component = by_name.get(row.get("component"))
        if not supplied or component is None:
            out_rows.append(row)
            continue
        merged = {**(row.get("config") or {}), **supplied}
        decl = RowDecl(label=row.get("label", "?"), path="", claims=[], line=1,
                       component=row.get("component"),
                       config=[(n, v, 1) for n, v in merged.items()])
        checked = _check_config(decl, _IRHeader(component), where,
                                row.get("source", "?"),
                                types=(document or {}).get("types"),
                                tagged=component["name"] not in native)
        new_row = dict(row)
        new_row["config"] = checked
        new_row["provenance"] = [
            *(row.get("provenance")
              or [{"level": 0, "layer": "<base>", "op": "row"}]),
            {"level": 3, "layer": HOST_LAYER, "op": "configure"}]
        out_rows.append(new_row)
        changed = True
    if not changed:
        return document
    new_table = {**table, "rows": out_rows}
    out = {**document, "rows": new_table}
    if isinstance(document.get("manifest"), dict):
        out["manifest"] = {**document["manifest"], "rows": new_table}
    return out


def check_resulting_rows(document: dict, where: str = "<apply>") -> None:
    """Re-check every row of an ALREADY-ASSEMBLED composition against the
    declared config of the component it places in the SAME document (issue
    #3534).

    At admit time each row is checked against the document's own headers as
    they are built. At apply the planner carries rows forward, so a
    replacement component whose schema dropped or retyped a field would
    otherwise start with the old row value and nothing would re-check it.
    Each row's values are typed by the same `_check_config` a fresh row gets;
    a value that no longer fits refuses naming the row, the field and the
    declared type — before anything is torn down."""
    rows = ((document or {}).get("rows") or {}).get("rows") or []
    by_name = {c["name"]: c for c in (document or {}).get("components") or []}
    for row in rows:
        component = by_name.get(row.get("component"))
        values = row.get("config") or {}
        if component is None or not values:
            continue
        decl = RowDecl(label=row.get("label", "?"), path="", claims=[], line=1,
                       component=row.get("component"),
                       config=[(n, v, 1) for n, v in values.items()])
        _check_config(decl, _IRHeader(component), where, row.get("source", "?"),
                      types=document.get("types"))


def sole_composition(program: Program, path: str) -> CompositionDecl:
    """The one composition a document declares, or a refusal naming what it
    found instead."""
    if not program.compositions:
        raise RevlError(path, 1, f"`{os.path.basename(path)}` declares no composition",
                        hint="a composition document reads `composition Name { row ... }`")
    if len(program.compositions) > 1:
        names = ", ".join(c.name for c in program.compositions)
        raise RevlError(path, program.compositions[1].line,
                        f"`{os.path.basename(path)}` declares {len(program.compositions)} "
                        f"compositions ({names})",
                        hint="one composition per document: the document IS the "
                             "composition's origin scope (426 §1.2)")
    if program.layers:
        raise RevlError(
            path, program.layers[0].line,
            f"`{os.path.basename(path)}` declares composition "
            f"`{program.compositions[0].name}` and also layer "
            f"`{program.layers[0].name}`",
            hint="a layer lives in its own document and is named in the "
                 "composition's `stack` (or `site`) list. A layer beside the "
                 "composition would be silently unapplied, and 426 §2.4 has no "
                 "silent no-ops")
    return program.compositions[0]


def resolve_file(path: str, root: str | None = None,
                 overlay: dict | None = None) -> RowTable:
    """Parse a composition document and resolve its row table, folding in the
    layers it declares.

    A document that declares no `stack` and no `site` folds to itself and
    produces the S1 table byte for byte, which is why this is the one entry
    point rather than two.
    """
    decl = sole_composition(parse_file(path), path)
    if not decl.stack and decl.site is None and not overlay:
        return resolve(decl, path, root)
    return fold(decl, path, root, overlay)


def _carry_rows(document: dict, table: RowTable) -> dict:
    """Carry the resolved row table into the IR and the manifest, so the
    document names the composition object whichever admission path built it."""
    document["rows"] = table.to_ir()
    if isinstance(document.get("manifest"), dict):
        document["manifest"]["rows"] = document["rows"]
    # issue #4253: resolution types a row with no type table, so a `null` for a
    # record or variant field is refused here, where the table is at hand
    check_resulting_rows(document, table.source)
    return document


def row_trust(row: "Row") -> str:
    """The row's TRUST CLASS by the DECLARING DOCUMENT (426 §4.1).

    Trust class is a distribution fact, not something a document chooses: a row
    whose current source was contributed by a STACK layer (level 1) is
    non-first-party whatever its `from` path names; the base composition (level
    0) and the operator's site layer (level 2) are first-party (§4.1). Read off
    the last add/replace/row entry in the fold provenance, which is where the
    source was set.
    """
    level = 0
    for lvl, _layer, op in row.provenance:
        if op in ("row", "add", "replace"):
            level = lvl
    return "non-first-party" if level == 1 else "first-party"


def _trusts(trust_host_code, qualified: str) -> bool:
    """Whether the operator asked to admit `qualified` under `--trust-host-code`
    (426 §8.8). `True` trusts every non-first-party row; a set trusts the named
    rows only. Anything else trusts none."""
    if trust_host_code is True:
        return True
    if isinstance(trust_host_code, (set, frozenset)):
        return qualified in trust_host_code
    return False


def _row_profiles(table: RowTable, root: str,
                  trust_host_code=False) -> dict | None:
    """The per-root admission-profile map `compile_files` takes (426 S4, §9.3
    Part 2), computed from each row's trust class (§4.1).

    A non-first-party row admits under `untrusted_author` — no host code, reach
    bounded to its `granted` set — so 425 F1's declared-`pure` exfiltrating body
    has no reachable spelling on the layer path. A first-party row is unmapped
    and falls back to the caller's single profile (the default trusted author).
    `--trust-host-code` lifts the profile off the named rows: they then admit
    like first-party source, which is the SHAPE change §8.8 describes, and the
    panel forfeits `clean` for having done so.
    """
    # The profile map is per SOURCE FILE, and one file can back several rows
    # (`component <Name>` picks which) or hold components no row names. So the
    # grant is key-precise (issue #1926): each confined row contributes the
    # `(component, key)` pairs its grant names, and a granted service covers a
    # requirement only for those pairs. A sibling component in the same file
    # that requires the same service is refused unless it is granted itself,
    # and two rows of one file each keep their own grant instead of the last
    # one overwriting the first.
    reach: dict[str, tuple[set, set]] = {}
    for row in table.rows:
        if row_trust(row) != "non-first-party":
            continue
        if _trusts(trust_host_code, row.qualified):
            continue
        services, pairs = reach.setdefault(_at(root, row.source),
                                           (set(), set()))
        services.update(_granted_services(row))
        pairs.update(_granted_requires(row))
    profiles = {path: AdmissionProfile.untrusted_author(services, requires=pairs)
                for path, (services, pairs) in reach.items()}
    return profiles or None


def _granted_services(row: Row) -> frozenset[str]:
    """The SERVICE names a confined row's granted KEYS are bound to, which is
    what the untrusted-author allowlist compares (`check_allowlist` tests the
    service a `requires` names). `granted` holds `requires` keys; the fold has
    already refused a row requiring a key outside it, so every granted key the
    row requires maps to its service here (issue #1921)."""
    return frozenset(row.services[key] for key in (row.granted or ())
                     if key in row.services)


def _granted_requires(row: Row) -> frozenset[tuple[str, str]]:
    """The `(component, requires key)` pairs a confined row's grant covers: its
    own component, under each granted key it requires (issue #1926)."""
    return frozenset((row.component, key) for key in (row.granted or ())
                     if key in row.services)


def _admit_full(table: RowTable, root: str, **kwargs) -> dict:
    """Compile every row a table names — whole-composition admission.

    This is the admission path S1 shipped: the file list `compile_files` takes,
    composition-declared rather than hand-listed (the 426 §6 point 3 bootstrap
    shrink). `admit_composition(full=True)` and a layer-free composition both
    reach this.
    """
    from .compiler import compile_files  # noqa: PLC0415 (cycle: compiler -> parser -> here)

    # 426 S4/S5 (§9.3 Part 2, §4.1): the per-root admission-profile map. A
    # caller confining non-first-party rows passes `confine=True`, which builds
    # the map from the row table's trust classes (each stack-layer row under its
    # own `untrusted_author`, honouring `trust_host_code`); an explicit
    # `profiles=` still wins, and the default (neither given) is byte-identical
    # to the single-profile path S1 shipped.
    trust_host_code = kwargs.pop("trust_host_code", False)
    confine = kwargs.pop("confine", False)
    if confine and "profiles" not in kwargs:
        profiles = _row_profiles(table, root, trust_host_code)
        if profiles is not None:
            kwargs["profiles"] = profiles

    # item 424 C2: a synthesized provider is compiled from memory. It is
    # ORDINARY revl source and the ordinary compiler compiles it, so `_link`
    # runs G2, G3 and G4 over it exactly as it does over a file row — which is
    # why nothing in `synthesize.py` is on the trusted path either.
    sources = dict(kwargs.pop("sources", None) or {})
    for rel, text in table.sources.items():
        sources[os.path.join(root, rel)] = text
    document = compile_files([_at(root, p) for p in table.paths()],
                             sources=sources or None, **kwargs)
    return _carry_rows(document, table)


def _resolved_delta(base: RowTable,
                    final: RowTable) -> tuple[list[Row], tuple[str, ...]]:
    """The resolved delta between an already-admitted base and the folded final
    composition (426 §5.1): the rows to (re)compile, and the running-manifest
    components the delta withdraws.

    A final row with no base row of its label is an ADD; one whose source
    component differs is a REPLACE; a base label absent from the final table is
    a REMOVE. Only ADD and REPLACE rows are compiled — the change §5.1 names.
    `replacing` withdraws every component a REMOVE drops or a REPLACE supersedes
    UNDER A NEW NAME; an in-place swap (same component name) is withdrawn
    implicitly by `compile_files`, so only a rename is named here. A
    configure-only patch changes neither source nor component, so it enters
    neither set — config never reaches the gate (§5.3), it lives in the rows IR.
    """
    base_by = {row.qualified: row for row in base.rows}
    final_by = {row.qualified: row for row in final.rows}
    delta: list[Row] = []
    replacing: list[str] = []
    for row in final.rows:
        prior = base_by.get(row.qualified)
        if prior is None:
            delta.append(row)                          # ADD
        elif prior.source != row.source or prior.component != row.component:
            delta.append(row)                          # REPLACE
            if prior.component != row.component:
                replacing.append(prior.component)      # a rename: name it
    for qualified, prior in base_by.items():
        if qualified not in final_by:
            replacing.append(prior.component)          # REMOVE
    return delta, tuple(replacing)


def _delta_sources(rows: list[Row], final: RowTable,
                   root: str) -> tuple[list[str], dict[str, str]]:
    """The compile roots for the delta rows — each row's source, deduplicated in
    order — plus the in-memory source for any SYNTHESIZED (remote) provider
    among them, keyed the way `compile_files` takes it (absolute path)."""
    paths: list[str] = []
    synth: dict[str, str] = {}
    for row in rows:
        if row.source not in paths:
            paths.append(row.source)
        text = final.sources.get(row.source)
        if text is not None:
            synth[_at(root, row.source)] = text
    return paths, synth


def compile_composition(path: str, root: str | None = None,
                        overlay: dict | None = None, **kwargs) -> dict:
    """Compile a composition document: resolve the row table, compile the rows
    it names, and carry the table into the IR and the manifest.

    This is the bootstrap shrink 426 §6 point 3 claims: a declared composition
    is compiled and READ (its rows are already in the IR) instead of compiled,
    emitted, exec'd, called and parsed back out of a JSON string.

    Whole-composition admission: every row is compiled. `admit_composition` is
    the S3 incremental door onto the same verdict.
    """
    root = os.path.abspath(root or os.getcwd())
    return _admit_full(resolve_file(path, root, overlay), root, **kwargs)


def admit_composition(path: str, root: str | None = None,
                      overlay: dict | None = None, full: bool = False,
                      trust_host_code=False, **kwargs) -> dict:
    """Admit a composition, INCREMENTALLY by default (426 S3, §5.1).

    A composition that declares layers is a DELTA over an already-admitted
    base: the layers add, replace and remove rows. Incremental admission
    compiles the base once, then admits only the changed and `replacing` rows
    INTO that running manifest — `admit_into` over the resolved delta (§5.1) —
    so the cost of the operator's decision is one compile of the patched rows,
    not of the whole composition. `_link` still spans the union of the ambient
    manifest and the delta (`compiler.py`, `lower.py:_link`), so the verdict
    and the resulting manifest are the ones a whole-composition compile reaches
    for the SAME final composition. That equivalence is the property S3 owes,
    and it is why the fold stays off the trusted path (§3.3): a delta that would
    collide with the running composition is refused with the collision's
    why-trace, exactly as a full compile refuses it.

    `full=True` forces whole-composition admission — every row compiled, the
    behaviour `compile_composition` has always had. It is the escape hatch §5.1
    (I1) names for a future cross-row invariant that a per-row admission cannot
    honour, and it is what a caller reaches for to re-establish the base line
    the incremental verdict is checked against.

    A composition with no declared layer has no delta: the base IS the whole
    composition, so both modes are the full compile and this returns that
    document.
    """
    from .compiler import compile_files, merge_roots  # noqa: PLC0415 (cycle: compiler -> parser -> here)

    root = os.path.abspath(root or os.getcwd())
    decl = sole_composition(parse_file(path), path)
    final = resolve_file(path, root, overlay)

    confine = kwargs.pop("confine", False)
    if full or (not decl.stack and decl.site is None):
        return _admit_full(final, root, trust_host_code=trust_host_code,
                           confine=confine, **kwargs)

    base = resolve(decl, path, root)
    delta_rows, replacing = _resolved_delta(base, final)

    # The already-admitted base: one whole compile, the running manifest every
    # delta row is admitted INTO. The base is all first-party, so it carries no
    # per-root profile; the layer delta is where the trust classes appear.
    base_doc = _admit_full(base, root, **kwargs)
    if not delta_rows and not replacing:
        # A configure-only delta changes no wiring and no component, so the base
        # manifest already IS the resulting one (§5.3). Only the rows IR carries
        # the new config, so re-key the base document onto the folded table.
        return _carry_rows(base_doc, final)

    extra = dict(kwargs.pop("sources", None) or {})
    paths, synth = _delta_sources(delta_rows, final, root)
    extra.update(synth)
    # 426 S4/S5: with `confine`, the delta admits each row against its own trust
    # profile, in one call, into the base manifest (§9.3 Part 2). The profile
    # map is built from the FOLDED table's trust classes; keys not among the
    # delta roots are inert. An explicit `profiles=` still wins.
    profiles = kwargs.pop("profiles", None)
    if profiles is None and confine:
        profiles = _row_profiles(final, root, trust_host_code)
    # The incremental compile checks component and service names as the full
    # compile does: one check, over every file of the resulting composition.
    whole = {**extra, **{_at(root, p): t for p, t in final.sources.items()}}
    merge_roots([_at(root, p) for p in final.paths()], whole or None,
                profiles=profiles, **{**kwargs, "report": None})
    document = compile_files(
        [_at(root, p) for p in paths],
        manifest=base_doc, replacing=replacing,
        sources=extra or None, profiles=profiles, **kwargs)
    return _carry_rows(document, final)
