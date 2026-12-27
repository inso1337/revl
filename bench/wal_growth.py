#!/usr/bin/env python3
"""WAL growth and recovery benchmark (live-path load coverage, first slice).

The performance audit of 2026-10-09 measured the compiler and admission paths
and left the live session paths unmeasured. This script covers the first item
of its missing coverage: how the durable write-ahead log grows and how long it
takes to recover from it. It needs no network, no second process and no
cordis runtime.

For each size N it writes N synthetic boundary effects through the REAL py
writer (`backends/python/replay.py`'s `WriteAheadLog.record_boundary`, which
flushes and fsyncs every record, exactly as a run does), with no
`activation-complete` marker, so the log is the crash case recovery exists for.
It then reports:

* bytes on disk, and bytes per effect (the header is excluded);
* append latency: median and p99 over all appends, and the median of the first
  and last 10% of appends, so growth of the per-append cost with log length is
  visible;
* `read_wal` time: parsing the log back through the tier-agnostic reader;
* recovery time: `revl.recovery.recover`, the function `revl recover` calls,
  rolling the N reconstructible inverses back against an in-memory `DictWorld`.
  Process start-up and CLI parsing are excluded.

Each inverse is declared idempotent (`undo_idempotent=True`), so recovery
replays it freely and appends no per-inverse fence: the timed recovery reads the
log and runs N inverses, and the WAL under measurement is not rewritten by it.

The figures are a BASELINE, not a pass/fail gate: fsync cost depends on the
filesystem and the machine, so treat a number as meaningful only once two runs
on a quiet machine agree. The 1,000,000-record size holds every parsed record
in memory during recovery; pass `--sizes` to skip it on a small machine.

Usage:
  python3 bench/wal_growth.py                          # 10k, 100k and 1M records
  python3 bench/wal_growth.py --sizes 10000,100000     # chosen sizes
  python3 bench/wal_growth.py --dir /path/on/the/disk  # where the WAL is written
  python3 bench/wal_growth.py --write                  # write results/wal-growth.md

`measure_one()` and `measure()` are imported by tests/test_wal_growth_bench.py,
so the guard test runs the same code at a small size.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

BENCH = Path(__file__).resolve().parent
ROOT = BENCH.parent
sys.path.insert(0, str(ROOT / "src"))
_BACKEND = str(ROOT / "backends" / "python")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import replay  # noqa: E402
from revl.recovery import DictWorld, recover  # noqa: E402
from revl.wal import read_wal  # noqa: E402

DEFAULT_SIZES = (10_000, 100_000, 1_000_000)
COMPONENT = "Store"


def _percentile(sorted_samples: list, fraction: float) -> float:
    n = len(sorted_samples)
    return sorted_samples[min(n - 1, int(n * fraction))]


def _append_effects(wal, n: int) -> list:
    """Append N boundary effects and return each append's latency in ms."""
    samples = []
    for i in range(n):
        t0 = time.perf_counter()
        wal.record_boundary(
            COMPONENT, f"create scratch {i}", resource="File",
            inverse_op={"receiver": "fs", "method": "unlink",
                        "args": [f"/bench/wal/{i}.tmp"]},
            undo_idempotent=True)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return samples


