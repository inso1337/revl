"""`revl split` — the read-only half of a "move to module" refactor (issue #3899).

Splitting a large module is a manual job today: a hand-built call graph to find
a cut, a hand-written import list, and renames for pub names that collide in
the merged program (#3831). This command computes the report instead of
applying the move:

    revl split FILES... --from FILE --decls a,b,c [--json]

  * `closure` — the declarations in FILE the selected ones transitively
    reference, so they must move together;
  * `imports` / `useLines` — the names the closure needs that live in OTHER
    program files, grouped by module, as the `use` lines the new module takes;
  * `collisions` — any name the move would make collide with a declaration in
    another file of the merged program (pub names are keyed bare, #3831).

Nothing is written; applying the move is a later slice.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import fields, is_dataclass
from pathlib import Path

from .errors import RevlError
from .parser import ExprVar, Parser

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# provenance spans are raw source text, not references — skip them in the walk
_SKIP_FIELDS = {"source", "filename"}


def _refs_of(decl) -> set[str]:
    """Every identifier a declaration references: `ExprVar` names plus the
    identifiers inside annotation strings (annotations are strings in the AST).
    Over-collection is safe here — references are intersected with declared
    names before use."""
    refs: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, ExprVar):
            refs.add(node.name)
        elif isinstance(node, str):
            for m in _IDENT.finditer(node):
                refs.add(m.group())
        elif is_dataclass(node) and not isinstance(node, type):
            for f in fields(node):
                if f.name in _SKIP_FIELDS:
                    continue
                walk(getattr(node, f.name))
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)

    walk(decl)
    return refs


def _decls_of(program) -> list[dict]:
    """Every named top-level declaration in one parsed file, with the names it
    references."""
    out = []
    for kind, decls in (
        ("fn", program.fn_decls),
        ("type", program.type_decls),
        ("service", program.services),
        ("component", program.components),
        ("event", program.event_decls),
        ("extern", program.externs),
        ("secret", program.secrets),
        ("retention", program.retentions),
        ("model_role", program.model_roles),
        ("model_council", program.model_councils),
    ):
        for decl in decls:
            out.append({
                "name": decl.name,
                "kind": kind,
                "public": bool(getattr(decl, "public", kind == "extern")),
                "refs": _refs_of(decl),
            })
    return out


def split_report(files: list[str], from_file: str, decls: list[str]) -> dict:
    """The module-split report for moving `decls` out of `from_file`.

    `files` is the whole program (the merged namespace is what collisions are
    read against); `from_file` must be one of them."""
    programs: dict[str, object] = {}
    decls_by_file: dict[str, list[dict]] = {}
    for path in files:
        text = Path(path).read_text(encoding="utf-8")
        programs[path] = Parser(text, path).parse()
        decls_by_file[path] = _decls_of(programs[path])
    if from_file not in decls_by_file:
        raise RevlError(from_file, 0,
                        f"--from file {from_file!r} is not one of the program "
                        f"files {files!r}")

    # the merged namespace: name -> the files declaring it
    owners: dict[str, list[tuple[str, dict]]] = {}
    for path, file_decls in decls_by_file.items():
        for decl in file_decls:
            owners.setdefault(decl["name"], []).append((path, decl))

    local = {d["name"]: d for d in decls_by_file[from_file]}
    unknown = [name for name in decls if name not in local]

    # closure over same-file references (BFS)
    closure: set[str] = set()
    todo = [name for name in decls if name in local]
    while todo:
        name = todo.pop()
        if name in closure:
            continue
        closure.add(name)
        for ref in local[name]["refs"]:
            if ref in local and ref not in closure:
                todo.append(ref)

    # imports: names the closure REFERENCES that are declared in other files,
    # grouped by module
    imports: dict[str, list[str]] = {}
    for name in sorted(closure):
        for ref in local[name]["refs"]:
            if ref in local:
                continue  # a same-file declaration covers the reference
            for path, _decl in owners.get(ref, []):
                if path != from_file:
                    imports.setdefault(path, [])
                    if ref not in imports[path]:
                        imports[path].append(ref)
    use_lines = [f'use "{path}" {{ {", ".join(sorted(names))} }}'
                 for path, names in sorted(imports.items())]

    # collisions: closure names also declared in another file of the merged
    # program (pub names are keyed bare there, #3831)
    collisions = []
    for name in sorted(closure):
        for path, decl in owners.get(name, []):
            if path != from_file:
                collisions.append({"name": name, "file": path,
                                   "kind": decl["kind"], "public": decl["public"]})

    return {
        "from": from_file,
        "decls": list(decls),
        "unknown": unknown,
        "closure": sorted(closure),
        "stays": sorted(set(local) - closure),
        "imports": {path: sorted(names) for path, names in sorted(imports.items())},
        "useLines": use_lines,
        "collisions": collisions,
    }


def run_split(args) -> int:
    """`revl split FILES... --from FILE --decls a,b,c [--json]`."""
    decls: list[str] = []
    for spec in getattr(args, "decls", None) or []:
        decls.extend(part.strip() for part in spec.split(",") if part.strip())
    if not getattr(args, "from_file", None):
        print("error: revl split needs --from FILE", file=sys.stderr)
        return 2
    if not decls:
        print("error: revl split needs --decls a,b,c", file=sys.stderr)
        return 2
    if not args.files:
        print("error: revl split needs the program's FILES...", file=sys.stderr)
        return 2
    try:
        report = split_report(args.files, args.from_file, decls)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if report["unknown"]:
        print(f"error: not declared in {report['from']}: "
              + ", ".join(report["unknown"]), file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        print(f"split report for {report['from']} (move {', '.join(report['decls'])}):")
        print(f"  closure ({len(report['closure'])}): {', '.join(report['closure']) or '—'}")
        print(f"  stays   ({len(report['stays'])}): {', '.join(report['stays']) or '—'}")
        if report["useLines"]:
            print("  imports the new module takes:")
            for line in report["useLines"]:
                print(f"    {line}")
        else:
            print("  imports: none (the closure is self-contained or stdlib-only)")
        if report["collisions"]:
            print("  collisions in the merged program (#3831):")
            for c in report["collisions"]:
                pub = "pub " if c["public"] else ""
                print(f"    {c['name']} also declared as {pub}{c['kind']} in {c['file']}")
        else:
            print("  collisions: none")
    return 0
