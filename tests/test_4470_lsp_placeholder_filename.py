"""P4-LSP-001 (#4470): the client-controlled URI reached the disk.

`_filename(uri)` stripped the `file://` prefix and the server passed the
result into every analysis entry point. The two that compile — `_publish`
(via `compute_diagnostics`) and `_code_action` (via `compute_code_actions`,
which re-runs `compute_diagnostics`) — handed the client-controlled path to
`compile_source`, whose export-rule path stats it
(`export_area.exported` -> `os.path.isfile`): a file-existence oracle for
any path the client names, observable through the diagnostics that come
back whenever the path lies under an export directory.

Both calls now compile under the placeholder filename default
(`"<lsp>.rvl"`), which no disk path ever stats. Nothing observable changes:
LSP diagnostic messages are built from `classify(error)`, which carries the
message without the file name, and the non-compiling entry points (hover,
definition, symbols, references, completion) keep the display name — they
never reach the disk with it (the parser and lexer perform no IO).
"""

import os

import pytest

from revl.compiler import compile_source
from revl.lsp.server import LspServer

CLEAN = "fn f(a: Str) -> Str { return a }\n"
REJECTED = 'fn f() -> Int { return "x" }\n'
PROBE_URI = "file:///nonexistent/probe.rvl"
PROBE_PATH = "/nonexistent/probe.rvl"


@pytest.fixture
def isfile_calls(monkeypatch):
    """Record every os.path.isfile argument while delegating to the real one."""
    calls: list = []
    real = os.path.isfile

    def recording(path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(os.path, "isfile", recording)
    return calls


def _open(server: LspServer, uri: str, text: str) -> None:
    server.handle({"jsonrpc": "2.0", "method": "textDocument/didOpen",
                   "params": {"textDocument": {"uri": uri, "text": text}}})


def test_a_direct_compile_still_stats_the_filename_it_is_given(isfile_calls):
    """Non-vacuousness control: the export-rule stat exists on the compile
    path and the recording catches it — what the server no longer does."""
    compile_source(CLEAN, PROBE_PATH)
    assert PROBE_PATH in isfile_calls


def test_did_open_never_stats_the_client_uri_path(isfile_calls):
    """The finding's oracle, didOpen half: on base the client path was
    stat'ed on every keystroke-driven publish."""
    server = LspServer()
    _open(server, PROBE_URI, CLEAN)
    assert PROBE_PATH not in isfile_calls
    assert not any("nonexistent" in str(call) for call in isfile_calls)


def test_code_action_never_stats_the_client_uri_path(isfile_calls):
    """The codeAction half: compute_code_actions re-runs compute_diagnostics,
    so it reached compile_source with the client path too."""
    server = LspServer()
    _open(server, PROBE_URI, CLEAN)
    isfile_calls.clear()
    server.handle({
        "jsonrpc": "2.0", "id": 7, "method": "textDocument/codeAction",
        "params": {"textDocument": {"uri": PROBE_URI},
                   "range": {"start": {"line": 0, "character": 0},
                             "end": {"line": 0, "character": 5}}},
    })
    assert PROBE_PATH not in isfile_calls
    assert not any("nonexistent" in str(call) for call in isfile_calls)


def test_diagnostics_are_still_published_for_a_rejected_document(isfile_calls):
    """Control: the publish itself is unchanged — same diagnostics, same
    shape, only the compile filename moved to the placeholder."""
    server = LspServer()
    out = server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": PROBE_URI, "text": REJECTED}},
    })
    notes = [m for m in out
             if m.get("method") == "textDocument/publishDiagnostics"]
    assert len(notes) == 1
    diagnostics = notes[0]["params"]["diagnostics"]
    assert diagnostics, "a rejected document must still squiggle"
    assert all("message" in d and "range" in d for d in diagnostics)


def test_clean_document_still_publishes_an_empty_diagnostic_list(isfile_calls):
    server = LspServer()
    out = server.handle({
        "jsonrpc": "2.0", "method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": PROBE_URI, "text": CLEAN}},
    })
    notes = [m for m in out
             if m.get("method") == "textDocument/publishDiagnostics"]
    assert notes[0]["params"]["diagnostics"] == []


def test_non_compiling_entry_points_still_answer(isfile_calls):
    """Control: hover, definition and documentSymbol keep the display name
    and their answers; they never compiled, so they are untouched."""
    server = LspServer()
    _open(server, PROBE_URI, CLEAN)
    symbols = server.handle({
        "jsonrpc": "2.0", "id": 3, "method": "textDocument/documentSymbol",
        "params": {"textDocument": {"uri": PROBE_URI}},
    })
    assert symbols[0]["result"], "the outline must still list declarations"
    hover = server.handle({
        "jsonrpc": "2.0", "id": 4, "method": "textDocument/hover",
        "params": {"textDocument": {"uri": PROBE_URI},
                   "position": {"line": 0, "character": 4}},
    })
    assert hover[0]["id"] == 4
