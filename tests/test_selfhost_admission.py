"""The self-hosted admission gate (selfhost/admission.rvl, self-host rewrite
wave 2, #84): compiled by revl, emitted through the python backend, executed,
and cross-checked against the reference src/revl/admission.py.

Class: oracle. The reference stays until the reference wave deletes it.

What is held equal:

* the type relation the gate rests on (`typecheck.compatible` with no
  declared-type table), over generated and hostile spellings;
* the service relation: equality, the drift a replacement makes, the running
  components that touch a service, and the admission verdict with the whole
  refusal (file, line, message, hint, code, category, why-trace), byte for byte;
* the state hand-off relation, its detail text and its refusal;
* the withdrawn-provision refusal;
* every argument list the gate was handed while the reference's own admission
  tests ran (tests/fixtures/selfhost_admission_corpus.json: file names cut to
  their base name, the checker's own entries dropped from the type tables),
  and the calls a few compilations make here.

A refusal is compared as the arguments the reference hands `RevlError`, so the
rewrite `RevlError` applies to its message stays on the host. Where the
reference faults on an input (an `IndexError` inside the type relation, say)
the port has to refuse: a fault is not an admission.

The negative corpus is `test_a_document_outside_the_domain_is_refused`: every
input there is one the port will not read, and it answers `{"input": ...}`.
"""

from __future__ import annotations

import importlib.util
import json
import random
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, admission, compile_source, lower  # noqa: E402
from revl.errors import source_spelling  # noqa: E402
from revl.typecheck import compatible  # noqa: E402

CORPUS = json.loads(
    (ROOT / "tests" / "fixtures" / "selfhost_admission_corpus.json")
    .read_text(encoding="utf-8"))

#: The reference faulted: whatever the port answers, it may not admit.
FAULT = object()


@pytest.fixture(scope="module")
def port() -> dict:
    ir = lower_selfhost()
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_admission", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime_dir = str(ROOT / "backends" / "python")
    added = runtime_dir not in sys.path
    if added:
        sys.path.insert(0, runtime_dir)
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_admission.py", "exec"), namespace)
    finally:
        if added:
            sys.path.remove(runtime_dir)
    return namespace


def lower_selfhost() -> dict:
    from revl import compile_files
    return compile_files([str(ROOT / "selfhost" / "admission.rvl")])


class _Refusal(Exception):
    """Stands in for `RevlError` inside the reference: keeps its arguments."""

    def __init__(self, filename, line, message, hint=None, code=None,
                 category=None, why=None):
        super().__init__(message)
        self.filename, self.line, self.message = filename, line, message
        self.hint, self.code, self.category, self.why = hint, code, category, why


@pytest.fixture(autouse=True)
def _keep_refusal_arguments(monkeypatch):
    monkeypatch.setattr(admission, "RevlError", _Refusal)


def _record(err) -> str:
    """The refusal as the port spells it."""
    return json.dumps({
        "filename": err.filename, "line": err.line, "message": err.message,
        "hint": err.hint, "code": err.code, "category": err.category,
        "why": {
            "kind": err.why.kind, "subject": err.why.subject,
            "shape": err.why.shape,
            "steps": [{"name": s.name, "kind": s.kind, "file": s.file,
                       "line": s.line, "detail": s.detail}
                      for s in err.why.steps],
        },
    })


def _gate(fn, *args, **kwargs):
    """A reference gate's verdict: "" admitted, the refusal text, or FAULT."""
    try:
        fn(*args, **kwargs)
    except (_Refusal, RevlError) as err:
        return _record(err)
    except Exception:  # noqa: BLE001 - a fault is a verdict here
        return FAULT
    return ""


def _value(fn, *args):
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001
        return FAULT


def _outside(ours: str) -> bool:
    """Is the port's answer its refusal of a document outside its domain?"""
    return ours.startswith("{") and list(json.loads(ours)) == ["input"]


def _same(theirs, ours: str, what) -> None:
    """The port's answer is the reference's; where the reference has no
    answer, the port refuses the document as outside its domain."""
    if theirs is FAULT:
        assert _outside(ours), (what, ours)
    else:
        assert ours == theirs, what


def _program(filename: str, lines: list) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        filename=filename,
        components=[types.SimpleNamespace(name=row["name"], line=row["line"])
                    for row in lines])


def _decl(name: str, spec: dict, line: int = 0):
    decl = admission._service_from_ir(name, spec)
    decl.line = line
    return decl


# ------------------------------------------------------------ the type relation

ATOMS = ["Int", "Str", "Float", "Int32", "Bool", "Any", "Never", "Value", "St",
         "Row", "T", "?T", "!poison", "Bytes", "Unit"]
ODD = ["", " ", "Opt", "List", "Map", "Async", "Fn", "->", "{}", "()", "[", "]",
       "Opt[]", "Opt[ ]", "(Int)", "Opt[Int", "Int]", "Fn[]", "Async[]", "{a}",
       "{a:}", "{:Int}", "() ->", "( ) -> Int", "(Int", "Int)", "Opt[Int] ",
       " Opt[Int]", "\tInt", "Int\x1f", "Int\x0b", "{a: Int, a: Str}",
       "{a: Int, a: Int}", "{a: Int, b: Int}", "(->) -> Int", "Fn[Int]",
       "Map[Str,]", "Map[,Str]", "[Int]", "(Int) ->(Str) -> Int", "{ }", "{",
       "}", "Value[Int]", "Never[Int]", "Opt[Opt]", "Async[Async[Int]]"]


