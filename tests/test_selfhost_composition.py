"""The self-hosted decision layer of composition rows
(selfhost/composition.rvl) against the reference checks it twins in
src/revl/composition.py, src/revl/synthesize.py and src/revl/tls_pin.py.

The port is compiled by revl, emitted through the python backend and executed.
Every call is compared as JSON text: the value the reference returns, or the
refusal it raises (document, line, message and hint).

Three sources of inputs:

  * every call the existing tests of these modules make to a ported check.
    Those tests run in a child pytest with the reference functions wrapped by a
    recorder (this file run as a script), and each recorded call is replayed
    through the port;
  * hand cases and seeded random text for the checks that read a string (peer
    address, pin, host authority, type spelling, names);
  * a corpus sample: every service declared in a fixed sample of the tree's
    .rvl files, through every check that takes a service.

One narrowing is asserted rather than compared: `host_of` does not decide a
bracketed or non-ASCII authority (status 2), and every caller refuses naming
the field. The test checks that this happens only on such an authority and that
the port never accepts there.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import a2a_task  # noqa: E402
from revl import composition as comp  # noqa: E402
from revl import compile_files  # noqa: E402
from revl import synthesize as synth  # noqa: E402
from revl import tls_pin  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.parser import parse_file  # noqa: E402

#: The existing tests of the ported modules; their calls are recorded.
RECORDED_TESTS = (
    "tests/test_1265_declared_emission_tokens.py",
    "tests/test_2719_remote_peer_pin.py",
    "tests/test_424_remote_row.py",
    "tests/test_424_seam_row.py",
    "tests/test_439_a2a_task.py",
    "tests/test_439_a2a_transport.py",
    "tests/test_457_host_row.py",
    "tests/test_capability_realm_placement.py",
    "tests/test_composition_confinement.py",
    "tests/test_composition_layers.py",
    "tests/test_composition_row_config.py",
    "tests/test_composition_rows.py",
)

_OK = {"refused": False, "doc": "", "line": 0, "message": "", "hint": ""}
_UNDECIDED = "which the self-hosted reach check does not decide"


def _j(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# ------------------------------------------------- reference -> port records

def _method(op, method) -> dict:
    return {"name": op, "emits": bool(method.emission), "is_async": bool(method.async_),
            "returns": method.returns or "",
            "bounded": method.capabilities is not None,
            "caps": list(method.capabilities or ()),
            "params": [{"name": n, "ty": t} for n, t in method.params]}


def _svc(service) -> dict:
    return {"name": service.name,
            "methods": [_method(op, m) for op, m in service.methods.items()]}


def _shim(shim) -> dict:
    if shim is None:
        return {"found": False, "module": "", "package": "", "caps": []}
    return {"found": True, "module": shim["module"], "package": shim["package"],
            "caps": [{"op": op, "cap": cap} for op, cap in (shim.get("caps") or {}).items()]}


def _bounds(reach) -> list:
    return [{"field": f, "bound": b} for f, b in (reach or {}).items()]


def _key_realms(pairs) -> list:
    return [{"key": k, "in_realm": r is not None, "rlm": r or ""} for k, r in pairs]


def _at(k) -> dict:
    return {"doc": k["doc"], "line": k["line"], "label": k["label"]}


class _Skip(Exception):
    """An input the port's signature does not take (a non-text value)."""


def _text(value) -> str:
    if not isinstance(value, str):
        raise _Skip
    return value


# Each spec: (module, attribute, encode the call's arguments, encode the
# reference's return value, call the port and encode its answer the same way).
# The port's answer is `(refusal, value)`.

def _plain(refusal) -> tuple:
    return refusal, None


