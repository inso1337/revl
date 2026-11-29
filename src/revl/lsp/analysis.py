"""The compiler surfaces, projected for a human editor.

Slice 1 reuses the exact machinery `revl` already runs — nothing here
re-implements a check, a message, or a symbol table:

  * diagnostics come from `compile_source` (the CLI's own entry point) run to
    its first rejection, each `RevlError` mapped through `diagnostics.classify`;
  * hover text for a diagnostic is `diagnostics.explain` — the same GUARANTEES
    and FIXES `revl explain` prints;
  * hover, go-to-definition, the outline, find-references, completion and
    rename over declared names read the parser's AST, with name columns from
    the lexer's tokens.

The module deals only in plain data (dicts and small dataclasses). The wire
protocol lives in `protocol`/`server`; keeping the analysis pure makes every
capability callable — and assertable — from a unit test without a socket.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..compiler import compile_source
from ..diagnostics import classify, explain
from ..errors import RevlError
from ..lexer import KEYWORDS, lex
from ..lower import _ALIASABLE_BUILTINS, _BUILTIN_CONSTRUCTORS, _DECLASSIFY_BUILTINS
from ..typecheck import _BUILTIN_TYPE_NAMES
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
    RecordPattern,
    TypeDecl,
)
from .document import Position, find_symbol_column, line_text, word_at

# LSP DiagnosticSeverity
_SEVERITY = {"error": 1, "warning": 2, "information": 3, "hint": 4}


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
    """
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
    # A `pub` declaration: files that import it name it too.
    public: bool = False
    # Bound by a record pattern (`let {id} = row`), whose name is also the
    # field it reads.
    field: bool = False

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
    follows it (a parameter, field or `requires` name), and whether it sits
    where a binder is written: after `for (`, or inside the parentheses of a
    match-arm pattern or an arrow's parameter list (the group a `=>`
    follows), or right before a `=>`."""
    name: str
    line: int
    column: int
    member: bool
    typed: bool = False
    binder: bool = False
    after: str = ""  # the token before it: its kind, or the keyword itself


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
        # the parse failure behind an empty table, if that is why it is empty
        self.parse_error: RevlError | None = None
        # (one-based line, source) of every `${...}` part of a backtick template
        self.templates: list[tuple[int, str]] = []
        # each name a `use` imports, with the line of its `use`
        self.imported: dict[str, int] = {}

    def scope_of(self, symbol: Symbol) -> _Scope | None:
        """The fn or component scope that binds `symbol`; None for a module
        declaration."""
        for scope in self._scopes:
            if any(local is symbol for local in scope.locals.values()):
                return scope
        return None

    def is_component_scope(self, scope: _Scope) -> bool:
        return any(own is scope for own in self._component_scopes.values())

    def scopes_at(self, at_line: int) -> list[_Scope]:
        return [scope for scope in self._scopes if scope.start <= at_line < scope.end]

    def global_named(self, name: str) -> Symbol | None:
        return self._globals.get(name)

    def all_symbols(self) -> list[Symbol]:
        out = list(self._globals.values())
        for scope in self._scopes:
            out.extend(scope.locals.values())
        return out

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
    while hover and definition simply resolve nothing."""
    try:
        program = Parser(text, filename).parse()
    except RevlError as exc:
        table = SymbolTable({}, [])
        table.parse_error = exc
        return table
    table = _collect(program)
    idents = _ident_tokens(text, filename)
    _place(table, text, idents)
    table.idents = idents
    table.templates = _template_parts(text, filename)
    return table


def _template_parts(text: str, filename: str) -> list[tuple[int, str]]:
    """The source of every `${...}` part of a backtick template, with the
    template's line. These are uses of names the `ident` tokens do not show."""
    try:
        tokens = lex(text, filename)
    except RevlError:
        return []
    out: list[tuple[int, str]] = []
    for token in tokens:
        if token.kind == "template" and isinstance(token.value, list):
            for part in token.value:
                if isinstance(part, tuple) and len(part) == 2 and part[0] == "expr":
                    out.append((token.line, str(part[1])))
    return out


