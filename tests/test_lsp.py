"""Slice-1 language server (roadmap item 126): diagnostics, hover, go-to-def,
and the stdio framing loop.

The three capabilities are asserted through the plain analysis functions (text
+ position in, LSP payload out — no socket), and one test drives real messages
through the `Content-Length` framing to prove the loop parses and serializes.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from revl.lsp import (
    LspServer,
    Position,
    compute_completions,
    compute_definition,
    compute_diagnostics,
    compute_document_symbols,
    compute_hover,
    compute_references,
)
from revl.lsp import protocol

# a program with one undeclared-variable rejection: `c` on line 2 is neither a
# parameter nor a `let`, which the checker refuses under G1
REJECTED = "fn add(a: Int, b: Int) -> Int {\n  return a + c\n}\n"

# a clean two-function program for cross-declaration go-to-definition
CLEAN = (
    "fn helper(x: Int) -> Int {\n"
    "  return x\n"
    "}\n"
    "fn main() -> Int {\n"
    "  return helper(1)\n"
    "}\n"
)


# ------------------------------------------------------------ diagnostics

def test_diagnostics_report_the_rejection_code_and_range():
    diags = compute_diagnostics(REJECTED)
    assert len(diags) == 1
    diag = diags[0]
    # the code is the guarantee the checker names, via diagnostics.classify
    assert diag["code"] == "G1"
    assert diag["severity"] == 1  # error
    assert diag["source"] == "revl"
    # the range lands on `c` (line 2 -> zero-based line 1), tightened onto the
    # named token rather than the whole line
    assert diag["range"]["start"]["line"] == 1
    assert diag["range"]["start"]["character"] == 13
    assert diag["range"]["end"]["character"] == 14
    assert "not declared" in diag["message"]


def test_clean_program_has_no_diagnostics():
    assert compute_diagnostics(CLEAN) == []


def test_syntax_error_still_produces_a_diagnostic():
    diags = compute_diagnostics("fn broken( {\n")
    assert len(diags) == 1
    assert diags[0]["message"]


# ------------------------------------------------------------ hover

def test_hover_on_a_diagnostic_token_surfaces_the_guarantee():
    # cursor on `c`, the offending token (line 2, column 13 zero-based)
    hover = compute_hover(REJECTED, Position(1, 13))
    value = hover["contents"]["value"]
    assert "G1" in value
    # the GUARANTEES text and the FIXES text, both from diagnostics.explain
    assert "declared access" in value
    assert "Fix:" in value


def test_hover_survives_a_covered_code_with_no_guarantee(monkeypatch):
    """issue #2028: `explain` now answers codes that enforce no guarantee, so
    the hover headline must not index `guarantee` directly — the reference
    raised `KeyError: 'guarantee'` here and the Rust reference-agreement suite
    caught it, the binary answering `result: null` where the reference 500'd."""
    from revl.lsp import analysis

    monkeypatch.setattr(analysis, "explain", lambda code: {
        "ok": True, "code": code, "category": "lifecycle",
        "meaning": "the session was halted", "fix": "reload the composition",
    })
    hover = compute_hover(REJECTED, Position(1, 13))
    value = hover["contents"]["value"]
    assert "G1" in value
    assert "the session was halted" in value
    assert "Fix: reload the composition" in value


def test_hover_on_a_valid_symbol_beside_the_error_shows_its_type():
    # `a` sits on the same line as the rejection but is a valid parameter; its
    # hover is its own type, not the neighbouring diagnostic's guarantee
    hover = compute_hover(REJECTED, Position(1, 9))
    assert hover["contents"]["value"] == "```revl\na: Int\n```"


def test_hover_on_a_declaration_shows_its_signature():
    hover = compute_hover(CLEAN, Position(0, 3))  # `helper` at its declaration
    assert "fn helper(x: Int) -> Int" in hover["contents"]["value"]


def test_hover_off_an_identifier_is_none():
    assert compute_hover(CLEAN, Position(2, 0)) is None  # the `}` line


