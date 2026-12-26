"""Composition rows: the row table (roadmap item 426, slice S1).

The design is `docs/design/426-composition-layers.md`; the exit tests it names
are in §12 and the slice split is §11. S1 is "the row table, buildable first,
depends on nothing": the composition document, label declaration with origin
scoping, the claim assertion checked against the component header, header-only
resolution, and the row table in the IR and the manifest.

Item 424's residual R2 (the `granted` clause, `docs/design/424-dsh-language-gaps.md`
§1.2 and slice A1) folds in here, which is where 424 itself files it.

Which of 426 §12's exit tests this file covers, and which it cannot yet:

  1  label survives a surface addition   COVERED (the layer half needs S2)
  2  label survives a rename             COVERED (empty wiring diff)
  3  a removed provision is a refusal    COVERED
  4  two origins, one bare label         COVERED
  5  an address resolving to nothing     COVERED for a row's own `from` and
                                         `component` addresses; the layer's
                                         `key(...)` address needs S2
  9  `configure` is typed                COVERED for the BASE composition's
                                         `config` clause; the layer operation
                                         needs S2
 12  header-only checking                COVERED
 18  resolution is reproducible          COVERED (no absolute path in the IR)

  6, 7, 8, 10, 11    need S2/S3 (layers, the fold, incremental admission)
 13, 14, 15, 16, 17  need S4/S5/S6 (confinement, the panel, distribution)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import os
import pathlib

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.composition import (  # noqa: E402
    compile_composition, origin_of, resolve_file)
from revl.errors import RevlError  # noqa: E402
from revl.parser import Parser  # noqa: E402

SERVICES = """
service Database {
  fn query(sql: Str) -> List[Row]
  emission fn execute(sql: Str) -> Int
}

service Cache {
  fn get(key: Str) -> Opt[Str]
  emission fn put(key: Str, value: Str)
}

service Metrics {
  fn tick() -> Int
}
"""

DB = """
use "services.rvl" { }

component PgDatabase provides db: Database {
  config { url: Str, pool_size: Int = 10 }
  let pool = effect Pool.open(config.url, config.pool_size) undo pool.close()
  provide db {
    fn query(sql)   = pool.query(sql)
    fn execute(sql) = pool.execute(sql)
  }
}
"""

CACHE = """
use "services.rvl" { }

component UserCache requires db: Database provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn get(key) = store.get(key)
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
      emit db.execute(`INSERT INTO cache_log VALUES (${key})`)
    }
  }
}
"""


def _project(tmp_path: Path, composition: str, **extra: str) -> Path:
    """A minimal project: the three sources plus a composition document."""
    (tmp_path / "services.rvl").write_text(SERVICES)
    (tmp_path / "db.rvl").write_text(DB)
    (tmp_path / "cache.rvl").write_text(CACHE)
    for name, text in extra.items():
        (tmp_path / f"{name}.rvl").write_text(text)
    doc = tmp_path / "base.rvl"
    doc.write_text(composition)
    return doc


BASE = """
composition Demo {
  use "services.rvl"
  row @db from "db.rvl" provides db
    config { url: "postgres://primary:5432/app", pool_size: 8 }
  row @cache from "cache.rvl" provides cache
}
"""


# ------------------------------------------------------- the row table itself

def test_the_row_table_resolves_header_only(tmp_path):
    """426 exit test 12: every row id resolves and the whole wiring renders
    with no component body lowered."""
    doc = _project(tmp_path, BASE)
    table = resolve_file(str(doc), str(tmp_path))

    assert [row.label for row in table.rows] == ["db", "cache"]
    assert [row.qualified for row in table.rows] == [".::@db", ".::@cache"]
    # `component` is resolved from the header, and it is PROVENANCE (§1.5)
    assert [row.component for row in table.rows] == ["PgDatabase", "UserCache"]
    assert table.rows[1].requires == ["db"]
    # the file list `compile_files` takes, composition-declared rather than
    # hand-listed: this is what §6 point 3's bootstrap shrink buys
    assert table.paths() == ["services.rvl", "db.rvl", "cache.rvl"]


def test_the_row_table_reaches_the_ir_and_the_manifest(tmp_path):
    """S1's deliverable: the base row table emitted into the IR and into the
    manifest, so the composition is an object the gate's output names."""
    doc = _project(tmp_path, BASE)
    document = compile_composition(str(doc), str(tmp_path))

    assert document["manifest"]["loadOrder"] == ["PgDatabase", "UserCache"]
    assert document["rows"] == document["manifest"]["rows"]
    rows = {row["label"]: row for row in document["rows"]["rows"]}
    assert rows["db"]["claims"] == [{"key": "db"}]
    assert rows["db"]["config"] == {"url": "postgres://primary:5432/app",
                                    "pool_size": 8}
    assert rows["cache"]["requires"] == ["db"]