SPECS = {
    "check_remotable": (
        synth, "check_remotable",
        lambda service, **k: {"svc": _svc(service), **_at(k),
                              "on_failure": k["on_failure"] or "",
                              "on_failure_line": k["on_failure_line"]},
        lambda v: None,
        lambda rv, a: _plain(rv.check_remotable(
            a["svc"], a["doc"], a["line"], a["label"], a["on_failure"],
            a["on_failure_line"]))),
    "check_transport": (
        synth, "check_transport",
        lambda transport, **k: {"named": transport is not None,
                                "transport": transport or "", **_at(k)},
        lambda v: None,
        lambda rv, a: _plain(rv.check_transport(
            a["named"], a["transport"], a["doc"], a["line"], a["label"]))),
    "check_address": (
        synth, "check_address",
        lambda host, **k: {"host": _text(host), **_at(k)},
        lambda v: None,
        lambda rv, a: _plain(rv.check_address(a["host"], a["doc"], a["line"], a["label"]))),
    "check_seam_kind": (
        synth, "check_seam_kind",
        lambda kind, **k: {"kind": _text(kind), **_at(k)},
        lambda v: None,
        lambda rv, a: _plain(rv.check_seam_kind(a["kind"], a["doc"], a["line"], a["label"]))),
    "check_decidable": (
        synth, "check_decidable",
        lambda service, **k: {"svc": _svc(service), **_at(k)},
        lambda v: None,
        lambda rv, a: _plain(rv.check_decidable(a["svc"], a["doc"], a["line"], a["label"]))),
    "check_hostable": (
        synth, "check_hostable",
        lambda service, shim, **k: {"svc": _svc(service), "shim": _shim(shim), **_at(k)},
        lambda v: None,
        lambda rv, a: _plain(rv.check_hostable(
            a["svc"], a["shim"], a["doc"], a["line"], a["label"]))),
    "check_a2a_method": (
        synth, "_check_a2a_method",
        lambda service, op, method, in_band, **k: {
            "svc": _svc(service), "m": _method(op, method), "in_band": bool(in_band),
            "transport": k["transport"], **_at(k)},
        lambda v: list(v),
        lambda rv, a: (lambda out: (out["err"], [out["in_modality"], out["out_modality"]]))(
            rv.check_a2a_method(a["svc"], a["m"], a["in_band"], a["doc"], a["line"],
                                a["label"], a["transport"]))),
    "classify_task_ops": (
        synth, "_classify_task_ops",
        lambda service, **k: {"svc": _svc(service), **_at(k)},
        lambda v: [[base, [ops[s] for s in a2a_task.SUFFIXES]] for base, ops in v],
        lambda rv, a: (lambda out: (out["err"], [
            [g["base"], [g[s] for s in a2a_task.SUFFIXES]] for g in out["groups"]]))(
            rv.classify_task_ops(a["svc"], a["doc"], a["line"], a["label"]))),
    "check_long_running": (
        synth, "_check_long_running",
        lambda is_a2a, is_rest, in_band, **k: {
            "is_a2a": bool(is_a2a), "in_band": bool(in_band),
            "named": k["transport"] is not None, "transport": k["transport"] or "", **_at(k)},
        lambda v: None,
        lambda rv, a: _plain(rv.check_long_running(
            a["is_a2a"], a["in_band"], a["doc"], a["line"], a["label"], a["named"],
            a["transport"]))),
    "cap_token": (
        synth, "cap_token",
        lambda host: {"host": _text(host)},
        lambda v: v,
        lambda rv, a: (_OK, rv.cap_token(a["host"]))),
    "type_head": (
        synth, "_type_head",
        lambda spelling: {"spelling": _text(spelling)},
        lambda v: [v[0], list(v[1])],
        lambda rv, a: (lambda out: (_OK, [out["head"], out["args"]]))(
            rv.type_head(a["spelling"]))),
    "projectable": (
        synth, "_projectable",
        lambda spelling: {"spelling": _text(spelling)},
        lambda v: bool(v),
        lambda rv, a: (_OK, rv.projectable(a["spelling"]))),
    "snake": (
        synth, "_snake",
        lambda name: {"name": _text(name)},
        lambda v: v,
        lambda rv, a: (_OK, rv.snake(a["name"]))),
    "pascal": (
        synth, "_pascal",
        lambda name: {"name": _text(name)},
        lambda v: v,
        lambda rv, a: (_OK, rv.pascal(a["name"]))),
    "normalize_pin": (
        tls_pin, "normalize_pin",
        lambda pin: {"pin": _text(pin)},
        lambda v: v,
        lambda rv, a: (lambda out: (
            _OK if out["ok"] else {"refused": True, "doc": "", "line": 0,
                                   "message": out["message"], "hint": ""},
            out["pin"] if out["ok"] else None))(rv.normalize_pin(a["pin"]))),
    "check_pin": (
        tls_pin, "check_pin",
        lambda pin, **k: {"present": pin is not None,
                          "pin": "" if pin is None else _text(pin), **_at(k)},
        lambda v: {"present": v is not None, "pin": v or ""},
        lambda rv, a: (lambda out: (out["err"], {"present": out["present"], "pin": out["pin"]}))(
            rv.check_pin(a["present"], a["pin"], a["doc"], a["line"], a["label"]))),
    "host_of": (
        comp, "_host_of",
        lambda value: {"value": _text(value)},
        lambda v: {"status": 0 if v is None else 1, "host": v or ""},
        lambda rv, a: (_OK, rv.host_of(a["value"]))),
    "check_reach_bounds": (
        comp, "_check_reach_bounds",
        lambda label, config, reach, doc, line, where: {
            "label": label, "doc": doc, "line": line, "where": where,
            "cfg": [{"name": n, "is_text": isinstance(v, str),
                     "text": v if isinstance(v, str) else "", "shown": repr(v)}
                    for n, v in config.items()],
            "reach": _bounds(reach)},
        lambda v: None,
        lambda rv, a: _plain(rv.check_reach_bounds(
            a["label"], a["cfg"], a["reach"], a["doc"], a["line"], a["where"]))),
    "merge_replacement_reach": (
        comp, "_merge_replacement_reach",
        lambda base, repl, layer, line, target: {
            "base": _bounds(base), "repl": _bounds(repl), "layer_name": layer.name,
            "layer_source": layer.source or "", "line": line, "target": target},
        lambda v: {"present": v is not None, "reach": _bounds(v)},
        lambda rv, a: (lambda out: (out["err"], {"present": out["present"],
                                                 "reach": out["reach"]}))(
            rv.merge_replacement_reach(a["base"], a["repl"], a["layer_name"],
                                       a["layer_source"], a["line"], a["target"]))),
    "merge_replacement_open": (
        comp, "_merge_replacement_open",
        lambda base, repl, layer, line, target: {
            "base_present": base is not None, "base": sorted(base or ()),
            "repl_present": repl is not None, "repl": sorted(repl or ()),
            "layer_name": layer.name, "layer_source": layer.source or "",
            "line": line, "target": target},
        lambda v: {"present": v is not None, "fields": sorted(v or ())},
        lambda rv, a: (lambda out: (out["err"], {"present": out["present"],
                                                 "fields": out["fields"]}))(
            rv.merge_replacement_open(
                a["base_present"], a["base"], a["repl_present"], a["repl"],
                a["layer_name"], a["layer_source"], a["line"], a["target"]))),
    "require_granted": (
        comp, "_require_granted",
        lambda label, requires, allowed, doc, line, where: {
            "label": label, "needs": list(requires), "allowed": list(allowed),
            "doc": doc, "line": line, "where": where},
        lambda v: None,
        lambda rv, a: _plain(rv.require_granted(
            a["label"], a["needs"], a["allowed"], a["doc"], a["line"], a["where"]))),
    "check_granted": (
        comp, "_check_granted",
        lambda row, header, doc: {
            "label": row.label, "present": row.granted is not None,
            "granted": [key for key, _ in row.granted or ()],
            "needs": list(header.requires), "doc": doc, "line": row.line},
        lambda v: {"present": v is not None, "allowed": list(v or ())},
        lambda rv, a: (lambda out: (out["err"], {"present": out["present"],
                                                 "allowed": out["allowed"]}))(
            rv.check_granted(a["label"], a["present"], a["granted"], a["needs"],
                             a["doc"], a["line"]))),
    "check_claims": (
        comp, "_check_claims",
        lambda row, header, doc, rel: {
            "label": row.label,
            "claims": [{"name": key, "line": line} for key, line in row.claims],
            "header_name": header.name, "serves": list(header.provides),
            "realms": _key_realms(header.realms.items()), "doc": doc, "rel": rel},
        lambda v: {"claims": _key_realms(v[0]), "extra": _key_realms(v[1])},
        lambda rv, a: (lambda out: (out["err"], {"claims": out["claims"],
                                                 "extra": out["extra"]}))(
            rv.check_claims(a["label"], a["claims"], a["header_name"], a["serves"],
                            a["realms"], a["doc"], a["rel"]))),
    "check_open_reach": (
        comp, "_check_open_reach",
        lambda row, header, doc, rel: {
            "label": row.label, "open_present": row.open is not None,
            "opened": [{"name": n, "line": ln} for n, ln in row.open or ()],
            "reach_present": row.reach is not None,
            "reach": [{"name": n, "bound": b, "line": ln} for n, b, ln in row.reach or ()],
            "header_name": header.name, "cfg_fields": list(header.config),
            "doc": doc, "rel": rel},
        lambda v: {"open_present": v[0] is not None, "open_fields": sorted(v[0] or ()),
                   "reach_present": v[1] is not None, "reach": _bounds(v[1])},
        lambda rv, a: (lambda out: (out["err"], {
            "open_present": out["open_present"], "open_fields": out["open_fields"],
            "reach_present": out["reach_present"], "reach": out["reach"]}))(
            rv.check_open_reach(
                a["label"], a["open_present"], a["opened"], a["reach_present"],
                a["reach"], a["header_name"], a["cfg_fields"], a["doc"], a["rel"]))),
    "check_seam_through": (
        comp, "_check_seam_through",
        lambda service, seam, doc: {"svc": _svc(service), "through": list(seam.through or ()),
                                    "label": seam.label, "line": seam.line, "doc": doc},
        lambda v: None,
        lambda rv, a: _plain(rv.check_seam_through(
            a["svc"], a["through"], a["label"], a["line"], a["doc"]))),
    "seam_reach_ceiling": (
        comp, "_seam_reach_ceiling",
        lambda service: {"svc": _svc(service)},
        lambda v: {"bounded": v is not None, "caps": sorted(v or ())},
        lambda rv, a: (_OK, rv.seam_reach_ceiling(a["svc"]))),
    "refuse_shipped_look_alike": (
        comp, "_refuse_shipped_look_alike",
        lambda rel, written, doc, line, what: {
            "rel": rel, "written": written, "doc": doc, "line": line, "what": what},
        lambda v: None,
        lambda rv, a: _plain(rv.refuse_shipped_look_alike(
            a["rel"], a["written"], a["doc"], a["line"], a["what"]))),
    "row_trust": (
        comp, "row_trust",
        lambda row: {"provenance": [{"level": lvl, "op": op}
                                    for lvl, _layer, op in row.provenance]},
        lambda v: v,
        lambda rv, a: (_OK, rv.row_trust(a["provenance"]))),
    "claim_str": (
        comp, "claim_str",
        lambda claim: {"key": claim[0], "in_realm": claim[1] is not None,
                       "rlm": claim[1] or ""},
        lambda v: v,
        lambda rv, a: (_OK, rv.claim_str(a["key"], a["in_realm"], a["rlm"]))),
    "qualified": (
        comp, "qualified",
        lambda origin, label: {"origin": origin, "label": label},
        lambda v: v,
        lambda rv, a: (_OK, rv.qualified(a["origin"], a["label"]))),
    "synth_path": (
        comp, "_synth_path",
        lambda origin, label: {"origin": origin, "label": label},
        lambda v: v,
        lambda rv, a: (_OK, rv.synth_path(a["origin"], a["label"]))),
    "synth_host_path": (
        comp, "_synth_host_path",
        lambda origin, label: {"origin": origin, "label": label},
        lambda v: v,
        lambda rv, a: (_OK, rv.synth_host_path(a["origin"], a["label"]))),
    "synth_seam_path": (
        comp, "_synth_seam_path",
        lambda origin, label: {"origin": origin, "label": label},
        lambda v: v,
        lambda rv, a: (_OK, rv.synth_seam_path(a["origin"], a["label"]))),
    "seam_inner_key": (
        comp, "_seam_inner_key",
        lambda key: {"key": key},
        lambda v: v,
        lambda rv, a: (_OK, rv.seam_inner_key(a["key"]))),
    "dedupe": (
        comp, "_dedupe",
        lambda keys: {"keys": list(keys)},
        lambda v: list(v),
        lambda rv, a: (_OK, rv.dedupe(a["keys"]))),
}

