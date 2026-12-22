"""Issue #3432: every refusal of the untrusted-author profile carries a plain
sentence for the person who wrote the source.

The sentence rides beside `message`, `hint` and `code` as `plain`, in the
`--json-diagnostics` record and in the MCP answer's diagnostic and `refusal`.
It is written for someone who has never read the compiler's design, so it names
no code, no item number and none of the profile's own vocabulary.

The list of codes is read from the profile's own module: every `RevlError` it
raises, with the code that raise names. A new refusal there without a sentence
fails (1); a sentence that leaks an internal term fails (2).

Issue #3498 widens the same reader to every refusal an untrusted author can
meet outside the profile: `AUTHOR_FACING` lists the (module, function) pairs
that raise them, and their sentences live in `revl.plain.PLAIN`. Each raise
there passes a literal `code=` and `plain=_plain(<code>, <kind>, ...)`, and
the sentence table obeys the same term check (5). The code may be a new one:
a literal code with a row in the guarantee catalogue or in
`diagnostics.OTHER_CODES` is explained, not a reserved curriculum code
(#3498), so a new refusal writes its code as a literal here and
adds the row, rather than naming the code through a module constant.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from revl import (admit_profile, compiler, diagnostics, holes, lower,
                  model_route, realm_placeholders, taint)
from revl.admit_profile import AdmissionProfile
from revl.compiler import compile_files
from revl.diagnostics import report
from revl.errors import RevlError
from revl.mcp import server

_MODULE = Path(admit_profile.__file__)
# read, not imported by name, so the base tree fails test by test rather than
# collecting nothing
PLAIN: dict = getattr(admit_profile, "PLAIN", {})

try:  # issue #3498: absent on the base tree, so each test below fails alone
    from revl import plain as _plain_module
    SHARED: dict = _plain_module.PLAIN
except ImportError:
    _plain_module = None
    SHARED = {}

#: Issue #3498: the functions outside the profile that raise a refusal an
#: untrusted author can meet from source they wrote. Every `RevlError` raised
#: inside one of them must carry a literal code and a sentence from
#: `revl.plain.PLAIN`. A new author-facing refusal joins this list.
AUTHOR_FACING = [
    (realm_placeholders, "_bound"),          # an unbound realm placeholder
    (realm_placeholders, "_bind_route"),     # a route bound to one realm twice
    (holes, "refuse_admission"),             # a candidate with an open hole
    (compiler, "_confine_use"),              # a `use` reaching out of the tree
    (taint, "_refuse_retention_declaration"),  # a write past its deadline
    (taint, "_resolve_policy_label"),        # `Retained[T]` with no rule
    (taint, "_derivation_of"),               # a malformed `derives` clause
    (taint, "_on_sink"),                     # unchecked input reaches a sink
    (taint, "_endorse"),                     # a downgrade not declared
    (taint, "_refuse_secret"),               # a bound key leaves its code
    (taint, "_refuse_confidential"),         # a `Secret[T]` value is disclosed
    (taint, "_refuse_codec_secret"),         # `encode` of a secret (#3611)
    (taint, "_refuse_retention"),            # a kept value stored past its date
    (taint, "_check_model_ceiling"),         # private data to a far model
    (taint, "_check_model_reach"),           # a model the action does not list
    (server, "_refuse_provider_displacement"),  # a module key a provider holds
    (lower, "_codec_refusal"),               # `decode`/`encode` of a type JSON cannot hold
    (lower, "_refuse_codec_word"),           # `encode (x)`: the form read as a name
]

#: The one code the roster passes by name rather than as a literal: the model
#: placement guarantee, which `model_route` owns and several modules raise.
_CODE_CONSTANTS = {"_mr": model_route}

_SOURCE = (
    "service Compute { fn run(x: Str) -> Str }\n"
    "extern pure fn peek(x: Str) -> Str = @py { return x }\n"
    "component C provides compute: Compute {\n"
    "  provide compute { fn run(x) = peek(x) }\n"
    "}\n")


def _raise_sites() -> list[ast.Call]:
    tree = ast.parse(_MODULE.read_text(encoding="utf-8"))
    return [node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name) and node.func.id == "RevlError"]


def _function_raise_sites(module, function: str) -> list[ast.Call]:
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    bodies = [node for node in ast.walk(tree)
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and node.name == function]
    assert len(bodies) == 1, f"{module.__name__}.{function}: {len(bodies)} found"
    return [node for node in ast.walk(bodies[0])
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name) and node.func.id == "RevlError"]


def _author_facing_sites() -> list[tuple[str, ast.Call]]:
    return [(f"{module.__name__}.{function}", call)
            for module, function in AUTHOR_FACING
            for call in _function_raise_sites(module, function)]


def _keyword(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _profile_codes() -> set[str]:
    codes = set()
    for call in _raise_sites():
        code = _keyword(call, "code")
        assert isinstance(code, ast.Constant), (
            f"admit_profile.py:{call.lineno}: a refusal names no literal code")
        codes.add(code.value)
    return codes


# ------------------------------------------------------- (1) every code covered

def test_the_profile_raises_refusals_with_codes():
    # the census is not empty: the reader below sees the real raise sites
    assert len(_raise_sites()) >= 11
    assert {"G8", "G9", "G-RETAIN", "R2"} <= _profile_codes()


def test_every_code_the_profile_refuses_with_has_a_plain_sentence():
    missing = sorted(code for code in _profile_codes()
                     if not any(s.strip() for s in PLAIN.get(code, {}).values()))
    assert missing == []


def test_every_refusal_site_passes_its_plain_sentence():
    bare = [call.lineno for call in _raise_sites()
            if _keyword(call, "plain") is None]
    assert bare == [], f"admit_profile.py refusals with no plain=: lines {bare}"


def test_every_site_names_its_own_code_and_a_known_kind():
    """`plain=_plain(code, kind, name)` at each site names the same code as the
    refusal's `code=`, and a kind that code's sentences hold, so a typo fails
    here rather than as a KeyError when the refusal fires."""
    wrong = []
    for call in _raise_sites():
        code = _keyword(call, "code").value
        plain = _keyword(call, "plain")
        if not (isinstance(plain, ast.Call) and isinstance(plain.func, ast.Name)
                and plain.func.id == "_plain" and len(plain.args) == 3
                and all(isinstance(a, ast.Constant) for a in plain.args[:2])):
            wrong.append((call.lineno, "not _plain(<code>, <kind>, name)"))
            continue
        said, kind = plain.args[0].value, plain.args[1].value
        if said != code:
            wrong.append((call.lineno, f"code={code} but _plain names {said}"))
        elif kind not in PLAIN.get(code, {}):
            wrong.append((call.lineno, f"{code} has no sentence kind {kind!r}"))
    assert wrong == []


def test_every_plain_kind_belongs_to_a_code_the_profile_refuses_with():
    assert sorted(set(PLAIN) - _profile_codes()) == []


# --------------------------- (1b) every author-facing refusal outside it

def test_the_author_facing_roster_reads_real_raise_sites():
    # every listed function raises at least one refusal: a renamed function
    # fails above, an emptied one here
    for module, function in AUTHOR_FACING:
        assert _function_raise_sites(module, function), (module, function)
    assert len(_author_facing_sites()) >= 23


def _code_of(call: ast.Call) -> str | None:
    """The code a raise names: a literal, or `<module>.CODE` of a module in
    `_CODE_CONSTANTS` whose code is a guarantee (a guarantee is never hidden
    from the curriculum, which counts literal codes only). Else None. A
    literal is the shape to write: whether its code has a row is checked once,
    for the table, below."""
    code = _keyword(call, "code")
    if isinstance(code, ast.Constant) and isinstance(code.value, str):
        return code.value
    if (isinstance(code, ast.Attribute) and code.attr == "CODE"
            and isinstance(code.value, ast.Name)
            and code.value.id in _CODE_CONSTANTS):
        named = _CODE_CONSTANTS[code.value.id].CODE
        return named if named in diagnostics.GUARANTEES else None
    return None


def test_every_author_facing_refusal_names_a_literal_code():
    bare = [(where, call.lineno) for where, call in _author_facing_sites()
            if _code_of(call) is None]
    assert bare == [], f"refusals with no literal code=: {bare}"


def test_every_author_facing_refusal_passes_its_plain_sentence():
    bare = [(where, call.lineno) for where, call in _author_facing_sites()
            if _keyword(call, "plain") is None]
    assert bare == [], f"refusals with no plain=: {bare}"


def test_every_author_facing_site_names_its_own_code_and_a_known_kind():
    wrong = []
    for where, call in _author_facing_sites():
        code = _code_of(call)
        plain = _keyword(call, "plain")
        if not (code is not None and isinstance(plain, ast.Call)
                and isinstance(plain.func, ast.Name)
                and plain.func.id == "_plain" and len(plain.args) == 3
                and all(isinstance(a, ast.Constant) or isinstance(a, ast.IfExp)
                        for a in plain.args[:2])):
            wrong.append((where, call.lineno, "not _plain(<code>, <kind>, name)"))
            continue
        said = plain.args[0].value
        kind = plain.args[1]
        kinds = ([kind.value] if isinstance(kind, ast.Constant)
                 else [kind.body.value, kind.orelse.value])
        if said != code:
            wrong.append((where, call.lineno,
                          f"code={code} but _plain names {said}"))
        for k in kinds:
            if k not in SHARED.get(code, {}):
                wrong.append((where, call.lineno,
                              f"{code} has no sentence kind {k!r}"))
    assert wrong == []


def _used_kinds() -> set[tuple[str, str]]:
    used = set()
    for _where, call in _author_facing_sites():
        plain = _keyword(call, "plain")
        if isinstance(plain, ast.Call) and len(plain.args) >= 2:
            code, kind = plain.args[0], plain.args[1]
            kinds = ([kind] if isinstance(kind, ast.Constant)
                     else [kind.body, kind.orelse]
                     if isinstance(kind, ast.IfExp) else [])
            used |= {(code.value, k.value) for k in kinds}
    return used


def test_every_shared_sentence_is_one_a_refusal_gives():
    """A row nothing raises with is dead text. The one row a non-`RevlError`
    gives (the per-turn verdict that would replace a running component) is
    named here rather than read."""
    rows = {(code, kind) for code, kinds in SHARED.items() for kind in kinds}
    assert rows, "revl.plain.PLAIN is missing or empty"
    assert sorted(rows - _used_kinds() - {("G2", "replace")}) == []


def test_every_shared_code_is_one_revl_explain_answers_for():
    """A product that shows the sentence can also offer the explanation. A
    code the table holds is a guarantee or has an `OTHER_CODES` row; a new
    code adds its row in the same change (#3498)."""
    assert SHARED, "revl.plain.PLAIN is missing or empty"
    unanswered = sorted(code for code in SHARED
                        if not diagnostics.explain(code)["ok"])
    assert unanswered == [], (
        f"`revl explain` has no answer for {unanswered}: give each code a row "
        "in diagnostics.OTHER_CODES or use an existing guarantee")


# ------------------------------------------------------ (2) no internal terms

# codes are matched case-sensitively (`G8`, `G-RETAIN`, `R2`), the words in
# any case
_FORBIDDEN = re.compile(
    r"\bG[0-9]+\b|\bG-[A-Z]+\b|\bR[0-9]+\b|\bT[0-9]+\b"
    r"|(?i:item\s*#?\s*[0-9]+|#[0-9]+|profile|admission|host-block|extern)")


def _sentences():
    return [(table, code, kind, text)
            for table, rows in (("profile", PLAIN), ("shared", SHARED))
            for code, kinds in rows.items() for kind, text in kinds.items()]


def _filled(text: str) -> str:
    """The sentence with every field it names filled in, `{name}` as `peek`."""
    import string
    fields = {f for _lit, f, _spec, _conv in string.Formatter().parse(text) if f}
    return text.format(**{f: "peek" if f == "name" else "x1" for f in fields})


@pytest.mark.parametrize("table,code,kind,text", _sentences(),
                         ids=[f"{t}-{c}-{k}" for t, c, k, _x in _sentences()])
def test_a_plain_sentence_names_no_internal_term(table, code, kind, text):
    rendered = _filled(text)
    assert _FORBIDDEN.search(rendered) is None, (code, kind, rendered)
    assert code not in rendered
    assert "{name}" in text, "the sentence names the author's own identifier"
    # one sentence, two at most
    assert len(re.findall(r"[.!?](?:\s|$)", rendered)) <= 2, rendered


def test_the_shared_table_is_checked_too():
    assert any(table == "shared" for table, *_rest in _sentences())


def test_the_term_check_catches_what_it_is_for():
    # a control: the reader above is aimed, not silent
    for leaked in ("see G8", "item 24 says", "the untrusted-author profile",
                   "admission refused", "a host-block body", "declare an extern",
                   "code G-RETAIN", "R2 allowlist"):
        assert _FORBIDDEN.search(leaked), leaked


# --------------------------------------- (3) the field rides both surfaces

def _plain_of(record: dict) -> str:
    assert record["code"] == "G8"
    plain = record.get("plain")
    assert isinstance(plain, str) and plain, record
    return plain


def test_the_extern_refusal_carries_plain_in_json_diagnostics(tmp_path):
    path = tmp_path / "rule.rvl"
    path.write_text(_SOURCE, encoding="utf-8")
    with pytest.raises(RevlError) as refused:
        compile_files([str(path)], profile=AdmissionProfile.untrusted_author(()))
    record = report(refused.value)["diagnostics"][0]
    plain = _plain_of(record)
    assert "`peek`" in plain
    assert _FORBIDDEN.search(plain) is None
    # the full message, hint and code are kept for whoever wants them
    assert "untrusted-author profile forbids new `extern`" in record["message"]
    assert "G8" in record["hint"]


@pytest.fixture
def _untrusted_server(tmp_path, monkeypatch):
    from revl.mcp.session import Session

    before = server.AUTHORING
    monkeypatch.setattr(server, "SESSION", Session())
    server.set_authoring_trust(host_code=False, granted=None, providers=None,
                               roots=(str(tmp_path),))
    yield
    server.AUTHORING = before


def test_the_extern_refusal_carries_plain_in_the_mcp_answer(_untrusted_server):
    response = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "revl_check", "arguments": {"source": _SOURCE}}})
    payload = json.loads(response["result"]["content"][0]["text"])
    assert payload["ok"] is False
    plain = _plain_of(payload["diagnostics"][0])
    assert "`peek`" in plain
    assert payload["refusal"]["plain"] == plain
    assert payload["refusal"]["message"] == payload["diagnostics"][0]["message"]


