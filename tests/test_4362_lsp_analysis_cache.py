"""PERF-12 (issue #4362): the LSP analysis memo, Python server half.

Every request used to re-run the whole pipeline over the whole document:
didChange compiled it, hover compiled it again for the guarantee lookup and
parsed it again for the symbol table, and codeAction compiled it (and every
candidate patch) again. `compute_diagnostics` and `build_symbols` are pure
in (text, filename) — a bare `compile_source` and the parser read nothing
from the disk — so their answers are now memoised on a hash of the content,
bounded and FIFO-evicted, with a deep copy handed to every caller.

These tests pin both halves of that deal:

  * the perf pins count `compile_source` / `Parser` calls and demand that a
    repeat request on an unchanged document does not re-run the pipeline;
  * the guard pins demand that the memo never changes an answer: same
    content, same answer; different content, recomputed; a caller mutating
    a returned object never poisons what the next caller reads; and the
    memo stays bounded however many documents a session opens.
"""

import pytest

from revl.lsp import analysis
from revl.lsp.document import Position

REJECTED = "fn add(a: Int, b: Int) -> Int {\n  return a + c\n}\n"
CLEAN = (
    "fn helper(x: Int) -> Int {\n"
    "  return x\n"
    "}\n"
    "fn main() -> Int {\n"
    "  return helper(1)\n"
    "}\n"
)
DOC = "".join(
    f"fn helper{i}(x: Int) -> Int {{\n  return x\n}}\n"
    f"fn main{i}() -> Int {{\n  return helper{i}(1)\n}}\n"
    for i in range(10))


@pytest.fixture(autouse=True)
def _empty_memo():
    """No memo entry leaks between tests (guarded: the base has no memo)."""
    memo = getattr(analysis, "_ANALYSIS_MEMO", None)
    if memo is not None:
        memo.clear()
    yield
    if memo is not None:
        memo.clear()


def _count_compiles(monkeypatch):
    real = analysis.compile_source
    calls = {"n": 0}

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(analysis, "compile_source", counting)
    return calls


def _count_parses(monkeypatch):
    real = analysis.Parser
    calls = {"n": 0}

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(analysis, "Parser", counting)
    return calls


def test_repeat_diagnostics_request_does_not_recompile(monkeypatch):
    calls = _count_compiles(monkeypatch)
    first = analysis.compute_diagnostics(REJECTED, "<t>.rvl")
    second = analysis.compute_diagnostics(REJECTED, "<t>.rvl")
    assert first == second and len(first) == 1
    assert calls["n"] == 1, (
        f"PERF-12: {calls['n']} compiles for two requests on an unchanged "
        "document — the content memo is not engaging")


def test_repeat_symbols_request_does_not_reparse(monkeypatch):
    calls = _count_parses(monkeypatch)
    first = analysis.build_symbols(DOC, "<t>.rvl")
    second = analysis.build_symbols(DOC, "<t>.rvl")
    assert len(first.idents) == len(second.idents) > 0
    assert calls["n"] == 1, (
        f"PERF-12: {calls['n']} parses for two requests on an unchanged "
        "document — the content memo is not engaging")


def test_hover_after_a_change_does_not_recompile(monkeypatch):
    """The editor's flow: didChange publishes, then hover asks again."""
    calls = _count_compiles(monkeypatch)
    analysis.compute_diagnostics(REJECTED, "<t>.rvl")   # the didChange publish
    hover = analysis.compute_hover(REJECTED, Position(1, 13), "<t>.rvl")
    assert hover is not None
    assert calls["n"] == 1, (
        f"PERF-12: {calls['n']} compiles for one change plus one hover on "
        "the same document — hover re-ran the whole pipeline")


def test_memo_is_bounded():
    memo = getattr(analysis, "_ANALYSIS_MEMO", None)
    assert memo is not None, "PERF-12: the analysis memo does not exist"
    bound = analysis._ANALYSIS_MEMO_BOUND
    for i in range(bound + 10):
        analysis.compute_diagnostics(f"fn f{i}(x: Int) -> Int {{ return x }}\n",
                                     "<t>.rvl")
    assert len(memo) <= bound, (
        f"PERF-12: the memo grew to {len(memo)} entries, past its bound "
        f"of {bound} — a long session would retain without limit")


def test_returned_diagnostics_are_independent_copies():
    first = analysis.compute_diagnostics(REJECTED, "<t>.rvl")
    first[0]["code"] = "MUTATED"
    first.append({"bogus": True})
    second = analysis.compute_diagnostics(REJECTED, "<t>.rvl")
    assert len(second) == 1 and second[0]["code"] == "G1", (
        "a caller mutating a returned answer poisoned the memo")


def test_returned_symbol_tables_are_independent_copies():
    first = analysis.build_symbols(DOC, "<t>.rvl")
    first.idents.append("bogus")
    for symbol in first.declarations():
        symbol.column = -1
    second = analysis.build_symbols(DOC, "<t>.rvl")
    assert len(second.idents) == len(first.idents) - 1
    assert all(s.column >= 0 for s in second.declarations()), (
        "a caller mutating a returned table poisoned the memo")


def test_different_content_is_recomputed_not_served_stale():
    rejected = analysis.compute_diagnostics(REJECTED, "<t>.rvl")
    clean = analysis.compute_diagnostics(CLEAN, "<t>.rvl")
    assert len(rejected) == 1 and clean == []
    assert analysis.compute_diagnostics(REJECTED, "<t>.rvl") == rejected
    assert analysis.compute_diagnostics(CLEAN, "<t>.rvl") == clean


def test_memo_hit_answers_match_a_cold_answer():
    """Warm and cold paths agree, for diagnostics and for symbols."""
    cold_diags = analysis._diagnostics_uncached(REJECTED, "<t>.rvl") \
        if hasattr(analysis, "_diagnostics_uncached") \
        else analysis.compute_diagnostics(REJECTED, "<t>.rvl")
    analysis.compute_diagnostics(REJECTED, "<t>.rvl")  # warm the memo
    assert analysis.compute_diagnostics(REJECTED, "<t>.rvl") == cold_diags
    cold_table = analysis._build_symbols_uncached(DOC, "<t>.rvl") \
        if hasattr(analysis, "_build_symbols_uncached") \
        else analysis.build_symbols(DOC, "<t>.rvl")
    analysis.build_symbols(DOC, "<t>.rvl")              # warm the memo
    warm = analysis.build_symbols(DOC, "<t>.rvl")
    assert [s.name for s in warm.declarations()] == \
        [s.name for s in cold_table.declarations()]
    assert [(i.name, i.line, i.column) for i in warm.idents] == \
        [(i.name, i.line, i.column) for i in cold_table.idents]