def _spelling(rnd: random.Random, depth: int = 0, loose: bool = False) -> str:
    def gap() -> str:
        return rnd.choice(["", " ", "  ", "\t"]) if loose else ""

    def sub() -> str:
        return _spelling(rnd, depth + 1, loose)

    roll = rnd.random()
    if depth > 2 or roll < 0.38:
        return rnd.choice(ATOMS)
    if roll < 0.52:
        return f"Opt[{gap()}{sub()}{gap()}]"
    if roll < 0.60:
        return f"List[{sub()}]"
    if roll < 0.67:
        return f"Map[{sub()},{gap()} {sub()}]"
    if roll < 0.72:
        return f"Result[{sub()}, {sub()}]"
    if roll < 0.78:
        return f"Async[{sub()}]"
    if roll < 0.86:
        params = ", ".join(sub() for _ in range(rnd.randint(0, 2)))
        return f"({params}){gap()}->{gap()} {sub()}"
    if roll < 0.90:
        return "Fn[" + ", ".join(sub() for _ in range(rnd.randint(1, 3))) + "]"
    if roll < 0.96:
        fields = ", ".join(f"{rnd.choice('abc')}:{gap()} {sub()}"
                           for _ in range(rnd.randint(0, 3)))
        return "{" + fields + "}"
    return rnd.choice(ODD)


def _pairs(seed: int, count: int, loose: bool):
    rnd = random.Random(seed)
    for _ in range(count):
        left = _spelling(rnd, 0, loose)
        right = left if rnd.random() < 0.25 else _spelling(rnd, 0, loose)
        if loose and rnd.random() < 0.2:
            right = rnd.choice(["", " ", "\n"]) + right + rnd.choice(["", " "])
        yield left, right


def test_the_type_relation_is_the_reference_relation(port):
    check = port["type_compatible"]
    pairs = [*_pairs(11, 6000, False), *_pairs(12, 6000, True),
             *((a, b) for a in ODD + ATOMS for b in ODD + ATOMS),
             *((None, a) for a in ODD + ATOMS), *((a, None) for a in ODD + ATOMS),
             (None, None)]
    verdicts = {True: 0, False: 0, "fault": 0}
    for expected, actual in pairs:
        theirs = _value(compatible, expected, actual)
        verdicts["fault" if theirs is FAULT else theirs] += 1
        _same(theirs if theirs is FAULT else json.dumps(theirs),
              check(expected, actual), (expected, actual))
    # the corpus reaches both verdicts and the reference's own fault
    assert verdicts[True] > 1000 and verdicts[False] > 1000 and verdicts["fault"] > 0


# ------------------------------------------------------------ services

TYPES = [None, "Int", "Float", "Int32", "Str", "Opt[Int]", "Opt[Float]",
         "List[Int]", "List[Float]", "Any", "Never", "Value", "St",
         "(Int) -> Str", "(Float) -> Str", "Fn[Int, Str]", "{a: Int}",
         "{a: Float}", "Map[Str, Int]", "Async[Int]", "Result[Int, Str]", "?T",
         "", "Fn", "->", "List[Fn]", "List[->]", "(Fn) -> Int", "(->) -> Int"]
CAPS = [None, [], ["net"], ["net", "fs"], ["fs", "net"], ["db"]]
FLAGS = [True, False, None, 0, 1, "", "yes", [], {}]


def _method(rnd: random.Random) -> dict:
    spec: dict = {
        "params": [{"name": rnd.choice(["a", "b", "key", None]),
                    "type": rnd.choice(TYPES)}
                   for _ in range(rnd.randint(0, 3))],
        "returns": rnd.choice(TYPES),
        "emission": rnd.choice([True, False, False]),
        "async": rnd.choice([True, False, False, False]),
        "commutative": rnd.choice([True, False, False, False]),
        "capabilities": rnd.choice(CAPS),
    }
    if rnd.random() < 0.4:
        spec["witnessed"] = rnd.choice(CAPS)
    if rnd.random() < 0.1:
        spec["params"] = rnd.choice([None, []])
    return spec


def _service(rnd: random.Random) -> dict:
    names = [n for n in ("get", "put", "bump", "scan") if rnd.random() < 0.6]
    spec: dict = {"methods": {n: _method(rnd) for n in names}}
    if rnd.random() < 0.8:
        spec["commutative"] = rnd.choice([True, False, False, False])
    if not names and rnd.random() < 0.5:
        spec["methods"] = rnd.choice([None, {}])
    return spec


def _mutated(rnd: random.Random, old: dict) -> dict:
    """`old` with a few single edits, so every rule of the relation is the
    first one to fire for some pair."""
    new = json.loads(json.dumps(old))
    methods = new.get("methods") or {}
    for _ in range(rnd.randint(0, 2)):
        roll = rnd.random()
        name = rnd.choice(sorted(methods)) if methods else None
        if roll < 0.08:
            new["commutative"] = not new.get("commutative")
        elif roll < 0.16 or name is None:
            methods["extra"] = _method(rnd)
            new["methods"] = methods
        elif roll < 0.24:
            del methods[name]
        else:
            m = methods[name]
            params = m.get("params") or []
            if roll < 0.40 and params:
                rnd.choice(params)["type"] = rnd.choice(TYPES)
            elif roll < 0.46:
                m["params"] = params + [{"name": "more", "type": "Int"}]
            elif roll < 0.50 and params:
                rnd.choice(params)["name"] = "renamed"
            elif roll < 0.62:
                m["returns"] = rnd.choice(TYPES)
            elif roll < 0.70:
                m["emission"] = rnd.choice(FLAGS)
            elif roll < 0.78:
                m["witnessed"] = rnd.choice(CAPS)
            elif roll < 0.88:
                m["capabilities"] = rnd.choice(CAPS)
            elif roll < 0.94:
                m["async"] = rnd.choice(FLAGS)
            else:
                m["commutative"] = rnd.choice(FLAGS)
    if rnd.random() < 0.3 and methods:
        new["methods"] = dict(reversed(list(methods.items())))
    return new


def _service_pairs(seed: int, count: int):
    rnd = random.Random(seed)
    for _ in range(count):
        old = _service(rnd)
        yield old, (_service(rnd) if rnd.random() < 0.15 else _mutated(rnd, old))


def _drift_text(drift) -> str:
    if drift is None:
        return "null"
    return json.dumps({"method": drift.method, "kind": drift.kind,
                       "reason": drift.reason})


