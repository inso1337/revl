"""issue #4025 — `revl run` keeps the host trace out of stdout on request, and
bounds one printed host trace line.

WHAT WAS WRONG. `revl run` installs a trace sink on every run
(`src/revl/run.py`, `runtime.set_trace(self._on_host)`) and prints each host
event as a `  host   | <subject> | <detail>` line with the whole key or item
interpolated (`backends/python/runtime.py`: `Map.insert` records
`f"{self._tag}.insert {key}"`, a pool records its whole url, a config line
records the whole table). A program that keeps a Map keyed by long text
prints that text on every insert: the issue's program wrote 3.7 GB in a few
days, 99.99% of it `map#N.insert` lines averaging 5.3 KB. There was no switch
to leave the host trace out of stdout, and no bound on one line.

WHAT HOLDS NOW. `--quiet-trace` leaves every `host` channel line out of
stdout — the lifecycle (`fiber`), load and `call` result lines stay, so a
long-running program's log holds its own output. A host line whose subject or
detail is longer than 300 characters is cut where the console prints it, with
the original length shown. The bound is on the PRINTED line only: the event
itself still reaches every other sink (the WAL, replay, trace observers) in
full, and a short line is byte-identical to before.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the py tier needs the cordis-py runtime (backends/python/setup.sh)",
)

# the issue's 5 KB map key, inserted on every poll
KEY = "k" * 5000

# one printed host line may hold the 300-character head of the detail plus
# the length note; the prefix (`  host   | <subject> | `) is ~31 characters
MAX_PRINTED_LINE = 400

CACHE = """service Cache {
  fn put(key: Str, value: Str)
  fn get(key: Str) -> Opt[Str]
}

component UserCache provides cache: Cache {
  let store = effect Map.new() undo store.drop()

  provide cache {
    fn get(key) = store.get(key)
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
    }
  }
}
"""

POOL = """service Database {
  fn query(sql: Str) -> List[Row]
}

component PgDatabase provides db: Database {
  config { url: Str }
  let pool = effect Pool.open(config.url, 4) undo pool.close()

  provide db {
    fn query(sql) = pool.query(sql)
  }
}
"""

DEADLINE_S = 120


def _run(tmp_path, composition, *flags, repl="", config=None):
    rvl = tmp_path / "app.rvl"
    rvl.write_text(composition, encoding="utf-8")
    cmd = [sys.executable, "-m", "revl", "run", *flags]
    if config is not None:
        cfg = tmp_path / "cfg.toml"
        cfg.write_text(config, encoding="utf-8")
        cmd += ["--config", str(cfg)]
    cmd.append(str(rvl))
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    proc = subprocess.run(cmd, input=repl, capture_output=True, text=True,
                          cwd=str(tmp_path), env=env, timeout=DEADLINE_S)
    return proc.returncode, proc.stdout


def _host_lines(out):
    # a host event that fires while the REPL waits on a line is printed right
    # after the `revl> ` prompt, on the same line
    lines = []
    for line in out.splitlines():
        if line.startswith("revl> "):
            line = line[len("revl> "):]
        if line.startswith("  host   |"):
            lines.append(line)
    return lines


def test_quiet_trace_keeps_the_host_trace_out_of_stdout(tmp_path):
    repl = f'cache.put("{KEY}", "v")\ncache.get("{KEY}")\n:q\n'
    code, out = _run(tmp_path, CACHE, "--quiet-trace", repl=repl)
    assert code == 0, out
    assert _host_lines(out) == [], out
    # the operator lines stay: the log still holds the run's own output
    assert "== live" in out, out
    assert "  fiber  |" in out, out
    assert "  call   | =>" in out, out  # the get() result


def test_one_host_line_is_capped_with_its_length_shown(tmp_path):
    repl = f'cache.put("{KEY}", "v")\n:q\n'
    code, out = _run(tmp_path, CACHE, repl=repl)
    assert code == 0, out
    lines = _host_lines(out)
    insert = [line for line in lines if "map#1.insert" in line]
    remove = [line for line in lines if "map#1.remove" in line]
    assert len(insert) == 1 and len(remove) == 1, out
    for line in insert + remove:
        assert len(line) <= MAX_PRINTED_LINE, (
            f"one host line is still kilobytes ({len(line)} chars)")
        assert f"[{len(KEY)} chars total]" in line, line
    # a short line is byte-identical to before the cap
    assert "  host   | map#1.new         |" in out, out


def test_cap_helper_boundary():
    from revl.run import _HOST_TRACE_DETAIL_MAX, _cap_host_trace_detail
    assert _cap_host_trace_detail("") == ""
    at_bound = "k" * _HOST_TRACE_DETAIL_MAX
    assert _cap_host_trace_detail(at_bound) == at_bound  # at the bound: unchanged
    over = "k" * (_HOST_TRACE_DETAIL_MAX + 1)
    capped = _cap_host_trace_detail(over)
    assert capped.startswith(at_bound)
    assert f"[{_HOST_TRACE_DETAIL_MAX + 1} chars total]" in capped
    # the printed line is bounded by a constant whatever the event holds
    assert len(_cap_host_trace_detail("k" * 100000)) <= _HOST_TRACE_DETAIL_MAX + 32


def test_quiet_trace_is_refused_where_its_own_runner_prints(tmp_path):
    # a --placement run or another --backend prints host events through its
    # own runner, which does not honor the flag: refused loudly (exit 2),
    # never silently ignored
    for flags in (("--placement", "place.toml"), ("--backend", "rust")):
        code, out = _run(tmp_path, CACHE, "--quiet-trace", *flags)
        assert code == 2, (flags, out)


def test_boot_time_host_lines_are_capped_and_quiet_trace_silences_them(tmp_path):
    url = "postgres://" + "k" * (len(KEY) - len("postgres://"))
    config = f'[PgDatabase]\nurl = "{url}"\n'
    code, out = _run(tmp_path, POOL, "--once", config=config)
    assert code == 0, out
    lines = _host_lines(out)
    # the config line, the pool open and the pool close each printed the
    # whole 5 KB url before the cap
    assert len(lines) == 3, out
    for line in lines:
        assert len(line) <= MAX_PRINTED_LINE, (
            f"one host line is still kilobytes ({len(line)} chars)")
        assert "chars total]" in line, line
    code, out = _run(tmp_path, POOL, "--once", "--quiet-trace", config=config)
    assert code == 0, out
    assert _host_lines(out) == [], out
    assert "no residue" in out, out
