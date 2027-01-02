"""`revl scaffold` — a typed, holed composition skeleton from a small spec.

Scaffolding is the front half of the scaffold-then-fill loop (docs/holes.md §8):
write a component whose not-yet-known expressions are `hole`s, let the checker
render its verdict on the parts that *are* written, then fill one hole at a time
against its fill spec. This module is the generator — it turns a CLI spec into
skeleton `.rvl` source. It invents *structure* (the service contract, the
component wiring, the effect scaffolding), never *finished code*: every place a
real decision belongs becomes a `hole[T]` obligation the compiler tracks.

The generator is deliberately conservative about authority, which is the whole
point applied to codegen:

* it declares only the capabilities the spec explicitly names, and an emission
  bound only for a capability whose boundary the spec actually injects
  (`--requires`) — or, for a self-bounded provider whose emissions are writes
  on its own resource, the component's own provision key; it never widens to
  a boundary that was not asked for;
* a requested capability whose boundary is *not* injected is not silently
  wired — the operation that would need it stays a `hole`, so the missing
  authority is a compiler-tracked obligation rather than a granted permission;
* the skeleton compiles as a draft (holes check) but is never admissible while a
  hole remains (admission refuses holes, docs/holes.md §4).

`build_skeleton(spec)` renders the source; `scaffold_document(spec)` compiles it
and returns the source together with its obligations and each hole's fill spec
(the `revl_check` shape, reused verbatim), so `revl scaffold --json` hands an
agent the skeleton and its remaining work in one response.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .compiler import compile_source
from .mcp.fillspec import enrich, step_name, unfillable


class ScaffoldError(Exception):
    """A spec the generator will not honor — a malformed signature, or a
    request that could only be satisfied by inventing authority the spec did
    not grant. Refusing beats emitting a widened or dishonest skeleton."""


_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_SIG = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*->\s*(.+?)\s*$")


@dataclass
class Method:
    """One service operation. `emits` marks it as crossing the emission
    boundary; its bound is the spec's wired capabilities, decided in `Spec`."""
    name: str
    params: list[tuple[str, str]]
    returns: str
    emits: bool = False


@dataclass
class Spec:
    """A scaffold request, already parsed and validated."""
    service: str
    component: str
    provides: str
    requires: dict[str, str] = field(default_factory=dict)  # key -> Service
    capabilities: list[str] = field(default_factory=list)   # human labels
    methods: list[Method] = field(default_factory=list)
    config: list[tuple[str, str]] = field(default_factory=list)
    effect: bool = True
    resource_type: str = ""
    #: True when the spec NAMED the resource (`--resource <Type>`), as opposed
    #: to the `<Service>Resource` placeholder the generator synthesizes.
    resource_declared: bool = False

    def owns_resource(self) -> bool:
        """Whether this spec declares a resource the component itself holds.

        Only then is the resource in scope for the component's own methods, so
        only then can a pure `Unit` method's body be a write on it (issue
        #1948). The synthesized `<Service>Resource` default is a placeholder,
        not a declared resource: nothing builds it, so the #1857 refusal stands
        for it."""
        return self.resource_declared and self.effect

    def wired_roots(self) -> list[str]:
        """Capability roots whose boundary the spec injects (`--requires`).

        A capability names the boundary a crossing goes through, and that
        boundary is a requirement key (docs/capabilities.md §2). The root of a
        dotted label like `filesystem.read` is `filesystem`; the `.read`
        refinement is below revl's granularity, so it survives as documentation,
        not as a distinct capability. A root that is not an injected key is
        *not* wired here — emitting a bound for it would grant authority the
        spec never handed the component."""
        from .emission_analysis import cap_head  # noqa: PLC0415 - lazy, avoids cycle
        roots: list[str] = []
        for cap in self.capabilities:
            root = cap_head(str(cap))
            if root in self.requires and root not in roots:
                roots.append(root)
        return sorted(roots)

    def unwired(self) -> list[str]:
        """Requested capabilities with no injected boundary — recorded in the
        obligation prose so the gap is visible, never silently wired."""
        return [cap for cap in self.capabilities
                if cap.split(".", 1)[0] not in self.requires]

    def self_bounded(self) -> bool:
        """Whether every emission method's fill is a write on this component's
        own resource, so the emission is bounded by the component's own
        provision key rather than an injected dependency — the pattern of
        `examples/app/notes.rvl`, where `emission[store]` is filled with an
        `effect ... undo ...` on the provider's own Map. Only a `Unit`
        method over a declared resource has such a fill: its crossing is the
        write, not an `emit` through another key."""
        emits = [m for m in self.methods if m.emits]
        return bool(emits) and all(m.returns == "Unit" for m in emits) \
            and self.owns_resource()

    def emission_bound(self) -> list[str]:
        """The boundary `emission[...]` methods are declared against: the
        injected capability roots, or — for a self-bounded provider — the
        component's own provision key."""
        wired = self.wired_roots()
        if wired:
            return wired
        if self.self_bounded():
            return [self.provides]
        return []


