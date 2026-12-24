"""Answer profiles: `agent` (bounded, paginated) and `full`.

An MCP answer used to have one shape: the verb's whole payload, whatever its
size, so an answer cost tokens in proportion to the artifact rather than to the
decision. A verb named in `PAGED` answers in one of two profiles, chosen by the
call's `profile` argument:

  full    the verb's payload unchanged: the shape the CLI prints and a human
          reads.
  agent   the default for MCP clients: a documented SUBSET of the full answer.

The agent profile keeps every field the next loop step acts on: `ok`,
`verdict`, `code`, `refusal`, `next`, `repairId`, `note`, `disk`, `hint`, every
id and name (a query's site ids, components, keys; a check's hole positions and
diagnostic codes, files and lines). It changes only three things:

  * prose the caller already has from the tool description or can ask for is
    dropped, and the dropped top-level keys are named in `omitted`
    (`DROPPED`: a query's `question`, `precisionNote`, `assumptions`,
    `guarantee`, the drift roll-up `existingCallSites`; a check's per-row
    guarantee sentences and its passing rows, summarised by `summary`);
  * every `message` and `plain` is cut to `MESSAGE_LIMIT` characters, the cut
    marked with a trailing `…` (a `hint`, `fix`, `note` or `repair` is the
    next step itself and is never cut);
  * the verb's one list-like result (`PAGED`) carries at most `limit` items
    (default `DEFAULT_LIMIT`, at most `MAX_LIMIT`), its full length as `total`
    and, when items remain, `nextCursor`: pass it back as `cursor` with the
    same arguments for the next page.

An answer in the agent profile says so with `profile: \"agent\"`; one in the
full profile carries no marker, so it is byte-identical to what it was.
"""

from __future__ import annotations

PROFILES = ("agent", "full")
DEFAULT_PROFILE = "agent"
DEFAULT_LIMIT = 20
MAX_LIMIT = 200
MESSAGE_LIMIT = 240
ELLIPSIS = "…"

#: The verbs with both profiles, and the key of their one paged list.
PAGED: dict[str, str] = {
    "revl_check": "holes",
    "revl_query_emitters": "sites",
    "revl_query_withdraw": "cascade",
    "revl_query_dependents": "keys",
    "revl_query_reach": "reachedComponents",
    "revl_query_drift": "callSites",
}

#: Top-level keys the agent profile drops, per verb family.
DROPPED_QUERY = ("question", "precisionNote", "assumptions", "guarantee",
                 "existingCallSites")
DROPPED_CHECK = ()

#: The text fields cut to `MESSAGE_LIMIT`, wherever they appear. A `hint`,
#: `fix`, `repair` or `note` is the next step itself, so it is never cut.
_TEXT = ("message", "plain")

#: The arguments every profiled verb declares.
OPTIONS = ("profile", "limit", "cursor")

SCHEMA = {
    "profile": {"type": "string", "enum": list(PROFILES),
                "description": "`agent` (default): a bounded subset with ids, "
                               "messages cut to " + str(MESSAGE_LIMIT) +
                               " characters and a paged list; `full`: the "
                               "whole answer, as the CLI prints it"},
    "limit": {"type": "integer",
              "description": "agent profile: items per page of the answer's "
                             "list (default " + str(DEFAULT_LIMIT) +
                             ", at most " + str(MAX_LIMIT) + ")"},
    "cursor": {"type": "string",
               "description": "agent profile: the `nextCursor` of the "
                              "previous page, to read the next one"},
}


class OptionError(ValueError):
    """A `profile`, `limit` or `cursor` the call cannot be answered with."""


def bounded(text, limit: int = MESSAGE_LIMIT):
    """`text` cut to `limit` characters, the cut marked; non-text unchanged."""
    if not isinstance(text, str) or len(text) <= limit:
        return text
    return text[:limit - 1] + ELLIPSIS


