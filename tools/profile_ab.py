#!/usr/bin/env python3
"""Per-answer tokens of the two MCP answer profiles over the committed corpus.

The same briefs `tools/shape_ab.py` replays (the admitted component of every
cell of the committed runs `bench/tokens.py` scores), each answered twice by
the real dispatcher: once in the `full` profile (the CLI's shape) and once in
the `agent` profile (the MCP default, `src/revl/mcp/answer_profile.py`). Two
verbs per brief, one per family the profile covers:

  * authoring: `revl_check {source}`;
  * query: `revl_query_withdraw {source, component}` for the brief's first
    component, when the check compiled it.

For every answer it records the tokens of the text the client receives
(`bench/tokens.py`'s proxy) and the facts the next loop step acts on: for a
check `ok`, `verdict`, the first diagnostic's code, line and fix, the `next`
verbs, `admissible` and the number of holes; for a query `ok`, the withdrawal
order and the number of components that break. The two profiles must agree on
those facts for every answer, so a saving cannot be bought by dropping what the
next step needs.

Usage:
  python3 tools/profile_ab.py            # print the table
  python3 tools/profile_ab.py --write    # rewrite bench/results/profile-ab.md
  python3 tools/profile_ab.py --compare  # reproduce it; exit 1 on any difference
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _import_root in (ROOT / "src", ROOT / "bench", ROOT / "tools"):
    if str(_import_root) not in sys.path:
        sys.path.insert(0, str(_import_root))

import shape_ab  # noqa: E402  (the corpus and the pinned replay world)
import tokens as token_proxy  # noqa: E402  (bench/tokens.py: the one tokenizer)
from revl.mcp import answer_profile, repeat, server  # noqa: E402
from revl.mcp.server import Session, handle  # noqa: E402

DEFAULT_DOC = ROOT / "bench" / "results" / "profile-ab.md"
PROFILES = ("full", "agent")
VERBS = ("revl_check", "revl_query_withdraw")


@dataclass(frozen=True)
class Answer:
    """One answer of one verb, in one profile, to one brief."""

    brief: str
    verb: str
    profile: str
    tokens: int
    facts: tuple


def _next_tools(value) -> tuple:
    items = value if isinstance(value, list) else [value]
    return tuple(str(item.get("tool") or item.get("operator"))
                 for item in items if isinstance(item, dict))


def next_step_facts(verb: str, answer: dict) -> tuple:
    """What the next loop step acts on, read from either profile's answer."""
    if verb == "revl_check":
        diagnostics = answer.get("diagnostics") or [{}]
        first = diagnostics[0] if isinstance(diagnostics[0], dict) else {}
        holes = answer.get("total") if "total" in answer \
            else len(answer.get("holes") or [])
        return (answer.get("ok"), answer.get("verdict"), first.get("code"),
                first.get("line"), first.get("fix"),
                _next_tools(answer.get("next")),
                (answer.get("selfCheck") or {}).get("admissible"), holes)
    return (answer.get("ok"), tuple(answer.get("withdrawalOrder") or ()),
            answer.get("breaks"))


def _call(verb: str, arguments: dict, profile: str) -> tuple[dict, int]:
    """One call on a fresh session: the answer and its received tokens."""
    server.SESSION = Session()
    repeat.forget()
    server.UNDO_STACK.clear()
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": verb,
                                  "arguments": {**arguments,
                                                "profile": profile}}})
    result = response["result"]
    return (result["structuredContent"],
            token_proxy.count_tokens(result["content"][0]["text"]))


def _answers(brief, verb: str, arguments: dict) -> list[Answer]:
    out = []
    for profile in PROFILES:
        answer, tokens = _call(verb, arguments, profile)
        out.append(Answer(brief.id, verb, profile, tokens,
                          next_step_facts(verb, answer)))
    return out


def measure(briefs: list) -> list[Answer]:
    """Every brief's answers, both profiles, in corpus order."""
    answers: list[Answer] = []
    with shape_ab.pinned():
        for brief in briefs:
            answers += _answers(brief, "revl_check", {"source": brief.source})
            full, _ = _call("revl_check", {"source": brief.source}, "full")
            components = [c.get("name") for c in full.get("components") or []
                          if isinstance(c, dict) and c.get("name")]
            if full.get("ok") and components:
                answers += _answers(brief, "revl_query_withdraw",
                                    {"source": brief.source,
                                     "component": components[0]})
    return answers


def pairs(answers: list[Answer], verb: str) -> list[tuple[Answer, Answer]]:
    """`(full, agent)` for every answer of `verb`."""
    by = {(a.brief, a.verb, a.profile): a for a in answers}
    return [(by[(a.brief, verb, "full")], by[(a.brief, verb, "agent")])
            for a in answers if a.verb == verb and a.profile == "full"]