#: One phrase of each reason `_service_compatible` gives.
DRIFT_PHRASES = [
    "which reorders every provider's calls", "(A6 completeness)",
    "may still call it", "existing call sites pass",
    "but a running provider implements it at", "was untyped",
    "a value a consumer passes no longer fits", "` return changes from `",
    "no longer returns a value", "a consumer uses the result as",
    "becomes an `emission`", "is no longer an `emission`",
    "becomes a `witnessed` operation", "is no longer `witnessed`",
    "widens its emission capabilities", "widens its witnessed capabilities",
    "narrows its witnessed capabilities", "narrows its emission capabilities",
    "becomes `async`", "is no longer `async`", "adds its `commutative` promise",
    "drops its `commutative` promise", "the service adds", "the service drops",
]


def test_the_service_relation_is_the_reference_relation(port):
    seen: set[str] = set()
    counts = {"equal": 0, "compatible": 0, "drift": 0, "fault": 0}
    for old, new in _service_pairs(21, 5000):
        old_decl, new_decl = _decl("Store", old), _decl("Store", new)
        equal = admission._service_equal(new_decl, old_decl)
        assert port["service_same"](new, old) == json.dumps(equal), (new, old)
        counts["equal"] += equal
        for strict in (False, True):
            drift = _value(admission._service_compatible, new_decl, old_decl,
                           strict)
            _same(drift if drift is FAULT else _drift_text(drift),
                  port["service_drift"](new, old, strict), (new, old, strict))
            if drift is FAULT:
                counts["fault"] += 1
                continue
            counts["drift" if drift else "compatible"] += 1
            if drift:
                seen.update(p for p in DRIFT_PHRASES if p in drift.reason)
    assert sorted(seen) == sorted(DRIFT_PHRASES)
    # every verdict is reached, the reference's own fault among them
    assert counts["fault"] > 0, counts
    assert min(counts["equal"], counts["compatible"], counts["drift"]) > 300, counts


KEYS = ["store", "cache", "db", "log", "zz"]


def _key_list(rnd: random.Random):
    if rnd.random() < 0.15:
        return rnd.choice([None, []])
    keys = [k for k in KEYS if rnd.random() < 0.35]
    if rnd.random() < 0.15:
        # a lowered component spells its keys as a record, key to service
        return {k: "Store" for k in keys}
    if rnd.random() < 0.08:
        keys.append(rnd.choice([7, None, True, 1.5]))
    return keys


def _touch_ambient(rnd: random.Random) -> dict:
    ambient: dict = {}
    if rnd.random() < 0.9:
        ambient["provision_services"] = {
            k: rnd.choice(["Store", "Store", "Other", None, 5])
            for k in KEYS[:4] if rnd.random() < 0.8}
    if rnd.random() < 0.9:
        entries = []
        for _ in range(rnd.randint(0, 4)):
            entry: dict = {}
            if rnd.random() < 0.92:
                entry["name"] = rnd.choice(["Kv", "App", "Web", "Kv", None])
            if rnd.random() < 0.9:
                entry["inject"] = _key_list(rnd)
            if rnd.random() < 0.9:
                entry["provides"] = _key_list(rnd)
            entries.append(entry)
        ambient["components"] = entries
    return ambient


def test_the_running_touchers_are_the_reference_touchers(port):
    rnd = random.Random(31)
    unresolved = 0
    for _ in range(3000):
        ambient = _touch_ambient(rnd)
        touch = admission._service_touchers("Store", ambient)
        unresolved += touch.unresolved
        assert port["service_touchers"]("Store", ambient) == json.dumps({
            "consumers": list(touch.consumers),
            "providers": list(touch.providers),
            "unresolved": touch.unresolved}), ambient
    assert 300 < unresolved < 2700


def test_a_service_replacement_is_admitted_or_refused_alike(port):
    rnd = random.Random(41)
    refused = admitted = spared = faults = 0
    for old, new in _service_pairs(42, 4000):
        ambient = _touch_ambient(rnd)
        program = _program("cand.rvl", [])
        theirs = _gate(admission._admit_service_replacement, program,
                       _decl("Store", new, 7), _decl("Store", old), ambient)
        ours = port["admit_service_replacement"]("cand.rvl", 7, "Store", new,
                                                 old, ambient)
        _same(theirs, ours, (new, old, ambient))
        if theirs is FAULT:
            faults += 1
        elif theirs:
            refused += 1
        else:
            admitted += 1
            touch = admission._service_touchers("Store", ambient)
            if not (touch.consumers or touch.providers or touch.unresolved):
                spared += admission._service_compatible(
                    _decl("Store", new), _decl("Store", old), False) is not None
    # refusals, admissions, admissions of a drift nothing running touches, and
    # pairs the reference has no answer for
    assert refused > 500 and admitted > 500 and spared > 20 and faults > 0


# ------------------------------------------------------------ state hand-off

NOMINALS = ["St", "Row", "Box", "Tree", "Leaf"]
FIELD_TYPES = ["Int", "Str", "St", "Row", "List[Row]", "Opt[Tree]", "Box[St]",
               "Map[Str, Leaf]", "T", "{x: Leaf}", "(St) -> Row", "", None]
STATE_TYPES = ["St", "Row", "List[St]", "Map[Str, Row]", "Opt[Box[St]]",
               "{a: St}", "{St: St}", "(St) -> Row", "Tree", "Box[Tree]", "Int",
               "Float", "Opt[Int]", "Leaf", "St ", "Result[St, Row]", None, "",
               "Fn", "->", "List[Fn]", "List[->]"]


def _declaration(rnd: random.Random) -> dict | None:
    roll = rnd.random()
    if roll < 0.05:
        return None
    spec: dict = {}
    if rnd.random() < 0.3:
        spec["params"] = rnd.choice([["T"], [], None, ["T", "U"]])
    if roll < 0.35:
        spec["kind"] = "variant"
        spec["cases"] = [
            {"name": name, **({"payload": rnd.choice(FIELD_TYPES)}
                              if rnd.random() < 0.7 else {})}
            for name in ("A", "B", "C") if rnd.random() < 0.7]
        if rnd.random() < 0.1:
            spec["cases"] = None
    else:
        if rnd.random() < 0.8:
            spec["kind"] = "record"
        spec["fields"] = {f: rnd.choice(FIELD_TYPES)
                          for f in ("a", "b", "c") if rnd.random() < 0.6}
        if rnd.random() < 0.1:
            spec["fields"] = None
    return spec