_ORIGINALS = {key: getattr(spec[0], spec[1]) for key, spec in SPECS.items()}


def _reference(key: str, *args, **kwargs):
    """One call of the reference as a record: its encoded arguments and what it
    answered. Returns `(record or None, outcome)`; the record is None for an
    input the port's signature does not take."""
    _module, _attr, encode_args, encode_out, _port = SPECS[key]
    try:
        encoded = encode_args(*args, **kwargs)
    except _Skip:
        encoded = None
    try:
        value = _ORIGINALS[key](*args, **kwargs)
    except RevlError as error:
        refusal = {"refused": True, "doc": error.filename, "line": error.line,
                   "message": error.message, "hint": error.hint or ""}
        outcome = ("raise", error)
        want = {"err": refusal, "value": None}
    except ValueError as error:
        if key != "normalize_pin":
            raise
        outcome = ("raise", error)
        want = {"err": {"refused": True, "doc": "", "line": 0, "message": str(error),
                        "hint": ""}, "value": None}
    else:
        outcome = ("return", value)
        want = {"err": _OK, "value": encode_out(value)}
    record = None if encoded is None else {"fn": key, "args": encoded, "want": want}
    return record, outcome


def _port(rv, record: dict) -> dict:
    refusal, value = SPECS[record["fn"]][4](rv, record["args"])
    return {"err": refusal, "value": None if refusal["refused"] else value}


