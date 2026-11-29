"""A human-facing Language Server for revl (roadmap item 126, slice 1).

The MCP server (`revl.mcp`) is the agent-facing language server; this package
is its counterpart for a person in an editor: inline diagnostics, hover,
go-to-definition, quick fixes, the document outline, find-references,
completion and rename over the same compiler surfaces, spoken as LSP (`docs/lsp.md`).

Slice 1 is deliberately small: three capabilities, each reusing machinery
`revl` already runs (`compile_source` for diagnostics, `diagnostics.explain`
for hover text, the parser AST for symbols). Run it as `revl lsp`; the
absolute-interpreter fallback is `python -P -m revl.lsp` (the `-P` is the
PYTHONSAFEPATH safety bit, issue #317).
"""

from __future__ import annotations

from .analysis import (
    compute_code_actions,
    compute_completions,
    compute_definition,
    compute_diagnostics,
    compute_document_symbols,
    compute_hover,
    compute_prepare_rename,
    compute_references,
    compute_rename,
    RenameRefused,
)
from .document import Position
from .fixgen import Fix, Repair, fix_code, generate_fix, generate_repairs
from .server import LspServer, serve

__all__ = [
    "LspServer",
    "serve",
    "Position",
    "compute_diagnostics",
    "compute_hover",
    "compute_definition",
    "compute_code_actions",
    "compute_completions",
    "compute_document_symbols",
    "compute_references",
    "compute_prepare_rename",
    "compute_rename",
    "RenameRefused",
    "Fix",
    "Repair",
    "fix_code",
    "generate_fix",
    "generate_repairs",
]
