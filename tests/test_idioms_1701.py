"""The served idiom for each construct (issue #1701).

Exit tests from the issue:

1. every construct a fillSpec can name has an idiom entry;
2. every idiom entry compiles and admits;
3. a fillSpec carries the idiom for its hole.

The idioms are `.rvl` files under src/revl/idioms/, so the round trip below is
what keeps the table and the fillSpec from drifting apart: with an idiom's
internal `fill` marker replaced by a typed hole, the fillSpec of that hole
names that very construct and serves that very idiom.

The served name for that marker is `exampleExpression`, not `fill` (issue
#2115): it is the expression position inside the example, so it carries the
example component's own names and is refused if submitted as a fill. Section 6
pins the name on all three doors.
"""

from __future__ import annotations

import json
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_source, idioms  # noqa: E402
from revl.parser import parse_text  # noqa: E402
from revl.admit_profile import AdmissionProfile  # noqa: E402
from revl.mcp import fillspec  # noqa: E402
from revl.mcp.server import handle  # noqa: E402

ENTRIES = idioms.table()

#: Idioms an untrusted author cannot be admitted with, and the refusal each one
#: must be refused for. `secret NAME for CAP` is refused unless an
#: `extern emission[CAP]` body serves CAP (the key is injected into that body
#: and nowhere else), and an extern needs a host body. `retention NAME { ... }`
#: is authority (a deadline the author writes is a deadline it can extend), so
#: the admission profile refuses the declaration itself (G-RETAIN).
#: `secret-value` shows the declared `endorse[confidential]` downgrade, and an
#: untrusted author may not declassify. All three are for an
#: operator-trusted author; the admission test still pins that the refusal is
#: exactly that one and nothing else.
OPERATOR_ONLY_IDIOMS = {
    "secret": "forbids new `extern`/host-block",
    "retention": "forbids declaring a retention policy",
    "secret-value": "forbids declassification",
}


def test_the_operator_only_idioms_exist():
    assert set(OPERATOR_ONLY_IDIOMS) <= set(ENTRIES)


def _compile(source, name, profile=None):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return compile_source(source, f"{name}.rvl", profile=profile)


def _call(tool, arguments):
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]


# ---- 1. every construct has an idiom ----------------------------------------

def test_every_construct_a_fill_spec_names_has_an_idiom():
    assert set(fillspec.CONSTRUCTS) <= set(ENTRIES)
    for construct in fillspec.CONSTRUCTS:
        assert "type" in ENTRIES[construct], construct


def test_the_idiom_files_are_well_formed():
    files = sorted(p.stem for p in idioms.IDIOM_DIR.glob("*.rvl"))
    assert files == idioms.names()
    assert len(files) >= len(fillspec.CONSTRUCTS) + 4
    for entry in ENTRIES.values():
        assert 1 <= len(entry["rules"]) <= 2, entry["name"]
        assert entry["fill"] in entry["example"]


# ---- 2. every idiom compiles and admits ---------------------------------------

def _is_composition_idiom(name, profile=None):
    """Issue #3532: a composition-document idiom (`grant`) is refused BY NAME
    on the module path, which used to answer OK with zero components. It must
    still parse as a composition; its rows resolve against real files, which
    `test_the_grant_idiom_resolves_as_a_composition` writes."""
    example = ENTRIES[name]["example"]
    try:
        _compile(example, name, profile=profile)
    except RevlError as exc:
        if "not a module" not in exc.message:
            raise
        assert parse_text(example, f"{name}.rvl").compositions, name
        return True
    return False


@pytest.mark.parametrize("name", sorted(ENTRIES))
def test_every_idiom_compiles_with_no_hole(name):
    if _is_composition_idiom(name):
        return
    ir = _compile(ENTRIES[name]["example"], name)
    assert not ir.get("holes")


@pytest.mark.parametrize("name", sorted(ENTRIES))
def test_every_idiom_admits_for_an_untrusted_author(name):
    """The profile the MCP server compiles agent text under, granted exactly
    the services the idiom declares. The idioms in `OPERATOR_ONLY_IDIOMS` are
    checked to be refused for exactly the reason named there."""
    if _is_composition_idiom(name):
        return
    ir = _compile(ENTRIES[name]["example"], name)
    granted = set(ir.get("services") or {})
    profile = AdmissionProfile.untrusted_author(granted)
    if name in OPERATOR_ONLY_IDIOMS:
        with pytest.raises(Exception, match=OPERATOR_ONLY_IDIOMS[name]):
            _compile(ENTRIES[name]["example"], name, profile=profile)
        return
    _compile(ENTRIES[name]["example"], name, profile=profile)


