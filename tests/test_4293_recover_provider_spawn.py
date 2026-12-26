"""Issue #4293: `revl recover` could not use a provider that spawns a
component. The sub-composition recover loads was cut to the provider closure
(components that provide the WAL's open keys, plus what they `require`), so a
template a booted component's bodies `spawn` was not DEFINED in the emitted
module: booting the provider failed with `NameError: name 'Wk' is not
defined` (activation-body spawn), or the compensation call failed inside the
method that spawns (provide-method spawn) and the failure was only counted in
the residue proof, never named.

The fix (src/revl/recover_binding.py):

- the loaded sub-composition also defines every template a booted component's
  bodies spawn, transitively, activation and provide-method bodies alike —
  templates stay out of the load order, so they are defined but never plugged
  standalone, and their config still comes from the spawner;
- the would-reactivate refusal walks the same activation-body spawn tree, so
  booting a provider whose spawned template's activation crosses is still
  refused rather than re-crossing the boundary a second time;
- a compensation the runtime replayed and that RAISED is named in the output
  with its error (`runtime.replay_descriptors` hands the scrubbed residue
  error back through the binding), where it was previously only counted.

These tests drive the issue's own reproduction end to end: a real `revl run`
that SIGKILLs itself, then a real `revl recover --composition`.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the WAL is written by a live cordis-py composition; install the "
           "pinned fork with `sh backends/python/setup.sh`")


def _host(line: str) -> str:
    return (f"    import os\n"
            f"    with open(os.environ['REVL_R_LOG'], 'a', encoding='utf-8') as f:\n"
            f"        f.write({line} + chr(10))\n"
            f"    return None\n")


def _head(tell_body: str) -> str:
    return f"""