def mismatches(answers: list[Answer]) -> list[tuple[Answer, Answer]]:
    """The answers where the agent profile lost a next-step fact."""
    return [(f, a) for verb in VERBS for f, a in pairs(answers, verb)
            if f.facts != a.facts]


def _pct(a: float, b: float) -> str:
    return "n/a" if a == 0 else f"{100.0 * (b - a) / a:+.1f}%"


def _row(label: str, pair: list) -> str:
    if not pair:
        return f"| {label} | 0 | | | | | |"
    full = [f.tokens for f, _ in pair]
    agent = [a.tokens for _, a in pair]
    return (f"| {label} | {len(pair)} | {sum(full)} | {sum(agent)} | "
            f"{_pct(sum(full), sum(agent))} | {statistics.median(full):g} | "
            f"{statistics.median(agent):g} |")


def render(answers: list[Answer]) -> str:
    """The committed markdown, byte-for-byte reproducible."""
    briefs = len({a.brief for a in answers})
    rows = []
    for verb in VERBS:
        pair = pairs(answers, verb)
        rows.append(_row(f"`{verb}`", pair))
        rows.append(_row(f"`{verb}`, ok", [p for p in pair if p[0].facts[0]]))
        rows.append(_row(f"`{verb}`, refused",
                         [p for p in pair if not p[0].facts[0]]))
    every = [p for verb in VERBS for p in pairs(answers, verb)]
    rows.append(_row("**every answer**", every))
    dearer = sum(1 for f, a in every if a.tokens > f.tokens)
    lines = [
        "# MCP answer profiles, measured per answer",
        "",
        "Received tokens of each answer in the `full` profile (the CLI's shape)",
        "and the `agent` profile (the MCP default), on the same briefs. Produced",
        "by `tools/profile_ab.py` from the text a client actually receives, and",
        "reproduced in CI by `tests/test_profile_ab.py`.",
        "",
        f"**Briefs:** {briefs}, the corpus of `bench/results/shape-ab.md`. Each",
        "brief is checked (`revl_check`); a brief that compiles is also queried",
        "(`revl_query_withdraw` of its first component). Tokens are",
        "`bench/tokens.py`'s `count_tokens`.",
        "",
        "| answers | n | full total | agent total | delta | full median | "
        "agent median |",
        "|---|---:|---:|---:|---:|---:|---:|",
        *rows,
        "",
        f"The agent answer is larger than the full one on {dearer} of "
        f"{len(every)} answers. It lost a next-step fact on "
        f"{len(mismatches(answers))} of them (`ok`, `verdict`, the first",
        "diagnostic's code, line and fix, the `next` verbs, `admissible`, the",
        "hole count; for a query the withdrawal order and the break count).",
        "",
        "## Reading it",
        "",
        "- These are *received* tokens: what enters the agent's context and is",
        "  paid again on every later turn. The agent profile is the default, so",
        "  it adds no argument and leaves *emitted* tokens, and so the",
        "  tokens-to-green baseline (mean 149, median 130 est. output tokens,",
        "  `bench/results/tokens-to-green.md`), unchanged; that number measures",
        "  what the model writes, which an answer profile does not touch.",
        f"- Messages are cut to {answer_profile.MESSAGE_LIMIT} characters and "
        f"lists paged at {answer_profile.DEFAULT_LIMIT} items by default.",
        "- Not measured: a real model's tokenizer (the proxy ranks and tracks,",
        "  it is not a bill) and whether a model reaches green in fewer turns.",
        "",
        "## Re-run",
        "",
        "```",
        "python3 tools/profile_ab.py            # print the table",
        "python3 tools/profile_ab.py --write    # rewrite this file",
        "python3 tools/profile_ab.py --compare  # reproduce it; exit 1 on drift",
        "```",
        "",
    ]
    return "\n".join(lines)


def compare(answers: list[Answer], path: Path) -> int:
    """0 when `path` is byte-identical to a fresh render, 1 when it is not."""
    rendered = render(answers)
    try:
        committed = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"profile A/B: cannot read {path}: {exc}", file=sys.stderr)
        return 1
    if rendered == committed:
        print(f"profile A/B: reproduced {path}")
        return 0
    print(f"profile A/B: {path} does not match a fresh run", file=sys.stderr)
    for want, got in zip(rendered.splitlines() + ["<missing>"],
                         committed.splitlines() + ["<missing>"]):
        if want != got:
            print(f"  committed: {got}\n  fresh:     {want}", file=sys.stderr)
            break
    print("  run `python3 tools/profile_ab.py --write` and review the diff",
          file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--compare", nargs="?", const=str(DEFAULT_DOC),
                      metavar="PATH")
    args = ap.parse_args(argv)
    answers = measure(shape_ab.corpus())
    print(render(answers), end="")
    if args.write:
        DEFAULT_DOC.write_text(render(answers), encoding="utf-8")
        return 0
    if args.compare is not None:
        return compare(answers, Path(args.compare))
    return 0


if __name__ == "__main__":
    sys.exit(main())