def _install_recorder(sink: set) -> None:
    for key, (module, attr, *_rest) in SPECS.items():
        original = _ORIGINALS[key]

        def recorded(*args, _key=key, **kwargs):
            record, (how, what) = _reference(_key, *args, **kwargs)
            if record is not None:
                sink.add(_j(record))
            if how == "raise":
                raise what
            return what

        wrapper = functools.wraps(original)(recorded)
        for holder in (synth, comp, tls_pin):
            if getattr(holder, attr, None) is original:
                setattr(holder, attr, wrapper)
        assert getattr(module, attr) is wrapper


def _record_main(argv: list) -> int:
    out, files = argv[0], argv[1:]
    sink: set = set()
    _install_recorder(sink)
    code = pytest.main(["-q", "-p", "no:cacheprovider", "-o", "addopts=", *files])
    Path(out).write_text("\n".join(sorted(sink)) + "\n", encoding="utf-8")
    return int(code)


# ------------------------------------------------------------------ fixtures

@pytest.fixture(scope="module")
def rv():
    ir = compile_files([str(ROOT / "selfhost" / "composition.rvl")])
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_composition", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_composition.py", "exec"), namespace)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return types.SimpleNamespace(**namespace)


@pytest.fixture(scope="module")
def recorded(tmp_path_factory) -> list:
    out = tmp_path_factory.mktemp("selfhost_composition") / "calls.jsonl"
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    done = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--record", str(out),
         *RECORDED_TESTS], cwd=ROOT, env=env, capture_output=True, text=True)
    assert out.exists(), done.stdout[-2000:] + done.stderr[-2000:]
    return [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line]


def _undecided_authority(text: str) -> bool:
    return any(ch in "[]" or ord(ch) > 126 for ch in text)


def _left_out(record: dict) -> bool:
    """A peer address or a pin that ends in a line feed is not compared; the
    port's own answer on it is in `test_the_port_reads_the_whole_text`."""
    args = record["args"]
    if record["fn"] == "check_address":
        return args["host"].endswith("\n")
    if record["fn"] in ("check_pin", "normalize_pin"):
        return args["pin"].endswith("\n")
    return False


def _compare(rv, records: list) -> dict:
    """Replay records through the port. Returns counts; fails on any
    difference that is not the asserted `host_of` narrowing."""
    counts = {"same": 0, "refusals": 0, "undecided": 0, "left_out": 0}
    for record in records:
        if _left_out(record):
            counts["left_out"] += 1
            continue
        got = _port(rv, record)
        want = record["want"]
        if _j(got) == _j(want):
            counts["same"] += 1
            counts["refusals"] += want["err"]["refused"]
            continue
        key, args = record["fn"], record["args"]
        if key == "host_of" and got["value"] == {"status": 2, "host": ""}:
            assert _undecided_authority(args["value"]), record
        elif key in ("check_reach_bounds", "merge_replacement_reach") \
                and got["err"]["refused"] and _UNDECIDED in got["err"]["message"]:
            texts = [b["bound"] for b in args.get("reach", [])] \
                + [b["bound"] for b in args.get("base", []) + args.get("repl", [])] \
                + [c["text"] for c in args.get("cfg", [])]
            assert any(_undecided_authority(t) for t in texts), record
        else:
            raise AssertionError(
                f"{key} differs\n args: {_j(args)}\n want: {_j(want)}\n  got: {_j(got)}")
        counts["undecided"] += 1
    return counts


def _records(key: str, calls) -> list:
    out = []
    for call in calls:
        args, kwargs = call if isinstance(call, tuple) and len(call) == 2 \
            and isinstance(call[1], dict) else (call, {})
        record, _ = _reference(key, *args, **kwargs)
        assert record is not None, (key, call)
        out.append(record)
    return out


_WHERE = {"doc": "app.rvl", "line": 7, "label": "billing"}


# ---------------------------------------------------- the existing tests' calls

def test_every_call_of_the_existing_tests_agrees(rv, recorded):
    by_fn: dict = {}
    for record in recorded:
        by_fn.setdefault(record["fn"], []).append(record)
    # the checks the existing tests are known to reach; a recorder that
    # silently stopped wrapping one would otherwise pass on nothing
    for key in ("check_remotable", "check_address", "check_transport", "check_pin",
                "check_seam_kind", "check_decidable", "check_hostable",
                "check_a2a_method", "classify_task_ops", "check_claims",
                "check_granted", "check_open_reach", "check_reach_bounds",
                "merge_replacement_reach", "merge_replacement_open", "host_of",
                "cap_token", "require_granted", "check_seam_through"):
        assert by_fn.get(key), f"no recorded call of {key}"
    counts = _compare(rv, recorded)
    assert counts["refusals"] > 0
    assert counts["same"] + counts["undecided"] + counts["left_out"] == len(recorded)


# ------------------------------------------------------------------- tables