def _tables(rnd: random.Random):
    mine = {n: _declaration(rnd) for n in NOMINALS if rnd.random() < 0.8}
    # the checker's own entries ride in the same table and are never read
    mine["__resource_ctx__"] = [["Delegate"], []]
    theirs = json.loads(json.dumps(mine))
    del theirs["__resource_ctx__"]
    for name in list(theirs):
        roll = rnd.random()
        spec = theirs[name]
        if roll < 0.10:
            del theirs[name]
        elif roll < 0.25:
            theirs[name] = _declaration(rnd)
        elif roll < 0.35 and spec and spec.get("fields"):
            fields = spec["fields"]
            spec["fields"] = dict(reversed(list(fields.items())))
        elif roll < 0.45 and spec and spec.get("fields"):
            spec["fields"][rnd.choice(sorted(spec["fields"]))] = rnd.choice(FIELD_TYPES)
        elif roll < 0.50 and spec and spec.get("cases"):
            spec["cases"] = list(reversed(spec["cases"]))
    pick = rnd.random()
    if pick < 0.06:
        return mine, rnd.choice([None, {}])
    if pick < 0.12:
        return rnd.choice([None, {}]), theirs
    return mine, theirs


def test_the_handoff_relation_is_the_reference_relation(port):
    rnd = random.Random(51)
    verdicts = {True: 0, False: 0, "fault": 0}
    detailed = renamed = 0
    for _ in range(5000):
        mine, theirs = _tables(rnd)
        accepted = rnd.choice(STATE_TYPES)
        exported = accepted if rnd.random() < 0.6 else rnd.choice(STATE_TYPES)
        args = (accepted, exported, mine, theirs)
        fits = _value(admission._handoff_compatible, *args)
        verdicts["fault" if fits is FAULT else fits] += 1
        renamed += bool(admission._changed_names(*args))
        _same(fits if fits is FAULT else json.dumps(fits),
              port["handoff_verdict"](*args), args)
        detail = admission._handoff_detail(*args)
        detailed += bool(detail[0])
        assert port["handoff_detail_text"](*args) == json.dumps(list(detail)), args
    assert verdicts[True] > 500 and verdicts[False] > 500 and verdicts["fault"] > 0
    assert detailed > 300 and renamed > 300


def test_a_spelling_names_what_the_reference_reads(port):
    rnd = random.Random(52)
    spellings = [*STATE_TYPES, *FIELD_TYPES, *ODD, "{a: Int, b :St}", "x9 9x _a",
                 "a\x1c: b", "a\x0b:b", "a :b", "a\n\t :b", "St:", ":St", "a::b",
                 *(_spelling(rnd, 0, True) for _ in range(1500))]
    for spelling in spellings:
        assert port["spelling_names_text"](spelling) == json.dumps(
            sorted(admission._spelling_names(spelling))), spelling


def _handoff_call(rnd: random.Random) -> dict:
    mine, theirs = _tables(rnd)
    keys = ["cache", "session", "queue"]
    running = {k: {"type": rnd.choice(STATE_TYPES),
                   **({"component": rnd.choice(["Cache", "Old", "", None])}
                      if rnd.random() < 0.85 else {})}
               for k in keys if rnd.random() < 0.7}
    components = []
    for name in ("Cache", "Web", "Queue"):
        if rnd.random() < 0.25:
            continue
        comp: dict = {"name": rnd.choice([name, name, name, None, ""])}
        roll = rnd.random()
        if roll < 0.7:
            key = rnd.choice(keys + ["cold", None, 3])
            accepted = rnd.choice(STATE_TYPES)
            if isinstance(key, str) and key in running and rnd.random() < 0.6:
                accepted = running[key]["type"]
            comp["handoff"] = {"key": key, "type": accepted}
        elif roll < 0.8:
            comp["handoff"] = rnd.choice([None, "cache", ["cache"]])
        components.append(comp)
    ambient: dict = {"handoffs": running if rnd.random() < 0.95
                     else rnd.choice([None, {}])}
    if rnd.random() < 0.9:
        ambient["handoff_types"] = theirs
    lines = [{"name": n, "line": i * 10 + 3}
             for i, n in enumerate(("Web", "Cache", "Cache", "Queue"))
             if rnd.random() < 0.8]
    return {"filename": "c.rvl", "lines": lines, "components": components,
            "ambient": ambient, "types": mine if rnd.random() < 0.9 else None}


def _ref_handoff(call: dict):
    return _gate(admission._admit_handoff_replacement,
                 _program(call["filename"], call["lines"]), call["components"],
                 call["ambient"], call["types"])


def _port_handoff(port: dict, call: dict) -> str:
    return port["admit_handoff_replacement"](
        call["filename"], call["lines"], call["components"], call["ambient"],
        call["types"])


def test_a_handoff_is_admitted_or_refused_alike(port):
    rnd = random.Random(53)
    refused = admitted = shown = faults = 0
    for _ in range(4000):
        call = _handoff_call(rnd)
        theirs = _ref_handoff(call)
        _same(theirs, _port_handoff(port, call), call)
        if theirs is FAULT:
            faults += 1
            continue
        refused += bool(theirs)
        admitted += not theirs
        shown += " is not declared" in theirs or " = {" in theirs
    assert refused > 500 and admitted > 500 and shown > 100 and faults > 0


# ------------------------------------------------------------ withdrawn provisions

REALMS = ["r1", "r1", "r2", ""]


def _entry(rnd: random.Random, name: str, *, consumer: bool) -> dict:
    entry: dict = {}
    if rnd.random() < 0.92:
        entry["name"] = rnd.choice([name, name, name, None, ""])
    if rnd.random() < 0.9:
        entry["provides"] = [k for k in KEYS[:4] if rnd.random() < 0.4]
        if rnd.random() < 0.3:
            entry["provides"] = {k: "Store" for k in entry["provides"]}
    if rnd.random() < 0.6:
        entry["isolate"] = {k: rnd.choice(REALMS)
                            for k in KEYS[:4] if rnd.random() < 0.6}
    if rnd.random() < 0.05:
        entry["isolate"] = None
    if consumer:
        if rnd.random() < 0.9:
            entry["inject"] = [k for k in KEYS[:4] if rnd.random() < 0.5]
        if rnd.random() < 0.2:
            entry["routes"] = {k: ["r1", "r2"] for k in KEYS[:4]
                               if rnd.random() < 0.4}
    return entry


