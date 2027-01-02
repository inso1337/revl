"""Third-pass adversarial-review hardening for the cross-process distribution
seam (item 363 follow-up: Findings A, B, C).

The value-copy boundary between components in different processes had three
holes the review found on top of the item-363 nested-resource-taint fix:

A (CRITICAL) a resource crossing two SAME-TIER processes (py<->py) was NOT
    refused: the refusal ran only inside `cross_tier_boundary_check`, which
    short-circuited same-tier seams, so a `Socket` crossed two py processes
    ungated and the encoder shipped it as a dead `{"fd": 7}`. The refusal is now
    tier-AGNOSTIC (`resource_crossing_refusal`), running on every cross-process
    seam. Only a CROSS-PROCESS crossing is refused: a resource shared WITHIN one
    process (a key a process both requires and provides) is fine.

B (HIGH) the wire encoder was FAIL-OPEN: `_encode_value` degraded any unknown
    object to a dead `{"$kind": <typename>}` tag, so every miss by the plan-time
    name check marshaled silently. It now RAISES `SeamMarshalError` on any value
    that is not a scalar/list/dict/declared value record/emitted ADT-Result
    case, on BOTH the return path and the argument path.

C (verify 363) a resource nested in a record/variant a wrapper renames, and a
    closed generic argument, must be caught. Item 363's transitive taint already
    walks record fields AND variant case payloads, and the signature-level scan
    resolves a closed generic argument (`ConnG[Socket]`), so all four shapes are
    already refused; these are the regression pins, at BOTH a cross-tier and a
    same-tier seam.

D (HIGH) the wire DECODER was FAIL-OPEN in the same way B was, on the other
    side: `_decode_value` resolved an untrusted `$kind` with a bare
    `getattr(module, kind)` and CALLED the result. Every program fn is emitted
    as a module-level `def`, so `{"$kind": "<fn name>", "$value": <arg>}` invoked
    that fn with an attacker-chosen argument — and `_invoke` decoded its args
    BEFORE consulting the export allow-list, so a forged tag reached functions
    the seam never exported. A tag must now name a declared ADT/`Result` case
    class and nothing else, refused as `SeamTagError` (a `SeamMarshalError`) and
    answered as an ordinary error reply.
"""

import asyncio
import json
import dataclasses
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl._process_runner import _load_module  # noqa: E402
from revl.distribute import _resource_taint  # noqa: E402
from revl.placement import (  # noqa: E402
    cross_tier_boundary_check,
    resource_crossing_refusal,
)


def _write(tmp: Path, name: str, text: str) -> str:
    p = tmp / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def _ir(tmp: Path, app: str) -> dict:
    return compile_files([_write(tmp, "app.rvl", app)])