# ---- 2b. the security declarations have an idiom (issue #2280) ------------------

SECURITY_IDIOMS = ("secret", "secret-value", "capability", "grant", "retention")


def test_every_security_declaration_form_has_an_idiom():
    """`revl idiom` was a picture of the language with no security form in it,
    so an agent hand-rolled what the language ships. Each declaration that
    carries security meaning has one."""
    assert set(SECURITY_IDIOMS) <= set(ENTRIES)


def test_the_secret_value_idiom_declassifies_only_through_a_declared_slot():
    """`Secret[T]` is the value-world form, not the bound `secret NAME for CAP`.
    The idiom must compile (the declared `endorse[confidential]` slot admits the
    downgrade), carry the confidential taint on its audit surface, and name the
    bound key as the thing it is not."""
    entry = ENTRIES["secret-value"]
    ir = _compile(entry["example"], "secret-value")
    comp = {c["name"]: c for c in ir["components"]}["Payer"]
    assert "confidential" in (comp.get("taint") or {}).get("declassify", [])
    assert "Secret[Str]" in entry["example"]
    assert "secret NAME for CAP" in entry["summary"]
    without_slot = entry["example"].replace("endorse[confidential] fn settle", "fn settle")
    with pytest.raises(RevlError) as excinfo:
        _compile(without_slot, "secret-value-no-slot")
    assert excinfo.value.code == "G9"
    assert "endorse[confidential]" in excinfo.value.message


def test_the_capability_idiom_declares_binds_and_scopes():
    example = ENTRIES["capability"]["example"]
    ir = _compile(example, "capability")
    assert "mail.send" in json.dumps(ir["capability_declarations"])
    assert "emission[mail.send(account=" in example


def test_the_grant_idiom_resolves_as_a_composition(tmp_path):
    """A `grant` only means something once the fold has run, so compiling the
    idiom is not enough: written into a real project it must widen exactly the
    row it names, and be the base composition's own statement."""
    sys.path.insert(0, str(ROOT / "tests"))
    import test_composition_confinement as conf
    from revl.composition import resolve_file
    conf._grant_project(tmp_path)
    doc = tmp_path / "base.rvl"
    doc.write_text(ENTRIES["grant"]["example"])
    table = resolve_file(str(doc), str(tmp_path))
    records = next(r for r in table.rows if r.label == "records")
    assert records.granted == ["approvals", "writer"]
    assert records.provenance[-1][2] == "grant"


# ---- 3. a fillSpec carries the idiom for its hole ------------------------------

@pytest.mark.parametrize("construct", fillspec.CONSTRUCTS)
def test_a_hole_at_the_construct_serves_its_idiom(construct):
    entry = ENTRIES[construct]
    ir = _compile(idioms.with_hole(entry), construct)
    obligations = fillspec.enrich(ir)
    assert len(obligations) == 1, obligations
    spec = obligations[0]["fillSpec"]
    assert spec["construct"] == construct
    assert spec["idiom"]["name"] == construct
    assert spec["idiom"]["example"] == entry["example"]
    assert spec["idiom"]["rules"] == entry["rules"]
    assert spec["expected"] == entry["type"]


def test_revl_check_delivers_the_idiom_with_each_hole():
    source = idioms.with_hole(ENTRIES["emission-method"])
    payload = _call("revl_check", {"source": source})["structuredContent"]
    assert [h["fillSpec"]["idiom"]["name"] for h in payload["holes"]] == ["emission-method"]


def test_an_emission_and_a_plain_method_get_different_idioms():
    source = (
        "service Db { emission fn put(k: Str, v: Str) -> Str\n"
        "  fn get(k: Str) -> Str }\n"
        "service Cache { emission[db] fn set(key: Str) -> Str\n"
        "  fn read(key: Str) -> Str }\n"
        "component C requires db: Db provides c: Cache {\n"
        "  let store = effect hole[Int] \"a\" undo hole[Unit] \"u\"\n"
        "  provide c {\n"
        "    fn set(key) = hole[Str] \"s\"\n"
        "    fn read(key) = hole[Str] \"r\"\n"
        "  }\n"
        "}\n")
    by_message = {o["message"]: o["fillSpec"]["construct"]
                  for o in fillspec.enrich(_compile(source, "mixed"))}
    assert by_message == {"a": "effect-acquire", "u": "effect-undo",
                          "s": "emission-method", "r": "provide-method"}


