"""The self-hosted diagnostics text layer (selfhost/diagnostics.rvl):
compiled by revl, emitted through the python backend, executed, and held
byte-equal to the reference modules it twins.

Oracle: every table entry of src/revl/diagnostics.py, plain.py and
navigate.py; the `revl explain` payload and text for every code; the
structured record, the human rendering and the report of every refusal the
rejection corpus (examples/rejections) raises; and the inputs the existing
tests of errors.py, why.py and navigate.py use. Byte-equal means the JSON
text with the reference's key order, not dict equality.

Not covered here because it is not ported: `report`'s verified repairs
(fixgen) and `emitted_codes` (it scans the reference's Python with `ast`).
"""

import contextlib
import importlib.util
import io
import json
import sys
import types
import unicodedata
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl import diagnostics as ref  # noqa: E402
from revl import navigate as nav  # noqa: E402
from revl import plain as plain_ref  # noqa: E402
from revl._paths import relpath_or_abs  # noqa: E402
from revl.cli.observe import _run_explain  # noqa: E402
from revl.errors import (  # noqa: E402
    RevlError, RevlErrors, foreign_increment_refusal, source_spelling)
from revl.why import TraceStep, WhyTrace, render as why_render  # noqa: E402


# The Unicode version the committed code-point tables in
# selfhost/diagnostics.rvl were generated from (the reference's Python 3.12).
# They only shape message text. On another version the tables are not
# regenerated and compared, and every parity input below uses code points
# whose digit and space classes are the same in Unicode 14.0, 15.0 and 15.1.
UNICODE_TABLES_VERSION = "15.0.0"