def test_tables_are_equal(rv):
    assert rv.synth_kinds() == list(synth.KINDS)
    assert rv.seam_kinds() == list(synth.SEAM_KINDS)
    assert rv.bound_transports() == list(synth.BOUND_TRANSPORTS)
    assert {k: rv.observer_method(k) for k in synth.SEAM_KINDS} == synth.OBSERVER_METHOD
    assert rv.observer_method("rewrite") == ""
    assert rv.host_shim_names() == list(synth.HOST_SHIMS)
    for name, shim in synth.HOST_SHIMS.items():
        assert _j(rv.host_shim(name)) == _j(_shim(shim))
    assert rv.host_shim("Nope")["found"] is False
    assert rv.task_suffixes() == list(a2a_task.SUFFIXES)
    for suffix in a2a_task.SUFFIXES:
        assert rv.task_return_type(suffix) == a2a_task.RETURN_TYPE[suffix]
        assert rv.task_params(suffix) == [
            {"name": n, "ty": t} for n, t in a2a_task.PARAMS[suffix]]
        assert rv.task_op_name("run", suffix) == a2a_task.op_name("run", suffix)
    assert rv.task_hint() == synth._task_hint()
    assert rv.pin_hex_len() == tls_pin.PIN_HEX_LEN
    assert rv.project_origin() == comp.PROJECT_ORIGIN


# ---------------------------------------------------- strings: hand and seeded

_HOST_PIECES = ["http", "https", "HTTP", "a2a+h", "1a", "://", "//", ":", "@", "/", "?",
                "#", "%", "a", "B", "example.com", "EXAMPLE.org", "10.0.0.1", "8443",
                "0080", "65535", "65536", "99999999", "0", ".", "-", "_", "+", "user",
                "pw", " ", "\\", "\t", "\n", "\x7f", "é", "[", "]", "::1", "x"]


def _seeded(pieces: list, count: int, seed: int, most: int = 6) -> list:
    rng = random.Random(seed)
    return ["".join(rng.choice(pieces) for _ in range(rng.randint(0, most)))
            for _ in range(count)]


_HOSTS = [
    "", "billing.internal", "billing.internal:8443", "Billing.Internal:8443",
    "https://billing.internal:8443/v1?x=1#f", "https://billing.internal",
    "http://user:pw@billing.internal:80/", "user@billing.internal", "//billing.internal",
    "billing.internal:", "billing.internal:0", "billing.internal:00080",
    "billing.internal:65535", "billing.internal:65536", "billing.internal:-1",
    "billing.internal:80a", ":8443", "http://:8443", "http:///path", "a:b://c",
    "//x://y", "1a://host", "ht*tp://host", "host/path?x=a://b", "Foo%Bar:1",
    "a b", "a\\b", "a\tb", "host\n", "\x7fhost", "[::1]", "[::1]:8443",
    "http://[::1]:8443/x", "[::1", "::1]", "a[b]:80", "héllo.example", "host/é",
    "http://host/[x]", "billing.internal:" + "0" * 4000 + "80",
    "billing.internal:" + "0" * 4301, "billing.internal:" + "9" * 4301,
    "x" * 300 + ".example:1", "HTTPS://UPPER.EXAMPLE:443", "a.b.c.d:1/2:3@4",
]


def test_host_of_reads_what_the_reference_reads(rv):
    values = _HOSTS + _seeded(_HOST_PIECES, 6000, seed=424)
    counts = _compare(rv, _records("host_of", [(v,) for v in values]))
    # the narrowing is the exception, and it never turns into an accepted host
    assert counts["same"] > 5 * counts["undecided"] > 0
    for value in values:
        got = rv.host_of(value)
        if got["status"] == 1:
            assert comp._host_of(value) == got["host"]


def test_reach_bounds_and_replacement_merges_agree(rv):
    layer = types.SimpleNamespace(name="ops", source="layers/ops.rvl")
    anon = types.SimpleNamespace(name="ops", source="")
    bounds = ["api.example.com", "api.example.com:443", "https://API.example.com:443/v1",
              "other.example", "not a host", "[::1]:443", ""]
    values = bounds + ["https://api.example.com/x", "api.example.com:443/y", "it's",
                       'q"uote', "back\\slash", "tab\there", "nul\x00", "é.example",
                       7, 7.5, True, None, ["a"], {"$kind": "X"}]
    reach_calls, merge_calls, open_calls = [], [], []
    for bound in bounds:
        for value in values:
            reach_calls.append(("billing", {"endpoint": value, "other": "x"},
                                {"endpoint": bound, "absent": "a.example"},
                                "app.rvl", 9, "layer `ops`"))
        for other in bounds:
            for which in (layer, anon):
                merge_calls.append(({"endpoint": bound, "keep": "k.example"},
                                    {"endpoint": other, "added": "n.example"},
                                    which, 4, ".::@billing"))
    reach_calls += [("b", {"endpoint": "x"}, None, "d", 1, "w"),
                    ("b", {"endpoint": "x"}, {}, "d", 1, "w")]
    merge_calls += [(None, None, layer, 1, "t"), ({}, {}, layer, 1, "t"),
                    ({"a": "h"}, None, layer, 1, "t"), (None, {"a": "h"}, layer, 1, "t")]
    sets = [None, set(), {"a"}, {"a", "b"}, {"b", "c", "a"}, {"z"}]
    for base in sets:
        for repl in sets:
            for which in (layer, anon):
                open_calls.append((base, repl, which, 5, ".::@billing"))
    counts = _compare(rv, _records("check_reach_bounds", reach_calls)
                      + _records("merge_replacement_reach", merge_calls)
                      + _records("merge_replacement_open", open_calls))
    assert counts["refusals"] > 50
    assert counts["same"] > 3 * counts["undecided"] > 0


_ADDRESS_PIECES = ["billing", ".internal", ":8443", ":", "8", "123456", "@", "/", "://",
                   "[", "]", "::1", "fe80", ".", "-", "_", "A", "z", "0", " ", "\n", "é",
                   "\r", "\u2028", "g", "%"]

_ADDRESSES = ["billing.internal:8443", "billing.internal", "b", "B-1.x", "-bad", "bad-",
              "a..b", "[::1]", "[::1]:8443", "[]", "[::g]", "[::1]x", "[::1]:", "a:",
              "a:123456", "a:1:2", "user@host", "user:pw@host:1", "https://host",
              "host/path", "host\n", "host\n\n", "\nhost", "host:1\n", "[::1]\n", "",
              "two\nlines", "a\u2028b", "a\r\nb", "h\u00e9llo"]