def _ident(value: str, what: str) -> str:
    if not _IDENT.match(value):
        raise ScaffoldError(f"{what} must be an identifier, found {value!r}")
    return value


def _type(value: str, what: str) -> str:
    """A type: an identifier, optionally applied to arguments (`Map[Str, Str]`).

    A resource's type is a type like any other the spec carries, and the only
    host family with `Unit`-returning writes (`Map`) is applied, so an
    identifier-only check would make a resource that offers a write
    undeclarable. The shape is still checked, so the `hole[...]` the scaffold
    writes is well-formed; whether the type exists is the checker's to say.
    """
    value = value.strip()
    if not _IDENT.match(value.partition("[")[0].strip()) \
            or value.count("[") != value.count("]"):
        raise ScaffoldError(f"{what} must be a type, found {value!r}")
    return value


def parse_requires(item: str) -> tuple[str, str]:
    """`key` or `key:Service` — the injected dependency's wiring name and its
    service type. A bare key defaults its service to the key capitalized."""
    key, _, service = item.partition(":")
    key = _ident(key.strip(), "a requires key")
    service = service.strip() or (key[:1].upper() + key[1:])
    return key, _ident(service, "a service name")


def parse_config(item: str) -> tuple[str, str]:
    """`name:Type` — one component config field."""
    name, sep, typ = item.partition(":")
    if not sep or not typ.strip():
        raise ScaffoldError(
            f"a config field is `name:Type`, found {item!r}")
    return _ident(name.strip(), "a config field name"), typ.strip()


def parse_method(sig: str, emits: bool) -> Method:
    """`name(p: T, q: U) -> R` — a return type is required: a provide body is
    `= hole[R]`, and the hole needs a type context to check (docs/holes.md §2)."""
    match = _SIG.match(sig)
    if not match:
        raise ScaffoldError(
            f"a method is `name(param: Type, ...) -> Return`, found {sig!r}"
            " — a return type is required so the hole in its body has a type")
    name, raw_params, returns = match.groups()
    params: list[tuple[str, str]] = []
    for part in (p for p in raw_params.split(",") if p.strip()):
        pname, sep, ptype = part.partition(":")
        if not sep or not ptype.strip():
            raise ScaffoldError(
                f"parameter {part.strip()!r} of {name!r} needs a `name: Type`")
        params.append((_ident(pname.strip(), "a parameter name"),
                       ptype.strip()))
    return Method(_ident(name, "a method name"), params, returns.strip(), emits)


