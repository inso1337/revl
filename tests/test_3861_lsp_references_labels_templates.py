"""issue #3861: find-references is exact about field labels and templates.

Two gaps in `compute_references` (src/revl/lsp/analysis.py):

1. a record field label with the same name as a binding was listed as a
   reference to that binding -- in `let r: Row = { id: id }` both `id` tokens
   were listed for the binding `id`. A label (a name followed by `:` right
   after `{` or `,`) now flags the token and is skipped; asking from the
   label itself returns nothing, like a member name.
2. a use inside a backtick template's `${...}` was never listed, because the
   references walk read only the top-level lex. Template parts are re-lexed
   with a line offset (the same way the parser re-parses them) and listed at
   their absolute line/column.
"""

from __future__ import annotations

from revl.lsp import Position, compute_references

URI = "file:///m.rvl"

LABELS = (
    "type Row = { id: Int, name: Str }\n"
    "fn make(id: Int) -> Row {\n"
    "  return { id: id, name: \"x\" }\n"
    "}\n"
    "fn read(r: Row) -> Int {\n"
    "  return r.id\n"
    "}\n"
)

TEMPLATE = (
    "fn show(count: Int) -> Str {\n"
    "  return `count: ${count} items`\n"
    "}\n"
    "fn twice(count: Int) -> Str {\n"
    "  return `${count}` + `${count + 1}`\n"
    "}\n"
)


def _at(text: str, needle: str, word: str) -> Position:
    for line, row in enumerate(text.split("\n")):
        if needle in row:
            return Position(line, row.index(needle) + needle.index(word))
    raise AssertionError(f"{needle!r} is not in the fixture")


def _starts(locations: list[dict]) -> list[tuple[int, int]]:
    return [(loc["range"]["start"]["line"], loc["range"]["start"]["character"])
            for loc in locations]


def test_field_label_is_not_a_reference_to_a_same_named_binding():
    # cursor on the `id` parameter of `make`: the declaration, and the VALUE
    # `id` after the `:` in the record literal -- but not the label `id`
    # (line 2, col 11) and not the field declaration in `type Row` (line 0)
    found = _starts(compute_references(LABELS, URI, _at(LABELS, "fn make(id", "id")))
    assert found == [(1, 8), (2, 15)], found


def test_cursor_on_a_field_label_finds_nothing():
    label = Position(2, 11)  # the `id` right after `{`
    assert compute_references(LABELS, URI, label) == []
    type_field = Position(0, 13)  # the `id` in `type Row = { id: Int, ... }`
    assert compute_references(LABELS, URI, type_field) == []


def test_member_uses_are_still_skipped():
    # `r.id` on the last line is a member, not a use of any `id` binding
    found = _starts(compute_references(LABELS, URI, _at(LABELS, "fn make(id", "id")))
    assert (4, 9) not in found


def test_template_interpolation_is_a_reference():
    # cursor on the `count` parameter of `show`: the declaration plus the
    # `${count}` use inside the backtick template, at its real column
    found = _starts(compute_references(TEMPLATE, URI, _at(TEMPLATE, "fn show(count", "count")))
    assert found == [(0, 8), (1, 19)], found


def test_template_uses_in_a_later_function_resolve_to_that_functions_param():
    # `count` in `twice` is a different symbol: its own declaration and its
    # two `${...}` uses, and none of `show`'s
    found = _starts(compute_references(TEMPLATE, URI, _at(TEMPLATE, "fn twice(count", "count")))
    assert found == [(3, 9), (4, 12), (4, 25)], found
    assert (0, 8) not in found and (1, 19) not in found