def measure_one(n: int, directory: str) -> dict:
    """Write an N-effect crash WAL in ``directory``, read it back and recover
    from it. The WAL file is removed afterwards."""
    if n < 1:
        raise ValueError(f"a WAL size is a positive record count, got {n!r}")
    path = os.path.join(directory, f"wal-growth-{n}.wal")
    if os.path.exists(path):
        os.remove(path)
    try:
        wal = replay.WriteAheadLog(path, ir={}, generation=1).open()
        try:
            header_bytes = os.path.getsize(path)
            samples = _append_effects(wal, n)
        finally:
            wal.close()  # no commit_activation(): the crash case
        size = os.path.getsize(path)

        t0 = time.perf_counter()
        loaded = read_wal(path)
        read_s = time.perf_counter() - t0
        effects = sum(1 for r in loaded["records"] if r.get("record") == "effect")
        assert effects == n, f"expected {n} effect records, read {effects}"

        t0 = time.perf_counter()
        report = recover(path, world=DictWorld())
        recover_s = time.perf_counter() - t0
        assert report["verdict"] == "rolled-back", report["verdict"]
        assert len(report["ran"]) == n, (len(report["ran"]), n)
    finally:
        if os.path.exists(path):
            os.remove(path)

    tenth = max(1, n // 10)
    ordered = sorted(samples)
    return {
        "records": n,
        "bytes": size,
        "bytes_per_effect": (size - header_bytes) / n,
        "append_median_ms": statistics.median(ordered),
        "append_p99_ms": _percentile(ordered, 0.99),
        "append_first_tenth_median_ms": statistics.median(samples[:tenth]),
        "append_last_tenth_median_ms": statistics.median(samples[-tenth:]),
        "append_total_s": sum(samples) / 1000.0,
        "read_s": read_s,
        "recover_s": recover_s,
    }


def measure(sizes=DEFAULT_SIZES, directory: "str | None" = None) -> list:
    """Run :func:`measure_one` for each size, in a fresh temporary directory
    unless ``directory`` names one."""
    own = directory is None
    where = tempfile.mkdtemp(prefix="revl-wal-growth-") if own else directory
    try:
        return [measure_one(n, where) for n in sizes]
    finally:
        if own:
            shutil.rmtree(where, ignore_errors=True)


def _machine() -> str:
    cpu = platform.processor() or platform.machine()
    return (f"{platform.system()} {platform.release()} · {cpu} · "
            f"Python {platform.python_version()}")


def render_table(rows: list) -> str:
    lines = [
        "| records | bytes | bytes/effect | append median | append p99 "
        "| append median, first 10% | append median, last 10% "
        "| read_wal | recover |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['records']:,} | {r['bytes']:,} | {r['bytes_per_effect']:.1f} "
            f"| {r['append_median_ms']:.3f} ms | {r['append_p99_ms']:.3f} ms "
            f"| {r['append_first_tenth_median_ms']:.3f} ms "
            f"| {r['append_last_tenth_median_ms']:.3f} ms "
            f"| {r['read_s']:.3f} s | {r['recover_s']:.3f} s |")
    return "\n".join(lines)


def render_md(rows: list) -> str:
    return f"""# WAL growth and recovery

How the durable write-ahead log grows and how long recovery from it takes, for
N synthetic boundary effects written through the real py writer (each record
flushed and fsynced) and recovered as a crash (no `activation-complete`).

These figures are a baseline, not a pass/fail gate, until two runs on a quiet
machine agree.

## Result

{render_table(rows)}

- **bytes/effect** excludes the header line.
- **append** is one `WriteAheadLog.record_boundary` call, fsync included.
- **read_wal** parses the log through the tier-agnostic reader.
- **recover** is `revl.recovery.recover` against an in-memory `DictWorld`,
  rolling back N idempotent inverses; process start-up is excluded.

## Methodology

- **Machine:** {_machine()}
- **Scenario:** defined in `bench/wal_growth.py`.

## Re-run

```
python3 bench/wal_growth.py            # print the figures
python3 bench/wal_growth.py --write    # rewrite this file
```
"""


def _sizes(text: str) -> tuple:
    try:
        sizes = tuple(int(part) for part in text.split(",") if part.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a comma-separated list of counts: {text!r}")
    if not sizes or any(n < 1 for n in sizes):
        raise argparse.ArgumentTypeError(f"sizes must be positive counts: {text!r}")
    return sizes


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sizes", type=_sizes, default=DEFAULT_SIZES,
                    help="comma-separated record counts (default 10000,100000,1000000)")
    ap.add_argument("--dir", default=None,
                    help="directory the WAL is written in (default: a temporary one)")
    ap.add_argument("--write", action="store_true",
                    help="rewrite bench/results/wal-growth.md")
    args = ap.parse_args()

    rows = []
    for n in args.sizes:
        rows.extend(measure((n,), args.dir))
        print(f"measured {n:,} records", file=sys.stderr)
    print(_machine())
    print(render_table(rows))
    if args.write:
        out = BENCH / "results" / "wal-growth.md"
        out.write_text(render_md(rows), encoding="utf-8")
        print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