def build_spec(*, service: str, provides: str | None = None,
               component: str | None = None,
               requires: list[str] | None = None,
               capabilities: list[str] | None = None,
               methods: list[str] | None = None,
               emits: list[str] | None = None,
               config: list[str] | None = None,
               effect: bool = True,
               resource_type: str | None = None) -> Spec:
    """Validate the raw CLI strings into a `Spec`, filling defaults.

    The conservative refusals live here. An emission method with no wired
    capability would have to be bound to nothing, which revl spells as bare
    `emission` — "any boundary". That is exactly the silent widening the
    generator exists to avoid, so it refuses instead — unless the provider is
    self-bounded (every emission is a `Unit` write on its own declared
    resource, #3836), in which case the emission is bound to the component's
    own provision key, the pattern of examples/app/notes.rvl. And a pure
    method returning `Unit` is refused unless the spec declares a resource:
    with no resource and no emission there is nothing in scope a fill could
    be (#1857), while with one the fill is a write on it (#1948)."""
    service = _ident(service, "a service name")
    provides = _ident(provides or (service[:1].lower() + service[1:]),
                      "a provides key")
    component = _ident(component or f"{service}Provider", "a component name")

    req: dict[str, str] = {}
    for item in requires or []:
        key, svc = parse_requires(item)
        if key in req and req[key] != svc:
            raise ScaffoldError(
                f"requires key {key!r} is bound to two services")
        req[key] = svc

    spec = Spec(
        service=service, component=component, provides=provides,
        requires=req, capabilities=list(capabilities or []),
        config=[parse_config(c) for c in config or []],
        effect=effect,
        resource_type=_type(resource_type or f"{service}Resource",
                            "a resource type"),
        resource_declared=bool(resource_type and resource_type.strip()),
    )

    parsed = [parse_method(m, emits=False) for m in methods or []]
    parsed += [parse_method(m, emits=True) for m in emits or []]
    if not parsed:
        # A default entry point so the one-line spec yields a useful skeleton:
        # it emits when the spec wired a boundary to emit through, otherwise it
        # is pure.
        parsed = [Method("run", [("input", "Str")], "Str",
                         emits=bool(spec.wired_roots()))]
    spec.methods = parsed

    for m in spec.methods:
        if m.returns == "Unit" and not m.emits and not spec.owns_resource():
            raise ScaffoldError(
                f"`{m.name}` returns `Unit` and is pure, so it computes nothing "
                "a caller can see and no fill can be written for it (revl has "
                "no unit value): give it the return type it computes, declare "
                "it with --emits so its body is the crossing it makes, or "
                "declare the resource it writes with --resource <Type> (with "
                "the effect block, so that resource is in scope for its "
                "methods)")
    if any(m.emits for m in spec.methods) and not spec.emission_bound():
        raise ScaffoldError(
            "an emission method needs a capability whose boundary is injected: "
            "declare `--requires <key>` and `--capabilities <key>` together, or "
            "drop --emits so the method scaffolds pure — the generator will not "
            "bind an emission to `any boundary`")
    return spec


def _render_signature(method: Method, bound: list[str]) -> str:
    """A service method's declared line: `emission[a, b] fn m(p: T) -> R`."""
    params = ", ".join(f"{n}: {t}" for n, t in method.params)
    prefix = f"emission[{', '.join(bound)}] " if method.emits else ""
    return f"  {prefix}fn {method.name}({params}) -> {method.returns}"


def _split_body(method: Method, names: str, bound: list[str]) -> str:
    """The issue-#1660 split: an emission method bound to two or more
    capabilities gets one statement hole per capability, then the result, so
    each obligation is one sentence. The services are TODO stubs here, so the
    split follows the bound the scaffold declares rather than their (not yet
    written) operations, and each step takes the method's return type."""
    lines = [f"    fn {method.name}({names}) {{"]
    # a `Unit` step has no pure value, so each step there is its crossing
    otherwise = "" if method.returns == "Unit" else ", if any; a pure value otherwise"
    for token in bound:
        lines.append(f"      let {step_name(token)} = hole[{method.returns}] "
                     f"\"the crossing through {token}{otherwise}\"")
    lines.append(f"      return hole[{method.returns}] \"the result of "
                 f"{method.name}, from the steps above\"")
    lines.append("    }")
    return "\n".join(lines)


def _provide_body(method: Method, unwired: list[str],
                  bound: list[str] | None = None,
                  resource: bool = False,
                  self_bounded: bool = False) -> str:
    """A provide method: `fn m(p) = hole[R] "obligation"`. The message names the
    boundary a fill may cross, and flags any capability the spec asked for but
    did not inject — a gap the fill must not paper over by emitting."""
    names = ", ".join(n for n, _ in method.params)
    if method.emits and len(bound or []) >= 2:
        return _split_body(method, names, list(bound))
    note = ""
    if method.emits and self_bounded:
        # the boundary is the component's own provision key, so the fill is
        # not an `emit` through another key but a write on its own resource
        # with a declared undo (the notes.rvl `MemoryStore` shape, #3836)
        note = (" (the fill is a write on `resource` with a declared undo — the"
                " emission is bounded by this component's own provision key; do"
                " not emit through another key)")
    elif method.emits and method.returns == "Unit":
        # a `Unit` has no literal: the fill is the crossing itself, an `emit`
        # of an operation that returns nothing (#1857)
        note = (" (the fill is the crossing: `emit` an operation of the declared"
                " boundary that returns nothing, declared on its service first)")
    elif method.emits:
        note = " (a fill here may emit through the declared boundary)"
    elif method.returns == "Unit" and resource:
        # #1948: not pure — a later read sees what it wrote. The fill is a call
        # on the resource this component acquired, which its own methods may
        # write; nothing else in scope may be. The write carries the effect's
        # declared undo and is not an `emit`, so the spec says which: it must
        # not emit through another key (#3836).
        note = (" (the fill is a write on `resource` with a declared undo — a"
                " call on the resource this component acquired that returns"
                " nothing; do not emit through another key)")
    elif unwired:
        note = (f" — the spec named capability {', '.join(unwired)} but injected"
                " no boundary for it, so a fill here must stay pure; add"
                " `--requires`/`--capabilities` to grant it")
    message = f"produce {method.name}'s {method.returns} result{note}"
    return f"    fn {method.name}({names}) = hole[{method.returns}] \"{message}\""