# ---- queryable by name ------------------------------------------------------

def test_the_mcp_tool_lists_and_serves_by_name():
    listed = _call("revl_idiom", {})["structuredContent"]
    assert [i["name"] for i in listed["idioms"]] == idioms.names()
    one = _call("revl_idiom", {"name": "spawn"})["structuredContent"]
    assert one["idiom"]["example"] == ENTRIES["spawn"]["example"]


def test_the_mcp_tool_refuses_an_unknown_name():
    result = _call("revl_idiom", {"name": "nope"})
    assert result["isError"] is True
    assert "no idiom named 'nope'" in result["structuredContent"]["diagnostics"][0]["message"]


def test_the_cli_prints_an_idiom():
    run = subprocess.run([sys.executable, "-m", "revl", "idiom", "effect-undo", "--json"],
                         capture_output=True, text=True, cwd=ROOT,
                         env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"})
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["exampleExpression"] == "store.drop()"
    missing = subprocess.run([sys.executable, "-m", "revl", "idiom", "nope"],
                             capture_output=True, text=True, cwd=ROOT,
                             env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"})
    assert missing.returncode == 2 and "no idiom named" in missing.stderr


# ---- 6. the served block is an example, not a fill (issue #2115) --------------

def test_the_served_expression_is_named_for_where_it_stands():
    """`served` never calls the marker a fill: the name says it is the
    expression position inside the example, and the internal marker is intact."""
    for entry in ENTRIES.values():
        block = idioms.served(entry)
        assert idioms.SERVED_EXPRESSION_KEY == "exampleExpression"
        assert block[idioms.SERVED_EXPRESSION_KEY] == entry["fill"]
        assert "fill" not in block, entry["name"]
        assert set(block) == {"name", "summary", "rules", "exampleExpression", "example"}


def test_every_door_serves_the_same_expression_name():
    """The three doors cannot disagree: fillSpec, `revl_idiom`, `revl idiom --json`."""
    hole = idioms.with_hole(ENTRIES["effect-undo"])
    payload = _call("revl_check", {"source": hole})["structuredContent"]
    idiom = payload["holes"][0]["fillSpec"]["idiom"]
    assert idiom["exampleExpression"] == ENTRIES["effect-undo"]["fill"]
    assert "fill" not in idiom

    served = _call("revl_idiom", {"name": "effect-undo"})["structuredContent"]["idiom"]
    assert served == idiom

    run = subprocess.run([sys.executable, "-m", "revl", "idiom", "effect-undo", "--json"],
                         capture_output=True, text=True, cwd=ROOT,
                         env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"})
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == idiom


def test_the_served_expression_is_not_a_submittable_fill():
    """The substance of #2115, measured on the scaffold the issue used.

    The served expression names the *example* component's binding (`store`,
    `db`, `key`), so it is refused as a fill; the author-facing fills are the
    hole's `fillable.producers[].write`, which for the `Str` hole names the
    component's own parameter `msg`.
    """
    scaffold = _call("revl_scaffold", {
        "service": "Audit", "component": "AuditLog", "provides": "audit",
        "methods": ["record(msg: Str) -> Str"], "resource": "Map[Str, Str]",
    })["structuredContent"]
    by_construct = {o["fillSpec"]["construct"]: o["fillSpec"]
                    for o in scaffold["obligations"]}
    assert set(by_construct) == {"effect-acquire", "effect-undo", "provide-method"}

    # every hole serves the expression under the honest name, never `fill`
    for spec in by_construct.values():
        assert "fill" not in spec["idiom"]
        assert spec["idiom"]["exampleExpression"] == ENTRIES[spec["construct"]]["fill"]

    # the example's names are the ones the issue measured, not the author's
    assert by_construct["effect-undo"]["idiom"]["exampleExpression"] == "store.drop()"
    assert by_construct["provide-method"]["idiom"]["exampleExpression"] == "db.get(key)"

    # the fills offered to the author carry no example binding
    writes = [p["write"] for p in
              by_construct["provide-method"]["fillable"]["producers"]]
    assert "msg" in writes
    assert not [w for w in writes if "db" in w or "key" in w], writes
