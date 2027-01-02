"""The compiler surfaces, projected for a human editor.

Slice 1 reuses the exact machinery `revl` already runs — nothing here
re-implements a check, a message, or a symbol table:

  * diagnostics come from `compile_source` (the CLI's own entry point) run to
    its first rejection, each `RevlError` mapped through `diagnostics.classify`;
  * hover text for a diagnostic is `diagnostics.explain` — the same GUARANTEES
    and FIXES `revl explain` prints;
  * hover, go-to-definition, the outline and find-references over declared
    names read the parser's AST, with name columns from the lexer's tokens.

The module deals only in plain data (dicts and small dataclasses). The wire
protocol lives in `protocol`/`server`; keeping the analysis pure makes every
capability callable — and assertable — from a unit test without a socket.
"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass

from ..compiler import compile_source
from ..diagnostics import classify, explain
from ..errors import RevlError
from ..lexer import KEYWORDS, _match_brace, _REVL_TRIVIA, lex
from ..parser import (
    ExprArrow,
    ExprMatch,
    ExternDecl,
    FnDecl,
    ForStmt,
    LetPatternStmt,
    LetStmt,
    Parser,
    Program,
    TypeDecl,
)
from .document import Position, find_symbol_column, line_text, word_at

# LSP DiagnosticSeverity
_SEVERITY = {"error": 1, "warning": 2, "information": 3, "hint": 4}


# ---------------------------------------------------------------- memo
#
# PERF-12 (issue #4362): every request re-ran the whole pipeline over the
# whole document — didChange compiled it, hover compiled it AGAIN for the
# guarantee lookup and parsed it again for the symbol table, and codeAction
# compiled it (and every candidate patch) again. Both memoed entry points
# are pure in (text, filename) — a bare `compile_source` and the parser read
# nothing from the disk — so their answers are memoised on a hash of the
# content, which is what makes a repeat request on an unchanged document
# free. The memo is bounded and FIFO-evicted: a long editing session must
# not grow it without bound, and a miss simply recomputes, so eviction
# costs speed and never correctness. Callers receive a deep copy, so no
# caller can mutate the memoed answer another caller later reads.
_ANALYSIS_MEMO: dict = {}
_ANALYSIS_MEMO_BOUND = 32


def _memoized(kind: str, text: str, filename: str, compute):
    """The content-keyed answer for one pure analysis entry point."""
    key = (kind, filename,
           hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest())
    hit = _ANALYSIS_MEMO.get(key)
    if hit is not None:
        return copy.deepcopy(hit)
    value = compute()
    if len(_ANALYSIS_MEMO) >= _ANALYSIS_MEMO_BOUND:
        _ANALYSIS_MEMO.pop(next(iter(_ANALYSIS_MEMO)))
    _ANALYSIS_MEMO[key] = copy.deepcopy(value)
    return value


# ---------------------------------------------------------------- diagnostics

def compute_diagnostics(text: str, filename: str = "<lsp>.rvl") -> list[dict]:
    """The document's diagnostics as LSP `Diagnostic` objects.

    A multi-refusal compile raises a `RevlErrors` carrier (item 386) whose
    `.errors` holds every collected refusal, so the editor shows every squiggle
    at once; a single `RevlError` still yields a one-element list. On a clean
    compile the list is empty, which is how the client clears stale squiggles.

    A compiler CRASH — anything that is not a `RevlError` — becomes a
    diagnostic too (issue #314). The editor calls this on every keystroke, so
    half-typed source reaches inputs the compiler was never asked to survive
    (deep nesting exhausts the parser's stack, an over-long integer literal
    raises out of the lexer). Letting those propagate took the whole language
    server down; reporting them squiggles the document and keeps the session
    alive. The crash is deliberately shown rather than swallowed: a silent
    empty list would read as "your file is clean".

    Memoised on the content (see `_ANALYSIS_MEMO`): a repeat request on an
    unchanged document answers from the memo instead of recompiling.
    """
    return _memoized("diagnostics", text, filename,
                     lambda: _diagnostics_uncached(text, filename))


def _diagnostics_uncached(text: str, filename: str) -> list[dict]:
    """The uncached compile behind `compute_diagnostics`."""
    try:
        compile_source(text, filename)
    except RevlError as error:
        if ("nests deeper than the compiler" in str(error)
                or "expression nesting is deeper than the parser" in str(error)
                or "outside the 64-bit range" in str(error)):
            return [_crash_diagnostic(str(error))]
        errors = getattr(error, "errors", None) or [error]
        return [_diagnostic_from(text, one) for one in errors]
    except RecursionError:
        return [_crash_diagnostic(
            "this document nests too deeply for the compiler to analyse; the "
            "rest of the file was not checked")]
    except Exception as exc:  # noqa: BLE001 — a crash must not end the session
        return [_crash_diagnostic(
            f"the compiler failed on this document: {type(exc).__name__}: {exc}")]
    return []


def _crash_diagnostic(message: str) -> dict:
    """A diagnostic standing in for a compiler crash.

    Anchored at the start of the document because a crash has no line to point
    at: the failure happened instead of producing a location.
    """
    return {
        "range": {"start": {"line": 0, "character": 0},
                  "end": {"line": 0, "character": 0}},
        "severity": _SEVERITY["error"],
        "code": "REVL-INTERNAL",
        "source": "revl",
        "message": message,
    }


def _diagnostic_from(text: str, error: RevlError) -> dict:
    """One `RevlError` as an LSP Diagnostic, its structured code and category
    supplied by `diagnostics.classify` (not re-derived here)."""
    record = classify(error)
    return {
        "range": _range_for(text, error),
        "severity": _SEVERITY.get(record.get("severity", "error"), 1),
        "code": record.get("code", "REVL"),
        "source": "revl",
        "message": _message_of(record),
    }


def _message_of(record: dict) -> str:
    message = record.get("message", "")
    hint = record.get("hint")
    return f"{message}\n{hint}" if hint else message


def _range_for(text: str, error: RevlError) -> dict:
    """A range for the rejection. A `RevlError` carries a one-based line but no
    column, so tighten onto the token the message names in backticks when it
    can be found on that line, else cover the whole trimmed line."""
    line0 = max(error.line - 1, 0)
    named = _first_backticked(error.message)
    if named is not None:
        col = find_symbol_column(text, error.line, named)
        if col is not None:
            return _span(line0, col, col + len(named))
    return _whole_line_span(text, line0)


def _first_backticked(message: str) -> str | None:
    start = message.find("`")
    if start < 0:
        return None
    end = message.find("`", start + 1)
    if end < 0:
        return None
    token = message[start + 1:end]
    # only worth locating when it is a bare identifier; a quoted phrase or type
    # would not match as a whole word on the source line
    return token if token and all(c.isalnum() or c == "_" for c in token) else None


def _whole_line_span(text: str, line0: int) -> dict:
    from .document import line_text

    row = line_text(text, line0)
    start = len(row) - len(row.lstrip())
    end = len(row) if row.strip() else start + 1
    return _span(line0, start, end)


def _span(line: int, start_char: int, end_char: int) -> dict:
    return {
        "start": {"line": line, "character": start_char},
        "end": {"line": line, "character": end_char},
    }


# ---------------------------------------------------------------- code actions

def compute_code_actions(text: str, uri: str, lsp_range: dict,
                         filename: str = "<lsp>.rvl") -> list[dict]:
    """Quick fixes for the diagnostics that overlap an editor's requested range.

    Each fixable diagnostic (see `fixgen`) becomes an LSP `CodeAction` of kind
    `quickfix` carrying a `WorkspaceEdit` against this document. A diagnostic
    with no safe mechanical rewrite yields no action, so the list is only the
    fixes the engine could verify. Recomputed from the text, matching slice 1's
    stateless stance — the client's `context.diagnostics` is not required."""
    from .fixgen import generate_fix

    actions: list[dict] = []
    for diag in compute_diagnostics(text, filename):
        if not _ranges_overlap(diag["range"], lsp_range):
            continue
        fix = generate_fix(text, diag, filename)
        if fix is None:
            continue
        actions.append({
            "title": fix.title,
            "kind": "quickfix",
            "diagnostics": [diag],
            "edit": {"changes": {uri: fix.edits}},
        })
    return actions


def _ranges_overlap(a: dict, b: dict) -> bool:
    """Whether two LSP ranges intersect, comparing by (line, character).

    Endpoints touch inclusively so an editor's zero-width cursor sitting on
    either edge of a diagnostic still surfaces its fix: overlap holds unless one
    range ends strictly before the other begins."""
    def point(p: dict) -> tuple[int, int]:
        return (p["line"], p["character"])

    return not (point(a["end"]) < point(b["start"]) or point(b["end"]) < point(a["start"]))


# ---------------------------------------------------------------- symbols

@dataclass
class Symbol:
    """A declared name the editor can hover, jump to, outline or find."""
    name: str
    line: int          # one-based, the declaration site
    kind: str          # fn | extern | type | service | component | param | let | bind
    detail: str        # the signature/type shown on hover
    # The one-based line the name becomes visible: the declaration line for
    # globals and parameters, the `let` line for a local, the line of the name
    # itself for a `for`, match-arm or arrow binder. Zero means `line`.
    bind_line: int = 0
    # Zero-based column of the name on `name_line`, taken from the lexer's
    # token span (the AST carries lines only).
    column: int = 0
    # The one-based line the name token itself sits on: `bind_line`, except
    # for a `let` pattern spread over several lines. Zero means `bind_line`.
    name_line: int = 0
    # One-based last line of a top-level declaration (the line before the next
    # one, trailing blank lines trimmed); zero for a local.
    end_line: int = 0

    def __post_init__(self) -> None:
        if not self.bind_line:
            self.bind_line = self.line
        if not self.name_line:
            self.name_line = self.bind_line


@dataclass
class _Scope:
    start: int         # one-based, inclusive
    end: int           # one-based, exclusive (next top-level decl, or 1<<30)
    locals: dict[str, Symbol]


@dataclass
class _Ident:
    """One `ident` token: its name, one-based line, zero-based column, whether
    it follows `.` or `?.` (a member name, not a binding use), whether a `:`
    follows it (a parameter, field or `requires` name), whether it sits
    where a binder is written: after `for (`, or inside the parentheses of a
    match-arm pattern or an arrow's parameter list (the group a `=>`
    follows), or right before a `=>`, and whether it is a record/config
    field label (a name followed by `:` right after `{` or `,`, which
    declares or names a field, not a binding use -- issue #3861)."""
    name: str
    line: int
    column: int
    member: bool
    typed: bool = False
    binder: bool = False
    label: bool = False


class SymbolTable:
    """Declared names from one parsed program, keyed for resolution by name and
    cursor line. Globals are the module's declarations; each fn/component adds a
    lexical scope of parameters and `let` bindings over its span."""

    def __init__(self, globals_: dict[str, Symbol], scopes: list[_Scope],
                 idents: list[_Ident] | None = None,
                 component_scopes: dict[str, _Scope] | None = None) -> None:
        self._globals = globals_
        self._scopes = scopes
        self.idents = idents or []
        self._component_scopes = component_scopes or {}
        # one-based lines of every top-level declaration, ascending
        self.starts: list[int] = []

    def component_scopes(self) -> list[tuple[str, _Scope]]:
        """Each component's name with its scope (config, requires, lets)."""
        return list(self._component_scopes.items())

    def resolve(self, name: str, at_line: int,
                at_column: int | None = None) -> Symbol | None:
        """The declaration `name` refers to at a one-based line and zero-based
        column: the innermost enclosing scope whose binding of `name` is
        visible there wins, falling back to a module-level declaration. A
        local therefore shadows a module name only from its `let` onward.
        Without a column, a binding is visible on its whole binding line."""
        best: Symbol | None = None
        best_start = -1
        for scope in self._scopes:
            if not scope.start <= at_line < scope.end:
                continue
            local = scope.locals.get(name)
            if local is None or not _visible(local, at_line, at_column):
                continue
            if scope.start > best_start:
                best, best_start = local, scope.start
        return best or self._globals.get(name)

    def visible(self, at_line: int, at_column: int | None = None) -> list[Symbol]:
        """Every name in force at a position: the innermost enclosing scope's
        locals already bound there (in source order), then the module
        declarations they do not shadow (in source order)."""
        inner: _Scope | None = None
        for scope in self._scopes:
            if scope.start <= at_line < scope.end and (inner is None or scope.start > inner.start):
                inner = scope
        local = [] if inner is None else sorted(
            (sym for sym in inner.locals.values() if _visible(sym, at_line, at_column)),
            key=lambda sym: (sym.name_line, sym.column))
        taken = {sym.name for sym in local}
        return local + [sym for sym in self.declarations() if sym.name not in taken]

    def declarations(self) -> list[Symbol]:
        """The module-level declarations in source order."""
        return sorted(self._globals.values(), key=lambda sym: (sym.line, sym.column))


def _visible(local: Symbol, at_line: int, at_column: int | None) -> bool:
    """Whether a local binding is in force at a position. After its binding
    line it always is. On that line a parameter (or `config` field, or
    `requires` binding) is bound from its own name token onward, while a `let`
    binds only its name token: the rest of the statement, its right-hand side
    included, still sees the outer name (`let total = total(1)` calls the
    module `total`)."""
    if at_line != local.bind_line:
        return at_line > local.bind_line
    if at_column is None:
        return True
    if local.kind == "let":
        return local.name_line == at_line and at_column == local.column
    # a parameter, field, `requires` binding, or a `for`/match/arrow binder
    return at_column >= local.column


def build_symbols(text: str, filename: str = "<lsp>.rvl") -> SymbolTable:
    """Parse the document and collect its declarations. A parse failure yields
    an empty table rather than raising: diagnostics report the syntax error,
    while hover and definition simply resolve nothing.

    Memoised on the content (see `_ANALYSIS_MEMO`): a repeat request on an
    unchanged document answers from the memo instead of re-parsing."""
    return _memoized("symbols", text, filename,
                     lambda: _build_symbols_uncached(text, filename))


def _build_symbols_uncached(text: str, filename: str) -> SymbolTable:
    """The uncached parse behind `build_symbols`."""
    try:
        program = Parser(text, filename).parse()
    except RevlError:
        return SymbolTable({}, [])
    table = _collect(program)
    idents = _ident_tokens(text, filename)
    _place(table, text, idents)
    # references also read the names inside backtick-template `${...}` parts
    # (issue #3861); placement above deliberately uses only the top-level
    # tokens, so a binding's name column never moves because a template on
    # the same line mentions the name first
    table.idents = idents + _template_idents(text, filename)
    return table


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
    return starts


def _ident_tokens(text: str, filename: str) -> list[_Ident]:
    """Every top-level `ident` token with its column, from the lexer's
    half-open source spans. String and comment contents are not `ident`
    tokens, so they never count as a use of a name; template contents are
    collected separately by `_template_idents`. A name followed by `:` right
    after `{` or `,` is a field label, flagged `label` so find-references does
    not list it as a use of a same-named binding (issue #3861)."""
    try:
        tokens = lex(text, filename)
    except RevlError:
        return []
    # `lex` drops a leading byte-order mark; positions here are in the text
    # the editor sent, which still has it
    shift = 1 if text.startswith("\ufeff") else 0
    line_starts = _line_starts(text)
    binders = _binder_sites(tokens)
    out: list[_Ident] = []
    for index, token in enumerate(tokens):
        if token.kind == "ident" and token.start >= 0 and 0 < token.line <= len(line_starts):
            column = token.start + shift - line_starts[token.line - 1]
            previous = tokens[index - 1] if index else None
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            member = previous is not None and previous.kind in (".", "?.")
            typed = following is not None and following.kind == ":"
            label = (previous is not None and previous.kind in ("{", ",")
                     and typed)
            out.append(_Ident(str(token.value), token.line, column, member,
                              typed, index in binders, label))
    return out


def _template_expr_spans(text: str, tok) -> list[tuple[int, int, int]]:
    """Absolute (start, end, first_line) of each `${...}` body in a template
    token, found by re-scanning the token's span with the lexer's own brace
    matching. The template already lexed cleanly, so the scan cannot fail;
    it mirrors `_lex_template`'s walk exactly."""
    out: list[tuple[int, int, int]] = []
    i = tok.start + 1  # past the opening backtick
    n = len(text)
    line = tok.line
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n and text[i + 1] in ("`", "\\"):
            i += 2
            continue
        if c == "`":
            break
        if c == "\n":
            line += 1
            i += 1
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "{":
            j = _match_brace(text, i + 1, _REVL_TRIVIA)
            if j is None:
                break
            raw_inner = text[i + 2:j]
            lead = len(raw_inner) - len(raw_inner.lstrip())
            out.append((i + 2, j, line + raw_inner[:lead].count("\n")))
            line += raw_inner.count("\n")
            i = j + 1
            continue
        i += 1
    return out


def _template_idents(text: str, filename: str) -> list[_Ident]:
    """Idents inside backtick-template `${...}` parts, at their absolute
    line/column (issue #3861): the references walk used to read only the
    top-level lex, so a use inside `${...}` was never listed. Each part is
    re-lexed with a line offset, exactly as the parser re-parses it."""
    try:
        tokens = lex(text, filename)
    except RevlError:
        return []
    shift = 1 if text.startswith("\ufeff") else 0
    line_starts = _line_starts(text)
    out: list[_Ident] = []
    for tok in tokens:
        if tok.kind != "template" or tok.start < 0:
            continue
        for start, end, first_line in _template_expr_spans(text, tok):
            try:
                sub = lex(text[start:end], filename, line_offset=first_line - 1)
            except RevlError:
                continue
            for index, st in enumerate(sub):
                if st.kind != "ident" or st.start < 0:
                    continue
                if not (0 < st.line <= len(line_starts)):
                    continue
                column = start + st.start + shift - line_starts[st.line - 1]
                previous = sub[index - 1] if index else None
                following = sub[index + 1] if index + 1 < len(sub) else None
                member = previous is not None and previous.kind in (".", "?.")
                label = (previous is not None and previous.kind in ("{", ",")
                         and following is not None and following.kind == ":")
                out.append(_Ident(str(st.value), st.line, column, member,
                                  label=label))
    return out


def _binder_sites(tokens) -> set[int]:
    """Indexes of the `ident` tokens written where a binder is introduced:
    `for (x of xs)`, the parenthesised group right before a `=>` (a match arm's
    `Some(v)` or an arrow's `(a, b)`, also when a return annotation sits
    between, as in `(a): Int => ...`), and a bare name right before `=>`."""
    sites: set[int] = set()
    opens: list[int] = []  # indexes of the `(` tokens still open
    annotated: set[int] = set()  # the `=>` of an arrow with a return annotation
    for index, token in enumerate(tokens):
        kind = token.kind
        if kind == "ident" and index >= 2 and tokens[index - 1].kind == "(" \
                and tokens[index - 2].kind == "kw" and tokens[index - 2].value == "for":
            sites.add(index)
        elif kind == "(":
            opens.append(index)
        elif kind == ")" and opens:
            start = opens.pop()
            after = tokens[index + 1] if index + 1 < len(tokens) else None
            arrow = None
            if after is not None and after.kind == "=>":
                arrow = index + 1
            elif after is not None and after.kind == ":":
                arrow = _annotation_arrow(tokens, index + 2)
                if arrow is not None:
                    annotated.add(arrow)
            if arrow is not None:
                sites.update(i for i in range(start + 1, index)
                             if tokens[i].kind == "ident")
        elif kind == "=>" and index not in annotated and index \
                and tokens[index - 1].kind == "ident":
            sites.add(index - 1)
    return sites


_TYPE_KINDS = frozenset({"ident", ".", "?", "arrow"})


def _annotation_arrow(tokens, index: int) -> int | None:
    """The index of the `=>` that ends the type starting at `index`, when the
    tokens there read as a type (names, `.`, `?`, `->`, and balanced brackets
    with commas inside them) and a `=>` follows it; else None. A ternary's
    `c ? (x) : (y)` reads as a type too, but no `=>` follows it."""
    depth = 0
    seen = False
    while index < len(tokens):
        kind = tokens[index].kind
        if kind in ("(", "["):
            depth += 1
        elif kind in (")", "]"):
            depth -= 1
            if depth < 0:
                return None
        elif kind == "," and depth:
            pass
        elif kind not in _TYPE_KINDS:
            return index if kind == "=>" and seen and not depth else None
        seen = True
        index += 1
    return None


def _place(table: SymbolTable, text: str, idents: list[_Ident]) -> None:
    """Give every symbol its name column (the first `ident` token with that
    name on its binding line, else the whole-word text match) and every
    top-level declaration its last line. A parameter takes the first such
    token a `:` follows, so `fn pick(pick: Int)` puts the parameter on its own
    name rather than on the function's."""
    first: dict[tuple[int, str], int] = {}
    typed: dict[tuple[int, str], int] = {}
    for ident in idents:
        first.setdefault((ident.line, ident.name), ident.column)
        if ident.typed:
            typed.setdefault((ident.line, ident.name), ident.column)

    def column_of(symbol: Symbol) -> int:
        hit = first.get((symbol.bind_line, symbol.name))
        if hit is not None:
            return hit
        return find_symbol_column(text, symbol.bind_line, symbol.name) or 0

    last_line = len(text.split("\n"))
    for scope in table._scopes:
        stop = min(scope.end, last_line + 1)
        for symbol in scope.locals.values():
            if symbol.kind == "bind":
                _place_binder(symbol, idents, stop)
                continue
            if symbol.kind == "param" and (symbol.bind_line, symbol.name) in typed:
                symbol.column = typed[(symbol.bind_line, symbol.name)]
                continue
            if (symbol.bind_line, symbol.name) in first or symbol.kind != "let":
                symbol.column = column_of(symbol)
                continue
            # a `let` pattern spread over several lines names its bindings on
            # the lines after the `let`: the first token with the name there
            later = next((line for line in range(symbol.bind_line + 1, stop)
                          if (line, symbol.name) in first), None)
            if later is None:
                symbol.column = column_of(symbol)
            else:
                symbol.name_line = later
                symbol.column = first[(later, symbol.name)]
    starts = table.starts
    for symbol in table._globals.values():
        symbol.column = column_of(symbol)
        end = _next_after(symbol.line, starts)
        end = last_line if end == 1 << 30 else end - 1
        while end > symbol.line and not line_text(text, end - 1).strip():
            end -= 1
        symbol.end_line = max(end, symbol.line)


def _place_binder(symbol: Symbol, idents: list[_Ident], stop: int) -> None:
    """A `for`, match-arm or arrow binder is visible from its own name token:
    the first binder site with its name at or after the statement's line. A
    binder whose site the scan cannot find keeps the statement's line."""
    for ident in idents:
        if symbol.bind_line <= ident.line < stop and ident.binder \
                and ident.name == symbol.name:
            symbol.bind_line = symbol.name_line = ident.line
            symbol.column = ident.column
            return


def _collect(program: Program) -> SymbolTable:
    globals_: dict[str, Symbol] = {}
    starts: list[int] = []  # top-level decl lines, to bound scope spans

    for fn in program.fn_decls:
        globals_[fn.name] = Symbol(fn.name, fn.line, "fn", _fn_signature(fn))
        starts.append(fn.line)
    for ext in program.externs:
        globals_[ext.name] = Symbol(ext.name, ext.line, "extern", _extern_signature(ext))
        starts.append(ext.line)
    for td in program.type_decls:
        globals_[td.name] = Symbol(td.name, td.line, "type", _type_signature(td))
        starts.append(td.line)
    for svc in program.services:
        globals_[svc.name] = Symbol(svc.name, svc.line, "service", f"service {svc.name}")
        starts.append(svc.line)
    for comp in program.components:
        globals_[comp.name] = Symbol(comp.name, comp.line, "component", f"component {comp.name}")
        starts.append(comp.line)

    scopes, component_scopes = _scopes_of(program, sorted(starts))
    table = SymbolTable(globals_, scopes, component_scopes=component_scopes)
    table.starts = sorted(starts)
    return table


def _scopes_of(program: Program,
               starts: list[int]) -> tuple[list[_Scope], dict[str, _Scope]]:
    """A lexical scope per fn/component: parameters (or config/requires) plus
    every `let` binding in the body, spanning from the declaration line to the
    next top-level declaration. Components are also returned by name, for
    the outline's children."""
    scopes: list[_Scope] = []
    component_scopes: dict[str, _Scope] = {}
    for fn in program.fn_decls:
        locals_ = {p.name: Symbol(p.name, p.line, "param", f"{p.name}: {p.type}")
                   for p in fn.params}
        _add_lets(fn.body, locals_)
        scopes.append(_Scope(fn.line, _next_after(fn.line, starts), locals_))
    for comp in program.components:
        locals_: dict[str, Symbol] = {}
        for field in comp.config:
            locals_[field.name] = Symbol(field.name, field.line, "param",
                                         f"{field.name}: {field.type}")
        for local, service, line in comp.requires:
            locals_[local] = Symbol(local, line, "param", f"{local}: {service}")
        _add_lets(comp.body, locals_)
        scope = _Scope(comp.line, _next_after(comp.line, starts), locals_)
        scopes.append(scope)
        component_scopes[comp.name] = scope
    return scopes, component_scopes


def _next_after(line: int, starts: list[int]) -> int:
    for start in starts:
        if start > line:
            return start
    return 1 << 30


def _add_lets(body, locals_: dict[str, Symbol]) -> None:
    """Record every `let` binding and every `for`, match-arm and arrow binder
    reachable in a statement body. A first binding wins so the declaration
    site is the one hover and definition land on, not a later shadow."""
    for stmt in _walk_lets(body):
        if isinstance(stmt, ForStmt):
            if isinstance(stmt.bind, str):
                locals_.setdefault(stmt.bind, Symbol(stmt.bind, stmt.line, "bind",
                                                     f"for {stmt.bind}"))
        elif isinstance(stmt, ExprMatch):
            for arm in stmt.arms:
                if not isinstance(arm, (list, tuple)) or len(arm) < 2:
                    continue
                pattern, bind = arm[0], arm[1]
                if isinstance(bind, str) and bind != "_":
                    locals_.setdefault(bind, Symbol(bind, stmt.line, "bind",
                                                    f"{pattern}({bind})"))
        elif isinstance(stmt, ExprArrow):
            for name in stmt.params:
                if isinstance(name, str) and name != "_":
                    locals_.setdefault(name, Symbol(name, stmt.line, "bind", name))
        elif isinstance(stmt, LetStmt):
            if stmt.name not in locals_:
                detail = f"let {stmt.name}: {stmt.type}" if stmt.type else f"let {stmt.name}"
                locals_[stmt.name] = Symbol(stmt.name, stmt.line, "let", detail)
        elif isinstance(stmt, LetPatternStmt):
            for name in _pattern_names(stmt.pattern):
                locals_.setdefault(name, Symbol(name, stmt.line, "let", f"let {name}"))


def _walk_lets(node):
    """Yield every node that binds a name (`let`, a `let` pattern, `for`, a
    `match`, an arrow) anywhere under a statement body, descending into nested
    blocks and expressions generically so a binding inside an `if` or a `for`
    is still in scope. The AST carries no columns, so this is name-and-line
    resolution; columns come from the lexer (`_ident_tokens`)."""
    if isinstance(node, (LetStmt, LetPatternStmt, ForStmt, ExprMatch, ExprArrow)):
        yield node
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk_lets(item)
        return
    fields = getattr(node, "__dataclass_fields__", None)
    if fields:
        for name in fields:
            yield from _walk_lets(getattr(node, name))


def _pattern_names(pattern):
    for attr in ("fields", "names", "elements", "items", "binds"):
        seq = getattr(pattern, attr, None)
        if isinstance(seq, (list, tuple)):
            for item in seq:
                if isinstance(item, str):
                    yield item
                else:
                    name = getattr(item, "name", None) or getattr(item, "bind", None)
                    if isinstance(name, str):
                        yield name
    rest = getattr(pattern, "rest", None)  # `let [a, ...more] = xs`
    if isinstance(rest, str) and rest != "_":
        yield rest


def _fn_signature(fn: FnDecl) -> str:
    prefix = ("pub " if fn.public else "") + ("verified " if fn.verified else "")
    params = ", ".join(f"{p.name}: {p.type}" for p in fn.params)
    ret = f" -> {fn.returns}" if fn.returns else ""
    return f"{prefix}fn {fn.name}({params}){ret}"


def _extern_signature(ext: ExternDecl) -> str:
    prefix = "pub " if ext.public else ""
    kind = ext.classification + (" async" if ext.async_ else "")
    params = ", ".join(f"{p.name}: {p.type}" for p in ext.params)
    ret = f" -> {ext.returns}" if ext.returns else ""
    return f"{prefix}extern {kind} fn {ext.name}({params}){ret}"


def _type_signature(td: TypeDecl) -> str:
    head = f"type {td.name}" + (f"[{', '.join(td.params)}]" if td.params else "")
    if td.cases:
        cases = " | ".join(c.name + (f"({c.payload})" if c.payload else "") for c in td.cases)
        return f"{head} = {cases}"
    if td.fields:
        fields = ", ".join(f"{f.name}: {f.type}" for f in td.fields)
        return f"{head} {{ {fields} }}"
    return head


# ---------------------------------------------------------------- hover

def compute_hover(text: str, position: Position, filename: str = "<lsp>.rvl") -> dict | None:
    """Hover for a position: the guarantee behind a diagnostic on that token,
    otherwise the type/signature of the declared symbol under the cursor.
    Returns an LSP `Hover` (`contents` + `range`) or None."""
    hit = word_at(text, position)
    if hit is None:
        return None
    word, start, end = hit
    line1 = position.line + 1

    guarantee = _guarantee_hover(text, position.line, start, end, filename)
    if guarantee is not None:
        return _hover(guarantee, position.line, start, end)

    symbol = build_symbols(text, filename).resolve(word, line1, start)
    if symbol is not None:
        body = f"```revl\n{symbol.detail}\n```"
        return _hover(body, position.line, start, end)
    return None


def _guarantee_hover(text: str, line0: int, start: int, end: int,
                     filename: str) -> str | None:
    """If a diagnostic covers the hovered token, surface its guarantee and fix
    — `diagnostics.explain`, the same pair `revl explain` prints. A diagnostic
    elsewhere on the line (a valid symbol beside the offending one) does not
    steal the hover from that symbol's own type."""
    for diag in compute_diagnostics(text, filename):
        span = diag["range"]
        if span["start"]["line"] != line0 or span["end"]["line"] != line0:
            continue
        if end <= span["start"]["character"] or start >= span["end"]["character"]:
            continue  # the token and the diagnostic do not overlap
        code = diag.get("code")
        payload = explain(code) if isinstance(code, str) else {"ok": False}
        if not payload.get("ok"):
            continue
        # `explain` covers codes that enforce no guarantee (issue #2028), so the
        # headline falls back to the meaning/category rather than indexing a key
        # that need not be there.
        headline = payload.get("guarantee") or payload.get("meaning") or payload.get("category")
        lines = [f"**{payload['code']} — {headline}**"] if headline else [f"**{payload['code']}**"]
        if payload.get("fix"):
            lines.append("")
            lines.append(f"Fix: {payload['fix']}")
        return "\n".join(lines)
    return None


def _hover(markdown: str, line: int, start: int, end: int) -> dict:
    return {
        "contents": {"kind": "markdown", "value": markdown},
        "range": _span(line, start, end),
    }


# ---------------------------------------------------------------- definition

def compute_definition(text: str, uri: str, position: Position,
                       filename: str = "<lsp>.rvl") -> dict | None:
    """Go-to-definition: resolve the symbol under the cursor to its declaration
    site and return an LSP `Location` in the same document, or None."""
    hit = word_at(text, position)
    if hit is None:
        return None
    word, start, _end = hit
    symbol = build_symbols(text, filename).resolve(word, position.line + 1, start)
    if symbol is None:
        return None
    decl_line = max(symbol.line - 1, 0)
    col = find_symbol_column(text, symbol.line, symbol.name) or 0
    return {"uri": uri, "range": _span(decl_line, col, col + len(symbol.name))}


# ---------------------------------------------------------------- document symbols

# LSP SymbolKind for each declaration kind the outline lists
_SYMBOL_KIND = {"fn": 12, "extern": 12, "type": 23, "service": 11, "component": 5}
_PROPERTY = 7


def compute_document_symbols(text: str, filename: str = "<lsp>.rvl") -> list[dict]:
    """The document outline: an LSP `DocumentSymbol` per module declaration in
    source order. A fn and an extern are `Function`, a type `Struct`, a
    service `Interface`, a component `Class` whose `config` fields and
    `requires` bindings are its `Property` children. A document that does not
    parse has no outline (its diagnostics say why)."""
    table = build_symbols(text, filename)
    children = _component_children(table)
    out: list[dict] = []
    for symbol in table.declarations():
        kind = _SYMBOL_KIND.get(symbol.kind)
        if kind is None:
            continue
        entry = {
            "name": symbol.name,
            "detail": symbol.detail,
            "kind": kind,
            "range": _declaration_range(text, symbol),
            "selectionRange": _name_span(symbol),
        }
        if symbol.kind == "component":
            entry["children"] = [
                {
                    "name": child.name,
                    "detail": child.detail,
                    "kind": _PROPERTY,
                    "range": _name_span(child),
                    "selectionRange": _name_span(child),
                }
                for child in children.get(symbol.name, [])
            ]
        out.append(entry)
    return out


def _component_children(table: SymbolTable) -> dict[str, list[Symbol]]:
    """Each component's config fields and requires bindings, in source order."""
    out: dict[str, list[Symbol]] = {}
    for name, scope in table.component_scopes():
        params = [sym for sym in scope.locals.values() if sym.kind == "param"]
        out[name] = sorted(params, key=lambda sym: (sym.line, sym.column))
    return out


def _declaration_range(text: str, symbol: Symbol) -> dict:
    """From the first non-blank character of the declaration line to the end
    of its last line."""
    head = line_text(text, symbol.line - 1)
    tail = line_text(text, symbol.end_line - 1).rstrip()
    start = len(head) - len(head.lstrip())
    return {
        "start": {"line": symbol.line - 1, "character": start},
        "end": {"line": symbol.end_line - 1, "character": len(tail)},
    }


def _name_span(symbol: Symbol) -> dict:
    line0 = max(symbol.name_line - 1, 0)
    return _span(line0, symbol.column, symbol.column + len(symbol.name))


# ---------------------------------------------------------------- references

def compute_references(text: str, uri: str, position: Position,
                       include_declaration: bool = True,
                       filename: str = "<lsp>.rvl") -> list[dict]:
    """Find-references within the document: every use of the symbol under the
    cursor as an LSP `Location`, in source order.

    Each `ident` token with the same name is resolved at its own line by the
    same rule hover and definition use, and kept when it resolves to the very
    declaration the cursor does. A local that shadows a module name is
    therefore a different symbol, and a module call before the shadowing `let`
    is still the module's. A name after `.` or `?.` is a member, not a use,
    and a field label (`{ id: id }`) is a field name, not a use either;
    names inside backtick-template `${...}` parts are uses, resolved at the
    part's own line (issue #3861). The declaration site is included only when
    `include_declaration` is set."""
    hit = word_at(text, position)
    if hit is None:
        return []
    table = build_symbols(text, filename)
    line1 = position.line + 1
    if any(ident.member and ident.line == line1 and ident.column == hit[1]
           for ident in table.idents):
        return []  # the cursor is on a member name, which declares nothing here
    if any(ident.label and ident.line == line1 and ident.column == hit[1]
           for ident in table.idents):
        return []  # ... nor on a record/config field label (issue #3861)
    target = table.resolve(hit[0], line1, hit[1])
    if target is None:
        return []
    declaration = (target.name_line - 1, target.column)
    sites: set[tuple[int, int]] = set()
    for ident in table.idents:
        # issue #3861: a field label (`{ id: id }` names the field, the value
        # after the `:` is the binding use) is not a reference to a same-named
        # binding; template `${...}` idents ARE uses and stay in
        if ident.name != target.name or ident.member or ident.label:
            continue
        if table.resolve(ident.name, ident.line, ident.column) is target:
            sites.add((ident.line - 1, ident.column))
    if include_declaration:
        sites.add(declaration)
    else:
        sites.discard(declaration)
    width = len(target.name)
    return [{"uri": uri, "range": _span(line0, col, col + width)}
            for line0, col in sorted(sites)]


# ---------------------------------------------------------------- completion

# LSP CompletionItemKind for each symbol kind; locals of every sort are Variable
_COMPLETION_KIND = {"fn": 3, "extern": 3, "type": 22, "service": 8, "component": 7}
_VARIABLE = 6
_KEYWORD = 14
# the lexer's reserved words, in a stable order
_KEYWORDS = tuple(sorted(KEYWORDS))


def compute_completions(text: str, position: Position,
                        filename: str = "<lsp>.rvl") -> list[dict]:
    """Completion at a position: an LSP `CompletionItem` for every name in
    force there (`SymbolTable.visible`: the enclosing fn or component's locals
    already bound at the cursor, then the module declarations), each with its
    hover detail, followed by the lexer's keywords. The client filters by the
    prefix typed. A document that does not parse offers the keywords alone."""
    table = build_symbols(text, filename)
    items: list[dict] = []
    seen: set[str] = set()
    for symbol in table.visible(position.line + 1, position.character):
        if symbol.name in seen:
            continue
        seen.add(symbol.name)
        items.append({
            "label": symbol.name,
            "kind": _COMPLETION_KIND.get(symbol.kind, _VARIABLE),
            "detail": symbol.detail,
        })
    for word in _KEYWORDS:
        if word not in seen:
            items.append({"label": word, "kind": _KEYWORD})
    return items