def _ident_tokens(text: str, filename: str) -> list[_Ident]:
    """Every `ident` token with its column, from the lexer's half-open source
    spans. String, template and comment contents are not `ident` tokens, so
    they never count as a use of a name."""
    try:
        tokens = lex(text, filename)
    except RevlError:
        return []
    # `lex` drops a leading byte-order mark; positions here are in the text
    # the editor sent, which still has it
    shift = 1 if text.startswith("\ufeff") else 0
    line_starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            line_starts.append(index + 1)
    binders = _binder_sites(tokens)
    out: list[_Ident] = []
    for index, token in enumerate(tokens):
        if token.kind == "ident" and token.start >= 0 and 0 < token.line <= len(line_starts):
            column = token.start + shift - line_starts[token.line - 1]
            previous = tokens[index - 1] if index else None
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            member = previous is not None and previous.kind in (".", "?.")
            typed = following is not None and following.kind == ":"
            out.append(_Ident(str(token.value), token.line, column, member,
                              typed, index in binders,
                              "" if previous is None
                              else str(previous.value) if previous.kind == "kw"
                              else previous.kind))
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
        globals_[fn.name] = Symbol(fn.name, fn.line, "fn", _fn_signature(fn),
                                   public=bool(fn.public))
        starts.append(fn.line)
    for ext in program.externs:
        globals_[ext.name] = Symbol(ext.name, ext.line, "extern", _extern_signature(ext),
                                    public=bool(ext.public))
        starts.append(ext.line)
    for td in program.type_decls:
        globals_[td.name] = Symbol(td.name, td.line, "type", _type_signature(td),
                                   public=bool(td.public))
        starts.append(td.line)
    for svc in program.services:
        globals_[svc.name] = Symbol(svc.name, svc.line, "service", f"service {svc.name}")
        starts.append(svc.line)
    for comp in program.components:
        globals_[comp.name] = Symbol(comp.name, comp.line, "component", f"component {comp.name}")
        starts.append(comp.line)

    # every other top-level item (a `use`, a `test`, an event, a secret, ...)
    # also ends the declaration before it
    for name in getattr(program, "__dataclass_fields__", {}):
        items = getattr(program, name)
        if isinstance(items, list):
            starts.extend(item.line for item in items
                          if isinstance(getattr(item, "line", None), int))
    starts = sorted(set(starts))
    scopes, component_scopes = _scopes_of(program, starts)
    table = SymbolTable(globals_, scopes, component_scopes=component_scopes)
    table.starts = starts
    for use in program.uses:
        for name in (use.names or []) + ([use.alias] if use.alias else []):
            table.imported.setdefault(name, use.line)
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
    # a `test` or `prop test` body binds its own names (a prop test's
    # parameters are its generated inputs)
    for test in list(program.tests) + list(program.prop_tests):
        locals_ = {p.name: Symbol(p.name, p.line, "param", f"{p.name}: {p.type}")
                   for p in getattr(test, "params", [])}
        _add_lets(test.body, locals_)
        scopes.append(_Scope(test.line, _next_after(test.line, starts), locals_))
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
            field = isinstance(stmt.pattern, RecordPattern)
            for name in _pattern_names(stmt.pattern):
                locals_.setdefault(name, Symbol(name, stmt.line, "let", f"let {name}",
                                                field=field))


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
    is still the module's. A name after `.` or `?.` is a member, not a use.
    The declaration site is included only when `include_declaration` is set."""
    hit = word_at(text, position)
    if hit is None:
        return []
    table = build_symbols(text, filename)
    line1 = position.line + 1
    if any(ident.member and ident.line == line1 and ident.column == hit[1]
           for ident in table.idents):
        return []  # the cursor is on a member name, which declares nothing here
    target = table.resolve(hit[0], line1, hit[1])
    if target is None:
        return []
    declaration = (target.name_line - 1, target.column)
    sites: set[tuple[int, int]] = set()
    for ident in table.idents:
        if ident.name != target.name or ident.member:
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


# ---------------------------------------------------------------- rename

# LSP `RequestFailed`: the request was well formed and the server declined it.
# A rename refusal carries this code and one plain sentence; the LSP wire has
# no place for a diagnostic code.
RENAME_REFUSED = -32803

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_DECLARED_BY = {"fn": "fn", "extern": "extern", "type": "type", "service": "service",
                "component": "component", "let": "let"}


def _described(symbol: Symbol) -> str:
    """How a refusal names a binding: `let pick`, `fn pick`, the parameter
    `pick`, the binder `pick`."""
    keyword = _DECLARED_BY.get(symbol.kind)
    if keyword is not None:
        return f"`{keyword} {symbol.name}`"
    return f"the {'binder' if symbol.kind == 'bind' else 'parameter'} `{symbol.name}`"


# names the language itself binds, from the compiler's own tables: the builtin
# constructors and declassifier, and the builtin types
_BUILTIN_NAMES = frozenset(_BUILTIN_CONSTRUCTORS | _DECLASSIFY_BUILTINS
                           | _ALIASABLE_BUILTINS | _BUILTIN_TYPE_NAMES)

# keywords a declared name follows; a same-named token after one that the
# table does not record as a declaration is a declaration rename cannot track
_DECLARING = frozenset({"fn", "let", "var", "type", "service", "component", "provide",
                        "provides", "requires", "effect", "test", "use", "as", "realm",
                        "subscribe", "intercept", "handoff", "acquire"})


class RenameRefused(Exception):
    """A rename the analysis declines, with the sentence that says why."""

    code = RENAME_REFUSED

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass
class _RenamePlan:
    table: SymbolTable
    target: Symbol
    span: dict                       # the identifier under the cursor
    sites: list[tuple[int, int]]     # zero-based (line, column), source order
    low: int                         # the target's scope, one-based, half-open
    high: int


def compute_prepare_rename(text: str, position: Position,
                           filename: str = "<lsp>.rvl") -> dict | None:
    """`textDocument/prepareRename`: the range of the identifier under the
    cursor when renaming it is safe, None when the cursor is on no name.
    Raises `RenameRefused` when the name is one rename declines."""
    plan = _rename_plan(text, position, filename)
    return None if plan is None else plan.span


def compute_rename(text: str, uri: str, position: Position, new_name: str,
                   filename: str = "<lsp>.rvl") -> dict | None:
    """`textDocument/rename`: a `WorkspaceEdit` replacing the declaration and
    every reference, or None when the cursor is on no name.

    Rename is conservative: it raises `RenameRefused` rather than produce an
    edit that could change what any other line means. It refuses a document
    that does not parse; an `extern`, a `service`, a `pub` declaration, a
    component or a part of its header (other files name those); a name this
    document does not declare; a record-pattern binding (its name is also the
    field it reads); a same-named token that resolves to another binding whose
    scope overlaps, or to none inside the scope; a same-named record field
    label or untracked parameter; a use inside a `${...}` template; and a new
    name that is not an identifier or that a binding or use already takes in
    the scopes the edit touches."""
    plan = _rename_plan(text, position, filename)
    if plan is None:
        return None
    old = plan.target.name
    if new_name != old:
        _check_new_name(plan, new_name)
    edits = [{"range": _span(line0, col, col + len(old)), "newText": new_name}
             for line0, col in plan.sites]
    return {"changes": {uri: edits}}


def _rename_plan(text: str, position: Position, filename: str) -> _RenamePlan | None:
    hit = word_at(text, position)
    if hit is None or hit[0] in KEYWORDS:
        return None
    word, start, end = hit
    table = build_symbols(text, filename)
    if table.parse_error is not None:
        raise RenameRefused(
            f"`{word}` cannot be renamed while the document does not parse "
            f"(line {table.parse_error.line}); fix that error first.")
    line1 = position.line + 1
    cursor = next((ident for ident in table.idents
                   if ident.line == line1 and ident.column == start), None)
    if cursor is None:
        return None  # inside a string, a template or a comment
    if cursor.member:
        raise RenameRefused(
            f"`{word}` on line {line1} is a member name after `.`, which this "
            "document does not declare, so rename cannot reach its declaration.")
    target = table.resolve(word, line1, start)
    if target is None:
        raise RenameRefused(
            f"`{word}` is not declared in this document, so rename cannot reach "
            "its declaration.")
    scope = table.scope_of(target)
    _refuse_kind(table, target, scope)
    # a binding named like a builtin or an import: a token the table resolves
    # to the binding may mean the other one (a binder stays in force to the
    # end of its function, past the loop, arm or arrow that binds it)
    if target.name in _BUILTIN_NAMES:
        raise RenameRefused(
            f"`{word}` is also a builtin name, which rename cannot tell apart from "
            "this binding, so rename refuses it.")
    if target.name in table.imported:
        raise RenameRefused(
            f"`{word}` is also imported by the `use` on line "
            f"{table.imported[target.name]}, which rename cannot tell apart from "
            "this binding, so rename refuses it.")
    low, high = (scope.start, scope.end) if scope is not None else (1, 1 << 30)
    declared = {(sym.name_line, sym.column) for sym in table.all_symbols()}
    if (target.name_line, target.column) not in {
            (ident.line, ident.column) for ident in table.idents
            if ident.name == target.name and not ident.member}:
        raise RenameRefused(
            f"`{word}` is bound on line {target.bind_line}, but rename cannot find "
            "its name there, so it would miss the declaration.")
    sites: set[tuple[int, int]] = {(target.name_line - 1, target.column)}
    for ident in table.idents:
        if ident.name != target.name or ident.member:
            continue
        inside = low <= ident.line < high
        if inside and ident.after in _DECLARING and (ident.line, ident.column) not in declared:
            raise RenameRefused(
                f"`{word}` on line {ident.line} names a declaration rename does not "
                "track (a second binding, a `service` or `provide` method, or a "
                "`provides` key), so renaming could change what that line means; "
                "rename it by hand.")
        if inside and _is_label(ident, declared):
            raise RenameRefused(
                f"`{word}` on line {ident.line} is a record field label or a "
                "parameter rename does not track, so renaming could change what "
                "that line means; rename it by hand.")
        other = table.resolve(ident.name, ident.line, ident.column)
        if other is target and ident.binder and (ident.line, ident.column) != (
                target.name_line, target.column):
            # a second `for`, arm or arrow binding of the name: the table folds
            # it into the first, so the two cannot be told apart
            raise RenameRefused(
                f"`{word}` is bound again by a binder on line {ident.line}, which "
                "rename cannot tell apart from this binding; rename it by hand.")
        if other is target:
            sites.add((ident.line - 1, ident.column))
            continue
        if other is None:
            if inside:
                raise RenameRefused(
                    f"`{word}` on line {ident.line} is used where this binding is "
                    "not yet in force, so rename cannot tell which name it means; "
                    "rename it by hand.")
            continue
        other_scope = table.scope_of(other)
        other_low, other_high = ((other_scope.start, other_scope.end)
                                 if other_scope is not None else (1, 1 << 30))
        if other_low < high and low < other_high:
            raise RenameRefused(
                f"`{word}` is also bound by {_described(other)} on line "
                f"{other.name_line}, so renaming it would change what that line "
                "means; rename one of them first.")
    for line, source in table.templates:
        if low <= line < high and _mentions(source, target.name):
            raise RenameRefused(
                f"`{word}` is used inside a `${{...}}` template on line {line}, "
                "which rename cannot see into; rename it by hand.")
    return _RenamePlan(table, target, _span(position.line, start, end),
                       sorted(sites), low, high)


def _refuse_kind(table: SymbolTable, target: Symbol, scope: _Scope | None) -> None:
    name, line = target.name, target.line
    if target.kind == "extern":
        raise RenameRefused(
            f"`{name}` is an `extern` declared on line {line}, whose name the "
            "host side binds, so rename refuses it.")
    if target.kind == "service":
        raise RenameRefused(
            f"`{name}` is a `service` declared on line {line}, a contract other "
            "files implement and require by name, so rename refuses it.")
    if target.public:
        raise RenameRefused(
            f"`{name}` is declared `pub` on line {line}, so files that import it "
            "name it too; rename refuses it.")
    if target.kind == "component":
        raise RenameRefused(
            f"`{name}` is a component declared on line {line}, which compositions "
            "in other files name, so rename refuses it.")
    if target.kind == "param" and scope is not None and table.is_component_scope(scope):
        raise RenameRefused(
            f"`{name}` on line {line} is part of a component's header, which "
            "compositions in other files read, so rename refuses it.")
    if target.field:
        raise RenameRefused(
            f"`{name}` is bound by the record pattern on line {target.bind_line}, "
            "which also names the field it reads, so renaming it would read "
            "another field; rename it by hand.")


def _is_label(ident: _Ident, declared: set[tuple[int, int]]) -> bool:
    """A name followed by `:` right after `{`, `(` or `,` that declares
    nothing the table records: a record field label, or the parameter of a
    signature the table does not track (a service or `provide` method)."""
    return (ident.typed and not ident.binder and ident.after in ("{", "(", ",")
            and (ident.line, ident.column) not in declared)


def _mentions(source: str, name: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])",
                     source) is not None


def _check_new_name(plan: _RenamePlan, new: str) -> None:
    old, table = plan.target.name, plan.table
    if not new:
        raise RenameRefused(f"`{old}` cannot be renamed to an empty name.")
    if not _IDENTIFIER.fullmatch(new) or new in KEYWORDS:
        raise RenameRefused(
            f"`{new}` is not an identifier, so `{old}` cannot be renamed to it.")
    if new in _BUILTIN_NAMES:
        raise RenameRefused(
            f"`{new}` is a builtin name, so renaming `{old}` to it would capture "
            "its uses; choose another name.")
    if new in table.imported:
        raise RenameRefused(
            f"`{new}` is imported by the `use` on line {table.imported[new]}, so "
            f"renaming `{old}` to it would capture its uses; choose another name.")
    taken = table.global_named(new)
    if taken is not None:
        raise RenameRefused(
            f"`{new}` is already bound by {_described(taken)} on line "
            f"{taken.name_line}, so renaming `{old}` to it would capture that "
            "name; choose another name.")
    # the scopes the edit touches: the target's own, or for a module
    # declaration every fn or component it is used in
    ranges: list[tuple[int, int]] = []
    if table.scope_of(plan.target) is not None:
        ranges.append((plan.low, plan.high))
    else:
        for line0, _col in plan.sites:
            ranges.extend((scope.start, scope.end) for scope in table.scopes_at(line0 + 1))
    for low, high in ranges:
        for scope in table.scopes_at(low):
            bound = scope.locals.get(new)
            if bound is not None:
                raise RenameRefused(
                    f"`{new}` is already bound by {_described(bound)} on line "
                    f"{bound.name_line}, so renaming `{old}` to it would capture "
                    "that name; choose another name.")
        for ident in table.idents:
            if ident.name == new and not ident.member and low <= ident.line < high:
                raise RenameRefused(
                    f"`{new}` is already used on line {ident.line}, so renaming "
                    f"`{old}` to it would capture that use; choose another name.")
        for line, source in table.templates:
            if low <= line < high and _mentions(source, new):
                raise RenameRefused(
                    f"`{new}` is already used inside a `${{...}}` template on line "
                    f"{line}, so renaming `{old}` to it would capture that use; "
                    "choose another name.")