def test_the_row_table_carries_no_absolute_path(tmp_path):
    """426 exit test 18: resolution is reproducible. Every path in the table is
    recorded relative to the project root, so two machines with the same
    composition produce a byte-identical row table."""
    doc = _project(tmp_path, BASE)
    rendered = json.dumps(resolve_file(str(doc), str(tmp_path)).to_ir())
    assert str(tmp_path) not in rendered


# ------------------------------------------------------------------ identity

def test_label_survives_a_component_rename(tmp_path):
    """426 exit test 2. Renaming a component upstream, with no other change,
    leaves the WIRING projection untouched — `component` is provenance, never
    identity (§1.4, §1.5)."""
    doc = _project(tmp_path, BASE)
    before = resolve_file(str(doc), str(tmp_path))

    (tmp_path / "db.rvl").write_text(DB.replace("PgDatabase", "PostgresDatabase"))
    after = resolve_file(str(doc), str(tmp_path))

    assert after.wiring() == before.wiring(), "a rename is a non-event"
    assert after.rows[0].label == "db"
    assert after.rows[0].component == "PostgresDatabase"


def test_label_survives_an_upstream_surface_addition(tmp_path):
    """426 exit test 1. Upstream adds a provision to a pinned component: the row
    keeps its label, every address still resolves, and the addition is LOUD (it
    shows up as an unasserted claim) rather than silent."""
    doc = _project(tmp_path, BASE)
    grown = DB.replace(
        "provides db: Database {",
        "provides db: Database, metrics: Metrics {").replace(
        "  provide db {",
        "  provide metrics { fn tick() = 1 }\n  provide db {")
    (tmp_path / "db.rvl").write_text(grown)

    table = resolve_file(str(doc), str(tmp_path))
    row = table.rows[0]
    assert row.label == "db", "the label survives; a claim-set id would not"
    assert row.claims == [("db", None)]
    assert row.extra_claims == [("metrics", None)]
    assert 'key("metrics")' in table.wiring()[".::@db"]["claims"]


def test_a_removed_provision_is_a_refusal(tmp_path):
    """426 exit test 3, and §1.4's other direction: the assertion the document
    made no longer holds, so resolution refuses naming the row, the lost key and
    the source that dropped it."""
    doc = _project(tmp_path, BASE)
    (tmp_path / "db.rvl").write_text(DB.replace("provides db: Database",
                                                "provides store: Database"))
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    message = str(excinfo.value)
    assert "@db" in message and "provides db" in message
    assert "PgDatabase" in message and "db.rvl" in message


def test_two_labels_in_one_origin_are_refused_at_parse(tmp_path):
    """426 exit test 4, first half — the same shape as a duplicate component
    name, and it fires in the PARSER, before anything is resolved."""
    with pytest.raises(RevlError) as excinfo:
        Parser("""
composition Demo {
  row @db from "db.rvl" provides db
  row @db from "cache.rvl" provides cache
}
""", "base.rvl").parse()
    assert "duplicate row label `@db`" in str(excinfo.value)


def test_two_origins_may_declare_the_same_bare_label(tmp_path):
    """426 exit test 4, second half. `.::@db` and `acme_pg::@db` are two
    different qualified labels, so there is nothing to arbitrate and no
    squatting policy to write (§1.2)."""
    doc = _project(tmp_path, BASE)
    vendored = tmp_path / "trucs" / "acme_pg"
    vendored.mkdir(parents=True)
    (vendored / "services.rvl").write_text(SERVICES)
    (vendored / "component.rvl").write_text(DB)
    (vendored / "composition.rvl").write_text("""
composition AcmeDemo {
  row @db from "component.rvl" provides db config { url: "x" }
}
""")

    ours = resolve_file(str(doc), str(tmp_path))
    theirs = resolve_file(str(vendored / "composition.rvl"), str(tmp_path))
    assert ours.rows[0].qualified == ".::@db"
    assert theirs.rows[0].qualified == "acme_pg::@db"
    assert ours.rows[0].label == theirs.rows[0].label == "db"


def test_origin_comes_from_the_vendor_directory(tmp_path):
    """§1.2: the origin namespace is the `[trucs]` table, which is also the
    vendor directory name. Trust class is a DISTRIBUTION fact (§4.1), so it is
    read off where the document lives, never written by the document."""
    assert origin_of(str(tmp_path / "src" / "base.rvl"), str(tmp_path)) == "."
    assert origin_of(str(tmp_path / "trucs" / "acme_pg" / "layer.rvl"),
                     str(tmp_path)) == "acme_pg"


