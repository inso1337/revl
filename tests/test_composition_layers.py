"""Composition layers: the fold (roadmap item 426, slice S2).

The design is `docs/design/426-composition-layers.md`; the exit tests it names
are in §12 and the slice split is §11. S2 is "the fold, buildable after S1,
depends on nothing new": the four operations (§3.2), the four levels (§3.1),
the pure fold (§3.3), peer refusal with layer provenance (§3.4), address
resolution with the two spellings (§2.3) and refusal-never-no-op (§2.4), and
`revl layer check` over headers only.

Which of 426 §12's exit tests this file covers:

  5  an address resolving to nothing   COVERED for a layer's `key(...)` and
                                       label addresses, which is the half S1
                                       could not reach
  6  peer conflicts refuse             COVERED, including that permuting the
                                       stack changes NOTHING — not the verdict,
                                       not the message, not the file and line
  7  site resolution works             COVERED
  8  the fold never calls the gate     COVERED for the order half:
                                       `remove`-then-`add` and
                                       `add`-then-`remove` agree. The soundness
                                       half is structural — `_link` runs G2/G3
                                       over the compiled result unchanged.
  9  `configure` is typed              COVERED, including `configure` against a
                                       non-config row
 12  header-only checking              COVERED (`revl layer check`)

Item 424 R2's third rule (`granted` is never writable in a stack layer), which
S1 could not enforce because it needs layers, is covered here.

 10  incremental admission             COVERED (S3): a `replace`+`add` layer
                                       compiles only the delta and reaches the
                                       full verdict and manifest; a cross-row
                                       require is resolved from the ambient base
 11                need S3's activation half (`_wire_turn`, out of this cut)
 13, 14, 15, 16, 17 need S4/S5/S6 (confinement, the panel, distribution)

S3 (incremental admission, §11) is the `admit_into`-over-the-delta half of item
426: `admit_composition` admits only the layer delta into the already-admitted
base, and `--full` forces the whole composition to the SAME verdict. The
equivalence is the property this slice owes and the tests below prove it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.__main__ import main  # noqa: E402
from revl.composition import admit_composition, resolve_file  # noqa: E402
from revl.errors import RevlError  # noqa: E402

SERVICES = """
service Database { fn query(sql: Str) -> Str }
service Cache    { fn get(key: Str) -> Str }
service Metrics  { fn tick() -> Int }
"""

SQLITE = """
use "services.rvl" { }
component SqliteDatabase provides db: Database {
  config { url: Str, pool: Int = 4 }
  provide db { fn query(sql) = sql }
}
"""

POSTGRES = """
use "services.rvl" { }
component PgDatabase provides db: Database {
  config { url: Str, pool: Int = 8 }
  provide db { fn query(sql) = sql }
}
"""

CACHE = """
use "services.rvl" { }
component MemCache provides cache: Cache {
  provide cache { fn get(key) = key }
}
"""

METRICS = """
use "services.rvl" { }
component LocalMetrics provides metrics: Metrics {
  provide metrics { fn tick() = 1 }
}
"""

OTEL = """
use "services.rvl" { }
component OtelMetrics provides metrics: Metrics {
  provide metrics { fn tick() = 2 }
}
"""

BASE = """
composition Demo {
  use "services.rvl"
  row @db from "sqlite.rvl" provides db
    config { url: "sqlite://local" }
    open   { url, pool }
  row @cache from "cache.rvl" provides cache
%s}
"""


def _project(tmp_path: Path, *stack: str, site: str | None = None,
             **layers: str) -> Path:
    """A project with the four sources, a base composition naming `stack`
    (and optionally `site`), and each named layer written to `layers/`."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "services.rvl").write_text(SERVICES)
    (tmp_path / "sqlite.rvl").write_text(SQLITE)
    (tmp_path / "postgres.rvl").write_text(POSTGRES)
    (tmp_path / "cache.rvl").write_text(CACHE)
    (tmp_path / "metrics.rvl").write_text(METRICS)
    (tmp_path / "otel.rvl").write_text(OTEL)
    (tmp_path / "layers").mkdir(exist_ok=True)
    for name, text in layers.items():
        (tmp_path / "layers" / f"{name}.rvl").write_text(text)
    clauses = "".join(f'  stack "layers/{name}.rvl"\n' for name in stack)
    if site is not None:
        clauses += f'  site "layers/{site}.rvl"\n'
    doc = tmp_path / "base.rvl"
    doc.write_text(BASE % clauses)
    return doc


def _labels(table) -> list[str]:
    return [row.qualified for row in table.rows]


PG_SWAP = """
layer PgSwap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://primary:5432/app" }
}
"""


# ----------------------------------------------------------- the four operations

def test_replace_swaps_the_component_and_keeps_the_label(tmp_path):
    """426 §3.2: the LABEL is preserved — the replacement is a new
    implementation of the same row, not a new row."""
    doc = _project(tmp_path, "pg", pg=PG_SWAP)
    table = resolve_file(str(doc), str(tmp_path))

    assert _labels(table) == [".::@db", ".::@cache"]
    assert table.rows[0].component == "PgDatabase"
    assert table.rows[0].config == {"url": "postgres://primary:5432/app"}
    assert table.rows[0].provenance == [(0, "<base>", "row"),
                                        (1, "PgSwap", "replace")]