extern emission fn tell(line: Str) -> Unit = @py {{
{tell_body}}}
type Gone = {{ at: Str }}
extern pure fn back(g: Gone) -> Unit = @py {{
    return None
}}
extern witnessed[proc] fn die() -> Result[Gone, Gone] undo back(result) = @py {{
    import os, signal
    os.killpg(os.getpgrp(), signal.SIGKILL)
}}
service Tickets {{
  emission fn file(t: Str)
  emission fn withdraw(t: Str)
}}
component Wk {{
  config {{ k: Int }}
}}
"""


_TELL_WRITES = _host("line")

#: A `tell` that RAISES on the compensation's line: the host body fails, so
#: the compensation fails.
_TELL_RAISES = (
    "    import os\n"
    "    if line.startswith(\"withdrawn\"):\n"
    "        raise RuntimeError(\"disk gone\")\n"
    + _host("line"))

#: The issue's first program: the spawn sits in Desk's ACTIVATION body.
SPAWN_IN_ACTIVATION = _head(_TELL_WRITES) + """
component Desk provides tickets: Tickets {
  config { prefix: Str }
  let w = effect spawn Wk with { k: 1 } undo w.dispose()
  provide tickets {
    fn file(t) { emit tell("filed:" + config.prefix + t) }
    fn withdraw(t) { emit tell("withdrawn:" + config.prefix + t) }
  }
}
component Agent requires tickets: Tickets {
  emit tickets.file("T1") compensate tickets.withdraw("T1")
  effect die()
}
"""

#: The issue's second program: the same spawn moved INTO `withdraw`, before
#: its `emit`. Desk boots; the compensation call itself spawns.
SPAWN_IN_METHOD = _head(_TELL_WRITES) + """
component Desk provides tickets: Tickets {
  config { prefix: Str }
  provide tickets {
    fn file(t) { emit tell("filed:" + config.prefix + t) }
    fn withdraw(t) {
      let w = effect spawn Wk with { k: 1 } undo w.dispose()
      emit tell("withdrawn:" + config.prefix + t)
    }
  }
}
component Agent requires tickets: Tickets {
  emit tickets.file("T1") compensate tickets.withdraw("T1")
  effect die()
}
"""

#: A compensation whose host body RAISES: recover must name the call and the
#: error, not only count a compensation-residue in the proof.
RAISING_WITHDRAW = _head(_TELL_RAISES) + """
component Desk provides tickets: Tickets {
  config { prefix: Str }
  let w = effect spawn Wk with { k: 1 } undo w.dispose()
  provide tickets {
    fn file(t) { emit tell("filed:" + config.prefix + t) }
    fn withdraw(t) { emit tell("withdrawn:" + config.prefix + t) }
  }
}
component Agent requires tickets: Tickets {
  emit tickets.file("T1") compensate tickets.withdraw("T1")
  effect die()
}
"""

#: The spawned template's own ACTIVATION crosses the boundary: booting the
#: provider would make that crossing a second time, so recover must refuse
#: (would-reactivate), naming the template — not re-cross it.
CROSSING_TEMPLATE = SPAWN_IN_ACTIVATION.replace(
    "component Wk {\n  config { k: Int }\n}",
    'component Wk {\n  config { k: Int }\n  emit tell("wk-boot")\n}')


def _revl(args: list, cwd: Path) -> subprocess.CompletedProcess:
    code = ("import sys\nfrom revl.__main__ import main\n"
            f"sys.exit(main({args!r}))\n")
    path = os.pathsep.join(p for p in (str(ROOT / "src"),
                                       os.environ.get("PYTHONPATH")) if p)
    env = dict(os.environ, REVL_R_LOG=str(cwd / "world.log"), PYTHONPATH=path)
    return subprocess.run([sys.executable, "-c", code], cwd=str(cwd), env=env,
                          capture_output=True, text=True, timeout=600,
                          start_new_session=True)


def _crash_and_recover(tmp_path: Path, composition: str) -> tuple:
    """Run the composition to its SIGKILL, then recover; return
    `(recover_proc, log_lines)`."""
    (tmp_path / "m.rvl").write_text(composition, encoding="utf-8")
    (tmp_path / "host.json").write_text('{"Desk": {"prefix": "p-"}}',
                                         encoding="utf-8")
    proc = _revl(["run", "m.rvl", "--wal", "run.wal", "--config", "host.json"],
                 tmp_path)
    assert proc.returncode == -9, proc.stdout[-3000:] + proc.stderr[-3000:]
    proc = _revl(["recover", "--wal", "run.wal", "--composition", "m.rvl",
                  "--config", "host.json"], tmp_path)
    log = (tmp_path / "world.log").read_text(encoding="utf-8").splitlines()
    return proc, log


@needs_cordis
def test_recover_boots_a_provider_whose_activation_spawns_a_component(tmp_path):
    """The issue's first program: the spawn is in Desk's activation body.
    Recover loads the template along with the provider, so the compensation
    runs and the log ends with `withdrawn:p-T1`, exit 0."""
    proc, log = _crash_and_recover(tmp_path, SPAWN_IN_ACTIVATION)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert log == ["filed:p-T1", "withdrawn:p-T1"]
    assert "ran      compensation" in proc.stdout


@needs_cordis
def test_recover_boots_a_provider_whose_method_spawns_a_component(tmp_path):
    """The issue's second program: the spawn is inside `withdraw`. Desk boots,
    the compensation call spawns the template and completes — exit 0."""
    proc, log = _crash_and_recover(tmp_path, SPAWN_IN_METHOD)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert log == ["filed:p-T1", "withdrawn:p-T1"]


@needs_cordis
def test_a_compensation_that_fails_is_named_with_its_error(tmp_path):
    """A compensation the runtime replayed and that raised is named in the
    output WITH the error — previously it was only counted in the residue
    proof ("1 compensation-residue"), naming neither the call nor the
    reason."""
    proc, log = _crash_and_recover(tmp_path, RAISING_WITHDRAW)
    assert proc.returncode == 1
    assert log == ["filed:p-T1"]          # the raising body wrote nothing
    assert "tickets.withdraw('T1')" in proc.stdout
    assert ("raised when the runtime replayed it: RuntimeError: disk gone"
            in proc.stdout)


@needs_cordis
def test_a_spawned_template_whose_activation_crosses_is_not_recrossed(tmp_path):
    """Booting the provider would run the spawned template's activation, which
    crosses `tell` — the WAL already holds that crossing, so recover refuses
    (would-reactivate), naming the template, and the log gains no second
    `wk-boot` line."""
    proc, log = _crash_and_recover(tmp_path, CROSSING_TEMPLATE)
    assert proc.returncode == 1
    assert log == ["wk-boot", "filed:p-T1"]   # no second crossing
    assert "reaching `tickets` needs Wk" in proc.stdout
    assert "crosses tell" in proc.stdout
    assert "reactivation-residue" in proc.stdout