# ---------------------------------------------------------------- addressing

def test_a_row_pointing_at_nothing_is_a_refusal(tmp_path):
    """426 §2.4: an address that resolves to nothing is a REFUSAL, never a
    no-op. This is the sharpest single difference from DSH, where a patch whose
    target vanished does nothing and the operator learns at runtime."""
    doc = _project(tmp_path, """
composition Demo {
  row @db from "gone.rvl" provides db
}
""")
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    assert "@db" in str(excinfo.value) and "gone.rvl" in str(excinfo.value)


def test_an_unknown_component_name_is_a_refusal_listing_what_is_there(tmp_path):
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db component Postgres config { url: "x" }
}
""")
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    assert "`Postgres`" in str(excinfo.value)
    assert "`PgDatabase`" in str(excinfo.value)


def test_an_ambiguous_source_asks_for_the_component_clause(tmp_path):
    doc = _project(tmp_path, """
composition Demo {
  row @db from "both.rvl" provides db config { url: "x" }
}
""", both=DB + CACHE)
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    assert "2 components" in str(excinfo.value)
    assert "component <Name>" in str(excinfo.value)


def test_two_rows_claiming_one_key_are_refused_naming_both_rows(tmp_path):
    """G2 (provision disjointness) seen at the ROW level. The refusal names the
    rows, which is what an operator can act on after layering (§3.4); `_link`
    still runs G2 unchanged over the compiled result, so this only buys a better
    message and cannot admit anything the linker would refuse."""
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db config { url: "x" }
  row @db2 from "other.rvl" provides db config { url: "y" }
}
""", other=DB.replace("PgDatabase", "OtherDatabase"))
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    message = str(excinfo.value)
    assert '.::@db' in message and '.::@db2' in message
    assert 'key("db")' in message


def test_two_rows_in_different_realms_do_not_collide(tmp_path):
    """The sanctioned multi-provider shape: the claim set G2 keys on is
    `(key, realm)`, so two rows claiming `kv` in two realms resolve. The realm
    is read from `isolate` in the parse tree, with no body lowered."""
    realmed = """
service Kv { fn get(k: Str) -> Opt[Str] }

component TenantA provides kv: Kv {
  isolate kv in realm("tenant_a")
  let store = effect Map.new() undo store.drop()
  provide kv { fn get(k) = store.get(k) }
}

component TenantB provides kv: Kv {
  isolate kv in realm("tenant_b")
  let store = effect Map.new() undo store.drop()
  provide kv { fn get(k) = store.get(k) }
}
"""
    doc = _project(tmp_path, """
composition Tenants {
  row @a from "tenants.rvl" provides kv component TenantA
  row @b from "tenants.rvl" provides kv component TenantB
}
""", tenants=realmed)
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].claims == [("kv", "tenant_a")]
    assert table.rows[1].claims == [("kv", "tenant_b")]
    assert table.wiring()[".::@a"]["claims"] == ['key("kv", realm: "tenant_a")']


# -------------------------------------------------------------------- config

def test_a_wrongly_typed_config_value_does_not_admit(tmp_path):
    """426 exit test 9 / §3.2, at the base composition. In DSH the equivalent
    typo reaches runtime; here it is a refusal naming the field and the declared
    type, before any body is lowered."""
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db config { url: 7 }
}
""")
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    message = str(excinfo.value)
    assert "`url`" in message and "`Str`" in message and "`Int`" in message


def test_an_unknown_config_field_is_a_refusal_listing_the_real_ones(tmp_path):
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db config { url: "x", timeout: 5 }
}
""")
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    assert "`timeout` is not a config field" in str(excinfo.value)
    assert "`url`, `pool_size`" in str(excinfo.value)


def test_missing_required_config_is_a_refusal(tmp_path):
    """A config field with no default must be supplied by the composition — the
    same rule `load C with { ... }` already enforces (lower.py:4197)."""
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db
}
""")
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    assert "missing required config `url`" in str(excinfo.value)


# ------------------------------------------------- item 424 R2: `granted`

def test_granted_defaults_to_empty_and_an_ungranted_require_is_refused(tmp_path):
    """424 R2 / slice A1, completing 426 §9.3 Part 2. `granted` is what
    `AdmissionProfile.untrusted_author(granted)` takes, and something has to
    produce it. It defaults to EMPTY, never to "whatever the row requires", so a
    row cannot grant itself authority by needing it."""
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db config { url: "x" }
  row @cache from "cache.rvl" provides cache granted { }
}
""")
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    message = str(excinfo.value)
    assert "@cache" in message and "requires `db`" in message
    assert "granted" in message


