"""A derived index over the comments a composition already has (issue #1745).

Knowledge slice 2 of the design study ("Knowledge served, not embedded",
§6-§7). A comment is a cache that never invalidates: of 163 `// expected
error:` blocks, 158 are reproduced by the compiler and 5 had silently drifted,
and none was pinned by a test. This module turns the comments of the files a
session reads into an index it can check and serve:

* each comment block (consecutive comment-only lines) is ANCHORED to the
  declaration it describes: the top-level declaration or nested member whose
  code starts on the first code line after it, else the declaration that
  contains it, else the file. The anchor is a symbol path, as `revl_source`
  addresses it, and a FINGERPRINT of the anchor's canonical, comment-free code
  (none for a block about the file as a whole, which no code edit stales);
* each block is CLASSIFIED by rule. An `expected error:` block, or a
  `REFUSED` / `REJECTED` / `ADMITTED` head, is `derived`: a reference to the
  diagnostic, re-checked against the compile and reported `live` or
  `refuted`. A block that cites a guarantee code or a `docs/` path is
  `served`: a reference, expanded by `revl explain` or the doc. Neither copies
  its body. Everything else is `doc`, with its body;
* an entry goes `stale` when its anchor's fingerprint changes. A comment-only
  edit or a reformat changes no fingerprint, so it stales nothing.

Pure: the caller supplies the compile verdict, and nothing here touches a
session.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

DOC_BODY_LIMIT = 2048
_VERDICT_HEAD = re.compile(r"^(REFUSED|REJECTED|ADMITTED)\b")
_DOCS_PATH = re.compile(r"\bdocs/[\w./-]+\.md\b")
#: a note record's id: `k_` and twelve lower-case hex digits. The one place
#: the shape is spelled; `revl.mcp.notes` re-exports it (issue #2576)
RECORD_ID = re.compile(r"k_[0-9a-f]{12}")
_NOTE_TRAILER = re.compile(rf"^\[{RECORD_ID.pattern}\]$")
_CODE = re.compile(r"\b(?:[AGT]\d{1,2}|G-[A-Z]+(?:-[A-Z]+)*|T-UNRESOLVED)\b")


@dataclass(frozen=True)
class Block:
    first: int          # 1-based line of the first comment line
    last: int
    lines: tuple[str, ...]   # the comment text, `//` and one space removed

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def comment_blocks(text: str) -> list[Block]:
    """Every run of consecutive comment-only lines."""
    return _comment_blocks(text.split("\n"))


def _comment_blocks(lines: list[str]) -> list[Block]:
    """Every run of consecutive comment-only lines, from the text's lines.
    `index_text` splits the text once per rebuild and passes the lines down
    (issue #4410), instead of every consumer splitting it again."""
    blocks: list[Block] = []
    current: list[tuple[int, str]] = []
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("//"):
            body = stripped[2:]
            current.append((number, body[1:] if body.startswith(" ") else body))
            continue
        if current:
            blocks.append(Block(current[0][0], current[-1][0],
                                tuple(b for _, b in current)))
            current = []
    if current:
        blocks.append(Block(current[0][0], current[-1][0],
                            tuple(b for _, b in current)))
    return blocks


# ---------------------------------------------------------------- rendered notes

_NOTE_HEAD = re.compile(rf"^note ({RECORD_ID.pattern}):$")


def split_note(block: Block) -> tuple["Block | None", "tuple[str, str] | None"]:
    """A block that ends in a rendered note (issue #1754) is the comment above
    it plus the note: `note k_<id>:`, the body, then `[k_<id>]`. Returns the
    comment part (None if there is none) and (id, body) of the note (None if
    the block carries none). A block that only looks like one is left whole."""
    if not block.lines or not _NOTE_TRAILER.match(block.lines[-1].strip()):
        return block, None
    note_id = block.lines[-1].strip()[1:-1]
    for index in range(len(block.lines) - 2, -1, -1):
        head = _NOTE_HEAD.match(block.lines[index].strip())
        if head and head.group(1) == note_id:
            body = "\n".join(block.lines[index + 1:-1])
            if index == 0:
                return None, (note_id, body)
            return Block(block.first, block.first + index - 1,
                         block.lines[:index]), (note_id, body)
    return block, None


# ---------------------------------------------------------------- classify

def expected_lines(block: Block) -> list[str] | None:
    """The lines of an `expected error:` block, or None."""
    for index, line in enumerate(block.lines):
        if line.strip() == "expected error:":
            out = []
            for rest in block.lines[index + 1:]:
                if not rest.strip():
                    break
                out.append(rest.strip())
            return out or None
    return None


def classify(block: Block, known_codes) -> dict:
    """{tier, kind, ref?, body?} by the study's rules."""
    expected = expected_lines(block)
    if expected is not None:
        return {"tier": "derived", "kind": "expected-error",
                "ref": {"kind": "diagnostic"}, "_expected": expected}
    head = next((line for line in block.lines if line.strip()), "")
    verdict = _VERDICT_HEAD.match(head.strip())
    if verdict:
        return {"tier": "derived", "kind": "verdict",
                "ref": {"kind": "diagnostic",
                        "verdict": verdict.group(1).lower()}}
    codes = sorted({c for c in _CODE.findall(block.text) if c in known_codes})
    docs = sorted(set(_DOCS_PATH.findall(block.text)))
    if codes or docs:
        ref = {"kind": "served"}
        if codes:
            ref["explain"] = codes
        if docs:
            ref["docs"] = docs
        return {"tier": "served", "kind": "reference", "ref": ref}
    return {"tier": "doc", "kind": "doc", "body": block.text[:DOC_BODY_LIMIT]}


# ---------------------------------------------------------------- re-check

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _haystack(report: dict) -> str:
    """The report as one normalized string, serialized once per index rebuild
    (issue #4410): every expected-error block of the file checks its lines
    against this haystack instead of re-serializing the report per block."""
    return _norm(json.dumps(report, ensure_ascii=False)).replace('\\"', '"')


def _reproduces_in(expected: list[str], haystack: str) -> bool:
    """Whether every expected line appears in the report haystack."""
    for line in expected:
        wanted = _norm(re.sub(r"^\S+\.rvl:\d+:\s*", "", line)).replace('\\"', '"')
        if wanted and wanted not in haystack:
            return False
    return True


def reproduces(expected: list[str], report: dict | None) -> bool:
    """Whether a compile's structured report says every expected line. A
    `file:line:` prefix is dropped, since the report carries those as fields;
    a `None` report means the file compiled clean, which reproduces nothing."""
    if report is None:
        return False
    return _reproduces_in(expected, _haystack(report))


def recheck(entry: dict, report: dict | None,
            haystack: str | None = None) -> str:
    """`live` or `refuted` for a derived entry, against the compile.
    `haystack` is the report serialized once by the caller (issue #4410); when
    it is None the report is serialized here, as `reproduces` does."""
    if entry["kind"] == "expected-error":
        if haystack is None:
            return "live" if reproduces(entry["_expected"], report) else "refuted"
        return "live" if _reproduces_in(entry["_expected"], haystack) else "refuted"
    if entry["kind"] == "verdict":
        refused = entry["ref"].get("verdict") in ("refused", "rejected")
        return "live" if (report is not None) == refused else "refuted"
    return "live"


# ---------------------------------------------------------------- reads

def _program(text: str, name: str):
    """`nested.parse`, through the one parse of `(text, name)` an MCP tool call
    shares (issue #2194): the index reads a text as a program and, for a member
    span, as tokens, and those two reads are one lex rather than two. None when
    the text does not parse, as `nested.parse` gives."""
    from . import nested, shared_parse  # noqa: PLC0415

    try:
        return shared_parse.program(text, name)
    except nested.RevlError:
        return None


def _tokens(text: str, name: str) -> list:
    """`nested.tokens_of`, through that same shared parse (issue #2194): a
    program an earlier read already parsed contributes its tokens instead of
    lexing the text again. Raises `NestedError` when the text does not lex, as
    `nested.tokens_of` does."""
    from . import nested, shared_parse  # noqa: PLC0415

    try:
        return shared_parse.tokens(text, name)
    except nested.RevlError as error:
        raise nested.NestedError(f"{name} does not lex: {error}") from None


# ---------------------------------------------------------------- anchor

def _first_code_line(lines: list[str], after: int) -> int | None:
    for number in range(after + 1, len(lines) + 1):
        stripped = lines[number - 1].strip()
        if stripped and not stripped.startswith("//"):
            return number
    return None


#: the key under which `anchor_of` keeps the text's tokens in its `nodes`
#: cache (every other key is a (kind, name) pair)
_TOKENS = "tokens"


def anchor_of(text: str, name: str, block: Block, decls: list,
              nodes: dict, program=None,
              lines: list[str] | None = None) -> tuple[str | None, int, int]:
    """(symbol path or None for the file, first line, last line) of what a
    block describes. `decls` are the file's top-level declarations, `nodes`
    a cache, for one text, of their parsed nodes and of the text's tokens once
    lexed (so the file is lexed once, not once per member comment, issue
    #2250; the tokens come from the shared parse of `program` when there is
    one, issue #2194), and `program` the file already parsed (so a declaration
    is looked up in it rather than parsed again, issue #2191). `lines` is the
    text's lines, split once by the caller (issue #4410); when it is None
    they are split here."""
    from . import nested  # noqa: PLC0415

    if lines is None:
        lines = text.split("\n")
    line = _first_code_line(lines, block.last)
    if line is None:
        return None, 1, len(lines)
    containing = [d for d in decls if d.start <= line <= d.end]
    if not containing:
        return None, 1, len(lines)
    decl = containing[0]
    if decl.start == line:
        return decl.name, decl.start, decl.end
    try:
        key = (decl.kind, decl.name)
        if key not in nodes:
            nodes[key] = (nested.node_of(text, name, decl.kind, decl.name)
                          if program is None
                          else nested.top_of(program, name, decl.kind, decl.name))
        node = nodes[key]
        for member in nested.members(node, decl.kind):
            if member.line == line:
                if _TOKENS not in nodes:
                    nodes[_TOKENS] = _tokens(text, name)
                first, last = nested.span(text, name, node, decl.kind, member,
                                          nodes[_TOKENS])
                return ".".join((decl.name,) + member.path), first, last
    except nested.NestedError:
        pass
    return decl.name, decl.start, decl.end


def fingerprint(text: str, name: str, first: int, last: int,
                lines: list[str] | None = None) -> str:
    """sha256 of the span's canonical, comment-free code. `lines` is the
    text's lines, split once by the caller (issue #4410); when it is None
    they are split here."""
    from .formatter import FormatError, format_source  # noqa: PLC0415

    if lines is None:
        lines = text.split("\n")
    span = "\n".join(lines[first - 1:last]) + "\n"
    try:
        code = format_source(span, name, comments=False)
    except FormatError:
        code = "\n".join(line for line in span.split("\n")
                         if not line.strip().startswith("//"))
    return "sha256:" + hashlib.sha256(code.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- the index

def index_text(path: str, text: str, report: dict | None, known_codes) -> list[dict]:
    """Every comment block of one file as an index entry. `report` is the
    structured diagnostic of compiling it, or None when it compiled clean."""
    from . import symbols  # noqa: PLC0415

    # parse once: every comment's anchor is looked up in this one program, and
    # a span several comments share is fingerprinted once (issue #2191); a
    # member span reads that parse's own tokens, so the text is lexed once, not
    # once per member comment and not once more for the tokens (issues #2250,
    # #2194)
    program = _program(text, path)
    decls = symbols.declarations(text, path, program) if program is not None else []
    nodes: dict = {}
    prints: dict = {}
    entries = []
    # issue #4410: the text is split once and the lines passed down, and the
    # report serialized once into one haystack, instead of per comment block
    # and per fingerprinted span
    lines = text.split("\n")
    haystack = _haystack(report) if report is not None else None
    for block in _comment_blocks(lines):
        block, _note = split_note(block)
        if block is None:
            continue  # all of it is a rendered note (issue #1754)
        record = classify(block, known_codes)
        symbol, first, last = anchor_of(text, path, block, decls, nodes,
                                       program, lines)
        if symbol is not None and (first, last) not in prints:
            prints[(first, last)] = fingerprint(text, path, first, last, lines)
        entry = {**record,
                 "id": hashlib.sha256(f"{path}\0{symbol}\0{block.text}"
                                      .encode("utf-8")).hexdigest()[:16],
                 # a block about the file as a whole has no code of its own to
                 # go stale against (anchored to no declaration)
                 "anchor": {"path": path, "symbol": symbol,
                            "fingerprint": (prints[(first, last)]
                                            if symbol is not None else None)},
                 "line": block.first, "status": "live"}
        if record["tier"] == "derived":
            entry["status"] = recheck(entry, report, haystack)
        entries.append(entry)
    return entries


def merge(previous: list[dict], current: list[dict]) -> list[dict]:
    """The index after a change: every entry the new text has, with an entry
    whose anchor's code changed marked `stale` (a refuted one stays refuted,
    and a stale one stays stale until it is confirmed). An entry whose comment
    is gone is dropped: the comment was edited or removed, and what the text
    says now is the new entry, so a comment-only edit stales nothing."""
    by_id = {entry["id"]: entry for entry in previous}
    out = []
    for entry in current:
        old = by_id.pop(entry["id"], None)
        if old is not None and old["status"] in ("stale", "refuted") \
                and entry["status"] == "live":
            entry = {**entry, "status": old["status"]}
        if old is not None \
                and old["anchor"]["fingerprint"] != entry["anchor"]["fingerprint"] \
                and entry["status"] != "refuted":
            entry = {**entry, "status": "stale", "staleSince": "its code changed"}
        out.append(entry)
    return out


def public(entry: dict, *, body_limit: int = 400) -> dict:
    """An entry as it is served: no internal fields, a bounded body."""
    out = {k: v for k, v in entry.items() if not k.startswith("_")}
    body = out.get("body")
    if body is not None and len(body) > body_limit:
        out["body"], out["more"] = body[:body_limit], True
    return out


def counts(entries: list[dict]) -> dict:
    out = {"entries": len(entries), "live": 0, "stale": 0, "refuted": 0}
    for entry in entries:
        out[entry["status"]] = out.get(entry["status"], 0) + 1
    return out



# ---------------------------------------------------------------- serving a record
#
# Knowledge slice 3 (issue #1754): what rides with a body, for a session note
# and for a record a registry entry ships (#1762). Here rather than in
# `revl.mcp.notes` so the registry, which is on the compile graph, serves by
# the same rule without importing the server (issue #1780).

#: what rides with a body: "evidence" (operator notes, and untrusted ones that
#: carry evidence; the default), "all", or "operator" (operator notes only)
RIDE_POLICY = "evidence"


def served(note: dict) -> dict:
    """A note as it rides: its body only if the ride policy allows it."""
    shown = {k: note[k] for k in ("id", "kind", "anchor", "author", "status",
                                  "evidence", "supersedes", "supersededBy",
                                  "changes", "vendored")
             if note.get(k) is not None}
    untrusted = note["author"].get("trust") == "untrusted"
    allowed = (RIDE_POLICY == "all"
               or (not untrusted)
               or (RIDE_POLICY == "evidence" and note.get("evidence")))
    if allowed:
        shown["body"] = note["body"]
    else:
        shown["bodyWithheld"] = ("an untrusted note without evidence: read it "
                                 "with revl_knowledge {op: query, id}")
    return shown


__all__ = ["Block", "comment_blocks", "classify", "reproduces", "recheck",
           "anchor_of", "fingerprint", "index_text", "merge", "public", "counts", "RIDE_POLICY", "served"]
