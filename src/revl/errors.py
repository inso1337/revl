"""Compiler diagnostics.

The error messages are a deliverable (DESIGN.md §9): every rejection names
the guarantee it enforces and, where possible, suggests the fix.
"""

from __future__ import annotations

import contextvars
import re

from .why import WhyTrace, render as render_why

# The module-privacy pass (`compiler._apply_module_privacy`) renames a top-level
# name that two modules share to `<name>__m<N>`, an internal spelling the author
# never wrote. A diagnostic shows the name as written (issue #3364).
_MODULE_SUFFIX = re.compile(r"(?<=[A-Za-z0-9_])__m\d+(?![A-Za-z0-9_])")


def source_spelling(text: str | None) -> str | None:
    """`text` with every `__m<N>` module suffix removed from the names in it."""
    if not text or "__m" not in text:
        return text
    return _MODULE_SUFFIX.sub("", text)


# Issue #3831: two modules may each declare a name, and an import alias lets
# one file hold both. With the suffix gone a message about the two reads
# "expects `Ctx`, got `Ctx`". The privacy pass records the declaring file of
# every spelling it told apart, so such a message can say which is which.
_DECLARED_IN: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "revl_declared_in", default={})
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def note_declaring_files(files: dict[str, str]) -> None:
    """Record {merged spelling: declaring file} for the names of this compile
    that two modules declare (`compiler._apply_module_privacy`)."""
    _DECLARED_IN.set(files)


def _told_apart(message: str | None) -> str | None:
    """`message` in the author's spelling. Where it names two declarations
    that are spelled alike once the module suffix is gone, each is followed by
    the file that declares it, the first time the message names it."""
    files = _DECLARED_IN.get()
    if not message or "__m" not in message or not files:
        return source_spelling(message)
    spellings: dict[str, set[str]] = {}
    for name in _NAME.findall(message):
        if name in files:
            spellings.setdefault(source_spelling(name), set()).add(name)
    alike = {name for names in spellings.values() if len(names) > 1
             for name in names}
    spans = message.split("`")
    if not alike or len(spans) % 2 == 0:
        return source_spelling(message)
    out: list[str] = []
    told: set[str] = set()
    for index, span in enumerate(spans):
        if index % 2 == 0:  # prose between two quoted spans
            out.append(source_spelling(span))
            continue
        out.append("`" + source_spelling(span) + "`")
        new = list(dict.fromkeys(name for name in _NAME.findall(span)
                                 if name in alike and name not in told))
        told.update(new)
        if new:
            out.append(" (declared in "
                       + " and ".join(files[name] for name in new) + ")")
    return "".join(out)


