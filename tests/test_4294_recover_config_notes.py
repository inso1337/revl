"""Issue #4294: `revl recover` said nothing about a wrong value INSIDE a
record or variant of the `--config` table. The boot refusal (`_unbootable`)
sees a top-level field's shape but not into its parts, so a nested misfit was
either used verbatim (`"w": "five"` printed as `w=five`) or surfaced only as
a failed compensation naming neither the call nor the field.

The fix (`src/revl/recover_binding.py::_nested_config_notes`, wired into
`config_notes`): for each booted component's supplied table, walk the value
into records, variant payloads, lists and maps, and emit a `note:` on stderr
naming the component and the field path (`b.w`, `b.t`, `p`) and the declared
type — never the value and never a map key, because a config field may be a
credential. Top-level shapes are left to the boot refusal, which already
names them; these are notes, not refusals — which compensations run does not
change (`revl run` does not check these values either).

The integration tests drive the issue's own table end to end (a real
`revl run` that SIGKILLs itself, then a real `revl recover` with one value
changed in `host.json`); the unit tests pin the walker's breadth.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the WAL is written by a live cordis-py composition; install the "
           "pinned fork with `sh backends/python/setup.sh`")


# ===========================================================================
# the issue's table, end to end
# ===========================================================================

COMPOSITION = """
extern emission fn tell(line: Str) -> Unit = @py {
    import os
    with open(os.environ['REVL_R_LOG'], 'a', encoding='utf-8') as f:
        f.write(line + chr(10))
    return None
}
type Gone = { at: Str }
extern pure fn back(g: Gone) -> Unit = @py {
    return None
}
extern witnessed[proc] fn die() -> Result[Gone, Gone] undo back(result) = @py {
    import os, signal
    os.killpg(os.getpgrp(), signal.SIGKILL)
}
type Box = { w: Int, t: Str }
type Pace = Fast | Slow(Int)
service Tickets {
  emission fn file(t: Str)
  emission fn withdraw(t: Str)
}
component Desk provides tickets: Tickets {
  config { b: Box, p: Pace }
  provide tickets {
    fn file(t) { emit tell("filed:" + t) }
    fn withdraw(t) { emit tell(`withdrawn:${t} w=${config.b.w}`) }
  }
}
component Agent requires tickets: Tickets {
  emit tickets.file("T1") compensate tickets.withdraw("T1")
  effect die()
}
"""

BASE_CONFIG = {"Desk": {"b": {"w": 1, "t": "x"}, "p": {"$kind": "Slow", "$value": 3}}}


def _revl(args: list, cwd: Path) -> subprocess.CompletedProcess:
    code = ("import sys\nfrom revl.__main__ import main\n"
            f"sys.exit(main({args!r}))\n")
    path = os.pathsep.join(p for p in (str(ROOT / "src"),
                                       os.environ.get("PYTHONPATH")) if p)
    env = dict(os.environ, REVL_R_LOG=str(cwd / "world.log"), PYTHONPATH=path)
    return subprocess.run([sys.executable, "-c", code], cwd=str(cwd), env=env,
                          capture_output=True, text=True, timeout=600,
                          start_new_session=True)


def _recover_with(tmp_path: Path, config: dict) -> subprocess.CompletedProcess:
    """Run the issue's program with the BASE config (it SIGKILLs itself),
    then recover with `config` changed in the table."""
    (tmp_path / "m.rvl").write_text(COMPOSITION, encoding="utf-8")
    (tmp_path / "host.json").write_text(json.dumps(BASE_CONFIG), encoding="utf-8")
    proc = _revl(["run", "m.rvl", "--wal", "run.wal", "--config", "host.json"],
                 tmp_path)
    assert proc.returncode == -9, proc.stdout[-3000:] + proc.stderr[-3000:]
    (tmp_path / "host.json").write_text(json.dumps(config), encoding="utf-8")
    return _revl(["recover", "--wal", "run.wal", "--composition", "m.rvl",
                  "--config", "host.json"], tmp_path)


def _log(tmp_path: Path) -> list:
    path = tmp_path / "world.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@needs_cordis
def test_a_wrong_scalar_inside_a_record_is_noted_without_the_value(tmp_path):
    """The issue's `"w": "five"` row: the note names `Desk` and `b.w`, never
    the value — and the compensation still runs as before (the log keeps
    `w=five`; which compensations run does not change)."""
    config = {"Desk": {"b": {"w": "five", "t": "x"},
                       "p": {"$kind": "Slow", "$value": 3}}}
    proc = _recover_with(tmp_path, config)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert "config field `b.w` of `Desk`" in proc.stderr
    assert "five" not in proc.stderr          # the value is never named
    assert _log(tmp_path) == ["filed:T1", "withdrawn:T1 w=five"]


@needs_cordis
def test_a_missing_field_inside_a_record_is_noted(tmp_path):
    """The issue's `t` left out row: the note names `b.t`."""
    config = {"Desk": {"b": {"w": 1},
                       "p": {"$kind": "Slow", "$value": 3}}}
    proc = _recover_with(tmp_path, config)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert "config field `b.t` of `Desk` is missing" in proc.stderr
    assert _log(tmp_path) == ["filed:T1", "withdrawn:T1 w=1"]