def split(arguments: dict) -> tuple[dict, dict]:
    """`(rest, options)`: the call's own arguments, and its profile options."""
    rest = {k: v for k, v in arguments.items() if k not in OPTIONS}
    options = {k: arguments[k] for k in OPTIONS if k in arguments}
    return rest, options


def parse(options: dict) -> tuple[str, int, int]:
    """`(profile, limit, offset)`, or `OptionError` naming the bad option."""
    profile = options.get("profile", DEFAULT_PROFILE)
    if profile not in PROFILES:
        raise OptionError(f"`profile` must be one of {', '.join(PROFILES)}, "
                          f"not {profile!r}")
    limit = options.get("limit", DEFAULT_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or not 1 <= limit <= MAX_LIMIT:
        raise OptionError(f"`limit` must be an integer from 1 to {MAX_LIMIT}, "
                          f"not {limit!r}")
    cursor = options.get("cursor")
    if cursor is None:
        offset = 0
    elif isinstance(cursor, str) and cursor.isdigit() and cursor.isascii():
        offset = int(cursor)
    else:
        raise OptionError(f"`cursor` must be a `nextCursor` this verb "
                          f"returned, not {cursor!r}")
    if profile == "full" and ("limit" in options or "cursor" in options):
        raise OptionError("`limit` and `cursor` page the agent profile; the "
                          "full profile is never paged")
    return profile, limit, offset


def page(items: list, limit: int, offset: int) -> tuple[list, str | None]:
    """One page of `items` and the cursor of the next, or None at the end."""
    if offset > len(items):
        raise OptionError(f"`cursor` {offset} is past the end of a list of "
                          f"{len(items)}: start again without `cursor`")
    end = offset + limit
    return items[offset:end], (str(end) if end < len(items) else None)


def _cut(value):
    """`value` with every text field in `_TEXT` bounded, at any depth."""
    if isinstance(value, dict):
        return {k: (bounded(v) if k in _TEXT else _cut(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_cut(v) for v in value]
    return value


def _diagnostic(record):
    """A diagnostic without its guarantee sentence, its prose bounded."""
    if not isinstance(record, dict):
        return record
    return _cut({k: v for k, v in record.items() if k != "guarantee"})


def _self_check(rows):
    """A self-check with only the rows that did not pass, each without its
    guarantee sentence: `summary` counts the passing ones."""
    if not isinstance(rows, dict):
        return rows
    out = dict(rows)
    if isinstance(rows.get("guarantees"), list):
        out["guarantees"] = [
            {k: v for k, v in row.items() if k != "guarantee"}
            for row in rows["guarantees"]
            if isinstance(row, dict) and row.get("status") != "pass"]
    return _cut(out)


def shape(verb: str, payload, options: dict):
    """`payload` in the profile `options` asks for. Raises `OptionError`."""
    profile, limit, offset = parse(options)
    if verb not in PAGED or not isinstance(payload, dict) or profile == "full":
        return payload
    is_query = verb.startswith("revl_query_")
    dropped = DROPPED_QUERY if is_query else DROPPED_CHECK
    answer = {k: v for k, v in payload.items() if k not in dropped}
    if not is_query:
        if "selfCheck" in answer:
            answer["selfCheck"] = _self_check(answer["selfCheck"])
        if isinstance(answer.get("diagnostics"), list):
            answer["diagnostics"] = [_diagnostic(d)
                                     for d in answer["diagnostics"]]
    answer = _cut(answer)
    key = PAGED[verb]
    items = answer.get(key)
    if isinstance(items, list):
        answer[key], cursor = page(items, limit, offset)
        answer["total"] = len(items)
        answer["limit"] = limit
        if cursor is not None:
            answer["nextCursor"] = cursor
    elif offset:
        raise OptionError(f"`cursor` pages `{key}`, and this answer has none")
    omitted = [k for k in dropped if k in payload]
    if omitted:
        answer["omitted"] = omitted
    answer["profile"] = "agent"
    return answer