def _source_spelling_deep(value):
    """`source_spelling` applied to every string inside a structured field."""
    if isinstance(value, str):
        return source_spelling(value)
    if isinstance(value, dict):
        return {key: _source_spelling_deep(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_source_spelling_deep(item) for item in value]
    return value


class RevlError(Exception):
    def __init__(self, filename: str, line: int, message: str, hint: str | None = None,
                 code: str | None = None, category: str | None = None,
                 expected: str | None = None, actual: str | None = None,
                 why: WhyTrace | None = None, navigate: dict | None = None,
                 fix: str | None = None, repair: dict | None = None,
                 acquire: dict | None = None, declared_class: dict | None = None,
                 repairs: list[dict] | None = None, plain: str | None = None):
        message = _told_apart(message)
        hint = source_spelling(hint)
        expected = source_spelling(expected)
        actual = source_spelling(actual)
        fix = source_spelling(fix)
        navigate = _source_spelling_deep(navigate)
        repair = _source_spelling_deep(repair)
        acquire = _source_spelling_deep(acquire)
        declared_class = _source_spelling_deep(declared_class)
        repairs = _source_spelling_deep(repairs)
        self.filename = filename
        self.line = line
        self.message = message
        self.hint = hint
        # structured fields for the agent-facing projection (diagnostics.py);
        # all optional — most rejections are classified from their message
        self.code = code
        self.category = category
        self.expected = expected
        self.actual = actual
        # item 274: the navigable-refusal map — the nearest allowed space this
        # refusal enumerates, computed from the tables that refused (navigate.py).
        # A structured field ONLY: it rides on the `classify()`/`--json` record
        # and is DELIBERATELY not rendered into the text below, so the first line
        # and the multi-error census render stay byte-identical (design §5/§7).
        self.navigate = navigate
        # The rewrite for THIS rejection, when it is more specific than the
        # per-code `diagnostics.FIXES` entry (a corrected line, say). A
        # structured field only, like `navigate`: not rendered below.
        self.fix = fix
        # issue #2845: the minimal repair for THIS refusal, where the
        # constructing check already knows it (target, edit, reason), or an
        # explicit `known: False` when it knows none. Also a structured field
        # only, so every rendered message stays byte-identical.
        self.repair = repair
        # issue #2684: the acquisition a G4 missing-undo refusal names, the
        # class the checker derived for it, and the ordered repairs. Structured
        # fields only, like `navigate` and `repair`: a rejection that carries
        # none renders byte-identically to what it did before.
        self.acquire = acquire
        self.declared_class = declared_class
        self.repairs = repairs
        # issue #3432: one sentence for the person who wrote the source, with
        # no internal terms, beside the message, hint and code kept for whoever
        # wants them. A structured field only, so the rendered text is unchanged.
        self.plain = plain
        # the derivation behind the verdict, where the check ran a search
        # (G4's fixed point, G3's cycle, G2's provider table) — see why.py.
        # It is appended *after* the message and hint so the first line of
        # every rejection is unchanged.
        self.why = why
        rendered = f"{filename}:{line}: {message}"
        if hint:
            rendered += f"\n  {hint}"
        trace = render_why(why)
        if trace:
            rendered += "\n" + trace
        super().__init__(source_spelling(rendered))


class RevlErrors(RevlError):
    """Carrier for a multi-refusal compile (roadmap item 386, Stage 1).

    The frontend used to abort on the FIRST `RevlError`; Stage 1 collects every
    recoverable refusal and raises them together at the end of
    `check_and_lower`. This carrier IS a `RevlError` so all ~70 `except
    RevlError` sites and `classify()` keep working with no change: its primary
    fields (`filename`/`line`/`message`/`code`/`category`/…) MIRROR THE FIRST
    diagnostic, so every legacy single-error consumer sees exactly what it saw
    before. The full ordered list lives on `.errors`; `diagnostics.report`,
    `plan._add` and the LSP iterate it. `__str__` renders the whole list plus a
    census line, so the many `print(f"error: {error}")` sites upgrade for free
    — and, for a lone refusal, renders byte-identically to that one error.
    """

    def __init__(self, errors: "list[RevlError]"):
        if not errors:
            raise ValueError("RevlErrors requires at least one error")
        self.errors: list[RevlError] = list(errors)
        first = self.errors[0]
        # the repair, like `diagnostics.report`, is the first one the refusal
        # carries: the primary diagnostic when it has one, else the first that
        # does. The payload and the carrier then agree (issue #2845).
        repair = next((one.repair for one in self.errors
                       if one.repair is not None), None)
        super().__init__(first.filename, first.line, first.message,
                         hint=first.hint, code=first.code, category=first.category,
                         expected=first.expected, actual=first.actual, why=first.why,
                         navigate=first.navigate, fix=first.fix, repair=repair,
                         acquire=first.acquire, declared_class=first.declared_class,
                         repairs=first.repairs, plain=first.plain)

    def __str__(self) -> str:
        # A single refusal renders exactly as a plain `RevlError` would: no
        # census line, so the text path stays byte-identical for the common case.
        if len(self.errors) == 1:
            return str(self.errors[0])
        files = {e.filename for e in self.errors}
        n, m = len(self.errors), len(files)
        census = (f"{n} refusals across {m} "
                  f"{'file' if m == 1 else 'files'}")
        # issue #3969: the first error is first and unchanged, the rest follow
        # in source order, and a long list is cut at `ERROR_CAP` with the count
        # of what was left out. The census line still closes the render.
        shown, more = capped(self.errors)
        lines = [str(e) for e in shown]
        if more:
            lines.append(f"and {more} more errors")
        return "\n".join(lines + [census])


# issue #3969: how many errors one report lists before it says "and N more
# errors". Twenty is enough to fix a whole file of one mistaken pattern in a
# single edit; the count says the list is not complete.
ERROR_CAP = 20


def capped(errors: "list[RevlError]", cap: int = ERROR_CAP) -> "tuple[list[RevlError], int]":
    """The first `cap` errors and how many were left out (issue #3969)."""
    if len(errors) <= cap:
        return list(errors), 0
    return list(errors[:cap]), len(errors) - cap


def foreign_increment_refusal(filename: str | None, line: int, op: str,
                              left: str | None = None,
                              right: str | None = None) -> RevlError:
    """The refusal for a foreign in/decrement operator (`++` / `--`).

    `++` is not a revl operator in any position, but it concatenates strings in
    JS, PHP, Lua, Perl and SQL, so an author whose task is building a `Str`
    reaches for `a ++ b` before `a + b` — and with a non-`Str` value in the same
    position, `"total: " ++ n`. When an operand is known to be `Str` the refusal
    names the spellings that DO join strings, because a message about numeric
    increment teaches that author nothing and the same sentence comes back turn
    after turn (issue #2150). Every other operand shape keeps the increment
    wording item 384 shipped — correct there, and pinned by
    `examples/rejections/foreign_increment.rvl`.

    Lives here because every end of the pipeline raises it: the parser, on the
    error path where no operand is known (`i++`), the checker
    (`typecheck._binop_type`, which types every binary node on both the parser
    and the IR strata), and lowering (`lower._refuse_foreign_increment`, which
    holds the position for a body the checker does not infer with a filename).
    One wording, one place.
    """
    if op == "++" and "Str" in (left, right):
        if left == "Str" and right == "Str":
            hint = ("both operands are `Str`: `a + b` joins two strings and "
                    "`a.concat(b)` is the method form (docs/stdlib-2.0.md); "
                    "`revl_idiom` serves the `str-concat` example")
        else:
            other = right if left == "Str" else left
            whose = (f"the other operand is `{other}`" if other else
                     "the other operand is not a `Str`")
            hint = (f"`+` joins `Str` to `Str`; {whose}, so convert it with "
                    "`.to_str()` or interpolate it — write `` `n=${n}` `` "
                    "(docs/stdlib-2.0.md); `revl_idiom` serves the "
                    "`str-format` example")
        return RevlError(
            filename, line,
            "`++` is not an operator in revl — string concatenation is `+` "
            "(`a + b`) or `a.concat(b)`",
            hint=hint,
        )
    sign = op[0]
    word = "increment" if sign == "+" else "decrement"
    return RevlError(
        filename, line,
        f"revl has no `{sign}{sign}` {word} operator — expressions are pure "
        "(syntax-2.0 §3.3)",
        hint=f"mutate a `var` with `{sign}= 1` (write `i {sign}= 1`), inside a "
             "`while`/`for` loop body",
    )