def _bridge():
    spec = importlib.util.spec_from_file_location(
        "revl_seam_bridge", ROOT / "backends" / "python" / "bridge.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The full corpus of resource-crossing shapes plus a genuinely value-typed one.
#   Socket   the bare handle (extern acquire return)
#   Conn     a resource NESTED in a record   (record fields walk)
#   Outer    a two-level nest Outer -> Conn -> Socket
#   Outcome  a resource in a VARIANT case payload  (variant cases walk)
#   ConnG[T] a generic instantiated over the resource (signature arg resolves)
#   ValRec   a genuinely value-typed nested record   (must still cross)
_SEAM_APP = """
type Socket = { fd: Int }
extern pure fn close_sock(h: Int) = @py { return None }
extern acquire fn open_sock() -> Socket undo close_sock(0) = @py { return {"fd": 1} }
type Conn = { sock: Socket }
type Outer = { c: Conn }
type Outcome = Live(Socket) | Dead
type ConnG[T] = { sock: T }
type Inner = { a: Int }
type ValRec = { inner: Inner, label: Str }

service TopSvc { async fn top() -> Socket }
service RecSvc { async fn getc() -> Conn }
service OuterSvc { async fn geto() -> Outer }
service VarSvc { async fn getv() -> Outcome }
service GenSvc { async fn getg() -> ConnG[Socket] }
service ValSvc { async fn getp() -> ValRec }
service Ctl { async fn go() -> Str }
component C provides t: TopSvc {
  let sock = effect open_sock() undo close_sock(0)
  provide t { async fn top() = sock }
}
"""


# --------------------------------------------------------------------------
# Finding A — the resource refusal is tier-AGNOSTIC (same-tier too)
# --------------------------------------------------------------------------

def _seams_for(service: str, host_backend: str, consumer_backend: str):
    """A one-key cross-process seam: `w` provides `k: <service>`, `c` requires
    it and provides an unrelated `ctl: Ctl`."""
    requires = {"c": {"k": service}}
    provides = {"c": {"ctl": "Ctl"}, "w": {"k": service}}
    owner = {"k": "w", "ctl": "c"}
    backends = {"c": consumer_backend, "w": host_backend}
    return requires, provides, owner, backends


def test_a_top_level_resource_same_tier_seam_is_refused(tmp_path):
    ir = _ir(tmp_path, _SEAM_APP)
    requires, provides, owner, backends = _seams_for("TopSvc", "py", "py")
    problem = resource_crossing_refusal(ir, requires, provides, owner, backends)
    assert problem is not None
    assert "TopSvc" in problem and "Socket" in problem and "top" in problem
    # and the public entry point (cross_tier_boundary_check) surfaces it too
    boundary, _ = cross_tier_boundary_check(
        ir, requires, provides, owner, backends, ir.get("services") or {})
    assert boundary is not None and "Socket" in boundary


def test_a_top_level_resource_cross_tier_seam_is_still_refused(tmp_path):
    ir = _ir(tmp_path, _SEAM_APP)
    requires, provides, owner, backends = _seams_for("TopSvc", "go", "py")
    problem = resource_crossing_refusal(ir, requires, provides, owner, backends)
    assert problem is not None and "Socket" in problem


def test_a_value_typed_same_tier_seam_still_admits(tmp_path):
    # no over-refusal: a value-typed service crossing two py processes is fine
    ir = _ir(tmp_path, _SEAM_APP)
    requires, provides, owner, backends = _seams_for("ValSvc", "py", "py")
    assert resource_crossing_refusal(ir, requires, provides, owner, backends) is None
    boundary, report = cross_tier_boundary_check(
        ir, requires, provides, owner, backends, ir.get("services") or {})
    assert boundary is None and report == []   # admits, no report on same tier


def test_a_resource_shared_within_one_process_is_not_refused(tmp_path):
    # only a CROSS-PROCESS crossing is the target: a key a single process both
    # provides and requires is served in-memory and must NOT be refused.
    ir = _ir(tmp_path, _SEAM_APP)
    requires = {"p": {"k": "TopSvc"}}
    provides = {"p": {"k": "TopSvc"}}       # same process owns and consumes it
    owner = {"k": "p"}
    backends = {"p": "py"}
    assert resource_crossing_refusal(ir, requires, provides, owner, backends) is None


# --------------------------------------------------------------------------
# Finding C — nested / variant / two-level / generic all refused, both tiers
# --------------------------------------------------------------------------

def test_c_363_already_taints_records_variants_and_two_level(tmp_path):
    ir = _ir(tmp_path, _SEAM_APP)
    taint = _resource_taint(ir)
    # the transitive closure over the type table (item 363): the bare handle,
    # the record nest, the two-level nest, and the VARIANT case payload
    assert {"Socket", "Conn", "Outer", "Outcome"} <= taint
    assert "ValRec" not in taint and "Inner" not in taint   # value types untainted


@pytest.mark.parametrize("service,method,carrier", [
    ("RecSvc", "getc", "Conn"),        # resource nested in a record
    ("OuterSvc", "geto", "Outer"),     # two-level record nest
    ("VarSvc", "getv", "Outcome"),     # resource in a variant case payload
    ("GenSvc", "getg", "Socket"),      # closed generic arg ConnG[Socket]
])
@pytest.mark.parametrize("host_backend", ["py", "go"])   # same-tier and cross-tier
def test_c_nested_resource_crossing_is_refused(tmp_path, service, method, carrier,
                                               host_backend):
    ir = _ir(tmp_path, _SEAM_APP)
    requires, provides, owner, backends = _seams_for(service, host_backend, "py")
    problem = resource_crossing_refusal(ir, requires, provides, owner, backends)
    assert problem is not None, (service, host_backend)
    assert service in problem and carrier in problem


@pytest.mark.parametrize("host_backend", ["py", "go"])
def test_c_value_typed_nested_record_still_crosses(tmp_path, host_backend):
    ir = _ir(tmp_path, _SEAM_APP)
    requires, provides, owner, backends = _seams_for("ValSvc", host_backend, "py")
    assert resource_crossing_refusal(ir, requires, provides, owner, backends) is None


# --------------------------------------------------------------------------
# Finding B — the wire encoder is fail-CLOSED
# --------------------------------------------------------------------------

# emitted case-class shapes, exactly as backends/python/emit.py produces them:
# a plain slots-only base, slots-only nullary/payload cases, and Ok/Err.
class _Base:
    __slots__ = ()


class _Live(_Base):
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class _Dead(_Base):
    __slots__ = ()


class _Ok:
    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value


@dataclasses.dataclass
class _Rec:
    a: int
    b: str


class _OpaqueDict:            # a plain host object: carries a per-instance __dict__
    def __init__(self):
        self.fd = 7


class _OpaqueSlots:          # slots-based, but a foreign slot name (not "value")
    __slots__ = ("fd",)

    def __init__(self):
        self.fd = 7


def test_b_encoder_encodes_legit_values():
    b = _bridge()
    assert b._encode_value(5) == 5
    assert b._encode_value([1, "a", {"k": 2}]) == [1, "a", {"k": 2}]
    assert b._encode_value({"k": [1, 2]}) == {"k": [1, 2]}
    assert b._encode_value(_Rec(1, "x")) == {"a": 1, "b": "x"}
    assert b._encode_value(_Live(3)) == {"$kind": "_Live", "$value": 3}
    assert b._encode_value(_Dead()) == {"$kind": "_Dead"}
    assert b._encode_value(_Ok(9)) == {"$kind": "_Ok", "$value": 9}
    # nested ADT-in-list still recurses
    assert b._encode_value([_Ok(1), _Live(2)]) == [
        {"$kind": "_Ok", "$value": 1}, {"$kind": "_Live", "$value": 2}]


@pytest.mark.parametrize("opaque", [_OpaqueDict(), _OpaqueSlots(), object()])
def test_b_encoder_refuses_opaque_objects(opaque):
    b = _bridge()
    with pytest.raises(b.SeamMarshalError):
        b._encode_value(opaque)


def test_b_arg_path_fails_closed_on_opaque_and_encodes_adt():
    # the argument path routes through the SAME marshaller as the return path,
    # so an opaque arg raises SeamMarshalError (was a bare TypeError from raw
    # json.dumps) while a value/ADT arg encodes.
    b = _bridge()
    assert b._encode_value([1, "x", {"k": 2}]) == [1, "x", {"k": 2}]     # values ok
    assert b._encode_value([_Ok(1)]) == [{"$kind": "_Ok", "$value": 1}]  # ADT ok
    with pytest.raises(b.SeamMarshalError):
        b._encode_value([_OpaqueDict()])                                 # opaque refused


def test_b_encode_decode_roundtrip_through_module():
    b = _bridge()
    mod = sys.modules[__name__]
    enc = b._encode_value(_Live(_Ok(4)))
    assert enc == {"$kind": "_Live", "$value": {"$kind": "_Ok", "$value": 4}}
    dec = b._decode_value(enc, mod)
    assert isinstance(dec, _Live) and isinstance(dec.value, _Ok) and dec.value.value == 4


def test_b_is_emitted_case_discriminates():
    b = _bridge()
    assert b._is_emitted_case(_Live(1))
    assert b._is_emitted_case(_Dead())
    assert b._is_emitted_case(_Ok(1))
    assert not b._is_emitted_case(_OpaqueDict())
    assert not b._is_emitted_case(_OpaqueSlots())
    assert not b._is_emitted_case(_Rec(1, "x"))


# --------------------------------------------------------------------------
# Finding D: a wire `$kind` may only name a DECLARED case, and a value is read
# by its declared type (issues #4237, #4238)
# --------------------------------------------------------------------------

_CODEC = ROOT / "tests" / "fixtures" / "py_seam" / "codec.rvl"


def _show(value) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k!r}: {_show(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_show, value)) + "]"
    if type(value).__module__ == "builtins":
        return repr(value)
    return f"{type(value).__name__}({_show(value.value) if hasattr(value, 'value') else ''})"