def test_peer_address_transport_and_pin_agree(rv):
    addresses = _ADDRESSES + _seeded(_ADDRESS_PIECES, 3000, seed=439)
    hexes = "0123456789abcdefABCDEF"
    rng = random.Random(2719)
    pins = [None, "", "ab" * 32, "AB" * 32, "\n" + "ab" * 32, "ab" * 31, "ab" * 33, "g" * 64, "ab" * 31 + "a ",
            "it's", 'say "x"', "both ' and \"", "back\\slash", "tab\tcr\rnl\n",
            "nul\x00del\x7f", "caf\u00e9 \u03bb \u4e2d", "\u00a0\u00ad\u2028\u2029\x85"]
    pins += ["".join(rng.choice(hexes) for _ in range(rng.choice([63, 64, 64, 64, 65])))
             for _ in range(300)]
    pins += _seeded(list(hexes) + ["\n", "'", '"', "\\", " ", "z"], 300, seed=7, most=70)
    records = (
        _records("check_address", [((a,), _WHERE) for a in addresses])
        + _records("cap_token", [(a,) for a in addresses + _HOSTS])
        + _records("check_transport", [((t,), _WHERE) for t in (
            None, "a2a", "a2a_rest", "grpc", "", "A2A", "a2a ", "canonical")])
        + _records("check_pin", [((p,), _WHERE) for p in pins])
        + _records("normalize_pin", [(p,) for p in pins if p is not None])
        + _records("check_long_running", [
            ((a, r, b), dict(_WHERE, transport=t))
            for a in (True, False) for r in (True, False) for b in (True, False)
            for t in (None, "a2a", "a2a_rest", "grpc")])
        + _records("check_seam_kind", [((k,), _WHERE) for k in (
            "observe", "decide", "rewrite", "", "Observe")]))
    counts = _compare(rv, records)
    assert counts["undecided"] == 0 and counts["refusals"] > 500


def test_the_port_reads_the_whole_text(rv):
    """A pin is 64 hex digits and a peer address is an authority, with nothing
    after it."""
    pin = "ab" * 32
    assert rv.normalize_pin(pin) == {"ok": True, "pin": pin, "message": ""}
    for text in (pin + "\n", pin + "\n\n", pin + " ", pin + "\r\n", "AB" * 32 + "\n"):
        assert rv.normalize_pin(text)["ok"] is False, text
        checked = rv.check_pin(True, text, "app.rvl", 7, "billing")
        assert checked["err"]["refused"] and not checked["present"], text
    assert not rv.check_address("billing.internal:8443", "app.rvl", 7, "billing")["refused"]
    for text in ("billing.internal:8443\n", "billing.internal\n", "b\n", "[::1]\n",
                 "[::1]:8443\n", "billing.internal:8443\n\n", "billing.internal\r\n"):
        assert rv.check_address(text, "app.rvl", 7, "billing")["refused"], text


def test_inputs_with_no_reference_counterpart_are_refused(rv):
    """The port takes lists where the reference holds mappings and sets. A list
    that repeats a field name is refused, and an open set passed as absent is
    absent whatever list comes with it."""
    layer = types.SimpleNamespace(name="ops", source="layers/ops.rvl")

    def text(name, value):
        return {"name": name, "is_text": True, "text": value, "shown": repr(value)}

    def bound(field, value):
        return {"field": field, "bound": value}

    good = rv.check_reach_bounds("b", [text("e", "a.example")], [bound("e", "a.example")],
                                 "app.rvl", 9, "layer `ops`")
    assert not good["refused"]
    for cfg, reach in (
            ([text("e", "a.example"), text("e", "evil.example")], [bound("e", "a.example")]),
            ([text("e", "evil.example"), text("e", "a.example")], [bound("e", "a.example")]),
            ([text("e", "a.example")], [bound("e", "a.example"), bound("e", "evil.example")]),
            ([text("e", "a.example"), text("e", "a.example")], []),
            ([text("x", "1"), text("e", "a.example"), text("x", "2")], [])):
        got = rv.check_reach_bounds("b", cfg, reach, "app.rvl", 9, "layer `ops`")
        assert got["refused"] and "more than once" in got["message"], (cfg, reach)
        assert (got["doc"], got["line"]) == ("app.rvl", 9)

    merged = rv.merge_replacement_reach([bound("e", "a.example")], [bound("e", "a.example")],
                                        "ops", "layers/ops.rvl", 4, ".::@b")
    assert not merged["err"]["refused"] and merged["reach"] == [bound("e", "a.example")]
    for base, repl in (
            ([bound("e", "a.example")], [bound("e", "a.example"), bound("e", "evil.example")]),
            ([bound("e", "a.example")], [bound("e", "evil.example"), bound("e", "a.example")]),
            ([bound("e", "a.example"), bound("e", "evil.example")], [bound("e", "a.example")]),
            ([bound("e", "a.example"), bound("e", "a.example")], [])):
        got = rv.merge_replacement_reach(base, repl, "ops", "layers/ops.rvl", 4, ".::@b")
        assert got["err"]["refused"] and "more than once" in got["err"]["message"], (base, repl)
        assert not got["present"] and got["reach"] == []

    # base open set absent: the list that comes with it is not read
    want = _reference("merge_replacement_open", None, {"x"}, layer, 5, ".::@b")[0]["want"]
    assert want["err"]["refused"]
    for stray in ([], ["x"], ["x", "y"]):
        got = rv.merge_replacement_open(False, stray, True, ["x"], "ops", "layers/ops.rvl",
                                        5, ".::@b")
        assert _j(got["err"]) == _j(want["err"]), stray
        kept = rv.merge_replacement_open(False, stray, False, [], "ops", "layers/ops.rvl",
                                         5, ".::@b")
        assert kept == {"err": _OK, "present": False, "fields": []}, stray