@needs_cordis
def test_a_wrong_variant_payload_is_noted_on_its_field(tmp_path):
    """The issue's `"$value": "five"` row: the note names the variant's own
    field `p`, not a `$value` path, and never the value."""
    config = {"Desk": {"b": {"w": 1, "t": "x"},
                       "p": {"$kind": "Slow", "$value": "five"}}}
    proc = _recover_with(tmp_path, config)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert "config field `p` of `Desk`" in proc.stderr
    assert "five" not in proc.stderr
    assert _log(tmp_path) == ["filed:T1", "withdrawn:T1 w=1"]


@needs_cordis
def test_a_missing_nested_field_the_method_reads_is_noted(tmp_path):
    """The issue's `w` left out row: the compensation fails (the method reads
    `config.b.w`), and the note names `b.w` — where before nothing named the
    field at all."""
    config = {"Desk": {"b": {"t": "x"},
                       "p": {"$kind": "Slow", "$value": 3}}}
    proc = _recover_with(tmp_path, config)
    assert proc.returncode == 1
    assert "config field `b.w` of `Desk` is missing" in proc.stderr
    assert _log(tmp_path) == ["filed:T1"]


@needs_cordis
def test_a_valid_table_gets_no_note(tmp_path):
    """FALSE POSITIVE control: the unchanged table boots and recovers clean,
    with no note on stderr."""
    proc = _recover_with(tmp_path, BASE_CONFIG)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert proc.stderr == ""
    assert _log(tmp_path) == ["filed:T1", "withdrawn:T1 w=1"]


# ===========================================================================
# the walker's breadth, unit level
# ===========================================================================

TYPES = {
    "Box": {"params": [], "kind": "record",
            "fields": {"w": "Int", "t": "Str", "nick": "Opt[Str]"}},
    "Outer": {"params": [], "kind": "record", "fields": {"inner": "Box"}},
    "Pace": {"params": [], "kind": "variant",
             "cases": [{"name": "Fast", "payload": None},
                       {"name": "Slow", "payload": "Int"}]},
}


def _notes(value, declared, path="b"):
    # imported at call time, so a base without the walker fails these tests
    # with an ImportError at call rather than erroring the whole file's
    # collection — the integration tests above must still run and fail on
    # their assertions
    from revl.recover_binding import _nested_config_notes

    return _nested_config_notes({"types": TYPES}, "Desk", path, value, declared)


def test_a_record_inside_a_record_notes_the_dotted_path():
    notes = _notes({"inner": {"w": "five", "t": "x"}}, "Outer")
    assert notes == ["config field `b.inner.w` of `Desk` does not fit its "
                     "declared type `Int`"]


def test_an_optional_record_field_left_out_is_not_noted():
    assert _notes({"w": 1, "t": "x"}, "Box") == []


def test_a_list_element_misfit_notes_the_field_not_the_index():
    notes = _notes([1, "five"], "List[Int]", path="ns")
    assert notes == ["config field `ns` of `Desk` does not fit its declared "
                     "type `Int`"]


def test_a_map_value_misfit_notes_the_field_never_the_key():
    # a map key may be a credential: the note keeps the field's own path
    notes = _notes({"secret-key": "five"}, "Map[Str, Int]", path="m")
    assert notes == ["config field `m` of `Desk` does not fit its declared "
                     "type `Int`"]
    assert "secret-key" not in notes[0]


def test_a_nested_null_where_a_scalar_is_declared_is_noted():
    notes = _notes({"w": None, "t": "x"}, "Box")
    assert notes == ["config field `b.w` of `Desk` is `null`, which does not "
                     "fit `Int`"]


def test_a_valid_nested_value_gets_no_note():
    assert _notes({"w": 1, "t": "x", "nick": "p"}, "Box") == []
    assert _notes({"$kind": "Fast"}, "Pace", path="p") == []
    assert _notes({"$kind": "Slow", "$value": 3}, "Pace", path="p") == []