def _withdrawal_call(rnd: random.Random) -> dict:
    ambient: dict = {
        "withdrawn": [_entry(rnd, n, consumer=False)
                      for n in ("Db", "Kv") if rnd.random() < 0.75],
        "components": [_entry(rnd, n, consumer=True)
                       for n in ("Store", "Web", "App") if rnd.random() < 0.7],
    }
    if rnd.random() < 0.05:
        ambient["withdrawn"] = rnd.choice([None, []])
    if rnd.random() < 0.05:
        ambient["components"] = None
    components = [_entry(rnd, n, consumer=False)
                  for n in ("Db", "Kv", "Fresh") if rnd.random() < 0.5]
    templates = [n for n in ("Db", "Kv", "Fresh") if rnd.random() < 0.2]
    lines = [{"name": n, "line": i * 5 + 2}
             for i, n in enumerate(("Db", "Kv", "Fresh")) if rnd.random() < 0.7]
    return {"filename": "candidate.rvl", "lines": lines,
            "components": components, "ambient": ambient,
            "templates": templates if rnd.random() < 0.9 else None}


def _ref_withdrawal(call: dict):
    templates = call["templates"]
    return _gate(admission._admit_provision_withdrawal,
                 _program(call["filename"], call["lines"]), call["components"],
                 call["ambient"],
                 templates=None if templates is None else set(templates))


def _port_withdrawal(port: dict, call: dict) -> str:
    return port["admit_provision_withdrawal"](
        call["filename"], call["lines"], call["components"], call["ambient"],
        call["templates"])


def test_a_withdrawal_is_admitted_or_refused_alike(port):
    rnd = random.Random(61)
    refused = admitted = in_realm = 0
    for _ in range(5000):
        call = _withdrawal_call(rnd)
        theirs = _ref_withdrawal(call)
        _same(theirs, _port_withdrawal(port, call), call)
        if theirs is FAULT:
            continue
        refused += bool(theirs)
        admitted += not theirs
        in_realm += " in realm `" in theirs
    assert refused > 500 and admitted > 500 and in_realm > 50


# ------------------------------------------------------------ recorded calls

def test_the_recorded_gate_calls_get_the_reference_verdict(port):
    counts = {}
    for call in CORPUS["service"]:
        theirs = _gate(admission._admit_service_replacement,
                       _program(call["filename"], []),
                       _decl(call["name"], call["new"], call["line"]),
                       _decl(call["name"], call["old"]), call["ambient"])
        ours = port["admit_service_replacement"](
            call["filename"], call["line"], call["name"], call["new"],
            call["old"], call["ambient"])
        assert ours == theirs, call
        counts["service", bool(theirs)] = counts.get(("service", bool(theirs)), 0) + 1
    for call in CORPUS["handoff"]:
        theirs = _ref_handoff(call)
        assert _port_handoff(port, call) == theirs, call
        counts["handoff", bool(theirs)] = counts.get(("handoff", bool(theirs)), 0) + 1
    for call in CORPUS["withdrawal"]:
        theirs = _ref_withdrawal(call)
        assert _port_withdrawal(port, call) == theirs, call
        counts["withdrawal", bool(theirs)] = counts.get(("withdrawal", bool(theirs)), 0) + 1
    # each leg both admits and refuses somewhere in the recorded calls
    assert all(counts.get((leg, verdict), 0) > 0
               for leg in ("service", "handoff", "withdrawal")
               for verdict in (True, False)), counts


# ------------------------------------------------------------ compiled programs

RUNNING = """
type St = { a: Int }
service Store {
  fn get(key: Str) -> Opt[Str]
  fn bump(n: Int) -> Int
}
service AppSvc { fn ping() -> Opt[Str] }
component Kv provides store: Store {
  handoff store: __STATE__
  let m = effect Map.new() undo m.drop()
  provide store {
    fn get(key) = m.get(key)
    fn bump(n) = n
  }
}
component App requires store: Store provides app: AppSvc {
  provide app { fn ping() = store.get("boot") }
}
"""

SWAP = """
type St = { a: Int__FIELD__ }
service Store {
  fn get(key: Str) -> Opt[Str]
  fn bump(n: __PARAM__) -> Int
}
component Kv provides store: Store {
  handoff store: __STATE__
  let m = effect Map.new() undo m.drop()
  provide store {
    fn get(key) = m.get(key)
    fn bump(n) = 1
  }
}
"""

DROPS_STORE = """
component Kv {
  let m = effect Map.new() undo m.drop()
}
"""


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _spec_of(decl) -> dict:
    """The IR `services` entry of a parsed service."""
    return {"commutative": bool(decl.commutative), "methods": {
        m.name: {
            "params": [{"name": n, "type": t} for n, t in m.params],
            "returns": m.returns, "emission": bool(m.emission),
            "async": bool(m.async_), "commutative": bool(m.commutative),
            "capabilities": None if m.capabilities is None else list(m.capabilities),
            "witnessed": None if m.witnessed is None else list(m.witnessed),
        } for m in decl.methods.values()}}


def _lines_of(program) -> list:
    return [{"name": c.name, "line": c.line} for c in program.components]


def _host_side(text: str) -> str:
    """What `RevlError` does to the port's refusal: the module-suffix rewrite
    of the message and the hint."""
    if not text:
        return text
    record = json.loads(text)
    record["message"] = source_spelling(record["message"])
    record["hint"] = source_spelling(record["hint"])
    return json.dumps(record)


ALL_LEGS = "service handoff withdrawal"