# --------------------------- (4) sentences true in every case they cover

def _key_precise_refusal(granted_requires, *components) -> RevlError:
    profile = AdmissionProfile.untrusted_author({"Db"}, requires=granted_requires)
    with pytest.raises(RevlError) as refused:
        admit_profile.check_allowlist(
            {"filename": "c.rvl", "components": list(components)}, profile)
    return refused.value


@pytest.mark.parametrize("granted_requires", [
    {("C", "db1")},      # the same component holds it under another key
    {("Elsewhere", "x")},  # the holder is not in this change
    set(),               # nothing holds it
], ids=["same-component-other-key", "holder-outside", "no-holder"])
def test_the_key_precise_sentence_is_true_whoever_holds_the_grant(
        granted_requires):
    error = _key_precise_refusal(
        granted_requires,
        {"name": "C", "requires": {"db1": "Db", "db2": "Db"}}
        if granted_requires == {("C", "db1")}
        else {"name": "C", "requires": {"db2": "Db"}})
    assert error.code == "R2"
    assert "no grant names `C.db2`" in error.message
    assert error.plain == PLAIN["R2"]["ungranted_key"].format(name="Db")
    # it claims nothing about who holds the grant
    assert "another part" not in error.plain


def test_a_rollback_rewrap_keeps_the_sentence():
    """The rollback path turns the realm-removal refusal into a session error;
    the author's sentence rides through to the answer's diagnostic."""
    from revl.compiler import compile_source
    from revl.mcp.session import Session, SessionError

    placed = ("service Kv { fn get(k: Str) -> Str }\n"
              "component Vault provides kv: Kv {\n"
              '  isolate kv in realm("tenant_a")\n'
              "  provide kv { fn get(k) = k }\n"
              "}\n")
    shared = placed.replace('  isolate kv in realm("tenant_a")\n', "")
    session = Session()
    session.ir = compile_source(placed, "vault.rvl")
    target = compile_source(shared, "vault.rvl")
    with pytest.raises(SessionError) as refused:
        session._refuse_realm_removal(target, AdmissionProfile.untrusted_author(()))
    assert refused.value.code == "G9"
    assert refused.value.plain and "`Vault`" in refused.value.plain
    payload = server._session_error(refused.value)
    assert payload["diagnostics"][0]["plain"] == refused.value.plain