def test_d_a_wire_value_is_read_by_its_declared_type():
    # every `//= <type> <- <wire> => <value>` line of the program
    b, ir = _bridge(), compile_files([str(_CODEC)])
    module, got, want = _load_module(ir), [], []
    for line in _CODEC.read_text(encoding="utf-8").splitlines():
        if line.startswith("//= "):
            declared, rest = line[4:].split(" <- ")
            wire, answer = rest.split(" => ")
            try:
                shown = _show(b.decode_as(b._parse_wire(wire.encode()),
                                          None if declared == "_" else declared, ir["types"], module))
            except b.SeamTagError as err:
                shown = f"refused: {err}"
            got.append((declared, wire, shown))
            want.append((declared, wire, answer))
    assert got == want and len(got) > 50


@pytest.mark.parametrize("typing", [None, {
    "signatures": {"svc": {"ping": {"params": ["Acc"], "returns": "Str"}}},
    "types": {"Acc": {"kind": "variant", "cases": [{"name": "_Live", "payload": "Str"}]}}}])
def test_d_a_forged_kind_never_reaches_a_function_outside_exports(typing):
    # `_invoke` decodes args BEFORE it consults `exports`, so a tag resolved with
    # a bare `getattr` invoked `privileged`, a fn the seam does not export. It is
    # answered, not raised, and only a declared case is delivered.
    b, module, seen = _bridge(), types.ModuleType("probe"), []
    module.privileged, module._Live = seen.append, _Live
    service = types.SimpleNamespace(ping=lambda arg: seen.append(arg) or "pong")

    def call(kind):
        req = {"key": "svc", "method": "ping", "args": [{"$kind": kind, "$value": "victim"}]}
        return asyncio.run(b._invoke({"svc": service}, {"svc": ["ping"]}, req, module, typing))

    refused = call("privileged")
    assert not refused["ok"] and seen == []
    assert "SeamTagError" in refused["error"] and "privileged" not in refused["error"]
    assert issubclass(b.SeamTagError, b.SeamMarshalError)
    assert call("_Live") == {"ok": True, "value": "pong"}
    assert [type(arg) for arg in seen] == [_Live] and seen[0].value == "victim"