# ------------------------------------------------------------ definition

def test_definition_jumps_to_the_declaration():
    # `helper` used on line 5 (zero-based 4) resolves to its declaration line 1
    loc = compute_definition(CLEAN, "file:///m.rvl", Position(4, 9))
    assert loc["uri"] == "file:///m.rvl"
    assert loc["range"]["start"]["line"] == 0
    assert loc["range"]["start"]["character"] == 3  # the `helper` token


def test_definition_of_a_parameter_lands_on_the_parameter():
    # `x` used in helper's body resolves to the parameter binding on line 1
    loc = compute_definition(CLEAN, "file:///m.rvl", Position(1, 9))
    assert loc["range"]["start"]["line"] == 0
    assert loc["range"]["start"]["character"] == 10  # `x` in the parameter list


def test_definition_of_an_unknown_symbol_is_none():
    assert compute_definition(CLEAN, "file:///m.rvl", Position(1, 2)) is None


# ------------------------------------------------------------ server dispatch

def test_initialize_advertises_the_slice_one_capabilities():
    server = LspServer()
    out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    caps = out[0]["result"]["capabilities"]
    assert caps["hoverProvider"] is True
    assert caps["definitionProvider"] is True
    assert caps["textDocumentSync"] == 1
    # issue #2701 slice 1: the outline and find-references
    assert caps["documentSymbolProvider"] is True
    assert caps["referencesProvider"] is True
    # slice 2: completion, with no resolve round trip and no trigger characters
    assert caps["completionProvider"] == {"resolveProvider": False, "triggerCharacters": []}
    assert "renameProvider" not in caps


def test_did_open_publishes_diagnostics():
    server = LspServer()
    out = server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": "file:///a.rvl", "text": REJECTED}},
    })
    assert len(out) == 1
    note = out[0]
    assert note["method"] == "textDocument/publishDiagnostics"
    assert note["params"]["uri"] == "file:///a.rvl"
    assert note["params"]["diagnostics"][0]["code"] == "G1"


def test_did_change_republishes_against_the_new_text():
    server = LspServer()
    server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": "file:///a.rvl", "text": REJECTED}},
    })
    out = server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didChange",
        "params": {"textDocument": {"uri": "file:///a.rvl"},
                   "contentChanges": [{"text": CLEAN}]},
    })
    # the edit fixed the program, so the client's squiggles are cleared
    assert out[0]["params"]["diagnostics"] == []


def test_hover_request_over_a_tracked_document():
    server = LspServer()
    server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": "file:///a.rvl", "text": CLEAN}},
    })
    out = server.handle({
        "jsonrpc": "2.0", "id": 7, "method": "textDocument/hover",
        "params": {"textDocument": {"uri": "file:///a.rvl"},
                   "position": {"line": 0, "character": 3}},
    })
    assert out[0]["id"] == 7
    assert "fn helper" in out[0]["result"]["contents"]["value"]


def test_unknown_request_is_a_method_not_found_error():
    server = LspServer()
    out = server.handle({"jsonrpc": "2.0", "id": 9, "method": "textDocument/rename"})
    assert out[0]["error"]["code"] == -32601


# ------------------------------------------------------------ outline and references
#
# issue #2701 slice 1. The fixture has one of each declaration kind and a
# component whose method calls the module `pick` before `let pick` shadows it.

NAVIGATION = (Path(__file__).parent / "fixtures" / "lsp" / "navigation.rvl").read_text(encoding="utf-8")
NAV_URI = "file:///navigation.rvl"


def _at(needle: str, word: str, text: str = NAVIGATION) -> Position:
    """The position of `word` inside the first line containing `needle`."""
    for line, row in enumerate(text.split("\n")):
        if needle in row:
            return Position(line, row.index(needle) + needle.index(word))
    raise AssertionError(f"{needle!r} is not in the fixture")


def _starts(locations: list[dict]) -> list[tuple[int, int]]:
    return [(loc["range"]["start"]["line"], loc["range"]["start"]["character"])
            for loc in locations]