@pytest.mark.parametrize("state, successor, field, param, legs, refused", [
    ("Opt[Str]", "Opt[Str]", "", "Int", ALL_LEGS, ""),
    ("Opt[Str]", "Str", "", "Int", ALL_LEGS, "state hand-off on `store` differs"),
    ("St", "St", "", "Int", ALL_LEGS, ""),
    ("St", "St", ", b: Int", "Int", ALL_LEGS, "state hand-off on `store` differs"),
    ("List[St]", "List[St]", ", b: Int", "Int", ALL_LEGS,
     "state hand-off on `store` differs"),
    ("Opt[Str]", "Opt[Str]", "", "Float", ALL_LEGS, ""),
    # a refused service ends the compilation before the two later legs
    ("Opt[Str]", "Opt[Str]", "", "Str", "service",
     "differs from the running manifest"),
    # no service is redeclared, so the service leg is never asked
    (None, None, "", "Int", "handoff withdrawal",
     "withdraws the running provider of `store`"),
])
def test_the_gate_of_a_compilation_gets_the_port_verdict(
        port, monkeypatch, state, successor, field, param, legs, refused):
    """Compile a replacement against a running composition and hand every call
    the gate receives to the port as well: the arguments are the compiler's
    own, the checker's type table included."""
    monkeypatch.setattr(admission, "RevlError", RevlError)
    calls = []

    def service(program, new, old, ambient):
        theirs = _gate(real_service, program, new, old, ambient)
        assert admission._service_equal(new, _decl(new.name, _spec_of(new)))
        ours = port["admit_service_replacement"](
            program.filename, new.line, new.name, _spec_of(new), _spec_of(old),
            _jsonable(ambient))
        calls.append(("service", theirs, ours))
        return real_service(program, new, old, ambient)

    def handoff(program, components, ambient, types=None):
        theirs = _gate(real_handoff, program, components, ambient, types=types)
        ours = port["admit_handoff_replacement"](
            program.filename, _lines_of(program), _jsonable(components),
            _jsonable(ambient), _jsonable(types))
        calls.append(("handoff", theirs, ours))
        return real_handoff(program, components, ambient, types=types)

    def withdrawal(program, components, ambient, templates=None):
        theirs = _gate(real_withdrawal, program, components, ambient,
                       templates=templates)
        ours = port["admit_provision_withdrawal"](
            program.filename, _lines_of(program), _jsonable(components),
            _jsonable(ambient), sorted(templates or ()))
        calls.append(("withdrawal", theirs, ours))
        return real_withdrawal(program, components, ambient, templates=templates)

    real_service = lower._admit_service_replacement
    real_handoff = lower._admit_handoff_replacement
    real_withdrawal = lower._admit_provision_withdrawal
    old = compile_source(RUNNING.replace("__STATE__", state or "Opt[Str]"),
                         "running.rvl")
    monkeypatch.setattr(lower, "_admit_service_replacement", service)
    monkeypatch.setattr(lower, "_admit_handoff_replacement", handoff)
    monkeypatch.setattr(lower, "_admit_provision_withdrawal", withdrawal)
    candidate = DROPS_STORE if state is None else (
        SWAP.replace("__STATE__", successor).replace("__FIELD__", field)
        .replace("__PARAM__", param))
    message = ""
    try:
        compile_source(candidate, "cand.rvl", manifest=old, replacing=("Kv",))
    except RevlError as err:
        message = err.message
    assert (refused in message) if refused else (message == ""), message
    assert sorted({leg for leg, _, _ in calls}) == sorted(legs.split())
    for leg, theirs, ours in calls:
        assert _host_side(ours) == theirs, (leg, theirs, ours)
    if refused:
        assert any(theirs and refused in theirs for _, theirs, _ in calls)


# ------------------------------------------------------------ outside the domain

STORE = {"methods": {"get": {"params": [{"name": "k", "type": "Str"}],
                             "returns": "Str"}}}
TOUCHED = {"provision_services": {"store": "Store"},
           "components": [{"name": "App", "inject": ["store"]}]}


def _service_case(new, old=STORE, ambient=TOUCHED):
    return ("service", new, old, ambient)


def _handoff_case(accepted="St", exported="St", *, types=None, running_types=None,
                  handoffs=None, components=None, lines=()):
    handoffs = ({"cache": {"type": exported, "component": "Cache"}}
                if handoffs is None else handoffs)
    components = ([{"name": "Cache", "handoff": {"key": "cache", "type": accepted}}]
                  if components is None else components)
    return ("handoff", {"filename": "c.rvl", "lines": list(lines),
                        "components": components, "types": types,
                        "ambient": {"handoffs": handoffs,
                                    "handoff_types": running_types}})


def _withdrawal_case(*, withdrawn=None, retained=None, components=None,
                     templates=None, lines=()):
    withdrawn = [{"name": "Db", "provides": ["db"]}] if withdrawn is None else withdrawn
    retained = ([{"name": "Store", "inject": ["db"]}]
                if retained is None else retained)
    return ("withdrawal", {"filename": "c.rvl", "lines": list(lines),
                           "components": [] if components is None else components,
                           "templates": templates,
                           "ambient": {"withdrawn": withdrawn,
                                       "components": retained}})


def _with_method(**changes) -> dict:
    spec = json.loads(json.dumps(STORE))
    spec["methods"]["get"].update(changes)
    return spec