_SPELLINGS = ["Str", "Int", "Int32", "Float", "Bool", "Bytes", "Unit", "", " Str ",
              "Opt[Str]", "List[Int]", "Opt[List[Int32]]", "List[Opt[List[Bool]]]",
              "Result[Str, Str]", "Result[Str,Str]", "Result[Bytes, Str]",
              "Result[Opt[Str], Str]", "Result[Map[Str, Int], Str]", "Result[Str]",
              "Result[Str, Str, Str]", "Result[, Str]", "Result[Str,]", "Result[]",
              "Map[Str, List[Int]]", "Opt[Str, Int]", "List[]", "[", "]", "[]", "A[B",
              "A]B[", "Opt [ Str ]", "\u00a0Str\u2003", "Opt[Str]]", "Opt[[Str]",
              "List[Rec]", "TaskRef", "(Int) -> Str", "Fn[(A, B)]", "Opt[Str] "]


def test_type_spellings_and_names_agree(rv):
    names = ["Billing", "billing_api", "BillingAPI", "billing-api v2", "__x__", "",
             "9lives", "a.b.c", "caf\u00e9", "\u00c9cole", "A", "a__b", " spaced out ",
             "net.peer", "10.0.0.1", "[::1]:8443", "user:pw@Host.Example:1/x"]
    names += _seeded(["a", "B", "9", "_", "-", ".", " ", "\u00e9", ":", "/", "@", "[",
                      "]", "://"], 1500, seed=11)
    records = []
    for key in ("type_head", "projectable"):
        records += _records(key, [(s,) for s in _SPELLINGS])
    for key in ("snake", "pascal", "cap_token"):
        records += _records(key, [(n,) for n in names])
    refs = [("app.rvl", 3, "billing", "charge", what, s)
            for what in ("parameter `amount`", "the return") for s in _SPELLINGS[:8]]
    for ref in refs:
        with pytest.raises(RevlError) as caught:
            synth._refuse_type(*ref)
        error = caught.value
        assert rv.refuse_type(*ref) == {
            "refused": True, "doc": error.filename, "line": error.line,
            "message": error.message, "hint": error.hint}
    assert _compare(rv, records)["same"] == len(records)


def test_row_helpers_agree(rv):
    row = types.SimpleNamespace

    def a_header(name, provides, requires, config, realms):
        return types.SimpleNamespace(name=name, provides=provides, requires=requires,
                                     config=config, realms=realms, realm_of=realms.get)

    header = a_header("Billing", {"billing": 1, "audit": 2, "extra": 3},
                      {"db": 1, "clock": 2}, {"endpoint": 1, "retries": 2},
                      {"audit": "secure", "extra": None})
    bare = a_header("Bare", {}, {}, {}, {})
    records = []
    for hdr in (header, bare):
        for claims in ([], [("billing", 4)], [("audit", 5), ("billing", 6)],
                       [("nope", 7)], [("billing", 4), ("gone", 8)]):
            records += _records("check_claims", [
                (row(label="b", claims=claims), hdr, "app.rvl", "billing.rvl")])
        for granted in (None, [], [("db", 3)], [("db", 3), ("clock", 4)],
                        [("clock", 4), ("other", 5)]):
            records += _records("check_granted", [
                (row(label="b", granted=granted, line=9), hdr, "app.rvl")])
        for opened in (None, [], [("endpoint", 3)], [("retries", 3), ("endpoint", 4)],
                       [("endpoint", 3), ("nope", 5)]):
            for reach in (None, [], [("endpoint", "api.example:443", 6)],
                          [("endpoint", "a.example", 6), ("endpoint", "b.example", 7)],
                          [("retries", "x", 6), ("nope", "y", 8)]):
                records += _records("check_open_reach", [
                    (row(label="b", open=opened, reach=reach), hdr, "app.rvl",
                     "billing.rvl")])
    for needs in ([], ["db"], ["db", "clock"], {"clock": 1, "queue": 2}):
        for allowed in ([], ["db"], ["db", "clock"]):
            records += _records("require_granted", [
                ("@b", needs, allowed, "app.rvl", 3, "its `granted` clause")])
    for rel in ("stdlib:http.rvl", "stdlib/http.rvl", "", "stdlib:"):
        records += _records("refuse_shipped_look_alike", [
            (rel, "./x.rvl", "app.rvl", 2, "row source")])
    for prov in ([], [(0, "<base>", "row")], [(1, "stack", "add")],
                 [(0, "<base>", "row"), (1, "s", "configure")],
                 [(0, "<base>", "row"), (1, "s", "replace")],
                 [(1, "s", "replace"), (2, "site", "configure")],
                 [(1, "s", "add"), (2, "site", "replace")]):
        records += _records("row_trust", [(row(provenance=prov),)])
    for origin in (".", "vendor_a", ""):
        for key in ("qualified", "synth_path", "synth_host_path", "synth_seam_path"):
            records += _records(key, [(origin, "billing")])
    records += _records("claim_str", [(("billing", None),), (("billing", "secure"),)])
    records += _records("seam_inner_key", [("billing",), ("",)])
    records += _records("dedupe", [([],), (["a", "b", "a", "c", "b"],)])
    counts = _compare(rv, records)
    assert counts["undecided"] == 0 and counts["refusals"] > 20


# ------------------------------------------------------------ corpus sample

def _corpus_services() -> list:
    files = []
    for top in ("examples", "stdlib", "bench", "tests/fixtures"):
        for path in sorted((ROOT / top).rglob("*.rvl")):
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if "\nservice " in "\n" + text or "\npub service " in "\n" + text:
                files.append(path)
    assert len(files) > 200, len(files)
    services = []
    for path in files[::5]:
        try:
            services += parse_file(str(path)).services
        except RevlError:
            continue
    return services