def test_document_symbol_lists_declarations_in_source_order():
    symbols = compute_document_symbols(NAVIGATION)
    assert [(s["name"], s["kind"]) for s in symbols] == [
        ("Row", 23), ("Clock", 11), ("parse_port", 12), ("pick", 12),
        ("shown", 12), ("Labeler", 11), ("Picker", 5), ("again", 12),
    ]
    pick = symbols[3]
    decl = _at("fn pick(", "pick")
    assert pick["detail"] == "fn pick(rows: List[Str], fallback: Str) -> Str"
    assert pick["selectionRange"] == {
        "start": {"line": decl.line, "character": decl.character},
        "end": {"line": decl.line, "character": decl.character + 4}}
    # the range runs from the declaration line to its closing brace, not into
    # the blank line before the next declaration
    assert pick["range"]["start"] == {"line": decl.line, "character": 0}
    assert pick["range"]["end"] == {"line": decl.line + 2, "character": 1}
    picker = symbols[6]
    assert [(c["name"], c["kind"], c["detail"]) for c in picker["children"]] == [
        ("clock", 7, "clock: Clock"), ("tag", 7, "tag: Str")]
    tag = _at("config { tag", "tag")
    assert picker["children"][1]["selectionRange"]["start"] == {
        "line": tag.line, "character": tag.character}
    assert all("children" not in s for s in symbols if s["kind"] != 5)


def test_document_symbol_of_a_document_that_does_not_parse_is_empty():
    assert compute_document_symbols("fn broken( {\n") == []


def test_references_for_a_function_exclude_shadowing_locals():
    found = _starts(compute_references(NAVIGATION, NAV_URI, _at("fn pick(", "pick")))
    before_let = _at("let first = pick(", "pick")
    module_call = _at("return pick(", "pick")
    decl = _at("fn pick(", "pick")
    assert found == [(decl.line, decl.character),
                     (before_let.line, before_let.character),
                     (module_call.line, module_call.character)]
    # asking from a use finds the same set
    assert _starts(compute_references(NAVIGATION, NAV_URI, module_call)) == found


def test_references_for_the_shadowing_local_are_its_own_uses():
    let_site = _at("let pick = first", "pick")
    use = _at("let later = pick", "pick")
    found = _starts(compute_references(NAVIGATION, NAV_URI, use))
    assert found == [(let_site.line, let_site.character), (use.line, use.character)]


def test_a_call_before_the_let_resolves_to_the_module_name():
    loc = compute_definition(NAVIGATION, NAV_URI, _at("let first = pick(", "pick"))
    decl = _at("fn pick(", "pick")
    assert loc["range"]["start"] == {"line": decl.line, "character": decl.character}
    hover = compute_hover(NAVIGATION, _at("let first = pick(", "pick"))
    assert "fn pick(rows: List[Str]" in hover["contents"]["value"]


def test_a_let_right_hand_side_resolves_to_the_module_name():
    # `let total = total(1)`: the call on the right-hand side runs before the
    # local exists, so it is the module `total`, and only later lines see the
    # local
    text = (
        "fn total(n: Int) -> Int {\n"
        "  return n\n"
        "}\n"
        "fn main() -> Int {\n"
        "  let total = total(1)\n"
        "  return total\n"
        "}\n"
    )
    module = _starts(compute_references(text, "file:///m.rvl", Position(0, 3)))
    assert module == [(0, 3), (4, 14)]
    local = _starts(compute_references(text, "file:///m.rvl", Position(5, 9)))
    assert local == [(4, 6), (5, 9)]
    hover = compute_hover(text, Position(4, 16))
    assert hover["contents"]["value"] == "```revl\nfn total(n: Int) -> Int\n```"
    loc = compute_definition(text, "file:///m.rvl", Position(4, 16))
    assert loc["range"]["start"] == {"line": 0, "character": 3}