#: Inputs the port does not read, with what the reference does on each:
#: "faults", "refuses" or "admits". On the last the port is the stricter one.
OUTSIDE = [
    # a document of the wrong shape
    (_service_case("Store"), "faults"),
    (_service_case({"methods": ["get"]}), "faults"),
    (_service_case({"methods": {"get": None}}), "faults"),
    (_service_case(_with_method(params="k")), "faults"),
    (_service_case(_with_method(params=[["k", "Str"]])), "faults"),
    (_service_case(_with_method(params=[{"name": "k", "type": 5}])), "faults"),
    (_service_case(_with_method(params=[{"name": 5, "type": "Int"}])), "refuses"),
    (_service_case(_with_method(returns=["Str"])), "faults"),
    (_service_case(_with_method(capabilities="net", emission=True),
                   _with_method(capabilities=["net"], emission=True)), "refuses"),
    (_service_case(_with_method(capabilities=[1], emission=True),
                   _with_method(capabilities=["net"], emission=True)), "faults"),
    (_service_case(_with_method(witnessed=True)), "faults"),
    (_service_case(_with_method(returns="Int"), ambient=["App"]), "faults"),
    (_service_case(_with_method(returns="Int"),
                   ambient={"provision_services": ["store"],
                            "components": [{"inject": ["store"]}]}), "faults"),
    (_service_case(_with_method(returns="Int"),
                   ambient={"components": {"App": {}}}), "faults"),
    (_service_case(_with_method(returns="Int"),
                   ambient={"components": ["App"]}), "faults"),
    (_service_case(_with_method(returns="Int"),
                   ambient={"components": [{"inject": "store"}]}), "refuses"),
    (_service_case(_with_method(returns="Int"),
                   ambient={"components": [{"inject": [["store"]]}]}), "faults"),
    (_service_case(_with_method(returns="Int"),
                   ambient={"components": [{"name": 5, "inject": ["zz"]}]}), "refuses"),
    # a type spelling that is not ASCII
    (_service_case(_with_method(returns="Gr\u00f6\u00dfe"),
                   _with_method(returns="Gr\u00f6\u00dfe")), "admits"),
    (_service_case(_with_method(returns="Int\u00a0")), "refuses"),
    (_handoff_case("St\u2192X", "St\u2192X"), "admits"),
    (_handoff_case("St\u2192X", "St\u2192X", types={"St": {"fields": {"a": "Int"}}},
                   running_types={"St": {"fields": {"a": "Str"}}}), "refuses"),
    (_handoff_case("St", "St", types={"St": {"fields": {"a": "\u00e9"}}},
                   running_types={"St": {"fields": {"a": "\u00e9"}}}), "admits"),
    # the hand-off documents
    (_handoff_case(handoffs=["cache"]), "faults"),
    (_handoff_case(handoffs={"cache": "St"}), "faults"),
    (_handoff_case(handoffs={"cache": {"type": 5}}), "faults"),
    (_handoff_case(5, "St"), "faults"),
    (_handoff_case(components=[{"name": "Cache",
                                "handoff": {"key": ["cache"], "type": "St"}}]), "faults"),
    (_handoff_case(components=["Cache"]), "faults"),
    (_handoff_case(components={"Cache": {}}), "faults"),
    (_handoff_case(types=["St"]), "faults"),
    (_handoff_case(types={"St": "record"}, running_types={"St": 5}), "faults"),
    (_handoff_case(types={"St": {"fields": ["a"]}}), "faults"),
    (_handoff_case(types={"St": {"fields": {"a": 5}}}), "faults"),
    (_handoff_case(types={"St": {"params": "T"}}, running_types={"St": {}}), "refuses"),
    (_handoff_case(types={"St": {"kind": "variant", "cases": ["A"]}}), "faults"),
    (_handoff_case(types={"St": {"kind": "variant", "cases": [{"payload": "Int"}]}},
                   running_types={"St": {"kind": "variant", "cases": []}}), "faults"),
    (_handoff_case("Int", "Str",
                   components=[{"name": 5, "handoff": {"key": "cache", "type": "Int"}}]),
     "refuses"),
    (_handoff_case("Int", "Str", handoffs={"cache": {"type": "Str", "component": 5}}),
     "refuses"),
    # the withdrawal documents
    (_withdrawal_case(withdrawn="Db"), "faults"),
    (_withdrawal_case(withdrawn=["Db"]), "faults"),
    (_withdrawal_case(withdrawn=[{"name": "Db", "provides": "db"}]), "admits"),
    (_withdrawal_case(withdrawn=[{"name": "Db", "provides": [["db"]]}]), "faults"),
    (_withdrawal_case(withdrawn=[{"name": "Db", "provides": ["db"],
                                  "isolate": ["db"]}]), "faults"),
    (_withdrawal_case(withdrawn=[{"name": "Db", "provides": ["db"],
                                  "isolate": {"db": None}}]), "admits"),
    (_withdrawal_case(withdrawn=[{"name": 5, "provides": ["db"]}]), "refuses"),
    (_withdrawal_case(retained={"Store": {}}), "faults"),
    (_withdrawal_case(retained=["Store"]), "faults"),
    (_withdrawal_case(retained=[{"name": "Store", "inject": "db"}]), "admits"),
    (_withdrawal_case(retained=[{"name": "Store", "inject": ["db"],
                                 "routes": ["db"]}]), "admits"),
    (_withdrawal_case(retained=[{"name": "Store", "inject": ["db"],
                                 "routes": "db"}]), "admits"),
    (_withdrawal_case(components=["Db"]), "faults"),
    (_withdrawal_case(components={"Db": {}}), "faults"),
    (_withdrawal_case(templates="Db"), "refuses"),
]


def test_a_document_outside_the_domain_is_refused(port):
    """The negative corpus. Whatever the reference makes of a document the
    port does not read, the port refuses it, by name; nothing here is
    admitted. The reference's own outcome is pinned beside each case, so the
    cases where the port is the stricter of the two are listed, not implied."""
    outcomes = {"faults": 0, "refuses": 0, "admits": 0}
    for (leg, *args), expected in OUTSIDE:
        if leg == "service":
            new, old, ambient = args
            theirs = _gate(lambda: admission._admit_service_replacement(
                _program("c.rvl", []), _decl("Store", new, 3), _decl("Store", old),
                ambient))
            ours = port["admit_service_replacement"]("c.rvl", 3, "Store", new, old,
                                                     ambient)
        elif leg == "handoff":
            theirs = _ref_handoff(args[0])
            ours = _port_handoff(port, args[0])
        else:
            theirs = _ref_withdrawal(args[0])
            ours = _port_withdrawal(port, args[0])
        outcome = ("faults" if theirs is FAULT else
                   "refuses" if theirs else "admits")
        assert outcome == expected, (leg, args, theirs)
        outcomes[outcome] += 1
        assert list(json.loads(ours)) == ["input"], (leg, args, ours)
    assert all(outcomes.values()), outcomes