def build_skeleton(spec: Spec) -> str:
    """Render the scaffold as `.rvl` source. Deterministic: the same spec always
    produces byte-identical output, so a re-scaffold is a clean diff."""
    wired = spec.wired_roots()
    unwired = spec.unwired()
    bound = spec.emission_bound()
    self_bounded = not wired and spec.self_bounded()
    lines: list[str] = [
        "// Scaffold generated by `revl scaffold` (docs/scaffold.md).",
        "// Every `hole[T]` below is an open obligation: this file compiles as a",
        "// draft, but admission refuses it until each hole is filled (docs/holes.md).",
        "",
    ]

    # Stub port services for the injected dependencies. The scaffold does not
    # invent a dependency's contract, so each is an empty service the developer
    # fills with the methods the fills actually call.
    for svc in sorted(set(spec.requires.values())):
        if svc == spec.service:
            continue
        lines.append(f"// TODO: declare the operations {svc} must offer.")
        lines.append(f"service {svc} {{ }}")
        lines.append("")

    # The provided service contract.
    lines.append(f"service {spec.service} {{")
    for method in spec.methods:
        lines.append(_render_signature(method, bound))
    lines.append("}")
    lines.append("")

    # The component: wiring is real, bodies are obligations. The requires list
    # is comma-separated, the form the rest of the project uses (#3836).
    header = f"component {spec.component}"
    if spec.requires:
        reqs = ", ".join(f"{key}: {svc}" for key, svc in spec.requires.items())
        header += f" requires {reqs}"
    header += f" provides {spec.provides}: {spec.service} {{"
    lines.append(header)
    if spec.config:
        fields = ", ".join(f"{n}: {t}" for n, t in spec.config)
        lines.append(f"  config {{ {fields} }}")

    if spec.effect:
        lines.append("")
        # Both halves are obligations. The inverse depends on what the
        # acquisition turns out to be (the inverse an `acquire` extern declares
        # over its `result`, or a builtin's own release), so writing one here
        # would be inventing a call that need not exist (issue #1846).
        lines.append("  // The acquire/undo pairing is real; the resource and its"
                     " release are obligations.")
        lines.append(f"  let resource = effect hole[{spec.resource_type}] "
                     f"\"acquire the resource {spec.component} manages\"")
        lines.append("                 undo hole[Unit] \"release `resource` fully"
                     " (no residue): the inverse its acquisition declares\"")

    lines.append("")
    lines.append(f"  provide {spec.provides} {{")
    for method in spec.methods:
        lines.append(_provide_body(method, unwired, bound,
                                   resource=spec.owns_resource(),
                                   self_bounded=self_bounded))
    lines.append("  }")
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def scaffold_document(spec: Spec, filename: str = "scaffold.rvl",
                      untrusted: bool = False) -> dict:
    """Compile the skeleton and return it with its obligations and fill specs.

    The obligations carry the same `fillSpec` per hole that `revl_check` adds
    (`fillspec.enrich`), so an agent gets the skeleton and, for every hole, its
    expected type, capability upper bound, in-scope bindings and reachable
    services — the remaining work — in one response. `admissible` is the
    standing verdict: a scaffold with open holes never is (docs/holes.md §4)."""
    source = build_skeleton(spec)
    # operator-generated: the generator builds the skeleton here from the
    # spec's CLI flags; no author text reaches it, so the command rule's
    # fail-closed default is lifted for this compile
    from .export_area import operator_generated  # noqa: PLC0415
    with operator_generated():
        ir = compile_source(source, filename)
    holes = ir.get("holes") or []
    obligations = enrich(ir, untrusted=untrusted)
    document = {
        "ok": True,
        "source": source,
        "holeCount": len(holes),
        "admissible": not holes,
        "obligations": obligations,
    }
    # a hole this author can never fill is flagged up front rather than
    # handed out as work (fillspec `fillable`); absent when there is none
    blocked = unfillable(obligations)
    if blocked:
        document["unfillable"] = blocked
    return document


__all__ = [
    "ScaffoldError", "Spec", "Method", "build_spec", "build_skeleton",
    "scaffold_document",
]