def test_a_one_line_body_sees_its_parameter():
    text = "pub fn exported(n: Int) -> Int { return n + 1 }\n"
    hover = compute_hover(text, Position(0, 40))
    assert hover["contents"]["value"] == "```revl\nn: Int\n```"
    assert _starts(compute_references(text, "file:///m.rvl", Position(0, 40))) == [
        (0, 16), (0, 40)]


def test_a_multi_line_let_pattern_names_its_bindings_where_they_are_written():
    text = (
        "type P = { a: Int, b: Int }\n"
        "fn pair(p: P) -> Int {\n"
        "  let {\n"
        "    a,\n"
        "    b\n"
        "  } = p\n"
        "  return a + b\n"
        "}\n"
    )
    assert _starts(compute_references(text, "file:///m.rvl", Position(6, 13))) == [
        (4, 4), (6, 13)]


def test_references_without_declaration_omits_the_declaration_site():
    position = _at("return pick(", "pick")
    with_decl = _starts(compute_references(NAVIGATION, NAV_URI, position, True))
    without = _starts(compute_references(NAVIGATION, NAV_URI, position, False))
    decl = _at("fn pick(", "pick")
    assert (decl.line, decl.character) in with_decl
    assert without == [hit for hit in with_decl if hit != (decl.line, decl.character)]


def test_references_skip_comments_strings_and_member_names():
    text = (
        "// pick is mentioned here\n"
        "fn pick(n: Int) -> Int {\n"
        "  return n\n"
        "}\n"
        "fn main(row: Row) -> Str {\n"
        "  let x = pick(1)\n"
        "  return \"pick\" + row.pick\n"
        "}\n"
    )
    found = _starts(compute_references(text, "file:///m.rvl", Position(1, 3)))
    assert found == [(1, 3), (5, 10)]
    # asking from the member name itself finds nothing
    assert compute_references(text, "file:///m.rvl", Position(6, 23)) == []


def test_references_off_an_identifier_or_unknown_name_are_empty():
    assert compute_references(CLEAN, "file:///m.rvl", Position(2, 0)) == []
    assert compute_references(CLEAN, "file:///m.rvl", Position(1, 2)) == []


def test_document_symbol_and_references_requests_over_a_tracked_document():
    server = LspServer()
    server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": NAV_URI, "text": NAVIGATION}},
    })
    out = server.handle({
        "jsonrpc": "2.0", "id": 11, "method": "textDocument/documentSymbol",
        "params": {"textDocument": {"uri": NAV_URI}},
    })
    assert out[0]["result"] == compute_document_symbols(NAVIGATION, "/navigation.rvl")
    position = _at("return pick(", "pick")
    out = server.handle({
        "jsonrpc": "2.0", "id": 12, "method": "textDocument/references",
        "params": {"textDocument": {"uri": NAV_URI},
                   "position": {"line": position.line, "character": position.character},
                   "context": {"includeDeclaration": False}},
    })
    assert out[0]["id"] == 12
    assert out[0]["result"] == compute_references(NAVIGATION, NAV_URI, position, False)
    # an unopened document has no outline and no references
    out = server.handle({
        "jsonrpc": "2.0", "id": 13, "method": "textDocument/references",
        "params": {"textDocument": {"uri": "file:///absent.rvl"},
                   "position": {"line": 0, "character": 0}},
    })
    assert out[0]["result"] == []


# ------------------------------------------------------------ binders

def test_a_parameter_named_like_its_function_keeps_its_own_column():
    text = (
        "fn pick(pick: Int) -> Int {\n"
        "  return pick\n"
        "}\n"
        "fn main() -> Int {\n"
        "  return pick(1)\n"
        "}\n"
    )
    # from the fn name: the declaration and the module call, not the parameter
    assert _starts(compute_references(text, "file:///m.rvl", Position(0, 3))) == [
        (0, 3), (4, 9)]
    # from the parameter's use: the parameter and its use
    assert _starts(compute_references(text, "file:///m.rvl", Position(1, 9))) == [
        (0, 8), (1, 9)]
    loc = compute_definition(text, "file:///m.rvl", Position(1, 9))
    assert loc["range"]["start"]["line"] == 0