def _j(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class _Result:
    """The shape of the runtime's `Ok`/`Err` (backends/python/runtime.py):
    one `value` field. The pure module imports them from the runtime, which
    this test stands in for."""

    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value


class _Ok(_Result):
    pass


class _Err(_Result):
    pass


@pytest.fixture(scope="module")
def rv():
    ir = compile_files([str(ROOT / "selfhost" / "diagnostics.rvl")])
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_diagnostics", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    stub.Ok, stub.Err = _Ok, _Err
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_diagnostics.py", "exec"), namespace)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return types.SimpleNamespace(**namespace)


# ---------------------------------------------------------------- tables

def test_guarantee_and_fix_tables_are_byte_equal(rv):
    assert _j(rv.diag_guarantees()) == _j(ref.GUARANTEES)
    assert _j(rv.diag_fixes()) == _j(ref.FIXES)
    assert _j(rv.diag_fixes_by_category()) == _j(
        {f"{c}|{m}": v for (c, m), v in ref.FIXES_BY_CATEGORY.items()})
    assert _j(rv.diag_guarantees_by_category()) == _j(
        {f"{c}|{m}": v for (c, m), v in ref.GUARANTEES_BY_CATEGORY.items()})


def test_other_codes_table_is_byte_equal(rv):
    # the revl rows spell the reference's None as "", so no reference value
    # may be "" itself or the two would be confused
    assert all(v != "" for row in ref.OTHER_CODES.values() for v in row.values())
    want = {code: {k: row[k] or "" for k in ("category", "guarantee", "meaning", "fix")}
            for code, row in ref.OTHER_CODES.items()}
    assert _j(rv.diag_other_codes()) == _j(want)


def test_roster_and_repair_tables_are_byte_equal(rv):
    assert rv.diag_all_codes() == list(ref.ALL_CODES)
    assert _j(rv.diag_repair_kinds()) == _j(
        {k: list(v) for k, v in ref.REPAIR_KINDS.items()})
    assert rv.diag_repair_compile_budget() == ref.REPAIR_COMPILE_BUDGET
    assert rv.diag_unclassified() == ref.UNCLASSIFIED


def _ranges(pred) -> list:
    out, start = [], None
    for cp in range(sys.maxunicode + 2):
        ok = cp <= sys.maxunicode and pred(chr(cp))
        if ok and start is None:
            start = cp
        if not ok and start is not None:
            out += [start, cp - 1]
            start = None
    return out


@pytest.mark.skipif(
    unicodedata.unidata_version != UNICODE_TABLES_VERSION,
    reason=f"the tables are Unicode {UNICODE_TABLES_VERSION}; this Python has "
           f"{unicodedata.unidata_version}")
def test_code_point_tables_match_the_running_python(rv):
    # `re`'s `\d` is exactly category Nd; `strip()` removes `isspace()`
    assert rv.nd_digit_ranges() == _ranges(lambda c: unicodedata.category(c) == "Nd")
    assert rv.py_space_ranges() == _ranges(str.isspace)


def test_plain_and_navigate_tables_are_byte_equal(rv):
    assert _j(rv.plain_table()) == _j(plain_ref.PLAIN)
    assert _j(rv.nav_b1_escape_text()) == _j(nav._B1_ESCAPE_TEXT)
    assert rv.nav_families() == sorted(nav.FAMILIES)
    assert _j(rv.nav_collapsed()) == _j(nav.collapsed())


# ---------------------------------------------------------------- explain

_EXPLAIN_INPUTS = (list(ref.ALL_CODES) + [c.lower() for c in ref.ALL_CODES]
                   + ["  g4 ", "", "ZZZ", "g99", "halted", "HALTED", "t-unresolved",
                      "\u00a0G4", "\u3000g4\u2028", "\x0bG4\x1c", "G\u00a04"])


def _cli_text(code: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        _run_explain(Namespace(code=code, json=False))
    return out.getvalue() + err.getvalue()


def test_explain_payload_is_byte_equal_for_every_code(rv):
    for code in _EXPLAIN_INPUTS:
        assert _j(rv.diag_explain(code)) == _j(ref.explain(code)), code


def test_explain_text_is_byte_equal_for_every_code(rv):
    for code in _EXPLAIN_INPUTS:
        assert rv.diag_explain_text(code) == _cli_text(code), code


# ---------------------------------------------------------------- refusals

_FIELDS = ("filename", "line", "message", "hint", "code", "category", "expected",
           "actual", "fix", "plain", "acquire", "declared_class", "repairs",
           "navigate", "repair")


def _as_record(error: RevlError) -> dict:
    out = {k: getattr(error, k) for k in _FIELDS if getattr(error, k, None) is not None}
    if error.why is not None:
        out["why"] = error.why.to_json()
    out["file"] = relpath_or_abs(error.filename)
    return out


def _corpus_refusals() -> list:
    found = []
    for path in sorted((ROOT / "examples" / "rejections").glob("*.rvl")):
        try:
            compile_files([str(path)])
        except RevlError as error:
            found.append((path.name, error))
        except Exception:  # noqa: BLE001 - a non-refusal failure is not this oracle's
            continue
    return found


@pytest.fixture(scope="module")
def corpus():
    found = _corpus_refusals()
    assert len(found) >= 150, len(found)
    return found


def _each(error):
    return list(getattr(error, "errors", None) or [error])


def test_corpus_refusals_classify_byte_equal(rv, corpus):
    for name, error in corpus:
        for one in _each(error):
            assert _j(rv.diag_classify(_as_record(one))) == _j(ref.classify(one)), name


def test_corpus_refusals_render_byte_equal(rv, corpus):
    for name, error in corpus:
        ones = _each(error)
        for one in ones:
            assert rv.error_text(_as_record(one)) == str(one), name
        assert rv.errors_text([_as_record(o) for o in ones]) == str(error), name


def test_corpus_reports_byte_equal(rv, corpus):
    for name, error in corpus:
        got = rv.diag_report([_as_record(o) for o in _each(error)])
        assert _j(got) == _j(ref.report(error)), name


_MESSAGES = [
    "`null` has no type here", "x `null` has no type",
    "argument expects `Int`, got `Str`", "expects `Int\n`, got `Str`",
    "non-exhaustive match on `Shape`", "`P` has no field `z`",
    "record literal for `P` misses `y`", "`f` takes 2 argument(s)",
    "`Box` takes 1 type argument", "takes x argument", "arity does not match",
    "`g` is not a method of service `S`", "`g` is not declared by service `S`",
    "the plan differs from the running manifest", "provision conflict on `k`",
    "dependency cycle: A -> B", "import cycle", "cannot reassign `x`",
    "`x` already declared", "`x` already bound", "`y` is not declared in this function",
    "`y` is not declared in this component", "`k` is not a declared requirement",
    "acquisition after `provide`", "no builtin method `zap` on Str",
    "verified fn `f` is not total", "witnessed extern `w` cannot be called in a fn",
    "inverse of witnessed extern `w`", "witnessed extern `w` must return a handle",
    "witnessed extern `w` must declare an inverse", "witness `h` is a host object",
    "`acquire` extern `a` cannot be called in a fn",
    "`deferred` emission extern `d` cannot be called in a fn",
    "unclassified extern `u`", "expected `)`, found `}`",
    "unexpected character `#`", "unterminated string", "nothing matches this",
    "a rule (G4) here", "an (R6) is not a tag but (R5) is", "(T0) (A9)",
    "(G-SECRET) is not a tag",
    # `\d` is every Unicode Nd digit, not only ASCII
    "takes \u0663 argument", "takes \uff11 argument", "takes \u00b2 argument",
    "takes 1\u00a0argument", "takes 1 type  argument",
]


def _synthetic_errors() -> list:
    out = [RevlError("f.rvl", 3, m) for m in _MESSAGES]
    out += [
        RevlError("f.rvl", 1, "plain words", hint="see the rule (G2)"),
        RevlError("f.rvl", 1, "plain words (A5)", category="emission"),
        RevlError("f.rvl", 2, "x", code="G1", category="binding"),
        RevlError("f.rvl", 2, "x", code="G1", category="wiring", fix="own fix"),
        RevlError("f.rvl", 2, "x", code="G1", category="delegation"),
        RevlError("f.rvl", 2, "x", code="G1", category="requirement"),
        RevlError("f.rvl", 2, "x", code="R1"),
        RevlError("f.rvl", 2, "x", code="HALTED"),
        RevlError("f.rvl", 2, "x", code="NOPE"),
        RevlError("f.rvl", 2, "x", expected="Int"),
        RevlError("f.rvl", 2, "x", actual="Str", plain="said plainly"),
        RevlError("f.rvl", 2, "x", code="G4", acquire={"extern": "open"}),
        RevlError("f.rvl", None, "no line", declared_class={"a": 1},
                  repairs=[{"kind": "site-undo"}], navigate=nav.collapsed(),
                  repair={"target": "t", "known": False}),
        RevlError("f__m3.rvl", 4, "`a__m0` is bad", hint="rename `a__m0`",
                  why=WhyTrace("provision-conflict", "k__m1",
                               (TraceStep("A", "provider", "a.rvl", 3),
                                TraceStep("B", "provider", "b.rvl", None)),
                               shape="set")),
    ]
    return out


def test_synthetic_refusals_classify_and_render_byte_equal(rv):
    errors = _synthetic_errors()
    for one in errors:
        assert _j(rv.diag_classify(_as_record(one))) == _j(ref.classify(one)), one.message
        assert rv.error_text(_as_record(one)) == str(one), one.message


def test_many_refusals_are_capped_with_a_census(rv):
    errors = _synthetic_errors()
    many = errors + [RevlError("g.rvl", 9, "more")] * 3
    assert len(many) > 20
    carrier = RevlErrors(many)
    assert rv.errors_text([_as_record(o) for o in many]) == str(carrier)
    assert _j(rv.diag_report([_as_record(o) for o in many])) == _j(ref.report(carrier))
    two = RevlErrors(errors[:2])
    assert rv.errors_text([_as_record(o) for o in errors[:2]]) == str(two)


def test_obligations_byte_equal(rv):
    holes = [{"file": "a.rvl", "line": 3, "type": "Int", "message": "fill me"},
             {"file": "b.rvl", "line": 7}]
    assert _j(rv.diag_obligations(holes)) == _j(ref.obligations(holes))


# ---------------------------------------------------------------- errors

@pytest.mark.parametrize("raw", [
    "`dice__m0` takes 1 argument(s)", "`Ctx__m12` and `h__m1`", "`a__mx` stays",
    "`a__m1x` stays", "__m0 alone stays", "(Item__m3) -> Item__m3", "no suffix",
    "a___m1 b", "x__m", "x__m12", "x__m1__m2", "é__m1", "_x__m9_", "",
    "a__m\u0663", "a__m1\u0663", "a__m\u00b2", "a__m\uff11x",
])
def test_source_spelling_byte_equal(rv, raw):
    assert rv.source_spelling(raw) == source_spelling(raw)


@pytest.mark.parametrize("op, left, right", [
    ("++", None, None), ("++", "Str", "Str"), ("++", "Str", "Int"),
    ("++", "Int", "Str"), ("++", "Str", None), ("++", None, "Str"),
    ("++", "Int", "Int"), ("--", None, None), ("--", "Str", "Str"),
])
def test_foreign_increment_refusal_byte_equal(rv, op, left, right):
    want = foreign_increment_refusal("f.rvl", 1, op, left, right)
    got = rv.foreign_increment_refusal(op, left or "", right or "")
    assert got == {"message": want.message, "hint": want.hint}


# ---------------------------------------------------------------- why

_TRACES = [
    WhyTrace("emission-propagation", "go", (
        TraceStep("go", "call", "a.rvl", 3),
        TraceStep("send", "call", "a.rvl", 9),
        TraceStep("Net.post", "emission", "a.rvl", 1, "emission", ("net", "fs")))),
    WhyTrace("dependency-cycle", "A", (TraceStep("A"), TraceStep("B"), TraceStep("A"))),
    WhyTrace("dependency-cycle", "A", (TraceStep("A", detail="d"), TraceStep("B"))),
    WhyTrace("provision-conflict", "k", (
        TraceStep("Alpha", "provider", "a.rvl", 3),
        TraceStep("B", "provider", "b.rvl")), shape="set"),
    WhyTrace("other", "x", (TraceStep("only", capabilities=("c",)),)),
    WhyTrace("other", "x", ()),
    WhyTrace("other", "x", (TraceStep("a", detail="d\u00a0\u2003"), TraceStep("bb"))),
]


def test_why_render_byte_equal(rv):
    for trace in _TRACES:
        for indent in ("  ", ""):
            assert rv.why_render(trace.to_json(), indent) == why_render(trace, indent)
        assert rv.why_headline(trace.to_json()) == trace.headline()
    assert rv.why_render(None, "  ") == why_render(None)


# ---------------------------------------------------------------- plain

def test_every_plain_sentence_renders_byte_equal(rv):
    facts = {"line": "12", "policy": "p30", "kind": "backup", "source": "inbox",
             "fix": "do this", "type": "Note"}
    for code, rows in plain_ref.PLAIN.items():
        for kind in rows:
            for name in ("x", "{source} literal"):
                want = plain_ref.plain(code, kind, name, **facts)
                got = rv.plain(code, kind, name, facts)
                assert isinstance(got, _Ok) and got.value == want, (code, kind)


def test_plain_refuses_where_the_reference_raises(rv):
    code, rows = next((c, r) for c, r in plain_ref.PLAIN.items()
                      if any("{source}" in v for v in r.values()))
    kind = next(k for k, v in rows.items() if "{source}" in v)
    with pytest.raises(KeyError):
        plain_ref.plain(code, kind, "x")
    got = rv.plain(code, kind, "x", {})
    assert isinstance(got, _Err) and "{source}" in got.value
    for c, k in ((code, "no-such-kind"), ("NO-SUCH-CODE", kind)):
        with pytest.raises(KeyError):
            plain_ref.plain(c, k, "x")
        assert isinstance(rv.plain(c, k, "x", {}), _Err)


# ---------------------------------------------------------------- navigate

class _Untrusted:
    untrusted = True


def _nav_pairs():
    u = _Untrusted()
    for prof, flag in ((None, False), (u, True)):
        yield (nav.approval_navigate(token="payment", ttl_ms=600000, profile=prof),
               ("nav_approval", "payment", 600000, "", flag))
        yield (nav.approval_navigate(token="payment", standing_grant="grant#7", profile=prof),
               ("nav_approval", "payment", -1, "grant#7", flag))
        yield (nav.approval_navigate(token="payment", ttl_ms=0, standing_grant="g#1",
                                     profile=prof),
               ("nav_approval", "payment", 0, "g#1", flag))
        for budget in (True, False):
            yield (nav.ceiling_navigate(param="calls", child_value="100", parent_bound="10",
                                        bound_site="P", is_budget=budget, profile=prof),
                   ("nav_ceiling", "calls", "100", "10", "P", budget, flag))
        for kw in ({"kind": "o1", "resource": "Sock"},
                   {"kind": "o1", "resource": "Sock", "binding": "s", "seam": True},
                   {"kind": "b1", "resource": "Sock", "mode": "borrowed", "clause": "compensate"},
                   {"kind": "b1", "resource": "Sock", "mode": "borrowed", "clause": "state"},
                   {"kind": "b1", "resource": "Sock", "mode": "borrowed", "clause": "other"},
                   {"kind": "f9", "binding": "inst"}, {"kind": "f9"},
                   {"kind": "r0", "returns": "Int", "handle_name": "Db"},
                   {"kind": "r0", "returns": "Int"}):
            args = [kw.get(k) or "" for k in ("kind", "resource", "mode", "clause",
                                              "binding", "returns", "handle_name")]
            yield (nav.ownership_navigate(**kw, profile=prof),
                   ("nav_ownership", *args, bool(kw.get("seam")), flag))
        for fact, rule in (("unavailable", None), ("8/12 partial", None),
                           ("8/12 partial", "component * requires evidence")):
            yield (nav.evidence_navigate(facet="fault-sweep", threshold="full", fact=fact,
                                         producer="the fault gauntlet run",
                                         rule_line=rule, profile=prof),
                   ("nav_evidence", "fault-sweep", "full", fact, "the fault gauntlet run",
                    rule or "", flag))
        yield (nav.cache_navigate(kind="add", what="`S.g`", profile=prof),
               ("nav_cache", "add", "`S.g`", "", "", flag))
        yield (nav.cache_navigate(kind="drop", what="`S.g`", clause="ttl", profile=prof),
               ("nav_cache", "drop", "`S.g`", "ttl", "", flag))
        yield (nav.cache_navigate(kind="blocked", what="`S.g`", category="witnessed",
                                  profile=prof),
               ("nav_cache", "blocked", "`S.g`", "", "witnessed", flag))
        yield (nav.blocked_record(family="cache", reason="anything", profile=prof),
               ("nav_blocked_record", "cache", "anything", None, flag))


def test_navigate_records_byte_equal(rv):
    for want, (fn, *args) in _nav_pairs():
        assert _j(getattr(rv, fn)(*args)) == _j(want), (fn, args)


def test_navigate_alternatives_sort_like_the_reference(rv):
    alts = [nav.alternative(enacts=e, action=a, ref=r, clears=c, mutable_operand=m)
            for e, a, r, c, m in (
                ("runtime-approval", "b", "r1", False, False),
                ("author", "z", None, True, False), ("operator", "a", "x", False, True),
                ("author", "a", "q", True, True), ("author", "a", None, False, False))]
    for a, (e, act, r, c, m) in zip(alts, (
            ("runtime-approval", "b", "r1", False, False),
            ("author", "z", None, True, False), ("operator", "a", "x", False, True),
            ("author", "a", "q", True, True), ("author", "a", None, False, False))):
        assert _j(rv.nav_alternative(e, act, r or "", c, m)) == _j(a)
    want = nav.record(family="policy-deny", refused={"k": "v"}, reason="r",
                      alternatives=alts)
    got = rv.nav_record("policy-deny", {"k": "v"}, False, "r", alts, False)
    assert _j(got) == _j(want)