def _service_records(service) -> list:
    methods = list(service.methods.items())
    shims = [synth.HOST_SHIMS.get(service.name), synth.HOST_SHIMS["Server"]]
    caps = [c for _, m in methods for c in (m.capabilities or ())]
    records = []
    for on_failure in ("withdraw", "result"):
        records += _records("check_remotable", [
            ((service,), dict(_WHERE, on_failure=on_failure, on_failure_line=11))])
    records += _records("check_decidable", [((service,), _WHERE)])
    records += _records("check_hostable", [((service, s), _WHERE) for s in shims])
    records += _records("classify_task_ops", [((service,), _WHERE)])
    records += _records("seam_reach_ceiling", [(service,)])
    for through in ([], caps[:1], caps[:1] + ["net.elsewhere"], ["net.elsewhere"]):
        seam = types.SimpleNamespace(through=through, label="watch", line=12)
        records += _records("check_seam_through", [(service, seam, "app.rvl")])
    for op, method in methods:
        for in_band in (False, True):
            records += _records("check_a2a_method", [
                ((service, op, method, in_band), dict(_WHERE, transport="a2a"))])
        for spelling in [method.returns or ""] + [t for _, t in method.params]:
            records += _records("type_head", [(spelling,)])
            records += _records("projectable", [(spelling,)])
    return records


def _shape(message: str) -> str:
    """A refusal message with every quoted name and number blanked."""
    return re.sub(r"\d+", "N", re.sub(r"`[^`]*`", "`_`", message))


def _hand_services() -> list:
    def method(name, params, returns, emission=True, async_=False, capabilities=None):
        return types.SimpleNamespace(name=name, params=params, returns=returns,
                                     emission=emission, async_=async_,
                                     capabilities=capabilities)

    def service(name, *methods):
        return types.SimpleNamespace(name=name, methods={m.name: m for m in methods})

    task = [method("run_start", [("message", "Str")], "TaskRef"),
            method("run_poll", [("task", "TaskRef")], "TaskEvent"),
            method("run_reply", [("task", "TaskRef"), ("message", "Str")], "TaskEvent"),
            method("run_cancel", [("task", "TaskRef")], "Unit")]
    other = [method(m.name.replace("run", "other"), m.params, m.returns) for m in task]
    return [
        service("Empty"),
        service("Plain", method("ask", [("m", "Str")], "Str", emission=False)),
        service("Async", method("ask", [("m", "Str")], "Str", emission=False, async_=True)),
        service("Text", method("ask", [("m", "Str")], "Str")),
        service("File", method("ask", [("m", "Bytes")], "Bytes")),
        service("Band", method("ask", [("m", "Str")], "Result[Bytes, Str]"),
                method("tell", [("m", "Bytes")], "Result[Str, Str]")),
        service("BadBand", method("ask", [("m", "Str")], "Result[Str, Int]")),
        service("Wide", method("ask", [("a", "Str"), ("b", "Str")], "Str")),
        service("None", method("ask", [], None)),
        service("Rec", method("ask", [("m", "Order")], "Order")),
        service("Tasks", *task),
        service("TwoTasks", *(other[1:] + task + other[:1])),
        service("PollFirst", task[1], task[0], task[2], task[3]),
        service("Missing", task[0], task[1]),
        service("WrongParams", method("run_start", [("task", "TaskRef")], "TaskRef"),
                *task[1:]),
        service("WrongReturn", task[0], method("run_poll", [("task", "TaskRef")], "Str"),
                *task[2:]),
        service("NoParams", method("run_start", [], "TaskRef"), *task[1:]),
        service("Stray", *task, method("status", [], "Str")),
        service("Suffix", method("_start", [("message", "Str")], "TaskRef")),
        service("Server", method("get", [("p", "Str")], "Unit",
                                 capabilities=("host.server.get",)),
                method("post", [("p", "Str")], "Unit", capabilities=("host.server.post",))),
        service("Server", method("get", [("p", "Str")], "Unit")),
        service("Server", method("get", [("p", "Str")], "Unit",
                                 capabilities=("host.server.post", "net.x"))),
        service("Server", method("fetch", [("p", "Str")], "Unit", capabilities=("net.x",))),
        service("Server", method("fetch", [("p", "Str")], "Unit", capabilities=())),
        service("Server", method("get", [("p", "Str")], "Unit", emission=False)),
        service("Mixed", method("a", [("m", "Str")], "Result[Str, Str]",
                                capabilities=("net.b", "net.a")),
                method("b", [("m", "Str")], "Str", emission=False, async_=True,
                       capabilities=("net.ignored",)),
                method("c", [("m", "Str")], "Result[Str, Str]", capabilities=("net.a",))),
        service("Bare", method("a", [("m", "Str")], "Result[Str, Str]",
                               capabilities=("net.a",)),
                method("b", [("m", "Str")], "Result[Str, Str]")),
    ]


def test_every_service_check_agrees_on_hand_services(rv):
    records = [r for service in _hand_services() for r in _service_records(service)]
    counts = _compare(rv, records)
    assert counts["undecided"] == 0 and counts["refusals"] > 100
    # every refusal a service check can raise is reached: 3 of check_remotable,
    # 1 of check_decidable, 4 of check_hostable, 4 of the Task classification
    # (its duplicate-operation refusal needs two methods of one name, which a
    # service cannot hold), 4 of the A2A method shape, 1 of the seam ceiling
    shapes = {r["fn"] + ": " + _shape(r["want"]["err"]["message"])
              for r in records if r["want"]["err"]["refused"]}
    assert len(shapes) >= 17, sorted(shapes)  # a site counts once per wording


def test_every_service_check_agrees_on_a_corpus_sample(rv):
    services = _corpus_services()
    assert len(services) > 40, len(services)
    records = [r for service in services for r in _service_records(service)]
    counts = _compare(rv, records)
    assert counts["undecided"] == 0
    assert counts["same"] == len(records) > 1000


if __name__ == "__main__":
    assert sys.argv[1] == "--record", sys.argv
    sys.exit(_record_main(sys.argv[2:]))