BINDERS = (
    "fn item(n: Int) -> Int {\n"
    "  return n\n"
    "}\n"
    "fn walk(xs: List[Int]) -> Int {\n"
    "  var sum = 0\n"
    "  for (item of xs) {\n"
    "    sum = sum + item\n"
    "  }\n"
    "  let got = match first(xs) {\n"
    "    Some(item) => item,\n"
    "    None => 0\n"
    "  }\n"
    "  let bump = (item) => item + 1\n"
    "  return sum\n"
    "}\n"
    "fn main() -> Int {\n"
    "  return item(2)\n"
    "}\n"
)


def test_for_match_and_arrow_binders_are_not_references_to_a_module_function():
    found = _starts(compute_references(BINDERS, "file:///m.rvl", Position(0, 3)))
    assert found == [(0, 3), (16, 9)]


def test_a_for_binder_is_a_local_from_its_own_name():
    found = _starts(compute_references(BINDERS, "file:///m.rvl", Position(6, 16)))
    # the first binding of `item` in `walk` is the `for` one; the match arm
    # and the arrow bind the same name in the same scope
    assert found[:2] == [(5, 7), (6, 16)]
    hover = compute_hover(BINDERS, Position(6, 16))
    assert hover["contents"]["value"] == "```revl\nfor item\n```"
    assert compute_definition(BINDERS, "file:///m.rvl", Position(6, 16))["range"]["start"] == {
        "line": 5, "character": 7}


def test_a_match_arm_and_an_arrow_bind_their_names():
    text = (
        "fn walk(xs: List[Int]) -> Int {\n"
        "  let got = match first(xs) {\n"
        "    Some(hit) => hit,\n"
        "    None => 0\n"
        "  }\n"
        "  let bump = (one) => one + 1\n"
        "  return got\n"
        "}\n"
    )
    assert _starts(compute_references(text, "file:///m.rvl", Position(2, 17))) == [
        (2, 9), (2, 17)]
    assert compute_hover(text, Position(2, 17))["contents"]["value"] == "```revl\nSome(hit)\n```"
    assert _starts(compute_references(text, "file:///m.rvl", Position(5, 22))) == [
        (5, 14), (5, 22)]


def test_an_arrow_with_a_return_annotation_binds_from_its_own_name():
    text = (
        "fn walk(n: Int) -> Int {\n"
        "  let step = (item): Int => item + n\n"
        "  return step(n)\n"
        "}\n"
        "\n"
        "fn item(n: Int) -> Int {\n"
        "  return n + 1\n"
        "}\n"
    )
    uri = "file:///m.rvl"
    # the use resolves to the binder, not to the module fn
    assert compute_definition(text, uri, Position(1, 28))["range"]["start"] == {
        "line": 1, "character": 14}
    assert _starts(compute_references(text, uri, Position(1, 28))) == [(1, 14), (1, 28)]
    # before the binder's own name, `item` is still the module fn
    for column in (0, 2):
        details = {item["label"]: item["detail"]
                   for item in compute_completions(text, Position(1, column))
                   if item["kind"] != 14}
        assert details["item"] == "fn item(n: Int) -> Int"


# ------------------------------------------------------------ completion

def _labels(items: list[dict]) -> list[str]:
    return [item["label"] for item in items]