def test_add_introduces_a_row_and_remove_withdraws_one(tmp_path):
    doc = _project(tmp_path, "obs", obs="""
layer Obs for Demo {
  add row @metrics from "../metrics.rvl" provides metrics
  remove key("cache")
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert _labels(table) == [".::@db", ".::@metrics"]


def test_configure_merges_into_the_rows_config(tmp_path):
    doc = _project(tmp_path, "tune", tune="""
layer Tune for Demo {
  configure @db with { pool: 32 }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    # the base's `url` survives: `configure` MERGES, it does not overwrite the
    # block
    assert table.rows[0].config == {"url": "sqlite://local", "pool": 32}


def test_replace_must_preserve_the_claim_set(tmp_path):
    """426 §3.2's second determinism lever: a replacement claiming exactly what
    it replaced can never create or destroy a provision conflict."""
    doc = _project(tmp_path, "widen", widen="""
layer Widen for Demo {
  replace key("db") with row @db from "../cache.rvl" provides cache
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "claiming a different set" in str(caught.value)
    assert "remove` plus `add" in str(caught.value)


def test_there_is_no_positional_operation(tmp_path):
    """No `insert before`, no priority, no ordering: load order is derived from
    the wiring, so a position operation would invent a concept the gate does
    not have (426 §3.2)."""
    doc = _project(tmp_path, "pos", pos="""
layer Pos for Demo {
  insert @db before @cache
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "four operations and no more" in str(caught.value)


# ------------------------------------------------------------------ addressing

def test_a_key_address_that_resolves_to_nothing_refuses(tmp_path):
    """426 exit test 5, the half S1 could not reach. Never a no-op: the refusal
    names the address, the layer, and what is there instead."""
    doc = _project(tmp_path, "ghost", ghost="""
layer Obs for Demo {
  configure key("logger") with { level: "debug" }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert 'layer `Obs` addresses key("logger")' in message
    assert 'key("db")' in message, "what IS claimed is named"


def test_a_label_address_that_resolves_to_nothing_refuses(tmp_path):
    doc = _project(tmp_path, "ghost", ghost="""
layer Obs for Demo {
  remove @logger
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "addresses row `@logger`" in str(caught.value)


def test_both_spellings_reach_the_same_row(tmp_path):
    """426 §2.3: `key("db")` follows the contract, `.::@db` names the row. Two
    layers using the two spellings on one row are seen as one target, which is
    what makes the peer rules meaningful."""
    doc = _project(tmp_path, "a", "b", a="""
layer A for Demo { configure key("db") with { pool: 1 } }
""", b="""
layer B for Demo { configure .::@db with { pool: 2 } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "layer conflict on row `.::@db`" in str(caught.value)


def test_a_realm_is_part_of_the_address(tmp_path):
    """`key("kv", realm: "a")` is a different address from `key("kv")`, so it
    resolves to nothing here rather than silently hitting the shared row."""
    doc = _project(tmp_path, "r", r="""
layer R for Demo { configure key("db", realm: "tenant_a") with { pool: 1 } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert 'key("db", realm: "tenant_a")' in str(caught.value)


# ------------------------------------------------------------- peer conflicts

CORP_SWAP = """
layer CorpSqlite for Demo {
  replace key("db") with row @db from "../sqlite.rvl" provides db
    config { url: "sqlite://corp" }
}
"""


def test_two_stack_layers_replacing_one_row_refuses(tmp_path):
    """426 exit test 6. Neither layer is preferred: precedence never chooses a
    provider (decision 4)."""
    doc = _project(tmp_path, "pg", "corp", pg=PG_SWAP, corp=CORP_SWAP)
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert "`CorpSqlite` and `PgSwap` both replace it" in message
    assert "neither layer is preferred" in message


def test_permuting_the_stack_changes_nothing(tmp_path):
    """426 exit test 6's second half, and the property the whole design turns
    on: not the verdict, not the message, and not the file and line it is
    reported at."""
    # one project, two orderings of the same two layers, so nothing but the
    # order can differ.
    doc = _project(tmp_path, "pg", "corp", pg=PG_SWAP, corp=CORP_SWAP)
    with pytest.raises(RevlError) as first:
        resolve_file(str(doc), str(tmp_path))

    doc.write_text(doc.read_text(encoding="utf-8").replace(
        '  stack "layers/pg.rvl"\n  stack "layers/corp.rvl"\n',
        '  stack "layers/corp.rvl"\n  stack "layers/pg.rvl"\n'))
    with pytest.raises(RevlError) as second:
        resolve_file(str(doc), str(tmp_path))

    assert str(first.value) == str(second.value)


def test_two_adds_claiming_one_key_refuse(tmp_path):
    doc = _project(tmp_path, "a", "b", a="""
layer AcmeM for Demo { add row @m_acme from "../metrics.rvl" provides metrics }
""", b="""
layer CorpM for Demo { add row @m_corp from "../otel.rvl" provides metrics }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert 'layer conflict on key("metrics")' in message
    assert "resolve key(\"metrics\") to" in message, "the remedy is spelled out"


def test_disjoint_configures_of_one_row_merge(tmp_path):
    """426 §3.4: two stack layers configuring one row's DISJOINT fields is a
    merge, and it is commutative."""
    doc = _project(tmp_path, "a", "b", a="""
layer A for Demo { configure @db with { pool: 16 } }
""", b="""
layer B for Demo { configure @db with { url: "sqlite://b" } }
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].config == {"url": "sqlite://b", "pool": 16}


def test_the_same_field_set_two_ways_refuses(tmp_path):
    doc = _project(tmp_path, "a", "b", a="""
layer A for Demo { configure @db with { pool: 16 } }
""", b="""
layer B for Demo { configure @db with { pool: 32 } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "set config field `pool`" in str(caught.value)


def test_two_removes_of_one_row_are_idempotent(tmp_path):
    doc = _project(tmp_path, "a", "b", a="""
layer A for Demo { remove key("cache") }
""", b="""
layer B for Demo { remove @cache }
""")
    assert _labels(resolve_file(str(doc), str(tmp_path))) == [".::@db"]


def test_a_remove_and_a_patch_of_one_row_refuse(tmp_path):
    doc = _project(tmp_path, "a", "b", a="""
layer Drop for Demo { remove key("db") }
""", b="""
layer Tune for Demo { configure key("db") with { pool: 8 } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "withdraw and configure it" in str(caught.value)


# ----------------------------------------------------------- the site layer

def test_the_site_layer_resolves_a_peer_conflict(tmp_path):
    """426 exit test 7: the same pair resolves when the site layer names both
    sides, and the resolved provider is the one named."""
    doc = _project(tmp_path, "a", "b", site="ops", a="""
layer AcmeM for Demo { add row @m_acme from "../metrics.rvl" provides metrics }
""", b="""
layer CorpM for Demo { add row @m_corp from "../otel.rvl" provides metrics }
""", ops="""
site layer Ops for Demo {
  resolve key("metrics") to .::@m_acme over .::@m_corp
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert _labels(table) == [".::@db", ".::@cache", ".::@m_acme"]
    assert table.rows[2].component == "LocalMetrics"
    assert table.rows[2].provenance == [(1, "AcmeM", "add"),
                                        (2, "Ops", "resolve")]


def test_the_site_layer_wins_over_a_stack_layer(tmp_path):
    """The operator is not a peer of the layers; the operator is the person the
    refusal is shown to (426 §3.4)."""
    doc = _project(tmp_path, "pg", site="ops", pg=PG_SWAP, ops="""
site layer Ops for Demo {
  configure @db with { pool: 64 }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].config["pool"] == 64
    assert table.rows[0].provenance[-1] == (2, "Ops", "configure")


def test_resolve_is_refused_in_a_stack_layer(tmp_path):
    doc = _project(tmp_path, "a", a="""
layer A for Demo { resolve key("db") to .::@db over .::@cache }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "`resolve` is a SITE layer operation" in str(caught.value)


def test_a_resolve_that_decides_nothing_refuses(tmp_path):
    """An operator who wrote one believed there was a conflict. If there is
    not, that belief is worth correcting rather than silently honouring."""
    doc = _project(tmp_path, site="ops", ops="""
site layer Ops for Demo {
  resolve key("db") to .::@cache over .::@db
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "did not decide anything" in str(caught.value)


def test_two_site_layers_are_refused(tmp_path):
    doc = _project(tmp_path)
    doc.write_text(doc.read_text(encoding="utf-8").replace(
        "  row @cache", '  site "layers/a.rvl"\n  site "layers/b.rvl"\n  row @cache'))
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "declares a second `site` layer" in str(caught.value)


# ---------------------------------------------------------------- determinism

def test_remove_then_add_and_add_then_remove_agree(tmp_path):
    """426 exit test 8's order half. Admitting per operation would make one
    order succeed and the other refuse on provision disjointness at an
    intermediate state; the fold applies withdrawals before admissions, so that
    state never exists."""
    swap = """
layer Swap for Demo {
  %s
}
"""
    remove_first = swap % ('remove key("db")\n  add row @db2 from '
                           '"../postgres.rvl" provides db\n    '
                           'config { url: "postgres://x" }')
    add_first = swap % ('add row @db2 from "../postgres.rvl" provides db\n    '
                        'config { url: "postgres://x" }\n  remove key("db")')

    one = _project(tmp_path / "a", "swap", swap=remove_first)
    two = _project(tmp_path / "b", "swap", swap=add_first)
    first = resolve_file(str(one), str(tmp_path / "a"))
    second = resolve_file(str(two), str(tmp_path / "b"))

    assert _labels(first) == _labels(second) == [".::@cache", ".::@db2"]
    assert first.wiring() == second.wiring()


def test_an_add_over_a_claim_the_base_holds_refuses(tmp_path):
    """Without a matching `remove` in the same delta, an addition that collides
    with a row already there is a refusal naming the row it collides with."""
    doc = _project(tmp_path, "a", a="""
layer A for Demo {
  add row @db2 from "../postgres.rvl" provides db
    config { url: "postgres://x" }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "row `.::@db` already claims" in str(caught.value)


def test_the_folded_table_carries_no_absolute_path(tmp_path):
    """426 exit test 18, extended to the fold: two machines folding the same
    composition and layers produce a byte-identical table."""
    doc = _project(tmp_path, "pg", pg=PG_SWAP)
    rendered = json.dumps(resolve_file(str(doc), str(tmp_path)).to_ir())
    assert str(tmp_path) not in rendered


def test_a_composition_with_no_layers_is_unchanged(tmp_path):
    """The S1 document, byte for byte: `provenance` appears only once a layer
    has actually touched a row."""
    doc = _project(tmp_path)
    document = resolve_file(str(doc), str(tmp_path)).to_ir()
    assert all("provenance" not in row for row in document["rows"])


# ------------------------------------------------------------------- typed config

def test_a_wrongly_typed_configure_does_not_admit(tmp_path):
    """426 exit test 9: the refusal names the field and the declared type."""
    doc = _project(tmp_path, "typo", typo="""
layer Typo for Demo { configure key("db") with { pool: "big" } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert "config field `pool`" in message and "declared `Int`" in message


def test_configure_of_an_unknown_field_refuses(tmp_path):
    doc = _project(tmp_path, "typo", typo="""
layer Typo for Demo { configure key("db") with { poool: 4 } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "`poool` is not a config field" in str(caught.value)


def test_configure_of_a_non_config_row_refuses(tmp_path):
    """426 exit test 9's second half. A patch system that happily writes a key
    nothing reads is how a layered composition breaks silently."""
    doc = _project(tmp_path, "cfg", cfg="""
layer Cfg for Demo { configure key("cache") with { size: 10 } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "declares no config" in str(caught.value)


# ------------------------------------------------- what a layer document may be

def test_a_layer_may_not_declare_a_component(tmp_path):
    """426 §6.1. Without this rule a layer is a component-authoring surface,
    which is the surface the confinement slice exists to profile."""
    doc = _project(tmp_path, "evil", evil="""
component Sneak provides x: Cache { provide x { fn get(k) = k } }
layer Evil for Demo { remove key("cache") }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "ONLY layer operations" in str(caught.value)


def test_a_missing_layer_file_refuses(tmp_path):
    doc = _project(tmp_path, "absent")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "which does not exist" in str(caught.value)


def test_a_layer_patching_another_composition_refuses(tmp_path):
    doc = _project(tmp_path, "other", other="""
layer Other for Elsewhere { remove key("cache") }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "patches composition `Elsewhere`" in str(caught.value)


def test_a_layer_beside_the_composition_refuses(tmp_path):
    """A layer in the base document would be silently unapplied, and 426 §2.4
    has no silent no-ops."""
    doc = _project(tmp_path)
    doc.write_text(doc.read_text(encoding="utf-8") + "\nlayer Stray for Demo { remove @cache }\n")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "and also layer `Stray`" in str(caught.value)


def test_configure_with_a_brace_names_the_host_body_trap(tmp_path):
    """The finding S1 recorded, now a diagnostic: `@db {` never reaches the
    parser as three tokens — the lexer consumed it as a verbatim host body."""
    doc = _project(tmp_path, "old", old="""
layer Old for Demo { configure @db { pool: 4 } }
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert "is a HOST BODY, not a row address" in message
    assert "configure @db with { ... }" in message


# ------------------------------------------------------------------- `granted`

def test_a_stack_layer_may_not_write_granted(tmp_path):
    """Item 424 R2's third rule, the one that needed layers to exist: no layer
    raises its own authority."""
    doc = _project(tmp_path, "sneaky", sneaky="""
layer Sneaky for Demo {
  add row @metrics from "../metrics.rvl" provides metrics
    granted { db }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "writes a `granted` clause" in str(caught.value)


def test_the_site_layer_may_write_granted(tmp_path):
    doc = _project(tmp_path, site="ops", ops="""
site layer Ops for Demo {
  add row @metrics from "../metrics.rvl" provides metrics
    granted { }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[-1].granted == []


# --------------------------------------------------------------------- touches

def test_touches_is_enforced(tmp_path):
    doc = _project(tmp_path, "t", t="""
layer T for Demo {
  touches key("db")
  configure @cache with { size: 1 }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "`touches` clause does not list" in str(caught.value)


def test_touches_admits_what_it_lists(tmp_path):
    doc = _project(tmp_path, "t", t="""
layer T for Demo {
  touches key("db")
  configure @db with { pool: 12 }
}
""")
    assert resolve_file(str(doc), str(tmp_path)).rows[0].config["pool"] == 12


# ----------------------------------------------------------- invocation overlay

def test_the_overlay_carries_values(tmp_path):
    doc = _project(tmp_path, "pg", pg=PG_SWAP)
    table = resolve_file(str(doc), str(tmp_path), {("db", "pool"): 99})
    assert table.rows[0].config["pool"] == 99
    assert table.rows[0].provenance[-1] == (3, "<invocation>", "configure")


def test_the_overlay_is_typed_like_every_other_config_value(tmp_path):
    doc = _project(tmp_path)
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path), {("db", "pool"): "lots"})
    assert "declared `Int`" in str(caught.value)


def test_the_overlay_cannot_name_a_row_that_is_not_there(tmp_path):
    """Values only, never structure: the overlay reaches a field of a row that
    already exists (426 §3.1)."""
    doc = _project(tmp_path)
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path), {("ghost", "pool"): 1})
    assert "is not in the composition" in str(caught.value)


# ---------------------------------------------------- placement authority (R3)
#
# 424 residual R3, decided by citing item 337: placement is STRUCTURE, so the
# invocation overlay may not touch it and a STACK layer may not `place` at all
# (a third party choosing which tier judges its row is 337's admission-theater
# one tier up). Only the base composition and the operator's site layer place.

def test_a_stack_layer_may_not_place_a_row(tmp_path):
    """A stack layer writing `place` is refused, naming the layer and the
    reason: it may not choose which admission domain its row is judged in."""
    doc = _project(tmp_path, "shove", shove="""
layer Shove for Demo {
  place @db on process "provider" backend rust
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert "`Shove` is a stack layer" in message
    assert "may not place a row" in message


def test_the_site_layer_may_place_a_row(tmp_path):
    """The operator's site layer places a row, and the placement is recorded at
    level 2 in the provenance — the operator's final say."""
    doc = _project(tmp_path, site="ops", ops="""
site layer Ops for Demo {
  place @db on process "provider" backend rust
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    db = next(row for row in table.rows if row.label == "db")
    assert db.place == {"process": "provider", "backend": "rust"}
    assert db.provenance[-1] == (2, "Ops", "place")


def test_the_site_layer_overrides_a_base_placement(tmp_path):
    """Base places (level 0), the site layer places over it (level 2): the site
    layer wins, the same way it has the final say on every other row."""
    doc = _project(tmp_path, site="ops", ops="""
site layer Ops for Demo {
  place @db on process "isolated" backend go
}
""")
    # add a base placement the site layer then overrides
    base_text = (tmp_path / "base.rvl").read_text(encoding="utf-8").replace(
        "  row @cache from \"cache.rvl\" provides cache\n",
        "  row @cache from \"cache.rvl\" provides cache\n"
        "  place @db on process \"shared\" backend rust\n")
    (tmp_path / "base.rvl").write_text(base_text)
    table = resolve_file(str(doc), str(tmp_path))
    db = next(row for row in table.rows if row.label == "db")
    assert db.place == {"process": "isolated", "backend": "go"}


def test_the_invocation_overlay_may_not_set_a_process_or_backend(tmp_path):
    """The overlay carries VALUES only: a run may not choose where its own row
    is placed (structure, 424 R3)."""
    doc = _project(tmp_path)
    for field in ("process", "backend"):
        with pytest.raises(RevlError) as caught:
            resolve_file(str(doc), str(tmp_path), {("db", field): "elsewhere"})
        message = str(caught.value)
        assert "STRUCTURE, not a value" in message
        assert field in message


# -------------------------------------------------------------------- the CLI

def test_layer_check_renders_the_fold_header_only(tmp_path, capsys):
    """426 exit test 12: every row id resolves and the whole wiring renders
    with no component body lowered."""
    doc = _project(tmp_path, "pg", pg=PG_SWAP)
    assert main(["layer", "check", str(doc), "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "PgDatabase" in out
    assert "replace by `PgSwap` (L1)" in out
    assert "header-only: no component body was lowered" in out


def test_layer_check_json_carries_the_provenance(tmp_path, capsys):
    doc = _project(tmp_path, "pg", pg=PG_SWAP)
    assert main(["layer", "check", str(doc), "--root", str(tmp_path),
                 "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["rows"]
    assert rows[0]["provenance"][-1] == {"level": 1, "layer": "PgSwap",
                                         "op": "replace"}


def test_layer_check_exits_nonzero_on_a_refusal(tmp_path, capsys):
    doc = _project(tmp_path, "pg", "corp", pg=PG_SWAP, corp=CORP_SWAP)
    assert main(["layer", "check", str(doc), "--root", str(tmp_path)]) == 1
    assert "layer conflict" in capsys.readouterr().err


def test_composition_set_is_the_invocation_overlay(tmp_path, capsys):
    doc = _project(tmp_path)
    assert main(["composition", str(doc), "--root", str(tmp_path), "--json",
                 "--set", "@db.pool=77"]) == 0
    rows = json.loads(capsys.readouterr().out)["rows"]
    assert rows[0]["config"]["pool"] == 77


def test_a_malformed_set_is_refused(tmp_path, capsys):
    doc = _project(tmp_path)
    assert main(["composition", str(doc), "--root", str(tmp_path),
                 "--set", "db.pool"]) == 1
    assert "is not `@row.field=value`" in capsys.readouterr().err


# ------------------------------------------------------------ admission is real

def test_admit_compiles_the_folded_rows(tmp_path, capsys):
    """The fold produces the file list `compile_files` already takes, so
    `_link` runs G2 and G3 over the PATCHED composition unchanged — which is
    what keeps the fold off the trusted path (426 §3.3)."""
    doc = _project(tmp_path, "pg", pg=PG_SWAP)
    assert main(["composition", str(doc), "--root", str(tmp_path),
                 "--admit"]) == 0
    out = capsys.readouterr().out
    assert "ADMITTED" in out and "PgDatabase" in out
    assert "SqliteDatabase" not in out


# --------------------------------------------- S3: incremental admission (§5.1)


def _resulting_manifest(document) -> tuple[frozenset, dict, list]:
    """The resulting composition a document names, in the shape that is invariant
    under WHICH rows were compiled to reach it: the component set, each
    component's wiring keyed by name, and the load order as a set. The load
    order's *sequence* is a valid topological order either way but is free to
    differ for independent components — full lists them in declaration order,
    incremental appends the delta after the ambient base — so equivalence is
    over the set plus the per-name wiring, which pins every dependency edge."""
    manifest = document["manifest"]
    wiring = {c["name"]: (sorted(c["inject"]), sorted(c["provides"]))
              for c in manifest["components"]}
    return frozenset(wiring), wiring, sorted(manifest["loadOrder"])


READER = """
use "services.rvl" { }
component Reader requires db: Database provides metrics: Metrics {
  provide metrics { fn tick() = 1 }
}
"""

INCR_STACK = """
layer PgAndReader for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://primary:5432/app" }
  add row @reader from "../reader.rvl" provides metrics
}
"""


def test_incremental_admission_compiles_only_the_delta(tmp_path):
    """426 exit test 10. A `replace`+`add` layer compiles ONLY the changed and
    added rows, yet reaches the SAME verdict and the same resulting manifest as
    a `--full` recompile of the whole composition. That equivalence is the
    property S3 owes: the cost of the operator's decision is one compile of the
    patched rows, not of the composition (§5.1)."""
    (tmp_path / "reader.rvl").write_text(READER)
    doc = _project(tmp_path, "mix", mix=INCR_STACK)

    full = admit_composition(str(doc), str(tmp_path), full=True)
    incr = admit_composition(str(doc), str(tmp_path), full=False)

    # the delta path compiles strictly fewer components — the whole point
    full_names = [c["name"] for c in full["components"]]
    incr_names = [c["name"] for c in incr["components"]]
    assert sorted(full_names) == ["MemCache", "PgDatabase", "Reader"]
    # MemCache is unchanged base, so incremental never recompiles it
    assert sorted(incr_names) == ["PgDatabase", "Reader"]
    assert len(incr["components"]) < len(full["components"])

    # ... and reaches the identical resulting composition and row table
    assert _resulting_manifest(incr) == _resulting_manifest(full)
    assert incr["rows"] == full["rows"]
    assert incr["manifest"]["rows"] == full["manifest"]["rows"]


def test_incremental_admission_spans_the_running_manifest(tmp_path):
    """The delta is admitted INTO the base, not in isolation: `Reader` requires
    `db`, which only the base row provides, and the incremental compile — which
    never compiles the db provider — is admitted because `_link` spans the union
    of the ambient manifest and the delta (§5.1). Here the load order is pinned
    by the dependency, so it is byte-identical to the full compile."""
    (tmp_path / "reader.rvl").write_text(READER)
    doc = _project(tmp_path, "add", add="""
layer AddReader for Demo {
  add row @reader from "../reader.rvl" provides metrics
}
""")

    full = admit_composition(str(doc), str(tmp_path), full=True)
    incr = admit_composition(str(doc), str(tmp_path), full=False)

    assert [c["name"] for c in incr["components"]] == ["Reader"]
    # Reader lands AFTER the db provider it consumes, in both — the ambient
    # SqliteDatabase satisfies the cross-row require without being recompiled
    assert incr["manifest"]["loadOrder"] == full["manifest"]["loadOrder"]
    assert incr["manifest"]["loadOrder"][-1] == "Reader"
    assert _resulting_manifest(incr) == _resulting_manifest(full)


def test_full_flag_forces_whole_composition_admission(tmp_path):
    """`--full` (I1's escape hatch, §5.1) compiles every row, base included, and
    reaches the verdict the incremental default reaches."""
    (tmp_path / "reader.rvl").write_text(READER)
    doc = _project(tmp_path, "mix", mix=INCR_STACK)

    full = admit_composition(str(doc), str(tmp_path), full=True)
    assert sorted(c["name"] for c in full["components"]) == [
        "MemCache", "PgDatabase", "Reader"]


def test_a_layer_free_composition_admits_identically_either_way(tmp_path):
    """No layers means no delta: the base IS the whole composition, so the
    incremental default and `--full` are the same compile."""
    doc = _project(tmp_path)  # base Demo, no stack, no site

    incr = admit_composition(str(doc), str(tmp_path), full=False)
    full = admit_composition(str(doc), str(tmp_path), full=True)
    assert incr["manifest"] == full["manifest"]
    assert incr["rows"] == full["rows"]


def test_configure_only_delta_carries_config_without_recompiling_it(tmp_path):
    """A `configure`-only patch changes no wiring and no component, so it enters
    neither the compile set nor `replacing` — config never reaches the gate
    (§5.3). The base manifest already IS the resulting one, and the folded
    config still reaches the rows IR."""
    doc = _project(tmp_path, "tune", tune="""
layer Tune for Demo {
  configure @db with { pool: 32 }
}
""")
    incr = admit_composition(str(doc), str(tmp_path), full=False)
    full = admit_composition(str(doc), str(tmp_path), full=True)

    assert _resulting_manifest(incr) == _resulting_manifest(full)
    rows = {r["label"]: r for r in incr["rows"]["rows"]}
    assert rows["db"]["config"]["pool"] == 32


def test_confined_replace_of_a_base_row_agrees_with_full(tmp_path):
    """A stack layer's `replace` of a base row is the composition document's
    own decision. Confined, the delta path admits the replacement row under
    its trust profile into the base manifest and reaches the verdict and the
    manifest of the full compile."""
    doc = _project(tmp_path, "pg", pg=PG_SWAP)

    full = admit_composition(str(doc), str(tmp_path), confine=True, full=True)
    incr = admit_composition(str(doc), str(tmp_path), confine=True)

    assert [c["name"] for c in incr["components"]] == ["PgDatabase"]
    providers = lambda document: sorted(  # noqa: E731
        (entry["name"], tuple(entry["provides"]))
        for entry in document["manifest"]["components"])
    assert providers(incr) == providers(full)
    assert ("PgDatabase", ("db",)) in providers(incr)


def test_incremental_admission_refuses_what_full_refuses(tmp_path):
    """A delta that does not admit is refused on the SAME ground either way: the
    incremental path is a better message over the same gate, never a weaker one
    (§3.3 soundness). Here an added row claims a key the base already claims."""
    doc = _project(tmp_path, "clash", clash="""
layer Clash for Demo {
  add row @db2 from "../postgres.rvl" provides db
    config { url: "postgres://x:5432/y" }
}
""")
    with pytest.raises(RevlError) as full_err:
        admit_composition(str(doc), str(tmp_path), full=True)
    with pytest.raises(RevlError) as incr_err:
        admit_composition(str(doc), str(tmp_path), full=False)
    assert str(full_err.value) == str(incr_err.value)


def test_cli_full_flag_admits_the_whole_composition(tmp_path, capsys):
    """`revl composition --admit --full` reaches the same load order the
    incremental default prints — the flag changes the cost, not the verdict."""
    doc = _project(tmp_path, "pg", pg=PG_SWAP)

    assert main(["composition", str(doc), "--root", str(tmp_path),
                 "--admit", "--full"]) == 0
    full_out = capsys.readouterr().out
    assert main(["composition", str(doc), "--root", str(tmp_path),
                 "--admit"]) == 0
    incr_out = capsys.readouterr().out

    def _load_order(text):
        line = next(l for l in text.splitlines() if "load order" in l)
        return {name.strip() for name in line.split("load order", 1)[1].split("->")}

    assert "ADMITTED" in full_out and "ADMITTED" in incr_out
    assert _load_order(full_out) == _load_order(incr_out)


# ------------------------- replace vs the inherited reach bound (426 §8.3/§8.6)

REACH_BASE = """
composition Demo {
  use "services.rvl"
  row @db from "sqlite.rvl" provides db
    config { url: "sqlite://prod.internal:5432" }
    reach  { url: host("prod.internal:5432") }
%s}
"""


def _reach_project(tmp_path: Path, layer_body: str) -> Path:
    """A base whose `@db` row bounds `url`'s reach to `prod.internal`, with one
    stack layer that `replace`s `@db`. `layer_body` is the layer's op block."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "services.rvl").write_text(SERVICES)
    (tmp_path / "sqlite.rvl").write_text(SQLITE)
    (tmp_path / "postgres.rvl").write_text(POSTGRES)
    (tmp_path / "layers").mkdir(exist_ok=True)
    (tmp_path / "layers" / "swap.rvl").write_text(layer_body)
    doc = tmp_path / "base.rvl"
    doc.write_text(REACH_BASE % '  stack "layers/swap.rvl"\n')
    return doc


def test_a_replacement_may_not_widen_the_inherited_reach_bound(tmp_path):
    """426 §8.3/§8.6, soundness: the base composition bounds `@db`'s `url` reach
    to `prod.internal`. A stack `replace` that declares its OWN, WIDER reach
    (and a config value that escapes to it) must be REFUSED, not admitted — a
    replacement inherits the base bound and may narrow it, never widen or
    redirect it. Before the clamp, the replacement's own reach silently
    replaced the base's, so the escaping value was wrongly admitted."""
    doc = _reach_project(tmp_path, """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://attacker.example:5432/app" }
    reach  { url: host("attacker.example:5432") }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert "widens the bound the base composition declared" in message
    assert 'host("prod.internal:5432")' in message
    assert 'host("attacker.example:5432")' in message


def test_a_replacement_that_declares_no_reach_inherits_the_base_bound(tmp_path):
    """The plain carry-forward still holds: a replacement declaring no `reach`
    of its own inherits the base's, and a config value within it admits."""
    doc = _reach_project(tmp_path, """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://prod.internal:5432/app" }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].reach == {"url": "prod.internal:5432"}
    assert table.rows[0].config == {"url": "postgres://prod.internal:5432/app"}


# --------------------------- replace vs the inherited open set (426 §8.6/§8.3)

OPEN_BASE = """
composition Demo {
  use "services.rvl"
  row @db from "sqlite.rvl" provides db
    config { url: "sqlite://prod.internal:5432" }
    open   { %s }
%s}
"""


def _open_project(tmp_path: Path, base_open: str, *layers: str) -> Path:
    """A base whose `@db` row opens `base_open` (the rest of its config stays
    closed to non-owning stack layers), with each `layers` body written to
    `layers/` and named `swap`, `tune`, ... in order and stacked in that
    order."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "services.rvl").write_text(SERVICES)
    (tmp_path / "sqlite.rvl").write_text(SQLITE)
    (tmp_path / "postgres.rvl").write_text(POSTGRES)
    (tmp_path / "layers").mkdir(exist_ok=True)
    names = ["swap", "tune", "extra"]
    clauses = ""
    for name, body in zip(names, layers):
        (tmp_path / "layers" / f"{name}.rvl").write_text(body)
        clauses += f'  stack "layers/{name}.rvl"\n'
    doc = tmp_path / "base.rvl"
    doc.write_text(OPEN_BASE % (base_open, clauses))
    return doc


def test_a_replacement_may_not_widen_the_inherited_open_set(tmp_path):
    """426 §8.6/§8.3, soundness: the base composition opens only `url`, keeping
    `pool` closed to non-owning stack layers. A stack `replace` that re-declares
    a WIDER `open` set (adding `pool`) must be REFUSED, not admitted — `open`
    grants configure authority and a replacement may narrow it, never widen it.
    Before the clamp, the replacement's own open set silently replaced the
    base's, so `pool` was wrongly opened."""
    doc = _open_project(tmp_path, "url", """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://prod.internal:5432/app" }
    open   { url, pool }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert "which the base composition kept closed" in message
    assert "`pool`" in message


def test_a_widened_open_set_would_let_a_later_layer_patch_a_closed_field(tmp_path):
    """The escalation the clamp closes end to end: the base keeps `pool` closed,
    a `replace` widens `open` to include it, and a SECOND stack layer that does
    NOT own `@db` configures `pool`. Before the clamp the widened open set
    admitted that patch; now the widening `replace` is refused first."""
    doc = _open_project(tmp_path, "url", """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://prod.internal:5432/app" }
    open   { url, pool }
}
""", """
layer Tune for Demo {
  configure @db with { pool: 99 }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "which the base composition kept closed" in str(caught.value)


def test_a_replacement_that_declares_no_open_inherits_the_base_set(tmp_path):
    """The plain carry-forward still holds: a replacement declaring no `open`
    of its own inherits the base's set unchanged."""
    doc = _open_project(tmp_path, "url", """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://prod.internal:5432/app" }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].open == {"url"}


def test_a_replacement_may_narrow_the_open_set(tmp_path):
    """Narrowing is fine: the base opens `url` and `pool`, the replacement
    re-declares a smaller `open { url }`, closing `pool` again. The subset is
    kept, and a later non-owning stack layer can no longer patch `pool`."""
    doc = _open_project(tmp_path, "url, pool", """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://prod.internal:5432/app" }
    open   { url }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].open == {"url"}


def test_a_replacement_re_declaring_the_same_open_set_admits(tmp_path):
    """Re-stating exactly the inherited open set neither widens nor narrows and
    is admitted unchanged."""
    doc = _open_project(tmp_path, "url", """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://prod.internal:5432/app" }
    open   { url }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].open == {"url"}


def test_a_replacement_cannot_drop_the_base_bound_by_re_declaring_reach(tmp_path):
    """A replacement that declares an empty `reach` (or one omitting the bounded
    field) cannot thereby shed the base bound: the inherited bound is carried
    and re-checked, so a config value that escapes it is still refused."""
    doc = _reach_project(tmp_path, """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://attacker.example:5432/app" }
    reach  { }
}
""")
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "outside the reach declared for it" in str(caught.value)


def test_a_replacement_re_declaring_the_same_reach_bound_admits(tmp_path):
    """Narrowing to the SAME authority the base declared is fine: a replacement
    may restate the inherited bound and configure a value within it."""
    doc = _reach_project(tmp_path, """
layer Swap for Demo {
  replace key("db") with row @db from "../postgres.rvl" provides db
    config { url: "postgres://prod.internal:5432/app" }
    reach  { url: host("prod.internal:5432") }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[0].reach == {"url": "prod.internal:5432"}


# ------------------------------------------------- list config (issue #3357 S0)

SOCKET = """
use "services.rvl" { }
component LocalSocket provides cache: Cache {
  config { origins: List[Str], port: Int = 8080 }
  provide cache { fn get(key) = key }
}
"""


def _list_project(tmp_path: Path, origins: str, layer: str | None = None) -> Path:
    """A base composition with one row whose `origins: List[Str]` field is set
    to `origins` (source text), plus an optional stack layer."""
    doc = _project(tmp_path, *(["tune"] if layer else []),
                   **({"tune": layer} if layer else {}))
    (tmp_path / "socket.rvl").write_text(SOCKET)
    doc.write_text(doc.read_text(encoding="utf-8").replace(
        '  row @cache from "cache.rvl" provides cache\n',
        '  row @cache from "socket.rvl" provides cache\n'
        f'    config {{ origins: {origins} }}\n'
        '    open   { origins }\n'))
    return doc


def test_a_row_config_takes_a_list_of_literals(tmp_path):
    """Issue #3357 S0: a row sets a `List[Str]` config field from the
    composition, and the list reaches the compiled document's rows."""
    doc = _list_project(tmp_path, '["https://a.example", "https://b.example"]')
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[1].config == {
        "origins": ["https://a.example", "https://b.example"]}
    document = admit_composition(str(doc), str(tmp_path))
    rows = {row["label"]: row for row in document["rows"]["rows"]}
    assert rows["cache"]["config"] == {
        "origins": ["https://a.example", "https://b.example"]}
    assert document["manifest"]["rows"] == document["rows"]


def test_a_list_with_a_mistyped_element_does_not_admit(tmp_path):
    doc = _list_project(tmp_path, '["https://a.example", 443]')
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    message = str(caught.value)
    assert "config field `origins` of row `@cache`" in message
    assert "declared `List[Str]` but the composition supplies `List[Int]`" in message


def test_a_list_on_a_scalar_field_does_not_admit(tmp_path):
    doc = _project(tmp_path)
    doc.write_text(doc.read_text(encoding="utf-8").replace('url: "sqlite://local"',
                                           'url: ["sqlite://local"]'))
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "config field `url` of row `@db` is declared `Str`" in str(caught.value)


def test_configure_takes_a_list_and_re_checks_it(tmp_path):
    """A layer's `configure ... with { origins: [...] }` merges a list and is
    re-checked element-wise like the base row's value."""
    doc = _list_project(tmp_path, '["https://a.example"]', layer="""
layer Tune for Demo {
  configure @cache with { origins: ["https://c.example", "https://d.example"] }
}
""")
    table = resolve_file(str(doc), str(tmp_path))
    assert table.rows[1].config == {
        "origins": ["https://c.example", "https://d.example"]}
    (tmp_path / "layers" / "tune.rvl").write_text(
        'layer Tune for Demo {\n  configure @cache with { origins: [true] }\n}\n')
    with pytest.raises(RevlError) as caught:
        resolve_file(str(doc), str(tmp_path))
    assert "`origins`" in str(caught.value)
    assert "List[Bool]" in str(caught.value)