# Pairs of spellings (`expected`, `actual`) the type relation has no answer
# for, at each depth a rule of the relation recurses through; and pairs where
# an element met earlier already settles the answer.
NO_ANSWER = [
    ("Fn", "->"), ("->", "Fn"), ("List[Fn]", "List[->]"), ("Opt[Fn]", "->"),
    ("Opt[->]", "Opt[Fn]"), ("Async[Fn]", "->"), ("Async[->]", "Async[Fn]"),
    ("{a: Fn}", "{a: ->}"), ("(Fn) -> Int", "(->) -> Int"),
    ("(Int) -> Fn", "(Int) -> ->"), ("Fn[Fn, Int]", "(->) -> Int"),
    ("Fn[Int, Fn]", "Fn[Int, ->]"), ("Result[Int, ->]", "Result[Int, Fn]"),
    ("Result[Fn, Int]", "Result[->, Str]"), ("{a: Fn, b: Int}", "{a: ->, b: Str}"),
    ("Map[Str, List[->]]", "Map[Str, List[Fn]]"),
]
SETTLED_FIRST = [
    ("{a: Int, b: Fn}", "{a: Str, b: ->}"), ("Result[Int, Fn]", "Result[Str, ->]"),
    ("(Int, Fn) -> Int", "(Str, ->) -> Int"), ("Fn[]", "->"), ("Fn", "Fn[]"),
    ("() ->", "Fn"),
]
TOUCHED = {
    "by nothing": {},
    "by a consumer": {"provision_services": {"store": "Store"},
                      "components": [{"name": "App", "inject": ["store"]}]},
    "by a provider": {"provision_services": {"store": "Store"},
                      "components": [{"name": "Kv", "provides": ["store"]}]},
}


def _typed(param, returns) -> dict:
    return {"methods": {"get": {"params": [{"name": "k", "type": param}],
                                "returns": returns}}}


def test_a_pair_the_type_relation_has_no_answer_for_is_refused_by_every_gate(port):
    """Where the reference has no answer the port has none either: it refuses
    the document, from every entry point that reaches the relation, whatever
    is running. An element that settles the answer first still settles it."""
    faults = {"type": 0, "relation": 0, "service": 0, "state": 0, "handoff": 0}
    answered = 0
    for pairs, outside in ((NO_ANSWER, True), (SETTLED_FIRST, False)):
        for expected, actual in pairs:
            theirs = _value(compatible, expected, actual)
            assert (theirs is FAULT) == outside, (expected, actual)
            faults["type"] += outside
            _same(theirs if outside else json.dumps(theirs),
                  port["type_compatible"](expected, actual), (expected, actual))
            # a parameter meets the relation as (new, old), a return as (old, new)
            for new, old in ((_typed(expected, "Int"), _typed(actual, "Int")),
                             (_typed("Int", actual), _typed("Int", expected))):
                new_decl, old_decl = _decl("Store", new, 7), _decl("Store", old)
                drift = _value(admission._service_compatible, new_decl, old_decl,
                               False)
                assert (drift is FAULT) == outside, (new, old)
                faults["relation"] += outside
                _same(drift if outside else _drift_text(drift),
                      port["service_drift"](new, old, False), (new, old))
                for touched, ambient in TOUCHED.items():
                    verdict = _gate(admission._admit_service_replacement,
                                    _program("cand.rvl", []), new_decl, old_decl,
                                    ambient)
                    ours = port["admit_service_replacement"](
                        "cand.rvl", 7, "Store", new, old, ambient)
                    _same(verdict, ours, (new, old, touched))
                    if verdict is FAULT:
                        faults["service"] += 1
                    else:
                        answered += 1
                    # the retained provider's identity rule answers first
                    assert (verdict is FAULT) == (
                        outside and touched != "by a provider"), (new, old, touched)
            fits = _value(admission._handoff_compatible, expected, actual, {}, {})
            assert (fits is FAULT) == outside, (expected, actual)
            faults["state"] += outside
            _same(fits if outside else json.dumps(fits),
                  port["handoff_verdict"](expected, actual, {}, {}),
                  (expected, actual))
            call = _handoff_case(expected, actual, types={}, running_types={},
                                 lines=[{"name": "Cache", "line": 9}])[1]
            verdict = _ref_handoff(call)
            assert (verdict is FAULT) == outside, call
            faults["handoff"] += outside
            _same(verdict, _port_handoff(port, call), call)
    n = len(NO_ANSWER)
    assert faults == {"type": n, "relation": 2 * n, "service": 4 * n, "state": n,
                      "handoff": n}, faults
    assert answered == 2 * n + 6 * len(SETTLED_FIRST)


def test_component_lines_of_the_wrong_shape_are_refused(port):
    """The lines are the caller's own rows, not a document the reference
    reads, so there is nothing to compare: the port refuses a row it cannot
    read."""
    for lines in (None, "Cache", ["Cache"], [{"name": "Cache"}],
                  [{"name": "Cache", "line": "7"}], [{"name": 5, "line": 7}]):
        call = _handoff_case("Int", "Str")[1]
        call["lines"] = lines
        assert list(json.loads(_port_handoff(port, call))) == ["input"], lines
        call = _withdrawal_case()[1]
        call["lines"] = lines
        assert list(json.loads(_port_withdrawal(port, call))) == ["input"], lines


def test_a_real_type_table_is_inside_the_domain(port):
    """The table the checker hands the gate carries entries that are not
    declarations (function signatures, the resource context). They are never
    read, so a real table is never refused as input."""
    table = {
        "St": {"kind": "record", "fields": {"a": "Int", "next": "Opt[St]"}},
        "__fns__": {"f": {"params": [["x", "Int"]], "returns": "Int"}},
        "__cases__": {"A": "V"},
        "__approval__": {"required": []},
        "__resource_ctx__": [["Delegate"], []],
    }
    older = dict(table, St={"kind": "record", "fields": {"a": "Str"}})
    assert port["handoff_verdict"]("St", "St", table, table) == "true"
    assert port["handoff_verdict"]("List[St]", "List[St]", table, older) == "false"
    assert admission._handoff_compatible("List[St]", "List[St]", table, older) is False