def test_completion_offers_the_names_in_force_then_the_keywords():
    position = _at("let later = pick", "pick")
    items = compute_completions(NAVIGATION, position)
    labels = _labels(items)
    # the component's requires and config, the locals bound by this line, then
    # the module declarations in source order
    names = [item["label"] for item in items if item["kind"] != 14]
    assert names == ["clock", "tag", "first", "pick", "Row", "Clock", "parse_port",
                     "shown", "Labeler", "Picker", "again"]
    # the local `pick` shadows the module one: listed once, as the local
    pick = items[labels.index("pick")]
    assert pick == {"label": "pick", "kind": 6, "detail": "let pick"}
    assert items[labels.index("parse_port")] == {
        "label": "parse_port", "kind": 3,
        "detail": "extern pure fn parse_port(raw: Str) -> Int"}
    assert items[labels.index("Row")]["kind"] == 22
    assert items[labels.index("Clock")]["kind"] == 8
    assert items[labels.index("Picker")]["kind"] == 7
    keywords = [item for item in items if item["kind"] == 14]
    assert {"fn", "let", "match", "return"} <= {item["label"] for item in keywords}
    assert all(set(item) == {"label", "kind"} for item in keywords)
    assert labels.index("again") < labels.index(keywords[0]["label"])


def test_completion_before_a_let_offers_the_module_name():
    # on the line that calls the module `pick`, the later `let pick` is not in
    # force yet, nor is `first`, which this very line binds
    items = compute_completions(NAVIGATION, _at("let first = pick(", "pick"))
    labels = _labels(items)
    assert "first" not in labels
    assert items[labels.index("pick")]["detail"] == "fn pick(rows: List[Str], fallback: Str) -> Str"


def test_completion_outside_any_declaration_offers_the_module_names():
    items = compute_completions(NAVIGATION, Position(0, 0))
    names = [item["label"] for item in items if item["kind"] != 14]
    assert names == ["Row", "Clock", "parse_port", "pick", "shown", "Labeler",
                     "Picker", "again"]


def test_completion_on_a_document_that_does_not_parse_offers_the_keywords():
    items = compute_completions("fn broken( {\n", Position(0, 3))
    assert items and all(item["kind"] == 14 for item in items)


def test_completion_request_over_a_tracked_document():
    server = LspServer()
    server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": NAV_URI, "text": NAVIGATION}},
    })
    position = _at("return later", "later")
    out = server.handle({
        "jsonrpc": "2.0", "id": 21, "method": "textDocument/completion",
        "params": {"textDocument": {"uri": NAV_URI},
                   "position": {"line": position.line, "character": position.character}},
    })
    assert out[0]["id"] == 21
    assert out[0]["result"] == compute_completions(NAVIGATION, position, "/navigation.rvl")
    assert "later" in _labels(out[0]["result"])
    out = server.handle({
        "jsonrpc": "2.0", "id": 22, "method": "textDocument/completion",
        "params": {"textDocument": {"uri": "file:///absent.rvl"},
                   "position": {"line": 0, "character": 0}},
    })
    assert out[0]["result"] == []


# ------------------------------------------------------------ stdio framing

def test_framing_round_trip_drives_initialize_and_hover():
    """Feed two real Content-Length frames through the byte-level loop and read
    the framed replies back, proving the wire codec parses and serializes."""
    server = LspServer()

    def frame(message: dict) -> bytes:
        buf = io.BytesIO()
        protocol.write_message(buf, message)
        return buf.getvalue()

    inbound = (
        frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        + frame({"jsonrpc": "2.0", "method": "textDocument/didOpen",
                 "params": {"textDocument": {"uri": "file:///a.rvl", "text": REJECTED}}})
    )
    stdin = io.BytesIO(inbound)
    stdout = io.BytesIO()

    # drive the two messages by hand through the same read/handle/write path
    # the serve loop uses
    for _ in range(2):
        message = protocol.read_message(stdin)
        assert message is not None
        for outgoing in server.handle(message):
            protocol.write_message(stdout, outgoing)

    stdout.seek(0)
    first = protocol.read_message(stdout)
    second = protocol.read_message(stdout)
    assert first["id"] == 1
    assert first["result"]["capabilities"]["hoverProvider"] is True
    assert second["method"] == "textDocument/publishDiagnostics"
    assert second["params"]["diagnostics"][0]["code"] == "G1"
    # the stream holds exactly the two framed replies
    assert protocol.read_message(stdout) is None


def test_read_message_returns_none_at_eof():
    assert protocol.read_message(io.BytesIO(b"")) is None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