def test_a_granted_row_whose_requires_are_listed_admits(tmp_path):
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db config { url: "x" }
  row @cache from "cache.rvl" provides cache granted { db }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[1].granted == ["db"]
    assert table.rows[1].to_ir()["granted"] == ["db"]


def test_an_empty_granted_on_a_row_that_requires_nothing_admits(tmp_path):
    """424 §1.3 slice A1's exit test, third clause."""
    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db config { url: "x" } granted { }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].granted == []


def test_a_row_without_a_granted_clause_is_unconfined(tmp_path):
    """The clause is absent, not empty: wiring the untrusted-author profile per
    row is 426 S4 and waits on 425 F1's decision, so an unwritten clause must
    not silently confine a first-party row."""
    doc = _project(tmp_path, BASE)
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[1].granted is None
    assert "granted" not in table.rows[1].to_ir()


# ------------------------------------------------------------------- grammar

def test_a_row_must_assert_what_it_claims(tmp_path):
    """§1.3: the assertion is what makes the document unable to lie about the
    wiring, so it is required. A sink row writes `provides nothing`, which is
    the ordinary case under a label scheme, not a special one."""
    with pytest.raises(RevlError) as excinfo:
        Parser('composition Demo {\n  row @db from "db.rvl"\n}\n', "base.rvl").parse()
    assert "expected `provides`" in str(excinfo.value)

    program = Parser(
        'composition Demo {\n  row @routes from "r.rvl" provides nothing\n}\n',
        "base.rvl").parse()
    assert program.compositions[0].rows[0].claims == []


def test_a_layer_clause_is_not_grammar_yet(tmp_path):
    """`variant` is still S-future surface. Until it is built, writing one is a
    parse error rather than a silently ignored clause — the fail-closed
    direction. `open` and `reach` are 426 S5 and `place` is 424 R3, both of
    which now DO parse (see below)."""
    with pytest.raises(RevlError):
        Parser('composition Demo {\n  row @db from "db.rvl" provides db '
               'variant "voice" { }\n}\n', "base.rvl").parse()


def test_place_is_a_base_composition_statement(tmp_path):
    """424 R3, 426 §6 point 4: `place @row on process "p" [backend b]` records a
    placement fact on the row it addresses. It is a STATEMENT about an existing
    row (it names one, never declares one), so it sits beside the rows rather
    than hanging off one, and a row nobody places is byte-identical."""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @db from "db.rvl" provides db
    config { url: "postgres://primary:5432/app", pool_size: 8 }
  row @cache from "cache.rvl" provides cache
  place @db on process "provider" backend rust
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    by_label = {row.label: row for row in table.rows}
    assert by_label["db"].place == {"process": "provider", "backend": "rust"}
    # a row nobody placed carries no placement fact and no `place` IR key
    assert by_label["cache"].place is None
    assert "place" not in by_label["cache"].to_ir()
    # base placement is level 0, so it adds no provenance a reader would see
    assert by_label["db"].to_ir()["place"] == {"process": "provider",
                                               "backend": "rust"}


def test_place_backend_is_optional(tmp_path):
    """The backend defaults to the composition's own, so a process-only
    placement stays a one-key fact."""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @db from "db.rvl" provides db
    config { url: "x" }
  place @db on process "provider"
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].place == {"process": "provider"}


def test_place_addressing_nothing_refuses(tmp_path):
    """426 §2.4: an address that resolves to nothing is a REFUSAL, never a
    no-op. A `place` naming a row that is not there is caught at resolution."""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @db from "db.rvl" provides db
    config { url: "x" }
  place @nope on process "provider"
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "@nope" in str(caught.value)
    assert "no row" in str(caught.value)


def test_place_names_an_unknown_backend_refuses(tmp_path):
    """Placement is structure and fails closed: an unknown backend is a refusal
    naming the value, never a silent default (424 R3)."""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @db from "db.rvl" provides db
    config { url: "x" }
  place @db on process "provider" backend fortran
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "fortran" in str(caught.value)


def test_open_and_reach_are_grammar(tmp_path):
    """426 S5, §8.6/§8.3: `open { field, ... }` and `reach { field: host(...) }`
    parse onto the row. They are checked against the component's declared config
    at RESOLUTION (a field the component does not declare is a refusal there),
    not at parse."""
    prog = Parser(
        'composition Demo {\n'
        '  row @db from "db.rvl" provides db\n'
        '    config { url: "x" }\n'
        '    open   { url, pool }\n'
        '    reach  { url: host("primary.internal:5432") }\n'
        '}\n', "base.rvl").parse()
    row = prog.compositions[0].rows[0]
    assert row.open == [("url", 4), ("pool", 4)]
    assert row.reach == [("url", "primary.internal:5432", 5)]


