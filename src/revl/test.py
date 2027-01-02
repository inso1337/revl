"""`revl test` across tiers — roadmap item 4 / §3.

One source's `test` blocks, proven on every backend whose toolchain is
present. ``py`` keeps the original in-process runner; every other tier reuses
that backend's existing execution recipe (the same subprocess shapes the
per-tier suites use). A tier whose toolchain is absent is *skipped with a
reason* — a skipped tier is never reported as passing, and ``--all`` is the
portability assertion: it fails the run if any *available* tier fails.

``--all`` reports one verdict line per tier — ``pass`` / ``skip: reason`` /
``fail`` — and a ``summary: N pass, M skipped, K failed`` line, so a by-design
refusal (a lifecycle test on a tier that does not lower it yet, a missing
toolchain) reads as a skip, never as a regression (FR-5).

**Where the toolchain IS installed, a skip is a lie** (issue #266). "Absent
toolchain -> skip" is right on a laptop and wrong in a job that just ran
``npm ci``: there the skip means the provisioning broke, and a skip is green,
so the coverage vanishes without a mark on the dashboard. ``REVL_REQUIRE_TIERS``
names the tiers a job has provisioned; an absent-toolchain skip on one of those
becomes a FAILURE. See :class:`Absent` for why only *that* kind of skip flips,
and ``tests/test_env_gated_skips_run_somewhere.py`` for the check that every
tier test in ``tests/`` is actually run under the switch by some CI job.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

from ._paths import backends_root, stdlib_root
from .refusal import refusals
from .runner_signals import RunnerStopped, stop_on_signal

BACKENDS = backends_root()


# --- capturing a child's output (issue #2977) -------------------------------
#
# Every input this module hands a child is written as UTF-8, so every child's
# output is read back as UTF-8 as well, explicitly. A bare
# `subprocess.run(..., text=True)` decodes with the host's locale encoding and
# `errors="strict"`: on a host whose locale is a single-byte codepage, a tick
# or a box-drawing character in a child's output raised
# `UnicodeDecodeError: 'charmap' codec can't decode byte 0x9d` out of the
# capture, left `stdout`/`stderr` as `None`, and the next `result.stdout +
# result.stderr` then raised `TypeError`. That crash is upstream of every
# assertion, so the child's real result reached nobody: two composition targets
# were reported as failures naming no test at all.
#
# A decode error must therefore not be able to end the capture. The bytes are
# decoded with `errors="surrogateescape"`, which maps each byte that is not
# valid UTF-8 to one lone surrogate instead of raising, and `_decoded` then
# turns those surrogates into U+FFFD and counts them. Using the surrogates as
# the intermediate step is what makes the count exact: a lone surrogate has no
# UTF-8 encoding, so one in the decoded text can only have come from a byte
# that could not be decoded, never from the child printing U+FFFD itself. The
# count is reported against the child that produced it, so an undecodable byte
# is stated and attributed rather than silently swallowed, and the rest of the
# output still reaches the report.
_SURROGATE_ESCAPES = {code: 0xFFFD for code in range(0xDC80, 0xDD00)}


def _decoded(text: str) -> "tuple[str, int]":
    """*text* with every undecodable byte shown as U+FFFD, and how many.

    The input is the `errors="surrogateescape"` decoding of a child's output;
    the output is safe to print, compare and write anywhere.
    """
    # No `text or ""` guard: with `errors=` set on the capture no decode can
    # fail, so neither stream can be `None` any more, and a `None` reaching
    # here would be a new defect worth raising rather than one to absorb.
    clean = text.translate(_SURROGATE_ESCAPES)
    if clean == text:
        return (text, 0)
    return (clean, sum(1 for char in text if "\udc80" <= char <= "\udcff"))


def _undecodable_note(argv: list, count: int) -> str:
    """What is printed when a child's output was not valid UTF-8.

    Deliberately ASCII, including the name of the character it talks about: it
    is printed on the host that could not decode the byte, and a console on a
    single-byte codepage cannot encode U+FFFD either.
    """
    child = Path(str(argv[0])).name if argv else "the child"
    bytes_ = "byte that is" if count == 1 else "bytes that are"
    return (f"note: {child} printed {count} {bytes_} not valid UTF-8; "
            f"shown as U+FFFD in its output below")


def _reporting_cannot_crash() -> None:
    """Let the report's own streams survive a child's characters (issue #2977).

    Decoding the capture as UTF-8 is half of it. The text then goes to a
    console whose encoding is still the host's, and on a single-byte codepage
    that write is the same defect from the other side: a tick, a box-drawing
    character or the U+FFFD standing in for an undecodable byte has no cp1252
    encoding, so `print` raises `UnicodeEncodeError` and destroys the child's
    result exactly as the strict decode did, upstream of every assertion.

    `errors="backslashreplace"` on the two report streams makes that write
    unraisable and loses nothing a person needs: a character the console cannot
    encode is written as its own escape, so it is still visible and still
    identifies itself. A stream with no `reconfigure` (a plain replaced object,
    an in-memory stub) is left exactly as it is.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (OSError, ValueError, TypeError):  # pragma: no cover - not a file stream
            pass


def _captured(argv: list, returncode: int, stdout: str, stderr: str,
              ) -> subprocess.CompletedProcess:
    """One `CompletedProcess` whose output is decoded text, never `None`."""
    out, out_bad = _decoded(stdout)
    err, err_bad = _decoded(stderr)
    if out_bad or err_bad:
        print(_undecodable_note(argv, out_bad + err_bad))
    return subprocess.CompletedProcess(argv, returncode, out, err)


def _capture(argv: list, **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` for every child this module reads (issue #2977).

    The one place the capture's decoding is decided: UTF-8, and a byte that
    cannot be decoded is reported rather than raised.
    """
    result = subprocess.run(argv, capture_output=True, text=True,
                            encoding="utf-8", errors="surrogateescape",
                            **kwargs)
    return _captured(list(argv), result.returncode, result.stdout, result.stderr)


def _emitter(backend: str) -> types.ModuleType:
    """The backend emitter, from the one cached loader every caller of that tier
    shares (`placement.backend_emit_module`, issue #2204): one module and one
    `EmitError` per tier in the process, loaded under a unique name because a
    bare ``import emit`` would collide across backends. `BACKENDS` is passed so
    a repointed root is honoured. This site always cached its module, so the
    shared loader changes who else holds it and not how often it is loaded."""
    from .placement import backend_emit_module  # noqa: PLC0415 - off the compile graph

    return backend_emit_module(backend, root=BACKENDS)


def _emit_cached(backend: str, ir: dict, **kwargs):
    """`_emitter(backend).emit(ir, **kwargs)` with the emitted module kept in
    the compile cache (issue #3508 item 3): when the same IR was already
    emitted on this tier under an unchanged emitter, the source is read back
    instead of emitted again. Refusals raise exactly as `emit` raises them,
    and a result that is not JSON text is emitted fresh every call."""
    from .compile_cache import emitted_key, lookup_emitted, note_emitted  # noqa: PLC0415

    key = emitted_key(backend, ir, kwargs)
    if key is not None:
        cached = lookup_emitted(key)
        if cached is not None:
            return cached
    result = _emitter(backend).emit(ir, **kwargs)
    note_emitted(key, result)
    return result


def _fault(ir: dict, module=None) -> list:
    """The document's `fault test` units (docs/fault-tests.md)."""
    from .fault import fault_units  # noqa: PLC0415 — no cordis needed to *read* them

    return fault_units(ir, module)


def _without_fault_tests(ir: dict) -> dict:
    """*ir* minus its fault-test section, for a tier that cannot run them.

    The emitters refuse a document carrying `fault_tests` outright — that is
    the hard guarantee against a silent mis-emit.  A tier runner strips the
    section first and says so, so a document's ordinary `test` blocks still
    get their cross-tier proof instead of being taken down with it.
    """
    if not (ir.get("fault_tests") or []):
        return ir
    stripped = dict(ir)
    stripped.pop("fault_tests", None)
    return stripped


def _without_lifecycle_tests(ir: dict) -> dict:
    """*ir* with its `lifecycle test` blocks removed, keeping the plain `test`
    blocks.

    A `lifecycle test` is not a pure test unit — the wasm emitter refuses one
    by name (it drives a live composition, not a standalone Bool export). To
    lower the *component* modules a lifecycle test drives (and to still emit a
    document's ordinary `test` blocks), the wasm lifecycle driver strips the
    lifecycle section before `emit()`, then runs those tests against the live
    cordis-wasm runtime itself (see ``run_wasm`` / backends/wasm/lifecycle.py).
    """
    tests = ir.get("tests") or []
    if not any(t.get("lifecycle") for t in tests):
        return ir
    stripped = dict(ir)
    stripped["tests"] = [t for t in tests if not t.get("lifecycle")]
    return stripped


def _fault_note(ir: dict, tier: str) -> str:
    units = ir.get("fault_tests") or []
    note = ""
    if units:
        print(f"[{tier}] note: {len(units)} fault test(s) not run on this tier — "
              f"`fault test` runs on the py reference tier only (docs/fault-tests.md)")
        note += f"; {len(units)} fault test(s) skipped (py tier only)"
    from .fault import roundtrip_units  # noqa: PLC0415 — no cordis needed to count them

    rt = roundtrip_units(ir)
    if rt:
        n = sum(len(u["verified"]) for u in rt)
        print(f"[{tier}] note: {n} verified-effect round-trip(s) not run on this tier — "
              f"inverse round-trip testing runs on the py reference tier only "
              f"(docs/verified-effect.md)")
        note += f"; {n} verified-effect round-trip(s) skipped (py tier only)"
    from .fault import prop_units  # noqa: PLC0415 — no cordis needed to count them

    props = prop_units(ir)
    if props:
        print(f"[{tier}] note: {len(props)} prop test(s) not run on this tier — "
              f"property testing runs on the py reference tier only "
              f"(docs/prop-test.md)")
        note += f"; {len(props)} prop test(s) skipped (py tier only)"
    return note


def _passed(count: int) -> str:
    """The test count every tier's verdict leads with, in one shape (issue
    #2286): ``N test(s) passed``, the wording the py tier always printed."""
    return f"{count} test(s) passed"


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_VITEST_TESTS = re.compile(r"^\s*Tests\s+(.*)$", re.MULTILINE)
_VITEST_PASSED = re.compile(r"(\d+) passed")
_CARGO_RESULT = re.compile(r"^test result: .*?(\d+) passed;", re.MULTILINE)
_GO_PASS = re.compile(r"^--- PASS: ", re.MULTILINE)


def _vitest_passed(output: str) -> int | None:
    """Tests vitest reports passing in its ``Tests  N passed (M)`` summary, or
    None when the summary line is absent. Counted from what ran, never from the
    source's declared tests."""
    lines = _VITEST_TESTS.findall(_ANSI.sub("", output))
    if not lines:
        return None
    # the LAST `Tests` line: the summary prints after every test's own stdout
    passed = _VITEST_PASSED.search(lines[-1])
    # a summary of only skipped/todo tests has no `passed` part: nothing passed
    return int(passed.group(1)) if passed else 0


def _cargo_passed(output: str) -> int | None:
    """The ``test result: ok. N passed`` of the lib harness in one ``cargo test``
    run, or None when there is no result line. The first result line is the
    lib's unit tests; later ones are doc-tests, which are rustdoc's own units
    and not revl tests."""
    counts = _CARGO_RESULT.findall(output)
    return int(counts[0]) if counts else None


def _count_disagreement(tier: str, ran: int, ir: dict) -> str | None:
    """A failure message when the tool ran a different number of tests than the
    document has, else None. The collected units are `ir["tests"]` (plain and
    lifecycle); fault, round-trip and prop units are py-only and not in it."""
    collected = len(ir.get("tests") or [])
    if ran == collected:
        return None
    return (f"the {tier} tier ran {ran} test(s) but the document has {collected}; "
            f"a verdict that disagrees with the collected tests is not a pass")


def _go_passed(output: str) -> int:
    """Top-level tests ``go test -v`` reports as ``--- PASS``. A run with no
    such line ran no test, which is a real 0, so there is no unreadable case."""
    return len(_GO_PASS.findall(output))


class Absent(str):
    """A skip reason that means *the toolchain is not installed here*.

    A tier runner answers ``("skip", reason)`` for two different things, and
    telling them apart is the whole point of issue #266:

    * **the toolchain is absent** — no node_modules, no cargo, no JDK, no
      cordis-py. Nothing about the DOCUMENT caused it; run the same call on a
      machine that has the tier and it executes. That skip is an environment
      report, and a CI job that provisioned the tier must never see one.
    * **the tier refuses this document** — a `lifecycle test` the wasm
      substrate cannot express, a timer step java does not lower yet
      (``_timer_follow_on``). That is a by-design answer, correct on every
      machine, and it stays a skip forever.

    Only the first kind carries this marker, and only the first kind is turned
    into a failure by ``REVL_REQUIRE_TIERS``. It is a ``str`` subclass, so it
    formats, compares, prints and serializes exactly like the plain reason it
    replaces — nothing downstream has to know it exists.
    """

    __slots__ = ()


#: The switch that makes "this tier is not installed" a FAILURE rather than a
#: skip, for the tiers named in it (comma- or space-separated, or ``all``).
#:
#: Issue #266, and the third instance of the class behind roadmap items 430,
#: 433 and 445. A tier test skips wherever its toolchain is missing, a skip is
#: green, and so `test_payload_bind_scope_executes[ts]` reported success by
#: omission in every fresh worktree AND in every CI job that does not run
#: `npm ci` — while a real `TypeError: Cannot mix BigInt and other types` sat
#: under it. Nothing about the test said so: it reads like it executes on ts.
#:
#: A CI job that installs a tier sets this, and from then on that tier cannot
#: quietly go missing there. Unset (a laptop, a fresh worktree) keeps the
#: old, correct behaviour: an absent toolchain still skips with a reason.
#: `tests/test_env_gated_skips_run_somewhere.py` is what checks that the CI
#: half is actually wired, per test file and per tier.
REQUIRE_TIERS_ENV = "REVL_REQUIRE_TIERS"


def required_tiers() -> frozenset[str]:
    """The tiers ``REVL_REQUIRE_TIERS`` says must really run here."""
    raw = os.environ.get(REQUIRE_TIERS_ENV, "")
    names = {n for n in raw.replace(",", " ").split() if n}
    if "all" in names:
        return frozenset(_RAW_RUNNERS)
    return frozenset(names)


def _require(tier: str, runner):
    """Wrap *runner* so an ABSENT-toolchain skip fails when the tier is required."""

    def run(ir: dict, *args, **kwargs) -> tuple[str, str]:
        outcome, message = runner(ir, *args, **kwargs)
        if outcome == "skip" and isinstance(message, Absent) \
                and tier in required_tiers():
            return ("fail", (
                f"the {tier} tier is REQUIRED here ({REQUIRE_TIERS_ENV}) but its "
                f"toolchain is absent, so this test would have measured nothing "
                f"and reported green: {message}"))
        return outcome, message

    run.__name__ = f"run_{tier}"
    run.__qualname__ = run.__name__
    run.__doc__ = runner.__doc__
    return run


def _cordis_available() -> bool:
    """Can THIS interpreter import the cordis-py runtime? (Seam for tests —
    monkeypatch to simulate the missing-runtime environment.)"""
    return importlib.util.find_spec("cordis") is not None


_PY_RUNTIME_REMEDY = (
    "preflight: this document's py-tier tests drive the cordis-py runtime "
    "(a `lifecycle test`), which this interpreter does not have\n"
    "       set it up:  sh backends/python/setup.sh\n"
    "       then rerun:  revl test                                       # the documented happy path\n"
    "                    backends/python/.venv/bin/python -P -m revl test    # absolute-interpreter fallback (the `-P` is PYTHONSAFEPATH, issue #317)")


def _render_report(results: list, report: str, function_specs: list | None = None,
                   collected: int | None = None, ran: int | None = None) -> str:
    """Serialize per-test results for `--report json|tap` (py tier).

    ``function_specs`` (issue #2705) is the per-function outcome of the
    `ensures` clauses this run checked; a document without one renders the
    same JSON it did before.

    ``collected`` (issue #3508) is the number of named test units this
    compilation collected — the same number `--list` prints — and ``ran`` is
    how many ran, so a runner can check "every collected test ran" from this
    one call's output instead of paying for a second compile with
    `--list --filter`. Both are omitted when the caller does not pass them,
    which keeps the older payload byte-identical.
    """
    if report == "tap":
        lines = ["TAP version 13", f"1..{len(results)}"]
        for index, result in enumerate(results, 1):
            if result["status"] == "skip":
                # issue #3449: TAP's own directive for a skipped test
                lines.append(f"ok {index} - {result['name']} "
                             f"# SKIP {result.get('reason', '')}")
                continue
            mark = "ok" if result["status"] == "pass" else "not ok"
            lines.append(f"{mark} {index} - {result['name']} "
                         f"# time={result['duration_ms']:.2f}ms")
        return "\n".join(lines)
    payload = {
        "tests": results,
        "passed": sum(1 for r in results if r["status"] == "pass"),
        "failed": sum(1 for r in results if r["status"] == "fail"),
        "total": len(results),
    }
    skipped = sum(1 for r in results if r["status"] == "skip")
    if skipped:
        # issue #3449: present only when a test was skipped, so a skip-free
        # payload stays byte-identical
        payload["skipped"] = skipped
    if collected is not None:
        payload["collected"] = collected
    if ran is not None:
        payload["ran"] = ran
    if function_specs:
        payload["function_specs"] = function_specs
    return json.dumps(payload, indent=2)


def _function_spec_report(ir: dict, prop_entries: list,
                          prop_dossier: dict) -> list:
    """The `function_specs` section of a `revl test --report json` run.

    One row per fn whose `ensures` clause this run checked, carrying the spec
    and that run's result. `revl audit --spec-results` reads this section to
    list a function's spec next to its last recorded result
    (docs/function-specs.md). Each row carries the digest of the function,
    clause and file it checked, which the audit recomputes before it shows the
    recorded result."""
    from .audit_diff import function_spec_digest  # noqa: PLC0415

    by_name = {p.get("name"): p for p in prop_dossier.get("properties") or []}
    ir_units = {u.get("name"): u for u in ir.get("prop_tests") or []}
    rows = []
    for unit in prop_entries:
        function = unit.get("spec_of")
        if not function:
            continue
        result = by_name.get(unit.get("name")) or {}
        row = {"function": function, "spec": unit.get("spec"),
               "property": unit.get("name"),
               "status": result.get("status") or "unrun",
               "digest": function_spec_digest(
                   ir, ir_units.get(unit.get("name")) or unit)}
        if result.get("counterexample"):
            row["counterexample"] = result["counterexample"]
        rows.append(row)
    return rows


def run_py(ir: dict, verbose: bool = False, report: str = None) -> tuple[str, str]:
    """Exec the cordis-py output in-process (the original runner).

    SIGTERM and SIGINT stop the run by unwinding it (issue #3461): the first
    one raises `RunnerStopped` in whatever the main thread is running, so the
    running `lifecycle test` tears its composition down through the driver's
    own `finally` dispose loop, and the runner then exits 143 or 130. Any
    teardown that is a `finally` path (a test's deferred calls, a file-level
    fixture) is covered the same way; a fixture belongs in a `try/finally`
    around the test loop in `_run_py`, inside this handler's scope.
    """
    with stop_on_signal() as stop:
        finished: list = []
        try:
            return _run_py(ir, verbose, report, finished)
        except RunnerStopped:
            pass
    # under `--report` stdout carries the machine-readable payload only
    print(stop.line(f"after {len(finished)} test(s)"), flush=True,
          file=sys.stdout if report is None else sys.stderr)
    raise SystemExit(stop.exit_code)


def _run_py(ir: dict, verbose: bool, report: "str | None",
            finished: list) -> tuple[str, str]:
    """The py runner proper; ``finished`` collects each test's name as it ends.

    ``verbose`` appends a per-test duration to the one-line-per-test output the
    py tier already prints. ``report`` (``"json"`` or ``"tap"``) suppresses the
    human per-test lines and emits a machine-readable per-test report for the
    document's `test` blocks instead (fault/prop/round-trip units are separate
    and keep their own output).
    """
    emit = _emitter("python")
    backend_dir = str(BACKENDS / "python")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    # issue #3449: the skip sentinel is the shared runtime's `_RevlSkip` class
    # (backends/python/runtime.py, stdlib-only), caught by isinstance below:
    # the same module object the emitted module imports it from, so one class
    # identity per process. Imported here, after the path insert, lazily like
    # the fault helpers.
    from runtime import _RevlSkip as _SkipSentinel  # noqa: PLC0415
    from .fault import prop_units, roundtrip_units  # noqa: PLC0415 — no cordis to find them

    prop_entries = prop_units(ir)
    roundtrip_entries = roundtrip_units(ir)
    # A `prop test`'s body is pure — the emitter lowers and runs it standalone
    # (src/revl/fault.py) — so a document that is *only* prop tests has no base
    # module to emit; skip the base emit rather than trip the "no content" guard.
    base_emittable = any(ir.get(section) for section in
                         ("components", "types", "functions", "externs", "tests"))
    module = None
    entries: list = []
    if base_emittable:
        try:
            source = _emit_cached("python", ir)
        except refusals(emit) as error:
            # issue #1393. The five non-py runners below already report an emit
            # refusal as a tier failure; this one did not, so the same refusal
            # that reads `[rust] fail: emitter refused: ...` on rust reached the
            # author as a raw traceback on py. Same wording as its siblings, so
            # there is one rendering of this class of failure and not two.
            # `refusals(emit)` is this module's own `EmitError` and nothing
            # wider: an internal emitter fault must still surface as a traceback
            # rather than be dressed up as a refusal (issue #1406).
            return ("fail", f"emitter refused: {error}")
        # Preflight before any test runs. The py emitter imports cordis LAZILY,
        # inside each `lifecycle test` body (not at module scope — a document may
        # mix pure and lifecycle blocks), so exec succeeds on an interpreter
        # without the runtime and the absence used to surface per-test as
        # `FAIL <name>: ModuleNotFoundError ... 0 of N passed` — a stack-shaped
        # verdict for an environment problem whose remedy is one command
        # (findings-uxprobe.md, longest stall).
        if "from cordis import" in source and not _cordis_available():
            # An absent runtime is an environment skip, never a fail: the other
            # tiers treat a missing toolchain the same way, and `--all` must
            # not read as a regression because this interpreter lacks cordis-py
            # (FR-5; the module docstring's "toolchain absent -> skip" contract).
            return ("skip", Absent(_PY_RUNTIME_REMEDY))
        module = types.ModuleType("revl_test_module")
        # Register before exec: the emitter renders record types as @dataclass,
        # and dataclasses._process_class resolves each field via
        # sys.modules[cls.__module__] — an unregistered module raises
        # AttributeError on any file that declares a record type (CPython 3.12+).
        sys.modules[module.__name__] = module
        try:
            exec(compile(source, "<revl-test>", "exec"), module.__dict__)
        finally:
            sys.modules.pop(module.__name__, None)
        entries = getattr(module, "REVL_TESTS", None) or []
    fault_entries = _fault(ir, module)
    if not entries and not fault_entries and not roundtrip_entries and not prop_entries:
        if report is not None:
            print(_render_report([], report, collected=len(collected_tests(ir)), ran=0))
        return ("pass", _passed(0) + "; no tests emitted by the backend"
                f"; {len(collected_tests(ir))} collected")

    failures = 0
    skipped = 0  # issue #3449: tests a `skip` modifier skipped, never passes
    results = []  # per-test {"name", "status", "duration_ms"} for --report
    function_specs = []  # issue #2705: per-fn `ensures` outcomes for --report
    for name, test_fn in entries:
        started = time.perf_counter()
        try:
            test_fn()
        except AssertionError as error:
            failures += 1
            detail = str(error).strip() or "assertion failed"
            status = "fail"
        except _SkipSentinel as error:
            # issue #3449: a `skip` modifier fired before the body ran. Caught
            # by isinstance against the shared runtime's sentinel class, not by
            # a marker attribute: only the genuine sentinel skips, so a real
            # failure can never be masked as a skip (the review concern on
            # PR #4241: an arbitrary exception carrying a `_revl_skip`
            # attribute used to read as a skip here).
            detail = str(error)
            status = "skip"
        except Exception as error:  # noqa: BLE001 — the runner reports every failure
            failures += 1
            detail = f"{type(error).__name__}: {error}"
            status = "fail"
        else:
            detail = None
            status = "pass"
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        row = {"name": name, "status": status, "duration_ms": duration_ms}
        if status == "skip":
            row["reason"] = detail
            skipped += 1
        results.append(row)
        finished.append(name)
        if report is None:
            suffix = f" ({duration_ms:.2f}ms)" if verbose else ""
            if status == "pass":
                print(f"PASS {name}{suffix}")
            elif status == "skip":
                print(f"SKIP {name}: {detail}{suffix}")
            else:
                print(f"FAIL {name}: {detail}{suffix}")

    # The verdict leads with the TOTAL of every unit that ran (plain, fault,
    # round-trip, prop), the same rule as the wasm fold (issue #2286); the
    # per-kind segments follow. `summary[0]` is filled in at the end.
    ran_total = len(entries)
    summary = [""]
    # `--report` owns stdout for the test blocks; the fault/prop/round-trip
    # runners' banners would corrupt the machine-readable payload, so silence
    # them (their verdicts still feed the exit code unchanged).
    silent = (lambda _line: None) if report is not None else None
    if fault_entries:
        from .fault import run_fault_units  # noqa: PLC0415 — lazy: needs cordis

        try:
            fault_failures, fault_total = run_fault_units(ir, fault_entries, out=silent)
        except ModuleNotFoundError as error:
            # a fault test drives a real activation, so it needs the runtime
            # the plain `test` blocks do not; missing it is a skip, never a pass
            reason = (f"{len(fault_entries)} fault test(s) skipped "
                      f"(the cordis-py runtime is not installed: {error.name!r} missing — "
                      f"sh backends/python/setup.sh)")
            if not entries:
                if report is not None:
                    print(_render_report(results, report,
                                         collected=len(collected_tests(ir)),
                                         ran=len(results)))
                return ("skip", reason)
            summary.append(reason)
        else:
            failures += fault_failures
            ran_total += fault_total
            summary.append(
                f"{fault_total - fault_failures} of {fault_total} fault test(s) passed")

    if roundtrip_entries:
        from .fault import run_roundtrip_units  # noqa: PLC0415 — lazy: needs cordis

        try:
            rt_failures, rt_dossier = run_roundtrip_units(ir, roundtrip_entries, out=silent)
        except ModuleNotFoundError as error:
            # a round-trip drives a real activation+teardown, so it needs the
            # runtime the plain `test` blocks do not; missing it is a skip
            reason = (f"{len(roundtrip_entries)} verified-effect round-trip(s) skipped "
                      f"(the cordis-py runtime is not installed: {error.name!r} missing — "
                      f"sh backends/python/setup.sh)")
            if not entries and not fault_entries:
                if report is not None:
                    print(_render_report(results, report,
                                         collected=len(collected_tests(ir)),
                                         ran=len(results)))
                return ("skip", reason)
            summary.append(reason)
        else:
            failures += rt_failures
            rt_total = rt_dossier["counts"]["effects"]
            ran_total += rt_total
            summary.append(
                f"{rt_total - rt_failures} of {rt_total} verified-effect round-trip(s) held")

    if prop_entries:
        from .fault import run_prop_units  # noqa: PLC0415 — needs only the emitter

        prop_failures, prop_dossier = run_prop_units(ir, prop_entries, out=silent)
        failures += prop_failures
        prop_total = prop_dossier["counts"]["props"]
        ran_total += prop_total
        summary.append(
            f"{prop_total - prop_failures} of {prop_total} prop test(s) held")
        # issue #2705: the `--report json` record a `revl audit --spec-results`
        # reads back, one row per fn whose `ensures` clause this run checked.
        function_specs = _function_spec_report(ir, prop_entries, prop_dossier)

    if report is not None:
        print(_render_report(results, report,
                             function_specs=function_specs or None,
                             collected=len(collected_tests(ir)),
                             ran=ran_total))
    # issue #3508: the summary states how many tests were collected beside how
    # many ran, so a runner without `--report json` has the same liveness check
    # issue #3449: a skipped test ran no body, so it is counted apart from
    # the passes and never inside the "of N" total
    ran_total -= skipped
    summary[0] = (f"{ran_total - failures} of {ran_total} test(s) passed"
                  if failures else _passed(ran_total))
    if skipped:
        summary[0] += f", {skipped} skipped"
    summary.append(f"{len(collected_tests(ir))} collected")
    if failures:
        return ("fail", "; ".join(summary))
    if skipped and ran_total == 0:
        # issue #3449 skip-masking guard (PR #4241 review concern 1): every
        # test was skipped, so NO test body ran anywhere in this run, and a
        # green verdict would then prove nothing while hiding whatever the
        # skipped bodies would have shown. `skip` must not become a way to
        # make a red suite green, so the degenerate all-skipped run fails
        # loudly instead of passing. A mixed run (at least one body ran)
        # keeps the design doc's exit 0; the skipped count stays surfaced in
        # the summary and in --report json/tap either way.
        return ("fail", "; ".join(summary)
                + f"; all {skipped} test(s) were skipped and no test body ran: "
                  "a suite that executes nothing cannot pass (skip-masking "
                  "guard, issue #3449); unskip at least one test or remove it")
    return ("pass", "; ".join(summary))


# --- the ts tier's runtime contract (issue #295) ----------------------------
#
# `revl test --backend ts` runs the emitted module under VITEST. Everything
# that SHIPS runs it under plain node: `revl run --backend ts` and
# `revl run --placement` both spawn `["node", placement_runner.ts, spec]`
# (src/revl/placement.py). Measured on this repo's own vitest 4.1.10 against
# node 26, vitest additionally hands the module a CommonJS scope (`require`,
# `module`, `exports`, `__dirname`, `__filename`), vite's resolution
# (extensionless imports, `.js`->`.ts`, directory/index, attribute-less JSON)
# and full TypeScript (`enum`, `namespace`, parameter properties,
# `import x = require(...)`) — every one of which node refuses. The whole list
# and the contract it implies are in docs/ts-runtime-contract.md.
#
# So a green vitest run proved "this runs under vitest", never "this runs on
# the ts tier", and no gate could tell the two apart. It cost a downstream
# consumer a green 34/34 suite over `@ts` extern bodies calling bare
# `require(...)`, which are a `ReferenceError` on the emitted module.
#
# The fix keeps vitest — it is what reports a failing assertion legibly — and
# re-executes THE SAME GENERATED BYTES under plain node through
# backends/typescript/scripts/node-tier-runner.mjs, which resolves the
# specifier `vitest` to a shim carrying exactly the two names emit.py emits.
# A tier verdict is `pass` only when both agree.

# The node that can execute an emitted module the way the tier ships it needs
# (a) unflagged TypeScript type stripping and (b) `module.registerHooks`, the
# synchronous resolve hook the runner uses to point `vitest` at the shim.
# Type stripping is on by default from 22.18 and (on the 23 line) 23.6;
# registerHooks lands in 22.15 / 23.5. Below that the contract cannot be
# checked, and the tier says so rather than reporting vitest's verdict as the
# tier's.
def _node_can_run_emitted(version: "tuple[int, int] | None") -> bool:
    if version is None:
        return False
    if version[0] == 22:
        return version[1] >= 18
    return version >= (23, 6)


def _node_version() -> "tuple[int, int] | None":
    """(major, minor) of the node on PATH, or None when node is absent/broken."""
    import re  # noqa: PLC0415 — only this one function needs it

    if shutil.which("node") is None:
        return None
    try:
        probe = _capture(["node", "--version"], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.match(r"^v(\d+)\.(\d+)\.", probe.stdout.strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


# --- the ts tier's wall-clock bound (issue #2229) ---------------------------
#
# Each generated ts test module is executed by ONE `vitest run <file>`, and on
# the green path re-run under plain node. Both are wall-clock deadlines on a
# process whose runtime is a property of the HOST, not of the code under test:
# on an idle machine they finish in seconds, and on a loaded one a test that is
# still working is killed and reported as a failure. Measured on 2026-10-10 at
# a 15-minute load average around 12, two compositions reported
# `subprocess.TimeoutExpired ... timed out after 180 seconds`: timeouts, not
# assertion failures, and both passed on a quiet host.
#
# `REVL_TS_TIMEOUT` (seconds) raises the bound. The vitest bound INSIDE the run
# is derived from the SAME variable in backends/typescript/vitest.shared.ts, at
# the ratio the two literals already had (60/180), so an unset variable is
# byte-identical to the old behaviour and an exported one moves both. Keeping
# the inner bound strictly below the outer is deliberate: vitest then reports
# first, with the named test that ran out of time, instead of the outer bound's
# blunt kill of the whole run.
_TS_TIMEOUT_DEFAULT = 180
# One day. Beyond ~6.4M s the inner vitest value overflows Node's 2^31-1 ms
# timer limit (clamped to 1 ms) and a huge outer value overflows communicate().
_TS_TIMEOUT_MAX = 86400


class _TsTimeoutInvalid(ValueError):
    """``REVL_TS_TIMEOUT`` is not a positive integer (reported, not raised raw)."""


def _ts_timeout_seconds() -> int:
    """The ts tier's wall-clock bound in seconds (``REVL_TS_TIMEOUT``).

    Read at call time, not at import: the same `os.environ` this returns from is
    the one handed to the vitest child below, so the outer bound and the inner
    one `vitest.shared.ts` derives from it always come from one snapshot.
    """
    raw = os.environ.get("REVL_TS_TIMEOUT")
    if raw is None:
        return _TS_TIMEOUT_DEFAULT
    if re.fullmatch(r"[0-9]+", raw.strip()) and 0 < int(raw) <= _TS_TIMEOUT_MAX:
        return int(raw)
    raise _TsTimeoutInvalid(
        f"REVL_TS_TIMEOUT must be a positive integer number of seconds, "
        f"at most {_TS_TIMEOUT_MAX}, got {raw!r}")


def _composition_name(ir: dict) -> str:
    """Name the composition in a tier message (issue #2229).

    A verdict that says "the composition ran out of time" is only actionable if
    it also says WHICH composition: the caller's own log is the only other place
    the name appears, and the point of the message is that the caller does not
    have to go and correlate it. The name is the distinct source files the
    manifest was compiled from: what the caller named on the command line.
    """
    files = sorted({entry.get("file") for entry
                    in ((ir.get("manifest") or {}).get("components") or [])
                    if entry.get("file")})
    return ", ".join(files) if files else "the composition"


def _ts_foreground(argv: list, cwd: Path, timeout: int,
                   env: "dict | None" = None) -> subprocess.CompletedProcess:
    """`subprocess.run(..., capture_output=True)` that kills the process GROUP.

    A killed `vitest run` does not take its children with it: `subprocess.run`
    kills only the process it spawned, and a vitest fork worker survived its
    parent at PPID 1, 37% CPU, for ~7 minutes, with the generated workspace
    already deleted (issue #2229). So the child is put in its OWN session and
    the timeout path kills the whole group, the idiom
    `tools/hooks/pre-commit` already uses for a wedged suite.
    `start_new_session=True` makes the child the leader of that group, so its
    pid IS the group id, and no `getpgid` lookup is needed.
    """
    # issue #3461: SIGTERM or SIGINT to the runner is forwarded to the group
    # (with its own session a terminal Ctrl-C no longer reaches it) instead of
    # leaving it running. Measured on vitest 4.1.12: it exits on either signal
    # without running `afterEach`/`afterAll`, so on this tier the forward
    # stops the run but tears nothing down; teardown on a signal is a py-tier
    # guarantee. The handlers go in BEFORE the spawn: a signal that lands
    # while the child starts must still reach it.
    with stop_on_signal() as stop:
        process = None
        try:
            process = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True,
                                       encoding="utf-8", errors="surrogateescape",
                                       env=env, **_ts_group_spawn_kwargs())
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            # Any exit from the wait (the bound, a signal, ...) must take the
            # group down: SIGTERM first, SIGKILL after a grace period. Shielded,
            # so a signal during the grace is recorded and the SIGKILL still
            # runs; a recorded signal then wins over the bound's own failure.
            stop.shield()
            if process is not None:
                _ts_stop_group(process, max(5, timeout // 10))
            if stop.signum is None:
                raise
    if stop.signum is not None:
        print(stop.line("during the ts tier's vitest run (vitest runs no "
                        "teardown on a signal)"), flush=True)
        raise SystemExit(stop.exit_code)
    return _captured(list(argv), process.returncode, stdout, stderr)


def _ts_group_spawn_kwargs() -> dict:
    """Popen kwargs that make the child the root of a group that can be stopped.

    POSIX: its own session, so its pid is the group id. Windows has no
    sessions or `os.killpg`: a new process group instead, and the tree is
    ended with `taskkill /T` (see `_ts_signal_group`).
    """
    if hasattr(os, "killpg"):
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}


def _ts_signal_group(process: subprocess.Popen, force: bool) -> None:
    """End the child's process tree: SIGTERM or SIGKILL to the POSIX group,
    `taskkill /T` (plus `/F` when forced) to the tree on Windows. Raises
    OSError when it cannot signal; the caller falls back to the child alone."""
    if hasattr(os, "killpg"):
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        return
    command = ["taskkill", "/T", "/PID", str(process.pid)]
    if force:
        command.insert(1, "/F")
    done = subprocess.run(command, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, check=False, text=True,
                          encoding="utf-8", errors="surrogateescape")
    if force and done.returncode != 0:
        # e.g. access denied: let the caller end the leader directly so the
        # final `communicate()` cannot block on a child taskkill left alive.
        raise OSError(f"taskkill /F /T exited {done.returncode}")


def _ts_stop_group(process: subprocess.Popen, grace: int) -> None:
    """SIGTERM the child's group, then SIGKILL whatever is left after `grace`.

    The SIGKILL is sent even when the leader exited in time: a vitest fork
    worker can outlive its parent (issue #2229), and the group id still names it.
    On Windows the same two steps are `taskkill /T` then `taskkill /T /F`;
    taskkill without /F usually cannot stop a windowless node, so a Windows
    bound waits out the grace before the forced step.
    """
    try:
        _ts_signal_group(process, force=False)
    except OSError:
        process.terminate()
    try:
        process.communicate(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    try:
        _ts_signal_group(process, force=True)
    except OSError:
        if process.poll() is None:
            process.kill()
    process.communicate()


def _ts_timeout_message(ir: dict, bound: int) -> str:
    """The named failure a ts run reports when the bound fires (issue #2229).

    It has to read as "this ran out of time", not as an unnamed crash: the
    caller must be able to tell a bound-versus-host from a broken test, and be
    told which knob moves the bound.
    """
    return (f"{_composition_name(ir)} ran out of time under vitest: nothing "
            f"failed, the run was still working when the {bound}s bound fired. "
            f"On a loaded host raise it with REVL_TS_TIMEOUT=<seconds> (the "
            f"vitest bound inside the run is a third of it) and rerun")


def _ts_runtime_contract(path: Path) -> tuple[str, str]:
    """Re-run the module vitest just passed under PLAIN NODE.

    Returns ``("pass", note)``, ``("fail", reason)`` or ``("skip", reason)`` —
    a skip when this machine's node cannot execute an emitted module at all,
    which is unmeasured, never a pass.
    """
    version = _node_version()
    if not _node_can_run_emitted(version):
        # This is a TOOLCHAIN-ABSENCE skip, not a by-design refusal. When
        # PR #286 (issue #266) lands its `Absent` marker, wrap this reason in
        # it so `REVL_REQUIRE_TIERS=ts` makes it a failure in a job that has
        # provisioned the tier.
        shown = f"node {version[0]}.{version[1]}" if version else "no node on PATH"
        return ("skip", f"the ts runtime contract could not be checked ({shown}; "
                        f"needs >= 22.18 or >= 23.6) — vitest's verdict is not "
                        f"the tier's (docs/ts-runtime-contract.md)")
    runner = BACKENDS / "typescript" / "scripts" / "node-tier-runner.mjs"
    try:
        result = _ts_foreground(
            ["node", str(runner), str(path)], BACKENDS / "typescript",
            _ts_timeout_seconds(),
        )
    except subprocess.TimeoutExpired:
        return ("fail", "the emitted module did not terminate under plain node "
                        "(docs/ts-runtime-contract.md)")
    if result.returncode != 0:
        detail = (result.stderr + result.stdout).strip()
        print(detail)
        first = next((line for line in detail.splitlines() if line.strip()), "")
        return ("fail", f"vitest passed but the emitted module does not run under "
                        f"plain node — the runtime the ts tier ships on "
                        f"(docs/ts-runtime-contract.md): {first}")
    return ("pass", "; also executed under plain node (ts runtime contract)")


# vitest's own entry script (its package.json `bin`), run through node. The
# `node_modules/.bin/vitest` file npm writes beside it is a POSIX shell shim,
# which Windows cannot execute (WinError 193; the runnable ones there are
# `vitest.cmd`/`vitest.ps1`), so executing the entry through node is the one
# spelling that is the same on every platform (issue #1940).
VITEST_ENTRY = BACKENDS / "typescript" / "node_modules" / "vitest" / "vitest.mjs"
# The config `run_ts` hands vitest (#3508); backends/typescript/vitest.shared.ts
# says why it is not the compiler suite's vitest.config.ts.
VITEST_USER_CONFIG = BACKENDS / "typescript" / "vitest.user.config.ts"


def vitest_command() -> list[str] | None:
    """The argv prefix that runs vitest, or None when it is not installed or
    there is no node to run it with."""
    node = shutil.which("node")
    if node is None or not VITEST_ENTRY.is_file():
        return None
    return [node, str(VITEST_ENTRY)]


def run_ts(ir: dict) -> tuple[str, str]:
    """Emit the v3 test blocks and run them under the backend's vitest, then
    re-run the same module under plain node (issue #295, above)."""
    vitest = vitest_command()
    if vitest is None:
        return ("skip", Absent(
            "vitest not installed (`cd backends/typescript && npm ci`), or no "
            "node on PATH"))
    try:
        _ts_timeout_seconds()
    except _TsTimeoutInvalid as error:
        return ("fail", str(error))
    note = _fault_note(ir, "ts")
    try:
        # issue #3454: the test tier tolerates an extern with no `@ts` body
        # that no selected test reaches — the py tier runs the same selection
        # — so the emitter stubs those instead of refusing the whole module;
        # an extern a selected test DOES reach still refuses at emit time.
        source = _emit_cached(
            "typescript", _without_fault_tests(ir),
            runtime_import="../../runtime.ts",
            tolerate_unreached_externs=True)
    except Exception as error:  # noqa: BLE001 — an emit refusal is a tier failure
        return ("fail", f"emitter refused: {error}")
    generated = BACKENDS / "typescript" / "tests" / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    path = generated / f"revl_test_{os.getpid()}.test.ts"
    try:
        # item 410 two-root scheme: a stdlib-origin `@ts ref` thunk (e.g. every
        # stdlib/fs.rvl consumer since item 410 stage 5) resolves lazily, at
        # first call, against `globalThis.__REVL_STDLIB_REF_ROOT__` — the
        # install tree — and throws loudly when it is unset (backends/
        # typescript/emit.py's `_revl_ref_path_stdlib`). Every OTHER ts runner
        # sets this before any host call can run: the node placement runner
        # self-derives it two directories up from its own location
        # (backends/typescript/placement_runner.ts), and `revl run --backend
        # ts` passes the same value explicitly (src/revl/run_ts.py's
        # `stdlibRefRoot: str(stdlib_root().parent)`). This runner has no
        # separate boot process to stamp the global on — it hands the emitted
        # test module straight to vitest — so it stamps it as the first
        # statement of the generated file itself, computed the same way
        # run_ts.py does (`stdlib_root().parent`) rather than re-deriving a
        # relative path in JS: the generated file's own directory depth is
        # this function's implementation detail, so a JS-side relative
        # derivation (as backends/typescript/tests/ts_witnessed_fs.test.ts
        # hand-writes for its fixed location) would be one more thing to keep
        # in sync. The assignment runs during module evaluation, before any
        # `it()`/`test()` body executes, so it is set well before a lazy ref
        # thunk's first call regardless of where it sits relative to the
        # generated file's own `import` lines. Harmless when the composition
        # has no stdlib ref.
        stdlib_ref_root_stmt = (
            "(globalThis as any).__REVL_STDLIB_REF_ROOT__ = "
            f"{json.dumps(str(stdlib_root().parent))}\n\n"
        )
        path.write_text(stdlib_ref_root_stmt + source, encoding="utf-8")
        bound = _ts_timeout_seconds()
        try:
            result = _ts_foreground(
                # The user config, not the compiler suite's vitest.config.ts:
                # that one re-emits every fixture module through emit.py before
                # collection, which this one generated module never needs and
                # which was most of the fixed cost of each call (#3508).
                [*vitest, "run", "--config", str(VITEST_USER_CONFIG), str(path)],
                BACKENDS / "typescript", bound,
                # Only vitest.config.ts runs emit.py (through REVL_PYTHON,
                # #2892); the user config does not, so this is a harmless
                # hand-off kept for a config that someday does.
                env={**os.environ, "CI": "1",
                     "REVL_PYTHON": os.environ.get("REVL_PYTHON") or sys.executable},
            )
        except subprocess.TimeoutExpired:
            # No handler here before #2229, so the caller saw the raw
            # `subprocess.TimeoutExpired` traceback: an unnamed crash rather
            # than "this composition ran out of the host's time".
            return ("fail", _ts_timeout_message(ir, bound))
        output = (result.stdout + result.stderr).strip()
        if output:
            print(output)
        if result.returncode != 0:
            return ("fail", f"vitest exited {result.returncode}")
        ran = _vitest_passed(output)
        if ran is None:
            return ("fail", "vitest passed but printed no `Tests  N passed` "
                            "summary, so the tier cannot state how many tests ran")
        mismatch = _count_disagreement("ts", ran, ir)
        if mismatch:
            return ("fail", mismatch)
        # Green under vitest says nothing about the runtime the tier ships on.
        # The contract check runs on the SAME file, and only on the green path
        # (a failing assertion is vitest's to report, legibly).
        contract, detail = _ts_runtime_contract(path)
    finally:
        path.unlink(missing_ok=True)
    if contract == "fail":
        return ("fail", detail)
    if contract == "skip":
        return ("skip", detail)
    return ("pass", f"vitest: {_passed(ran)}" + detail + note)


_CRATES_IO: bool | None = None


def _crates_io_reachable() -> bool:
    """Whether cordis-rs can be resolved. Cached: probed once per run.

    cordis-rs is a crates.io dependency (see backends/rust/emit.cargo_toml);
    an offline resolve fails with "no matching package", so probe once and
    skip with a reason instead of failing after minutes of retries.
    """
    global _CRATES_IO
    if _CRATES_IO is None:
        try:
            socket.create_connection(("index.crates.io", 443), timeout=3).close()
            _CRATES_IO = True
        except OSError:
            _CRATES_IO = False
    return _CRATES_IO


def _rust_test_target_dir() -> Path:
    """The shared cargo target dir for rust test documents: `CARGO_TARGET_DIR`
    when set, else the gitignored `backends/rust/target/`.  It is shared on
    purpose, so the cordis-rs dependency graph is compiled ONCE across
    documents instead of from scratch per document (PERF-90, issue #4447);
    the same reason `placement._rust_runner_target_dir` shares one.  Cargo's
    own lock on the target dir serializes concurrent builds, and every
    document stages its crate under a content key with its own crate name
    (see `run_rust`), so two documents never clobber each other's binary.
    """
    override = os.environ.get("CARGO_TARGET_DIR")
    return Path(override) if override else backends_root() / "rust" / "target"


def _write_if_changed(path: Path, text: str) -> None:
    """Write `text` to `path` only when the content differs, so re-running an
    unchanged document leaves the file's mtime and cargo's fingerprint
    untouched and the rebuild a no-op."""
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.write_text(text, encoding="utf-8")


def run_rust(ir: dict) -> tuple[str, str]:
    """Emit a throwaway crate and run its ``#[test]``s under ``cargo test``.

    rust lowers `timer` steps as of item 99 (schedule/cancel on the clock
    coeffect, residue-accounted), so a timer document routes to real execution
    here like py/ts — no timer follow-on skip. Only wasm/java still refuse
    timers as a documented follow-on (see ``_timer_follow_on``).

    The crate is staged under the SHARED target dir (`_rust_test_target_dir`)
    in a directory named by the hash of its emitted source, with the crate
    name carrying the same key: identical documents land on the same crate
    and cargo has nothing to recompile, different documents never share a
    binary, and the dependency graph is built once for all of them
    (issue #4447).  The staged tree lives in the gitignored target dir, never
    in a temporary directory that is deleted after the run.
    """
    if shutil.which("cargo") is None:
        return ("skip", Absent("cargo not installed"))
    if not _crates_io_reachable():
        return ("skip", Absent(
            "crates.io unreachable (cordis-rs is resolved from the index)"))
    note = _fault_note(ir, "rust")
    try:
        emit = _emitter("rust")
        source = _emit_cached("rust", _without_fault_tests(ir))
        key = hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]
        cargo_toml = emit.cargo_toml(f"revl_test_{key}")
    except Exception as error:  # noqa: BLE001 — an emit refusal is a tier failure
        return ("fail", f"emitter refused: {error}")
    target_dir = _rust_test_target_dir()
    crate = target_dir / "revl-test-crates" / key
    (crate / "src").mkdir(parents=True, exist_ok=True)
    _write_if_changed(crate / "src" / "lib.rs", source)
    _write_if_changed(crate / "Cargo.toml", cargo_toml)
    result = _capture(["cargo", "test", "--manifest-path",
                       str(crate / "Cargo.toml"),
                       "--target-dir", str(target_dir)],
                      cwd=crate, timeout=600)
    output = (result.stdout + result.stderr).strip()
    if output:
        print(output)
    if result.returncode != 0:
        return ("fail", f"cargo test exited {result.returncode}")
    ran = _cargo_passed(output)
    if ran is None:
        return ("fail", "cargo test passed but printed no `test result:` line, "
                        "so the tier cannot state how many tests ran")
    mismatch = _count_disagreement("rust", ran, ir)
    if mismatch:
        return ("fail", mismatch)
    return ("pass", f"cargo test: {_passed(ran)}" + note)


#: `run_go`'s stc-go resolve probe: ``""`` = not probed yet, ``None`` =
#: resolvable, anything else = why it is not. One answer per process, because it
#: is a property of the machine rather than of the document, and a lifecycle
#: document reaches that runner once per test case.
_STC_GO_REASON: str | None = ""


def _stc_go_reason() -> str | None:
    """``None`` when the emitted module's pinned stc-go can be resolved here.

    A document carrying a `lifecycle test` lowers onto the live stc-go runtime,
    so the throwaway module pins a `require` and :func:`run_go` resolves it
    OFFLINE (`GOPROXY=off`) — the honest gate, and the reason a network hiccup
    cannot redden the tier. That only holds while the module is already in the
    local cache, which this runner cannot assume: the cache is warmed as a side
    effect of *whatever else happened to run first*. ``tests/test_run_go.py``
    warms it for the `frontend` job by importing ``revl.run_go`` at module
    scope, and the `conformance` validator warms it by executing the corpus —
    but that is a property of the SELECTION, not of the document. A job whose
    selection happens to pull in a lifecycle go case without a warmer (the
    `root-suite-affected` job on a `stdlib/value.rvl` diff) failed the tier with
    `go test exited 1` and `module lookup disabled by GOPROXY=off` underneath,
    which reads as a broken emitter and is not one.

    So resolve the way every other go path in the tree already resolves —
    :func:`revl.run_go.go_runtime_reason`, and `tools/validate.py`'s
    ``GoValidator`` before it: probe offline first, and retry over the network
    only when the offline attempt failed for a *resolution* reason and
    proxy.golang.org answers. The answer is cached; see ``_STC_GO_REASON``.
    """
    global _STC_GO_REASON
    if _STC_GO_REASON == "":
        from . import run_go as _run_go  # noqa: PLC0415 — placement stays off `revl test`'s import path

        _STC_GO_REASON = _run_go.go_runtime_reason()
    return _STC_GO_REASON


def run_go(ir: dict) -> tuple[str, str]:
    """Emit a throwaway module and run its ``Test*`` funcs under ``go test``.

    The v3 tier is ordinary Go with no dependencies, so unlike rust this needs
    no network — a bare `go.mod` is enough, and the tier is as cheap to execute
    as python and TypeScript. A document carrying a `lifecycle test` lowers to
    the live stc-go runtime path instead, so the throwaway module pins the
    same stc-go require the go placement runner and the conformance validator
    use, and resolves it offline once :func:`_stc_go_reason` has confirmed the
    pinned module is obtainable (FR-5).

    go lowers `timer` steps as of item 99 (schedule/cancel on the clock
    coeffect, residue-accounted), so a timer document routes to real execution
    here like py/ts — no timer follow-on skip. Only wasm/java still refuse
    timers as a documented follow-on (see ``_timer_follow_on``).
    """
    go = shutil.which("go")
    if go is None:
        return ("skip", Absent("go not installed"))
    note = _fault_note(ir, "go")
    try:
        source = _emit_cached("go", _without_fault_tests(ir))
        if isinstance(source, dict):  # some emitters return a file map
            source = next(iter(source.values()))
    except Exception as error:  # noqa: BLE001 — an emit refusal is a tier failure
        return ("fail", f"emitter refused: {error}")
    go_mod = "module revltest\n\ngo 1.25\n"
    if any(t.get("lifecycle") for t in (ir.get("tests") or [])):
        go_mod += ("\nrequire github.com/0xdenny218/stc-go "
                   "v0.6.1-0.20260818143352-b3d6788a428e\n")
    with tempfile.TemporaryDirectory(prefix="revl_test_go_") as tmpd:
        tmp = Path(tmpd)
        (tmp / "gen_test.go").write_text(source, encoding="utf-8")
        (tmp / "go.mod").write_text(go_mod, encoding="utf-8")
        env = {**os.environ, "GOFLAGS": "-mod=mod"}
        if "stc-go" in go_mod:
            reason = _stc_go_reason()
            if reason is not None:
                # a resolution failure stays a FAILURE rather than the rust
                # tier's `Absent` skip, even where go is not required: a pinned
                # module that cannot be obtained is a provisioning break rather
                # than an absent toolchain.
                return ("fail", f"stc-go could not be resolved: {reason}")
            # the module is in the cache now; an offline resolve is the gate
            env["GOPROXY"] = "off"
        # item 314: run with `-vet=off`. `go test` invokes `go vet` by
        # default, whose `bools` analyzer rejects tautological boolean
        # operands (`a || a`, `a && a`, `false || false`) as "redundant or"/
        # "redundant and". revl LEGITIMATELY admits redundant boolean
        # expressions — the py reference evaluates them and every other tier
        # runs them — so a program admitted by the frontend is failed on go
        # only because a go-specific STYLE lint fires on machine-generated
        # code the compiler itself accepts. The cross-tier contract is "the
        # emitter's output runs", not "it passes go vet's style rules";
        # `-vet=off` restores that contract without distorting revl's
        # semantics to satisfy a linter (architect decision, roadmap 314).
        result = _capture([go, "test", "-vet=off", "-v", "./..."], cwd=tmp,
                          timeout=600, env=env)
        output = (result.stdout + result.stderr).strip()
    if output:
        print(output)
    if result.returncode != 0:
        return ("fail", f"go test exited {result.returncode}")
    ran = _go_passed(output)
    mismatch = _count_disagreement("go", ran, ir)
    if mismatch:
        return ("fail", mismatch)
    return ("pass", f"go test: {_passed(ran)}" + note)


def _java_toolchain() -> tuple[str, str] | str:
    """``(javac, java)`` for a JDK this tier can actually build with, or a
    string saying why there is none.

    Two things have to hold, and only the first one used to be checked:

    * a javac/java that RESPOND (macOS ships a `javac` shim that errors until a
      JDK is installed, so being on PATH proves nothing), and
    * a javac that accepts ``--release 21``. The emitter lowers `match` to Java
      21 pattern switches (FR-10 / item 77(e)) and every javac call in this
      module compiles at ``--release 21``, so an OLDER JDK responds to
      ``-version`` and then fails the compile with "release version 21 not
      supported". That is an environment gap, exactly like a missing JDK, and
      it has to read as a skip-with-reason rather than a tier failure — on a
      contributor's machine as much as in a CI job that pins no JDK.

    Both halves already existed for `revl run --backend java`
    (:func:`revl.run_java.java_runtime_reason`); this reuses that resolver
    rather than keeping a second, weaker idea of "a usable JDK" in the repo.
    Reusing it also picks up its search of the common install locations, so a
    keg-only JDK that is absent from PATH stops reading as "no JDK at all".
    """
    from .run_java import _accepts_release21, _working_jdk_bin  # noqa: PLC0415

    bin_dir = _working_jdk_bin()
    if bin_dir is None:
        return ("no working JDK (a javac/java that respond to -version); "
                "install one (>= 21) or point JAVA_HOME/JAVA21_HOME at it")
    if not _accepts_release21(Path(bin_dir) / "javac"):
        return ("the JDK here is older than 21, which this tier compiles at "
                "(`match` lowers to Java 21 pattern switches, FR-10 / item "
                "77(e)); install a JDK >= 21 or point JAVA_HOME/JAVA21_HOME "
                "at one")
    return (str(Path(bin_dir) / "javac"), str(Path(bin_dir) / "java"))


def _has_timers(ir: dict) -> bool:
    """True when any component body carries a `timer` step (item 57).

    Timers lower on py + ts, and on go + rust as of item 99 (schedule/cancel on
    the clock coeffect, residue-accounted); only wasm and java still refuse them
    honestly as a documented follow-on (docs/time-coeffect.md). Detecting the
    step here lets those two tiers report a clean "not yet lowerable" skip
    instead of an opaque `unsupported component step` dump from the emitter."""
    def walk(node) -> bool:
        if isinstance(node, dict):
            if node.get("step") == "timer":
                return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False
    return any(walk(comp.get("body")) for comp in (ir.get("components") or []))


def _timer_follow_on(tier: str) -> tuple[str, str]:
    """The honest refusal for a tier that cannot yet lower timers (item 57).

    py + ts + go + rust lower timers (go/rust as of item 99); only wasm and java
    still reach this refusal."""
    return ("skip", f"timers (`every`/`after`, item 57) are not yet lowerable on "
                    f"the {tier} tier — they lower on py, ts, go, and rust; a "
                    f"documented follow-on (docs/time-coeffect.md)")


def _lifecycle_refusal(ir: dict, error: Exception) -> bool:
    """True when the emit refusal is a by-design lifecycle-test refusal.

    A tier that cannot express a `lifecycle test` refuses it BY NAME rather
    than dropping it; that refusal is a skip-with-reason, never a tier failure
    — exactly the signal `--all`'s verdict column exists for. Any other emit
    error is a real bug and stays a fail.

    Both remaining refusals are per-construct, not per-tier: java drives
    lifecycle tests on ir_version 3 (item 178(b)) and refuses only the older
    dialects and an `advance` step (timers are the item-57 follow-on), and wasm
    refuses what its scalar substrate cannot express.
    """
    return (any(t.get("lifecycle") for t in (ir.get("tests") or []))
            and "lifecycle test" in str(error)
            and "not lowerable" in str(error))


def _lifecycle_count(ir: dict) -> int:
    return sum(1 for t in (ir.get("tests") or []) if t.get("lifecycle"))


def run_java(ir: dict) -> tuple[str, str]:
    """Compile the emitted cordis4j plugin against the stubs (or the real
    classes on ``REVL_CORDIS4J_CLASSES``) and run ``REVL_TESTS`` on a JVM.

    ``REVL_TESTS`` carries the document's `lifecycle test` blocks alongside its
    plain ones (item 178(b)): each drives a live composition on a cordis4j
    ``Context`` — load -> call -> unload -> `assert no_residue` — so the R4/R1
    no-residue proof runs on the JVM rather than being skipped there."""
    if _has_timers(ir):
        return _timer_follow_on("java")
    toolchain = _java_toolchain()
    if isinstance(toolchain, str):
        return ("skip", Absent(toolchain))
    javac, java = toolchain
    note = _fault_note(ir, "java")
    try:
        source = _emit_cached("java", _without_fault_tests(ir))
    except Exception as error:  # noqa: BLE001 — an emit refusal is a tier failure
        if _lifecycle_refusal(ir, error):
            return ("skip", "lifecycle tests are a documented follow-up on "
                            f"this tier — {error}")
        return ("fail", f"emitter refused: {error}")
    with tempfile.TemporaryDirectory(prefix="revl_test_java_") as tmpd:
        tmp = Path(tmpd)
        pkg = tmp / "revl"
        pkg.mkdir()
        (pkg / "Components.java").write_text(source, encoding="utf-8")
        out = tmp / "out"
        out.mkdir()

        real_classes = os.environ.get("REVL_CORDIS4J_CLASSES")
        # issue #1888: the real classes are not copied into `out`, so every
        # step that compiles or runs against the plugin needs them on its
        # classpath, not only the first compile; the stubs ARE compiled into
        # `out`, so without the variable `out` alone is the whole classpath
        classpath = str(out) + (os.pathsep + real_classes if real_classes else "")
        if real_classes:
            compile_components = _capture(
                [javac, "--release", "21", "-cp", classpath,
                 "-d", str(out), str(pkg / "Components.java")],
                timeout=600)
        else:
            stubs = [str(s) for s in sorted((BACKENDS / "java" / "stubs").rglob("*.java"))]
            compile_components = _capture(
                [javac, "--release", "21", "-d", str(out)] + stubs
                + [str(pkg / "Components.java")],
                timeout=600)
        if compile_components.returncode != 0:
            return ("fail", f"javac failed: {compile_components.stderr.strip()}")

        runner = tmp / "RunRevlTests.java"
        runner.write_text(
            "public class RunRevlTests {\n"
            "    public static void main(String[] args) {\n"
            "        int ran = 0;\n"
            "        for (Runnable test : revl.Components.REVL_TESTS) {\n"
            "            test.run();\n"
            "            ran++;\n"
            "        }\n"
            "        System.out.println(\"REVL_TESTS_OK \" + ran);\n"
            "    }\n"
            "}\n",
            encoding="utf-8")
        compile_runner = _capture(
            [javac, "--release", "21", "-cp", classpath, "-d", str(out), str(runner)],
            timeout=600)
        if compile_runner.returncode != 0:
            return ("fail", f"javac runner failed: {compile_runner.stderr.strip()}")
        run = _capture([java, "-cp", classpath, "RunRevlTests"], timeout=600)
        run_output = run.stdout

    if run.returncode != 0:
        return ("fail", run.stderr.strip() or f"JVM exited {run.returncode}")
    done = re.findall(r"REVL_TESTS_OK (\d+)", run_output)
    if not done:
        return ("fail", "REVL_TESTS did not complete")
    lifecycle = _lifecycle_count(ir)
    ran = int(done[-1])
    mismatch = _count_disagreement("java", ran, ir)
    if mismatch:
        return ("fail", mismatch)
    detail = f"JVM: {_passed(ran)}"
    if lifecycle:
        detail += (f", including {lifecycle} lifecycle test(s) "
                   "(load -> call -> unload -> no-residue)")
    return ("pass", detail + note)


def _wasm_lifecycle_module() -> types.ModuleType:
    """Load backends/wasm/lifecycle.py (the revl-side classifier/spec builder)
    under a unique module name, the same recipe ``_emitter`` uses for emit.py."""
    spec = importlib.util.spec_from_file_location(
        "revl_wasm_lifecycle", BACKENDS / "wasm" / "lifecycle.py")
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_wasm_pure(ir: dict, wasmtime: str, note: str) -> tuple[str, str] | None:
    """Run the document's plain `test` blocks on the wasmtime substrate.

    Each `test` block is an exported zero-arg Bool function (`revl_test_*`,
    true = pass); a failed `assert` traps, which wasmtime reports as a nonzero
    exit — the same recipe backends/wasm/test_v3_emit.py uses. Any `lifecycle
    test` is stripped first (it is driven separately, on the live runtime); its
    presence must not take the pure tests down with an emit refusal. Returns a
    verdict, or ``None`` when the document has no pure tests to emit."""
    pure_ir = _without_lifecycle_tests(_without_fault_tests(ir))
    pure_tests = [t for t in (ir.get("tests") or []) if not t.get("lifecycle")]
    if not pure_tests:
        return None
    try:
        emit = _emitter("wasm")
        modules = _emit_cached("wasm", pure_ir)
        exports = emit.test_export_names(pure_tests)
    except Exception as error:  # noqa: BLE001 — an emit refusal is a tier failure
        return ("fail", f"emitter refused: {error}")
    if not exports:
        return ("pass", _passed(0) + "; no tests emitted by the backend" + note)
    source = modules.get("functions")
    if source is None:
        return ("fail", "emitter produced no functions module for the tests")

    failures = 0
    with tempfile.TemporaryDirectory(prefix="revl_test_wasm_") as tmpd:
        wat = Path(tmpd) / "mod.wat"
        wat.write_text(source, encoding="utf-8")
        for tname, export in exports:
            run = _capture(
                [wasmtime, "--invoke", export, str(wat)], timeout=600)
            if run.returncode != 0:
                failures += 1
                detail = (run.stderr.strip().splitlines() or [""])[-1]
                print(f"FAIL {tname}: {detail or f'wasmtime exited {run.returncode}'}")
            else:
                print(f"PASS {tname}")

    if failures:
        return ("fail", f"{failures} of {len(exports)} test(s) failed" + note)
    return ("pass", f"wasmtime: {_passed(len(exports))}" + note)


def _run_wasm_lifecycle(ir: dict, lifecycle: list) -> tuple[str, str]:
    """Drive the document's `lifecycle test` blocks on a live cordis-wasm
    composition (roadmap item 142).

    Mirrors the once-mode driver split (:mod:`revl.run_wasm` on the revl side,
    ``run_harness.py`` on the cordis-wasm side): here we compile + emit the
    component modules (with the lifecycle section stripped, so the emitter does
    not refuse them), decide which tests the substrate can express
    (backends/wasm/lifecycle.py), and hand a wasmtime-bearing cordis-wasm
    interpreter a spec of modules + reduced step scripts to execute
    (``lifecycle_harness.py``). A test the substrate cannot express is skipped
    *with a reason*, per test — never a false pass. A missing cordis-wasm
    runtime is a skip-with-reason for the whole lifecycle portion, exactly as
    the py tier skips a missing cordis-py."""
    # issue #3449 fail-closed guard (PR #4241 review): the wasm emitter never
    # sees `lifecycle test` units (they are stripped before emit), so a `skip`
    # modifier on one would reach this driver unseen and its body would run
    # and count as passed. Refuse by name, with the same sentence the wasm
    # emitter raises for the plain tests it does see; the doc-specified wasm
    # mechanism (`__revl_skip_<n>` export, docs/design/dx/1-test-and-assert.md
    # #3449) is the cross-tier port follow-up. This is a hard failure, not a
    # per-test classify skip: a skipped unit is never counted as passed, and
    # it is never silently run either.
    carrying = [
        (test.get("name"), (test.get("skip") or {}).get("reason"))
        for test in lifecycle
        if test.get("skip")
    ]
    if carrying:
        named = ", ".join(
            f"test {name!r} (reason: {reason!r})" for name, reason in carrying)
        # "emitter refused:" keeps the one rendering every other tier gives
        # this class of failure (see the py runner's issue #1393 note): the
        # driver stands in for the emitter for the units the runner strips
        # before emit.
        return ("fail",
                f"emitter refused: `skip` on {named}: the wasm tier does not "
                f"implement the skip modifier yet, so it refuses rather than "
                f"run a skipped test's body and count it as passed "
                f"(docs/design/dx/1-test-and-assert.md #3449). Run it on the "
                f"py tier, or drop the `skip` modifier for this tier.")
    from .run_wasm import (  # noqa: PLC0415 — sibling driver; reused, not edited
        _cordis_wasm_dir,
        _cordis_wasm_python,
        wasm_runtime_reason,
    )

    lifecycle_mod = _wasm_lifecycle_module()

    # Classify first — a document may carry only tests the substrate cannot
    # express (config, non-scalar boundaries, timers), in which case we skip
    # honestly without ever needing the runtime.
    runnable: list[dict] = []
    skips: list[str] = []
    for test in lifecycle:
        ok, reason = lifecycle_mod.classify(ir, test)
        if ok:
            runnable.append(test)
        else:
            skips.append(f"{test.get('name')!r}: {reason}")

    # Emit the component modules the runnable tests drive. If the components do
    # not lower (config blocks, host builtins, …) every lifecycle test skips
    # honestly with that emit reason rather than reporting a false pass.
    modules: dict[str, str] = {}
    if runnable:
        try:
            modules = _emit_cached(
                "wasm", _without_lifecycle_tests(_without_fault_tests(ir)))
        except Exception as error:  # noqa: BLE001 — components do not lower
            for test in runnable:
                skips.append(f"{test.get('name')!r}: its components do not lower on "
                             f"the wasm tier — {error}")
            runnable = []

    if not runnable:
        detail = "; ".join(skips) if skips else "no lifecycle tests"
        return ("skip", "lifecycle tests skipped on the wasm substrate — " + detail)

    reason = wasm_runtime_reason()
    if reason is not None:
        note = ""
        if skips:
            note = "; also skipped — " + "; ".join(skips)
        return ("skip", Absent("the cordis-wasm runtime is not available to run "
                               f"{len(runnable)} lifecycle test(s): {reason}" + note))

    component_modules = {c["name"]: modules[c["name"]]
                         for c in (ir.get("components") or [])
                         if c["name"] in modules}
    spec = {
        "name": "lifecycle",
        "modules": component_modules,
        "tests": [lifecycle_mod.build_spec_test(t) for t in runnable],
    }
    harness = BACKENDS / "wasm" / "lifecycle_harness.py"
    env = dict(os.environ)
    env["CORDIS_WASM"] = str(_cordis_wasm_dir())

    passed = 0
    with tempfile.TemporaryDirectory(prefix="revl_test_wasm_lifecycle_") as tmpd:
        spec_file = Path(tmpd) / "lifecycle.spec.json"
        spec_file.write_text(json.dumps(spec), encoding="utf-8")
        result = _capture(
            [_cordis_wasm_python(), str(harness), str(spec_file)],
            timeout=600, env=env)
    output = (result.stdout + result.stderr).strip()
    for line in output.splitlines():
        if line.startswith("SUMMARY "):
            try:
                passed = int(line.split()[1])
            except (IndexError, ValueError):  # pragma: no cover — malformed line
                pass
        elif line.startswith(("PASS ", "FAIL ")):
            print(line)

    ran = len(runnable)
    for skip_line in skips:
        print(f"SKIP {skip_line}")
    tail = (f"; {len(skips)} lifecycle test(s) skipped (not wasm-expressible) — "
            + "; ".join(skips)) if skips else ""
    if result.returncode != 0 or passed != ran:
        return ("fail", f"{ran - passed} of {ran} lifecycle test(s) failed on the "
                        f"live cordis-wasm runtime" + tail)
    return ("pass", f"{_passed(ran)}; cordis-wasm: {ran} lifecycle test(s) ran "
                    f"(boot -> call -> unload -> no-residue)" + tail)


_LEADING_COUNT = re.compile(r"^(?:wasmtime: )?(\d+) test\(s\) passed(?:; )?")


def _wasm_pass_total(present: list) -> str | None:
    """The folded message of a pure + lifecycle pass: it leads with the TOTAL of
    both, so a mixed document reports the same number here as on java. None
    when fewer than two portions passed with a count (nothing to total)."""
    passes = [m for o, m in present if o == "pass" and _LEADING_COUNT.match(m)]
    if len(passes) < 2:
        return None
    total = sum(int(_LEADING_COUNT.match(m).group(1)) for m in passes)
    pure, lifecycle = passes[0], passes[1]
    # the lifecycle message repeats its own count first; the total replaces it
    rest = _LEADING_COUNT.sub("", lifecycle, count=1)
    others = [m for o, m in present if m not in (pure, lifecycle) and m]
    return "; ".join([_passed(total), pure, rest, *others])


def _combine_wasm_verdicts(*verdicts: tuple[str, str] | None) -> tuple[str, str]:
    """Fold the pure- and lifecycle-portion verdicts into one tier verdict:
    any failure fails the tier; otherwise a pass if anything ran; else a skip
    (the `--all` verdict semantics — a skip inside a pass is not a regression)."""
    present = [v for v in verdicts if v is not None]
    if not present:  # pragma: no cover — run_wasm only calls with at least one
        return ("pass", "no tests to run")
    messages = "; ".join(m for _, m in present if m)
    if any(o == "fail" for o, _ in present):
        return ("fail", messages)
    if any(o == "pass" for o, _ in present):
        return ("pass", _wasm_pass_total(present) or messages)
    # The join above flattens every reason to a plain `str`, which would drop
    # the `Absent` marker and quietly exempt the wasm tier from
    # REVL_REQUIRE_TIERS. Carry it: if any portion skipped because the runtime
    # is not installed, the folded skip is a toolchain absence too.
    if any(isinstance(m, Absent) for _, m in present):
        return ("skip", Absent(messages))
    return ("skip", messages)


def run_wasm(ir: dict) -> tuple[str, str]:
    """Run the document's `test` and `lifecycle test` blocks on the wasm tier.

    Plain `test` blocks run as exported Bool functions on wasmtime
    (``_run_wasm_pure``); `lifecycle test` blocks — new in item 142 — boot the
    emitted components on the live cordis-wasm runtime, call through provision
    keys, unload LIFO, and check R4/R1 residue (``_run_wasm_lifecycle``),
    instead of the former blanket skip. A test the substrate cannot express
    (a `config` load, a non-scalar service boundary, a timer step) skips *with
    a reason*, never a false pass.
    """
    if _has_timers(ir):
        return _timer_follow_on("wasm")
    wasmtime = shutil.which("wasmtime")
    if wasmtime is None:
        return ("skip", Absent("wasmtime not installed (brew install wasmtime)"))
    note = _fault_note(ir, "wasm")
    lifecycle = [t for t in (ir.get("tests") or []) if t.get("lifecycle")]

    pure_verdict = _run_wasm_pure(ir, wasmtime, note)
    if not lifecycle:
        # No lifecycle tests: preserve the original single-verdict behaviour
        # (including the "no tests emitted" pass for a tests-free document).
        return pure_verdict if pure_verdict is not None else (
            "pass", _passed(0) + "; no tests emitted by the backend" + note)

    lifecycle_verdict = _run_wasm_lifecycle(ir, lifecycle)
    return _combine_wasm_verdicts(pure_verdict, lifecycle_verdict)


#: The bare runners, un-gated. `RUNNERS` is what everything calls; this exists
#: so `required_tiers()` knows the tier names `all` expands to, and so the
#: gating wrapper has something to wrap.
_RAW_RUNNERS: dict[str, callable] = {
    "py": run_py,
    "ts": run_ts,
    "rust": run_rust,
    "java": run_java,
    "wasm": run_wasm,
    "go": run_go,
}

#: Every tier runner, each one gated by `REVL_REQUIRE_TIERS` (issue #266). The
#: gate is here rather than at each of the ~40 call sites in `tests/` that
#: write `if status == "skip": pytest.skip(...)`: a rule enforced per call site
#: is a rule the next test forgets, which is how this class keeps recurring.
RUNNERS: dict[str, callable] = {
    tier: _require(tier, runner) for tier, runner in _RAW_RUNNERS.items()
}

# Rebind the module-level names onto the gated runners as well. Two suites
# (tests/test_crypto_stdlib.py, tests/test_run_ts_stdlib_fs_root.py) import
# `run_py`/`run_ts` by name rather than through `RUNNERS`; without this they
# would hold the ungated function and be exempt from the switch by accident,
# which is the bypass this whole issue is about.
run_py = RUNNERS["py"]
run_ts = RUNNERS["ts"]
run_rust = RUNNERS["rust"]
run_java = RUNNERS["java"]
run_wasm = RUNNERS["wasm"]
run_go = RUNNERS["go"]

_TAG = {"pass": "pass", "skip": "skip", "fail": "fail"}


def sweep_command(ir: dict) -> int:
    """`revl test --sweep`: the exhaustive fault sweep (docs/fault-tests.md).

    A `fault test` proves A8/R4 at one author-chosen point; the sweep injects
    failure at *every* top-level step of *every* component and runs the full
    assertion set at each. It runs on the py reference tier — the only tier
    that executes fault tests — so, like a single fault test, a missing
    cordis-py runtime is a *skip with a reason*, never a pass.
    """
    if not _cordis_available():
        print("[sweep] skipped: the fault sweep activates components for real "
              "and needs the cordis-py runtime, which this interpreter does "
              "not have\n"
              "        set it up:  sh backends/python/setup.sh\n"
              "        then rerun:  revl test --sweep                                            # the documented happy path\n"
              "                    backends/python/.venv/bin/python -P -m revl test --sweep    # absolute-interpreter fallback (the `-P` is PYTHONSAFEPATH, issue #317)")
        return 0

    from .fault import run_sweep  # noqa: PLC0415 — lazy: needs cordis

    if not (ir.get("components") or []):
        print("[sweep] no components to sweep")
        return 0
    failures, _dossier = run_sweep(ir)
    if failures:
        print(f"[sweep] {failures} step(s) left residue or broke containment",
              file=sys.stderr)
        return 1
    return 0


_CROSS_TIER_CAP = int(os.environ.get("REVL_SWEEP_CAP", "0")) or None


def cross_tier_sweep_command(ir: dict) -> int:
    """`revl test --backend all --sweep`: the fault sweep on every tier.

    Inject the same fault at the same step on every runtime whose toolchain is
    present (py via the real activation interrogation, the compiled/hosted
    tiers via their `--once` boot -> LIFO teardown -> no-residue proof), assert
    each is residue-free at every fault point, and assert the tiers AGREE. A
    tier whose toolchain is absent — or whose `--once` runner cannot yet drive
    a *faulting* activation to a residue proof — is a loud skip with a reason,
    never a false green (docs/fault-tests.md §10).

    Heavy compiled tiers pay an emit+build per fault point, so set
    ``REVL_SWEEP_CAP=N`` to take a representative corpus (first/middle/last step
    per component); a full CI run leaves it unset and sweeps every step.
    """
    from .fault import cross_tier_sweep  # noqa: PLC0415 — lazy: pulls the tier runners

    if not (ir.get("components") or []):
        print("[sweep-all] no components to sweep")
        return 0
    failures, dossier = cross_tier_sweep(ir, cap=_CROSS_TIER_CAP)
    if failures:
        counts = dossier["counts"]
        print(f"[sweep-all] {counts['tiersLeakingResidue']} tier(s) left "
              f"residue, {counts['tiersDiverging']} tier(s) ran compensations "
              f"other than those declared, {counts['disagreements']} "
              f"cross-tier disagreement(s)",
              file=sys.stderr)
        return 1
    if dossier["counts"]["executed"] == 0:
        # every tier loud-skipped: a skip is never a pass, but (like the rest
        # of the cross-tier suite) a toolchain-absent environment exits 0 so a
        # laptop without runtimes is not a red build.
        print("[sweep-all] skipped: no tier could execute the sweep "
              "(see the reasons above)")
    return 0


def schedule_command(ir: dict, seed=None, seeds: int = None) -> int:
    """`revl test --schedule-seed <S>` / `--schedule-seeds <N>`: deterministic
    concurrency / schedule testing (roadmap item 295, docs/design/295-schedule-
    testing.md).

    A `fault test` proves A8/R4 at one failure *point*; the fault sweep sweeps
    every point. This sweeps every *interleaving*: a seeded scheduler drives the
    composition through many orderings of its concurrent lifecycle steps and,
    for each, checks residue-free / no-deadlock / stable-final-state / correct
    teardown / no-use-after-withdrawal. Like the sweep it activates components
    for real on the py reference tier, so a missing cordis-py runtime is a *skip
    with a reason*, never a pass.
    """
    if not (ir.get("components") or []):
        print("[schedule] no components to schedule")
        return 0
    if not _cordis_available():
        print("[schedule] skipped: schedule testing activates components for "
              "real and needs the cordis-py runtime, which this interpreter "
              "does not have\n"
              "        set it up:  sh backends/python/setup.sh\n"
              "        then rerun:  revl test --schedule-seeds 200                                  # the documented happy path\n"
              "                    backends/python/.venv/bin/python -P -m revl test --schedule-seeds 200   # absolute-interpreter fallback (the `-P` is PYTHONSAFEPATH, issue #317)")
        return 0

    from .schedule import run_schedules  # noqa: PLC0415 — lazy: needs cordis

    failures, _dossier = run_schedules(ir, seed=seed, seeds=seeds)
    if failures:
        print(f"[schedule] {failures} interleaving(s) violated a property",
              file=sys.stderr)
        return 1
    return 0


def fault_profile_command(ir: dict, seed: int, events: int = None) -> int:
    """`revl test --fault-profile <SEED>`: a seeded run of fault events
    (docs/fault-tests.md, issue #2728).

    The sweep injects at every point in IR order; the profile draws a seeded
    list of events from the same points, judges each with the sweep's full
    assertion set, and prints the seed, every injected fault and the count of
    failures with no classified cause. It exits 1 when any event did not end
    contained (failed or unclassified), and when nothing could be injected. Like the sweep it activates
    components for real, so a missing cordis-py runtime is a skip with a
    reason, never a pass.
    """
    if not (ir.get("components") or []):
        print("[fault-profile] no components to inject")
        return 0
    if not _cordis_available():
        print("[fault-profile] skipped: the fault profile activates components "
              "for real and needs the cordis-py runtime, which this interpreter "
              "does not have\n"
              "        set it up:  sh backends/python/setup.sh\n"
              f"        then rerun:  revl test --fault-profile {seed}")
        return 0

    from .fault import _PROFILE_EVENTS, run_fault_profile  # noqa: PLC0415 - lazy: needs cordis

    failures, dossier = run_fault_profile(
        ir, seed, _PROFILE_EVENTS if events is None else events)
    counts = dossier["counts"]
    if failures:
        print(f"[fault-profile] seed {seed}: {failures} injected fault(s) did "
              f"not end contained, {counts['unclassified']} with no classified "
              f"cause", file=sys.stderr)
        return 1
    if counts["injected"] == 0:
        # nothing checked must never read as clean (docs/fault-tests.md 9.3)
        print(f"[fault-profile] seed {seed}: nothing was injected; no "
              f"component has an addressable sweep point", file=sys.stderr)
        return 1
    return 0


def mock_requires_command(ir: dict) -> int:
    """`revl test --mock-requires`: run every `lifecycle test` in mock world
    (docs/auto-mocks.md).

    Every `requires` a loaded component leaves unsatisfied is filled by a
    generated mock — item-37-typed, seeded, deterministic responses; an
    `emission` operation is recorded-not-crossed — so a consumer is
    lifecycle-tested with zero real providers and zero setup code. It runs on
    the py reference tier (the only tier that boots the runtime for a lifecycle
    test), so a missing cordis-py runtime is a *skip with a reason*, never a
    pass.
    """
    from .mocks import lifecycle_tests, run_mock_requires  # noqa: PLC0415 — lazy: needs cordis

    if not lifecycle_tests(ir):
        print("no `lifecycle test` to mock (--mock-requires runs lifecycle tests "
              "against auto-generated mock providers)")
        return 0
    if not _cordis_available():
        print("[mock-requires] skipped: booting a composition in mock world "
              "activates components for real and needs the cordis-py runtime, "
              "which this interpreter does not have\n"
              "        set it up:  sh backends/python/setup.sh\n"
              "        then rerun:  revl test --mock-requires                       # the documented happy path\n"
              "                    backends/python/.venv/bin/python -P -m revl test --mock-requires   # absolute-interpreter fallback (the `-P` is PYTHONSAFEPATH, issue #317)")
        return 0
    try:
        failures, _total = run_mock_requires(ir)
    except ModuleNotFoundError as error:  # pragma: no cover — guarded above
        print(f"[mock-requires] skipped: the cordis-py runtime is not installed "
              f"({error.name!r} missing — sh backends/python/setup.sh)")
        return 0
    return 1 if failures else 0


# --------------------------------------------------------------------------- #
# Selection and collection (issue #843).                                        #
# --------------------------------------------------------------------------- #
#
# `revl test` had exactly one mode: run every `test` block the compilation
# collects and report one aggregate count plus the failures. That answers "is
# the suite green" and nothing else. It cannot answer "which tests does this
# compilation actually collect" (the half of the liveness question that had no
# answer at all), and it cannot answer "did the test I just wrote execute"
# without sabotaging an assertion and watching the global count move: slow, and
# unsafe as routine practice, because a deliberately broken assertion is
# exactly the edit that gets committed by accident.
#
# `--list` answers the first, `--filter` the second. Both are SELECTION AND
# REPORTING ONLY: the same units run with the same verdicts, the checker is not
# consulted differently, and a command line carrying neither flag behaves as it
# did before. An empty selection is never a silent green -- it exits 2 with a
# message -- because that is precisely the ambiguity the issue is about: a
# green run over zero tests is indistinguishable from a green run over tests
# that all passed.

#: The IR sections that carry *named* test units, with the source keyword that
#: names them, in the order the py reference tier runs them.
_NAMED_TEST_SECTIONS = (("test", "tests"),
                        ("fault test", "fault_tests"),
                        ("prop test", "prop_tests"))


def collected_tests(ir: dict) -> list:
    """Every named test unit this compilation collects, as ``(kind, name)``.

    ``kind`` is the source keyword; a ``lifecycle test`` is a ``test``. A name
    collected twice is returned twice -- two files of one composition may
    declare the same test name and neither the runner nor this listing can tell
    them apart, so it does not pretend to.

    The verified-effect round trips (docs/verified-effect.md) are keyed by
    *component*, not by a test name, so they sit outside the selection surface:
    ``--list`` does not name them and ``--filter`` does not select them. They
    keep running, which is what "selection and reporting only" means for a
    check with no name to select.
    """
    units: list = []
    for kind, section in _NAMED_TEST_SECTIONS:
        for unit in ir.get(section) or []:
            name = unit.get("name")
            if name is not None:
                units.append((kind, name))
    return units


def select_tests(ir: dict, pattern: str) -> dict:
    """*ir* pruned to the named test units whose name contains *pattern*.

    A plain substring match, deliberately, not a regex: a regex is a second
    language for the same job, and an accidentally special character (``.``,
    ``(``, ``|``) would silently select a different set than the author read.

    The IR's test sections are pruned, rather than a runner's output filtered,
    so every tier runner and every mode that reads a test section honours the
    same selection -- ``--mock-requires`` runs the `tests` section's lifecycle
    blocks and therefore selects them too. The input IR is not mutated.
    """
    kept = {name for _kind, name in collected_tests(ir) if pattern in name}
    pruned = dict(ir)
    for _kind, section in _NAMED_TEST_SECTIONS:
        if pruned.get(section):
            pruned[section] = [
                unit for unit in pruned[section] if unit.get("name") in kept]
    return pruned


def tier_verdict_for_selection(ir: dict, tier: str, pattern) -> "tuple[str, str] | None":
    """The verdict for *tier* when an active ``--filter`` left it nothing to run.

    ``None`` means the tier HAS a selected unit to execute and the caller runs
    it normally. A string is the ``(outcome, message)`` the tier reports
    instead.

    The pruning `select_tests` does is over named units of every kind, and each
    tier then runs the kinds it runs: the py reference tier runs all of them,
    an emitter tier lowers the `tests` section only. So a filter that keeps only
    `prop test` / `fault test` units -- exactly what filtering a property by
    name does in a file whose plain tests do not match -- hands an emitter tier
    a document with no test to run and, in a file that declares nothing else, no
    content at all. Handing that document to the emitter is a hard, misleading
    "emitter refused" failure for a command that asked for nothing on that tier,
    and on wasm it was not even that: the pure-test path found no test, no
    lifecycle test followed, and the tier reported the empty document as
    ``pass`` (issue #843).

    So a tier the SELECTION emptied reports the same skip its own note already
    documents -- `prop test` / `fault test` are py-tier-only -- instead of
    reaching an emitter with nothing to emit. That is a by-design tier skip, not
    a toolchain absence (`Absent`), so `REVL_REQUIRE_TIERS` does not flip it:
    the tier is present and refuses nothing, it simply has no selected unit.
    """
    if pattern is None or tier == "py" or (ir.get("tests") or []):
        return None
    notes = _fault_note(ir, tier)
    skipped = notes.lstrip("; ")
    return ("skip", f"--filter {pattern!r} selected no test unit for the {tier} "
                    f"tier; {skipped or 'nothing was left to run'}")


def _empty_selection(ir: dict, pattern) -> int:
    """Report an empty selection on stderr; the exit code is 2 (a usage error).

    ``--list`` and ``--filter`` both end here, so "nothing was collected" and
    "nothing matched" read the same however you asked, and neither can be
    mistaken for a run: 2 is never 1 (a test FAILED) and never 0 (everything
    was fine).
    """
    total = len(collected_tests(ir))
    if total == 0:
        print("error: this compilation collects no test units, so there is "
              "nothing to list or select; nothing ran", file=sys.stderr)
    else:
        print(f"error: --filter {pattern!r} matched none of the {total} "
              f"collected test unit(s); nothing ran", file=sys.stderr)
    return 2


def list_command(ir: dict, pattern=None) -> int:
    """`revl test --list`: print the collected test names; execute nothing.

    Compiling the sources IS the collection, so this needs no toolchain and
    runs no tier: no emit, no runner, no interpreter. That is the point -- it
    answers "which tests does this compilation collect" without paying for a
    run, and it is the liveness proof an aggregate pass count cannot give.
    """
    units = collected_tests(ir)
    if pattern is not None:
        units = [(kind, name) for kind, name in units if pattern in name]
    if not units:
        return _empty_selection(ir, pattern)
    for _kind, name in units:
        print(name)
    print(f"{len(units)} test(s) collected")
    return 0


def test_command(ir: dict, backend: str, sweep: bool = False,
                 mock_requires: bool = False, schedule_seed=None,
                 schedule_seeds: int = None, fault_profile=None,
                 fault_profile_events: int = None, list_tests: bool = False,
                 filter_pattern=None, verbose: bool = False,
                 report: str = None) -> int:
    """Run the document's `test` blocks on the chosen tier(s); exit code.

    With ``sweep`` set, run the exhaustive fault sweep instead (py tier only —
    the only tier that executes fault tests); ``--backend`` does not apply.

    With ``mock_requires`` set, run every `lifecycle test` in mock world — every
    unmet `requires` satisfied by a generated mock, zero real providers (py tier
    only; docs/auto-mocks.md).

    With ``schedule_seed`` / ``schedule_seeds`` set, run schedule testing — the
    seeded interleaving sweep (py tier only; roadmap item 295,
    docs/design/295-schedule-testing.md).

    With ``fault_profile`` set (a seed), run the seeded fault profile instead
    (py tier only; docs/fault-tests.md, issue #2728); ``fault_profile_events``
    is how many events it draws.

    With ``list_tests`` set, print the collected test names and execute nothing
    (issue #843); the mode flags above do not apply to a listing.

    With ``filter_pattern`` set, run only the collected test units whose name
    contains it (a plain substring). The selection is pruned on the IR, so every
    tier and every mode that reads a test section runs the same set. A filter
    that selects nothing is a usage error (exit 2), never a silent green; a
    filter that selects only units the requested tier does not run -- `prop
    test` and `fault test` are py-tier-only -- makes that tier report a `skip`
    with the reason (exit 0: nothing was expected to run there) instead of
    handing the emitter a document with nothing to emit, or reporting an empty
    document as a pass (`tier_verdict_for_selection`). `--mock-requires` runs
    lifecycle test units and therefore honours the selection; `--sweep`,
    `--schedule-*` and `--fault-profile` do not run named units at all, so combining them with a
    filter is also a usage error rather than a filter that quietly does
    nothing.

    ``verbose`` (the `-v` observe verb, issue #843) appends a per-test duration
    to the py tier's one-line-per-test output; ``report`` (``"json"`` or
    ``"tap"``) emits a machine-readable per-test report on the py tier instead
    of the human summary. Both apply to the py reference tier only.
    """
    # Before anything is reported: a child's characters must not be able to
    # take the report down on the way out either (issue #2977).
    _reporting_cannot_crash()

    if list_tests:
        return list_command(ir, filter_pattern)

    if filter_pattern is not None:
        if not any(filter_pattern in name for _kind, name in collected_tests(ir)):
            return _empty_selection(ir, filter_pattern)
        if (sweep or schedule_seed is not None or schedule_seeds is not None
                or fault_profile is not None):
            # `--sweep` sweeps every top-level body step of every component,
            # `--schedule-*` every interleaving and `--fault-profile` a seeded
            # draw of those steps; none runs named test units,
            # so a filter over test names cannot select inside them. Refusing
            # is the honest answer: a filter that appeared to select while the
            # whole sweep ran anyway is exactly the silent mismatch #843 is
            # about.
            print("error: --filter selects test units by name, and --sweep / "
                  "--schedule-* / --fault-profile sweep the composition's steps or interleavings "
                  "rather than running named units; run them separately "
                  "(issue #843)", file=sys.stderr)
            return 2
        ir = select_tests(ir, filter_pattern)

    if fault_profile_events is not None and fault_profile is None:
        print("error: --fault-profile-events sets how many events a fault "
              "profile draws; pass it with --fault-profile SEED",
              file=sys.stderr)
        return 2
    if fault_profile_events is not None and fault_profile_events < 1:
        print(f"error: --fault-profile-events must be at least 1, got "
              f"{fault_profile_events}", file=sys.stderr)
        return 2
    if fault_profile is not None and (
            sweep or mock_requires or schedule_seed is not None
            or schedule_seeds is not None):
        # each is its own run mode; running one and dropping the others
        # without a word would read as all of them having run
        print("error: --fault-profile is its own run mode and does not combine "
              "with --sweep, --mock-requires or --schedule-*; run them "
              "separately", file=sys.stderr)
        return 2
    if fault_profile is not None:
        if backend not in ("py", "all"):
            print(f"[fault-profile] note: the fault profile runs on the py "
                  f"reference tier only, not `{backend}` (docs/fault-tests.md)")
        return fault_profile_command(ir, fault_profile, fault_profile_events)

    if schedule_seed is not None or schedule_seeds is not None:
        if backend not in ("py", "all"):
            print(f"[schedule] note: schedule testing runs on the py reference "
                  f"tier only, not `{backend}` (docs/design/295-schedule-testing.md)")
        return schedule_command(ir, seed=schedule_seed, seeds=schedule_seeds)

    if mock_requires:
        if backend not in ("py", "all"):
            print(f"[mock-requires] note: mock world runs on the py reference "
                  f"tier only, not `{backend}` (docs/auto-mocks.md)")
        return mock_requires_command(ir)

    if sweep:
        if backend == "all":
            return cross_tier_sweep_command(ir)
        if backend != "py":
            print(f"[sweep] note: the single-tier fault sweep runs on the py "
                  f"reference tier, not `{backend}` — use `--backend all "
                  f"--sweep` to sweep every runtime (docs/fault-tests.md)")
        return sweep_command(ir)

    from .fault import prop_units, roundtrip_units  # noqa: PLC0415 — no cordis to find them

    if (not (ir.get("tests") or []) and not (ir.get("fault_tests") or [])
            and not roundtrip_units(ir) and not prop_units(ir)):
        print("no tests to run")
        return 0

    if verbose or report:
        if backend != "py":
            print(f"[note] --verbose/--report apply to the py reference tier "
                  f"only, not `{backend}`", file=sys.stderr)

    if backend == "all":
        verdicts = {"pass": 0, "skip": 0, "fail": 0}
        for name, runner in RUNNERS.items():
            # A tier the selection emptied skips with its own reason rather
            # than being handed a document with no unit it runs (#843).
            verdict = tier_verdict_for_selection(ir, name, filter_pattern)
            outcome, message = verdict if verdict is not None else runner(ir)
            verdicts[outcome] += 1
            print(f"[{name}] {_TAG[outcome]}: {message}")
        summary = (f"summary: {verdicts['pass']} pass, "
                   f"{verdicts['skip']} skipped, {verdicts['fail']} failed")
        if verdicts["fail"]:
            print(summary, file=sys.stderr)
            print(f"{verdicts['fail']} tier(s) failed", file=sys.stderr)
            return 1
        print(summary)
        print("all tiers passed")
        return 0

    verdict = tier_verdict_for_selection(ir, backend, filter_pattern)
    if verdict is not None:
        # Nothing the selection keeps runs on this tier, so nothing was
        # expected to run here: report that (a skip, with the reason) instead of
        # failing the run or, on wasm, reporting an empty document as a pass.
        outcome, message = verdict
        print(f"[{backend}] {_TAG[outcome]}: {message}")
        return 0
    if backend == "py":
        if verbose or report:
            outcome, message = RUNNERS["py"](ir, verbose=verbose, report=report)
        else:
            outcome, message = RUNNERS["py"](ir)
        if report is not None:
            # run_py already printed the machine-readable report; do not follow
            # it with the human `[py] ...` summary line.
            return 0 if outcome == "pass" else 1
    else:
        outcome, message = RUNNERS[backend](ir)
    if outcome == "pass":
        print(f"[{backend}] pass: {message}")
        return 0
    print(f"[{backend}] {_TAG[outcome]}: {message}", file=sys.stderr)
    return 1