def test_d_without_a_module_a_tagged_dict_still_passes_through():
    b = _bridge()
    assert b._decode_value({"$kind": "anything"}, None) == {"$kind": "anything"}
    assert b.decode_as({"$kind": "Sta"}, "Acc", {"Acc": {"kind": "variant", "cases": [
        {"name": "Sta", "payload": None}]}}, None) == {"$kind": "Sta"}


def test_d_is_case_class_discriminates():
    # the predicate's discriminator is `__slots__`: emitted cases declare it, a
    # record does not, which is what keeps `$kind: "<record name>"` refused.
    b = _bridge()
    assert all(map(b._is_case_class, (_Live, _Dead, _Ok, _Base)))
    assert not any(map(b._is_case_class, (_Rec, object, _Live(1), _show, None)))


def test_d_a_refusal_shows_its_place_and_an_overdeep_request_is_answered(tmp_path_factory):
    # the text of a refusal is made of declared names, so an argument that is
    # spelled like one of them does not hide it; a request too deep to read, or
    # to decode, gets an error reply and the connection stays up
    b = _bridge()
    typing = {"signatures": {"svc": {"ping": {"params": ["Acc"], "returns": "Str", "names": ["v"]}}},
              "types": {"Acc": {"kind": "variant", "cases": [{"name": "Sta", "payload": None}]}}}
    path = str(tmp_path_factory.mktemp("s") / "s")

    async def run(*args):
        server = await b.serve({"svc": types.SimpleNamespace(ping=lambda v: "pong")}, {"svc": ["ping"]},
                               path, module=types.SimpleNamespace(Sta=_Dead), typing=typing)
        reader, writer = await asyncio.open_unix_connection(path)
        replies = []
        for arg in args:
            writer.write(b'{"key": "svc", "method": "ping", "args": [' + arg + b"]}\n")
            replies.append(json.loads(await reader.readline()))
        writer.close()
        server.close()
        return [reply.get("value") or reply["error"] for reply in replies]

    # Index 1 is the depth-3000 request. WHICH phase refuses it is the
    # interpreter's choice, not the bridge's: on 3.11 the json C scanner
    # counts its nesting against the Python recursion limit (default 1000),
    # so the parse itself refuses and the reply is "the request nests too
    # deep"; on 3.12+ the scanner runs under a separate, larger C recursion
    # limit, the parse succeeds, and the decode walk refuses instead, answered
    # through seam_failure as "RecursionError: the arguments nest too deep".
    # Both are the error reply this test pins; what must not happen is a
    # dropped connection or a crash. The depth-90000 request is too deep to
    # READ on every supported interpreter, so its text is pinned exact.
    replies = asyncio.run(run(b'{"$kind": "Sta", "$value": "Sta"}', b"[" * 3000 + b"]" * 3000,
                              b"[" * 90000 + b"]" * 90000, b'{"$kind": "Sta"}'))
    assert replies[0] == "SeamTagError: argument 0 of svc.ping (`v`): expected one of Sta"
    assert replies[1] in ("RecursionError: the arguments nest too deep",
                          "the request nests too deep")
    assert replies[2] == "the request nests too deep"
    assert replies[3] == "pong"