def test_composition_is_a_contextual_keyword():
    """`composition` heads a declaration only in the shape `composition NAME {`,
    so a program that already uses it as an ordinary name still compiles and the
    self-hosted lexer's KEYWORDS table needs no sync."""
    program = Parser("fn composition(x: Int) -> Int { return x }\n",
                     "m.rvl").parse()
    assert [fn.name for fn in program.fn_decls] == ["composition"]
    assert program.compositions == []


def test_one_composition_per_document(tmp_path):
    """The document IS the composition's origin scope (§1.2)."""
    doc = _project(tmp_path, "composition A { }\ncomposition B { }\n")
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    assert "2 compositions" in str(excinfo.value)


# ----------------------------------------------------------------------- CLI

def test_cli_renders_the_row_table_header_only(tmp_path, capsys):
    from revl.__main__ import main

    doc = _project(tmp_path, BASE)
    assert main(["composition", str(doc), "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "COMPOSITION  Demo" in out
    assert ".::@db" in out and "PgDatabase" in out
    assert "header-only: no component body was lowered" in out


def test_cli_admit_compiles_the_rows(tmp_path, capsys):
    from revl.__main__ import main

    doc = _project(tmp_path, BASE)
    assert main(["composition", str(doc), "--root", str(tmp_path),
                 "--admit", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["composition"] == "Demo"
    assert out["loadOrder"] == ["PgDatabase", "UserCache"]


def test_cli_reports_a_refusal_without_a_traceback(tmp_path, capsys):
    from revl.__main__ import main

    doc = _project(tmp_path, """
composition Demo {
  row @db from "db.rvl" provides db config { url: 7 }
}
""")
    assert main(["composition", str(doc), "--root", str(tmp_path)]) == 1
    assert "error:" in capsys.readouterr().err


def test_the_formatter_keeps_a_row_label_tight(tmp_path):
    """`revl fmt` is token-based, and a bare `@` piece exists only as a row
    label's sigil (a host body is scanned as one verbatim span). It must not
    become `@ db`: that still lexes, so the formatter's IR gate would not catch
    it, and the row table must survive a format unchanged."""
    from revl.formatter import format_source

    doc = _project(tmp_path, BASE)
    before = resolve_file(str(doc), str(tmp_path)).to_ir()

    formatted = format_source(doc.read_text(encoding="utf-8"), str(doc))
    assert "@db" in formatted and "@ db" not in formatted
    doc.write_text(formatted)
    assert resolve_file(str(doc), str(tmp_path)).to_ir() == before
    assert format_source(formatted, str(doc)) == formatted, "idempotent"


# ------------------------------------------- a row `from` names a shipped stdlib

STDLIB_SOCKET = """
composition Web {
  row @wire from "stdlib/socket.rvl" provides wire
    config { address: "127.0.0.1", port: 8080, origins: ["http://localhost"] }
}
"""


def test_row_from_stdlib_resolves_against_the_shipped_stdlib(tmp_path):
    """Issue #3483: `row ... from "stdlib/socket.rvl"` resolves the way
    `use "stdlib/..."` does, against the stdlib the compiler ships."""
    doc = tmp_path / "web.rvl"
    doc.write_text(STDLIB_SOCKET)
    table = resolve_file(str(doc), str(tmp_path))
    (row,) = table.rows
    assert row.component == "SocketWire"
    assert row.config["port"] == 8080
    # the recorded source is the path as written behind a marker, never a
    # machine path
    assert row.source == "stdlib:stdlib/socket.rvl"
    assert not os.path.isabs(row.source)


def test_row_from_stdlib_composition_compiles(tmp_path):
    doc = tmp_path / "web.rvl"
    doc.write_text(STDLIB_SOCKET)
    document = compile_composition(str(doc), str(tmp_path))
    assert [c["name"] for c in document["components"]] == ["SocketWire"]
    assert document["rows"]["rows"][0]["component"] == "SocketWire"


def test_row_from_a_missing_stdlib_path_keeps_the_old_refusal(tmp_path):
    doc = tmp_path / "web.rvl"
    doc.write_text(STDLIB_SOCKET.replace("socket.rvl", "nope.rvl"))
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "row `@wire` reads `stdlib/nope.rvl`, which does not exist" \
        in str(caught.value)


def test_row_from_a_local_file_named_like_a_stdlib_path_wins(tmp_path):
    """Same precedence as `use`: the importer-relative file wins over the
    shipped stdlib."""
    (tmp_path / "stdlib").mkdir()
    (tmp_path / "stdlib" / "socket.rvl").write_text(DB)
    (tmp_path / "services.rvl").write_text(SERVICES)
    doc = tmp_path / "web.rvl"
    doc.write_text("""
composition Web {
  use "services.rvl"
  row @db from "stdlib/socket.rvl" provides db
    config { url: "x" }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].component == "PgDatabase"


def test_row_from_stdlib_in_a_subdirectory_ignores_a_project_stdlib_file(tmp_path):
    """The header is checked against, and the compile reads, ONE file: the
    shipped stdlib. A `<root>/stdlib/socket.rvl` the composition's own
    directory does not see must not stand in for it at compile time."""
    (tmp_path / "services.rvl").write_text(SERVICES)
    (tmp_path / "stdlib").mkdir()
    (tmp_path / "stdlib" / "socket.rvl").write_text(DB)  # PgDatabase, a decoy
    sub = tmp_path / "app"
    sub.mkdir()
    doc = sub / "web.rvl"
    doc.write_text(STDLIB_SOCKET)
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].component == "SocketWire"
    document = compile_composition(str(doc), str(tmp_path))
    assert [c["name"] for c in document["components"]] == ["SocketWire"]


@pytest.mark.parametrize("spelling", ["stdlib/../db.rvl", "stdlib/./socket.rvl",
                                      "stdlib//socket.rvl"])
def test_row_from_a_non_canonical_stdlib_spelling_is_refused(
        tmp_path, monkeypatch, spelling):
    """`stdlib/../x` must not climb out of the stdlib base into the project (a
    search-path base can be the project root) and borrow the shipped verdict."""
    (tmp_path / "services.rvl").write_text(SERVICES)
    (tmp_path / "db.rvl").write_text(DB)
    monkeypatch.setenv("REVL_IMPORT_PATH", str(tmp_path))
    doc = tmp_path / "sub" / "web.rvl"
    doc.parent.mkdir()
    doc.write_text(f"""
composition Web {{
  use "../services.rvl"
  row @db from "{spelling}" provides db
    config {{ url: "x" }}
}}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert f"reads `{spelling}`, which does not exist" in str(caught.value)


def test_row_from_stdlib_prefers_import_path_and_keeps_it_ordinary(
        tmp_path, monkeypatch):
    """A REVL_IMPORT_PATH hit wins over the shipped stdlib (the `use` order) and
    is an ordinary file: its source is recorded as a path, not as shipped."""
    imp = tmp_path / "imp"
    (imp / "stdlib").mkdir(parents=True)
    (imp / "stdlib" / "socket.rvl").write_text(DB)
    (tmp_path / "services.rvl").write_text(SERVICES)
    (imp / "stdlib" / "services.rvl").write_text(SERVICES)
    monkeypatch.setenv("REVL_IMPORT_PATH", str(imp))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "services.rvl").write_text(SERVICES)
    doc = proj / "web.rvl"
    doc.write_text("""
composition Web {
  use "services.rvl"
  row @db from "stdlib/socket.rvl" provides db
    config { url: "x" }
}
""")
    table = resolve_file(str(doc), str(proj))
    assert table.rows[0].component == "PgDatabase"
    assert not table.rows[0].source.startswith("stdlib:")


def test_a_project_path_cannot_claim_the_shipped_record(tmp_path):
    """A project file `<root>/stdlib:stdlib/socket.rvl` records as the shipped
    form, so the header would be checked on it while the compile read the
    shipped file. Refused instead."""
    (tmp_path / "services.rvl").write_text(SERVICES)
    d = tmp_path / "stdlib:stdlib"
    d.mkdir()
    (d / "socket.rvl").write_text('use "../services.rvl" { }\n'
                                  + DB.split("\n", 2)[2])
    doc = tmp_path / "web.rvl"
    doc.write_text("""
composition W {
  row @db from "stdlib:stdlib/socket.rvl" provides db config { url: "x" }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "reserved form" in str(caught.value)


def test_a_stdlib_colon_directory_cannot_redirect_to_an_absolute_file(tmp_path):
    """A directory named `stdlib:` recorded `stdlib:/abs/path`, and joining that
    remainder dropped the stdlib parent: the compile opened an arbitrary file."""
    (tmp_path / "services.rvl").write_text(SERVICES)
    target = tmp_path / "elsewhere" / "other.rvl"
    target.parent.mkdir()
    target.write_text("this is not rvl\n")
    mirror = pathlib.Path(str(tmp_path / "stdlib:") + str(target))
    mirror.parent.mkdir(parents=True)
    mirror.write_text(f'use "{os.path.relpath(tmp_path / "services.rvl", mirror.parent)}" {{ }}\n'
                      + DB.split("\n", 2)[2])
    rel = os.path.relpath(mirror, tmp_path)
    doc = tmp_path / "web.rvl"
    doc.write_text(f"""
composition W {{
  row @db from "{rel}" provides db config {{ url: "x" }}
}}
""")
    with pytest.raises(RevlError) as caught:
        compile_composition(str(doc), str(tmp_path))
    assert "reserved form" in str(caught.value)


def test_at_reads_only_a_canonical_shipped_remainder(tmp_path):
    from revl.composition import _at
    for rest in ("/etc/passwd", "stdlib/../x.rvl", "other/x.rvl"):
        assert _at(str(tmp_path), "stdlib:" + rest) == os.path.join(
            str(tmp_path), "stdlib:" + rest)


def test_composition_use_stdlib_resolves_against_the_shipped_stdlib(tmp_path):
    """Issue #3530: a composition-level `use "stdlib/..."` resolves the way a
    row `from "stdlib/..."` does (#3529): composition-relative file first,
    then the shipped stdlib."""
    doc = tmp_path / "web.rvl"
    doc.write_text('composition Web {\n  use "stdlib/wire.rvl"\n}\n')
    table = resolve_file(str(doc), str(tmp_path))
    assert table.uses == ["stdlib:stdlib/wire.rvl"]
    document = compile_composition(str(doc), str(tmp_path))
    # the shipped wire.rvl's service joins the document's service table
    assert "Wire" in document["services"]


def test_composition_use_a_missing_stdlib_path_keeps_the_same_refusal(tmp_path):
    doc = tmp_path / "web.rvl"
    doc.write_text('composition Web {\n  use "stdlib/nope.rvl"\n}\n')
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "composition Web uses `stdlib/nope.rvl`, which does not exist" \
        in str(caught.value)


def test_composition_use_a_local_file_named_like_a_stdlib_path_wins(tmp_path):
    """Same precedence as a row `from`: the composition-relative file wins over
    the shipped stdlib."""
    (tmp_path / "stdlib").mkdir()
    (tmp_path / "stdlib" / "wire.rvl").write_text(SERVICES)
    doc = tmp_path / "web.rvl"
    doc.write_text('composition Web {\n  use "stdlib/wire.rvl"\n}\n')
    table = resolve_file(str(doc), str(tmp_path))
    assert table.uses == ["stdlib/wire.rvl"]


# --------------------------------------- issue #2703 follow-up: `only` clause

TWO_COMPONENTS = """
use "services.rvl" { }

component First provides db: Database {
  provide db { fn query(sql) = [] fn execute(sql) = 1 }
}

component Second provides cache: Cache {
  provide cache { fn get(key) = None fn put(key, value) { } }
}
"""


def test_only_clause_parses(tmp_path):
    """`only ComponentName` is a contextual keyword on a row."""
    prog = Parser(
        'composition Demo {\n'
        '  row @a from "two.rvl" provides db only First\n'
        '}\n', "base.rvl").parse()
    row = prog.compositions[0].rows[0]
    assert row.only == "First"
    assert row.component is None


def test_only_clause_duplicate_is_refused(tmp_path):
    with pytest.raises(RevlError) as excinfo:
        Parser(
            'composition Demo {\n'
            '  row @a from "two.rvl" provides db only First only Second\n'
            '}\n', "base.rvl").parse()
    assert "duplicate `only` clause" in str(excinfo.value)


def test_only_and_component_must_agree(tmp_path):
    """`only` replaces `component` as the disambiguator; writing both with
    different names is a refusal."""
    doc = _project(tmp_path, """
composition Demo {
  row @a from "two.rvl" provides db component First only Second
}
""", two=TWO_COMPONENTS)
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    assert "must name the same component" in str(excinfo.value)


def test_only_disambiguates_and_filters(tmp_path):
    """`only First` picks First out of a two-component file AND filters Second
    out of the compile, so no G2 collision on the sibling's keys."""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @a from "two.rvl" provides db only First
}
""", two=TWO_COMPONENTS)
    document = compile_composition(str(doc), str(tmp_path))
    names = {c["name"] for c in document["components"]}
    assert names == {"First"}, f"expected only First, got {names}"


def test_only_row_ir_carries_the_clause(tmp_path):
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @a from "two.rvl" provides db only First
}
""", two=TWO_COMPONENTS)
    table = resolve_file(str(doc), str(tmp_path))
    row = table.rows[0]
    assert row.only == "First"
    assert row.component == "First"  # `only` also disambiguates
    assert row.to_ir()["only"] == "First"


def test_row_without_only_loads_all_components(tmp_path):
    """The default is unchanged: a row with no `only` loads every component
    in its file."""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @a from "two.rvl" provides db component First
  row @b from "two.rvl" provides cache component Second
}
""", two=TWO_COMPONENTS)
    document = compile_composition(str(doc), str(tmp_path))
    names = {c["name"] for c in document["components"]}
    assert names == {"First", "Second"}


def test_only_unknown_component_is_a_refusal(tmp_path):
    doc = _project(tmp_path, """
composition Demo {
  row @a from "two.rvl" provides db only Nope
}
""", two=TWO_COMPONENTS)
    with pytest.raises(RevlError) as excinfo:
        resolve_file(str(doc), str(tmp_path))
    message = str(excinfo.value)
    assert "`Nope`" in message
    assert "`First`" in message and "`Second`" in message


def test_two_rows_one_file_each_with_only_load_both(tmp_path):
    """Two rows of one file, each with `only` naming a different component:
    both named components load, the filter is the union."""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @a from "two.rvl" provides db only First
  row @b from "two.rvl" provides cache only Second
}
""", two=TWO_COMPONENTS)
    document = compile_composition(str(doc), str(tmp_path))
    names = {c["name"] for c in document["components"]}
    assert names == {"First", "Second"}


def test_only_avoids_g2_collision_with_sibling(tmp_path):
    """The ticket's scenario: file A holds a provider AND a consumer; file B
    holds a second provider for the same key. Without `only`, composing both
    files loads A's provider too and G2 refuses. With `only` naming just the
    consumer, A's provider stays out and the composition admits."""
    store_a = """
use "services.rvl" { }
component MemoryStore provides store: Database {
  provide store { fn query(sql) = [] fn execute(sql) = 1 }
}
component HttpApp requires store: Database provides api: Cache {
  provide api { fn get(key) = None fn put(key, value) { } }
}
"""
    store_b = """
use "services.rvl" { }
component SqliteStore provides store: Database {
  provide store { fn query(sql) = [] fn execute(sql) = 2 }
}
"""
    # Without `only`: row @app loads BOTH components of a.rvl, so MemoryStore
    # and SqliteStore collide on `store` at link time (G2).
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @app from "a.rvl" provides api component HttpApp
  row @sql from "b.rvl" provides store component SqliteStore
}
""", a=store_a, b=store_b)
    with pytest.raises(RevlError) as excinfo:
        compile_composition(str(doc), str(tmp_path))
    assert "store" in str(excinfo.value)

    # With `only HttpApp` on the first row: MemoryStore stays out, no collision.
    sub = tmp_path / "with_only"
    sub.mkdir()
    doc2 = _project(sub, """
composition Demo {
  use "services.rvl"
  row @http from "a.rvl" provides api only HttpApp
  row @sql from "b.rvl" provides store component SqliteStore
}
""", a=store_a, b=store_b)
    document = compile_composition(str(doc2), str(sub))
    names = {c["name"] for c in document["components"]}
    assert names == {"HttpApp", "SqliteStore"}


def test_only_drops_tests_naming_excluded_siblings(tmp_path):
    """Ride-along (issue #2703 follow-up): a filtered root's `lifecycle test`
    and `fault test` that name a component its `only` clause leaves out do not
    ride into the composition — they belong to the file's own `revl test` run.
    Without the drop the compile is refused with `unknown component`, which is
    exactly the notes.rvl scenario (its lifecycle tests load MemoryStore)."""
    app = """
use "services.rvl" { }

component MemoryStore provides store: Database {
  let rows = effect Map.new() undo rows.drop()
  provide store { fn query(sql) = [] fn execute(sql) = 1 }
}

component HttpApp provides api: Cache {
  provide api { fn get(key) = None fn put(key, value) { } }
}

lifecycle test "memory store round-trips" {
  load MemoryStore
  unload MemoryStore
  assert no_residue
}

fault test "memory store dies" for MemoryStore {
  fail at step 1
  assert failed
}
"""
    doc = _project(tmp_path, """
composition Demo {
  use "services.rvl"
  row @app from "app.rvl" provides api only HttpApp
}
""", app=app)
    document = compile_composition(str(doc), str(tmp_path))
    names = {c["name"] for c in document["components"]}
    assert names == {"HttpApp"}
    assert not document.get("tests"), "the excluded sibling's test must not ride"
    assert not document.get("fault_tests")

    # Control: the same file as an unfiltered root still carries both tests.
    sub = tmp_path / "unfiltered"
    sub.mkdir()
    doc2 = _project(sub, """
composition Demo {
  use "services.rvl"
  row @app from "app.rvl" provides api component HttpApp
  row @mem from "app.rvl" provides store component MemoryStore
}
""", app=app)
    document2 = compile_composition(str(doc2), str(sub))
    assert [t["name"] for t in document2["tests"]] == ["memory store round-trips"]
    assert [f["component"] for f in document2["fault_tests"]] == ["MemoryStore"]
