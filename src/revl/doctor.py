"""`revl doctor` — per-tier install / toolchain / runtime diagnosis + smoke test
(roadmap item 291).

This project fans out over six backends, several external runtimes, and a
handful of optional dependencies. Any one of them can be absent or subtly wrong
(a too-old Node, a JDK the emitter's `--release 21` rejects, a cordis runtime
that never got installed), and until now the only way to find out was to run the
tier and read the traceback. `revl doctor` answers the whole question in one
command: for every tier and dependency it reports an OK / WARN / MISSING status
with the detected version, then runs a tiny end-to-end smoke test on each tier
that is actually available.

Two rules, the same honesty the runtime drivers already keep (see
:mod:`revl.run_ts` and friends):

  * **Never claim a tool is present without probing it.** Every status comes
    from actually launching the tool (`--version`), resolving an import, or
    checking a path. A probe that raises is a WARN/MISSING with the reason, not
    a crash.
  * **Absence is normal.** A missing optional tool is a WARN, never an error.
    `revl doctor` prints the whole report and exits 0 even when several tiers
    are missing, because reporting the gaps is the entire job.

All probing goes through a small :class:`Prober` seam so the report is testable
without depending on which tools happen to be installed on the test box
(tests/test_doctor.py injects a deterministic fake).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import _childproc

# ------------------------------------------------------------------ statuses

OK = "ok"
WARN = "warn"
MISSING = "missing"

# Smoke-test outcomes, kept distinct from the status vocabulary above: a smoke
# test either ran (pass/fail) or never ran because the tier's toolchain is not
# here (skipped). A skip is never a failure — the roadmap is explicit about that.
PASS = "pass"
FAIL = "fail"
SKIPPED = "skipped"

# The default timeout for a single probe (`--version` and friends answer in
# milliseconds; the ceiling only guards a hung binary).
PROBE_TIMEOUT = 30

# A smoke test compiles and boots a real composition, which can mean a first
# build for a compiled tier, so it gets a much larger ceiling than a version
# probe. A tier that blows past it is reported as a timed-out smoke, not a hang.
SMOKE_TIMEOUT = 90

# The version facts the emitters pin, mirrored here (with their source named) so
# doctor stays decoupled from the runtime drivers and cheap to import — it must
# not drag in the whole run stack just to say what Node it wants.
MIN_NODE = (23, 6)   # revl.run_ts._MIN_NODE — native .ts type-stripping
JAVA_RELEASE = 21    # revl.run_java.JAVAC_RELEASE — emitter lowers `match` to 21

# The trivial, self-contained composition every tier's smoke test boots. It is
# deliberately the *least common denominator* across all six emitters so that a
# smoke FAIL means the tier is broken, never that the program was too fancy:
#
#   * no config block, host builtin, or method-time effect (the wasm tier is the
#     strictest emitter and rejects all three);
#   * Int-only service methods, pure bodies, no Opt/Result construction (the go
#     emitter only builds those in return position);
#   * the service and the component are named apart (a shared name collides in
#     the go emitter's generated types).
#
# What remains is a pure provider that loads, provides, tears down, and proves no
# residue on every tier.
SMOKE_PROGRAM = """\
service Calc {
  fn dbl(n: Int) -> Int
}
component Doubler provides calc: Calc {
  provide calc {
    fn dbl(n) = n + n
  }
}
"""


# ------------------------------------------------------------------- results


@dataclass
class Check:
    """One diagnosed item: its status, the version we detected (if any), and a
    one-line reason. `tier`, when set, links the check to a runnable backend so
    the smoke runner knows whether that tier is available."""

    name: str
    status: str
    version: str | None = None
    detail: str = ""
    tier: str | None = None
    available: bool = False


@dataclass
class Smoke:
    """The outcome of one tier's end-to-end smoke test."""

    tier: str
    outcome: str
    detail: str = ""


@dataclass
class Report:
    revl_version: str
    checks: list[Check] = field(default_factory=list)
    smoke: list[Smoke] = field(default_factory=list)
    # The PYTHONPATH a source checkout needs (see `checkout_pythonpath`); None
    # when revl runs from an installed wheel, where nothing needs exporting.
    checkout: dict | None = None


# -------------------------------------------------------------------- prober


@dataclass
class ProbeResult:
    """The outcome of launching one external command. `found` is False when the
    executable could not be launched at all (not on PATH, or an OSError); a
    launched-but-erroring tool has `found=True` and a nonzero `returncode`."""

    found: bool
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.found and not self.timed_out and self.returncode == 0

    @property
    def text(self) -> str:
        # Version banners land on stdout or stderr depending on the tool
        # (`java -version` writes to stderr); callers want whichever spoke.
        return (self.stdout or self.stderr or "").strip()


class Prober:
    """The real probing seam: run a command, resolve an import, test a path.

    Every method is trivial and side-effect-light on purpose — a test injects a
    fake with the same surface (tests/test_doctor.py) so the whole report can be
    asserted deterministically, independent of the host's installed tools."""

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    def run(self, argv: list[str], timeout: int = PROBE_TIMEOUT,
            stdin: str = "") -> ProbeResult:
        try:
            proc = _childproc.run(argv, capture_output=True,
                                  input=stdin, timeout=timeout, check=False)
        except (OSError, ValueError):
            return ProbeResult(found=False)
        except subprocess.TimeoutExpired:
            return ProbeResult(found=True, timed_out=True)
        return ProbeResult(found=True, returncode=proc.returncode,
                           stdout=proc.stdout or "", stderr=proc.stderr or "")

    def module_available(self, name: str) -> bool:
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):  # a broken install resolves to absent
            return False

    def module_origin(self, name: str) -> str | None:
        """The on-disk file a module would import from (its ``spec.origin``), or
        None when it is not resolvable or has no file (a namespace/builtin). This
        is the exact binding a reproduction pins — *which* copy of ``cordis``
        actually loads, out of however many are on the box."""
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            return None
        if spec is None:
            return None
        origin = spec.origin
        if origin in (None, "built-in", "frozen"):
            locations = list(getattr(spec, "submodule_search_locations", None) or [])
            return locations[0] if locations else None
        return origin

    def dist_version(self, name: str) -> str | None:
        """The installed distribution version of a package, or None when it has
        no resolvable metadata (importable-but-unpackaged — a path-installed
        backend often is — or simply absent). Never raises: an unversioned
        binding is a fact to report, not a crash."""
        try:
            from importlib.metadata import version  # noqa: PLC0415
            return version(name)
        except Exception:  # noqa: BLE001 — any metadata failure reads as "no version"
            return None

    def read_text(self, path: Path) -> str | None:
        """The text of a file, or None if it cannot be read. Used to read a
        runtime's own version stamp off disk (e.g. a ``package.json``) without
        importing or launching it."""
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError:
            return None

    def is_dir(self, path: Path) -> bool:
        try:
            return Path(path).is_dir()
        except OSError:
            return False


# ------------------------------------------------------------ small helpers


def _first_version(text: str) -> str | None:
    """The first dotted version token in a banner, e.g. `1.85.1` from
    `cargo 1.85.1 (...)` or `26.7.0` from `v26.7.0`."""
    match = re.search(r"(\d+(?:\.\d+)+)", text)
    return match.group(1) if match else None


def _major_minor(version: str | None) -> tuple[int, int] | None:
    if not version:
        return None
    parts = version.split(".")
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return None


def revl_version() -> str:
    """The revl version, `revl._version.version()`: the one definition shared
    with the attestation, the gate and the MCP build id (issue #2203)."""
    from revl._version import version  # noqa: PLC0415
    return version()


# ------------------------------------------------------------------- checks
#
# Each check probes one item and returns a Check. None of them raise: a probe
# that cannot answer is a MISSING/WARN with the reason, so the report never
# crashes on a broken tool.


def check_compiler(prober: Prober, version: str) -> Check:
    """The revl compiler itself — the one thing that is definitionally present,
    since it is the code answering. Reported so the version is on the record."""
    return Check("compiler (revl)", OK, version, "the running compiler")


def check_invocation(prober: Prober, argv0: str | None = None,
                     safe_path: bool | None = None) -> Check:
    """Which revl invocation is in use, and whether it has the CWD-shadowing
    window issue #317 closed (roadmap #336).

    The `revl` and `truc` console scripts never had the CWD-shadowing window
    (a script entry point puts its own directory on `sys.path`, never the
    caller's). `python -P -m revl` (PYTHONSAFEPATH, 3.11+) is also window-free.
    The unsafe shape is `python -m revl` (no `-P`) — that puts the CWD at
    `sys.path[0]` ahead of site-packages, and a sibling `.py` (e.g. `cordis.py`
    in a composition's directory) is importable ahead of the real module.

    The check is purely informational: a WARN is the right status when running
    under the unsafe shape, because the program still works for the operator
    doing it on purpose (issue #317's `drop_cwd_entry` closes most of the
    window), but a host reading the doctor output should know which invocation
    they are under. The doctor's `--json` output carries the same fact
    structured, so an automation can alert on the unsafe shape.

    `argv0` and `safe_path` are explicit so a test can pin them; both default
    to the values the running process saw (`sys.argv[0]` and
    `sys.flags.safe_path`).
    """
    argv0 = sys.argv[0] if argv0 is None else argv0
    if safe_path is None:
        safe_path = bool(getattr(sys.flags, "safe_path", False))
    # The console-script path ends in `revl` or `truc` (or the same with a
    # `.exe` suffix on Windows); both land a directory on `sys.path` and
    # never the caller's, so they are the safe shape.
    if Path(argv0).name in ("revl", "truc", "revl.exe", "truc.exe"):
        return Check("invocation", OK, None,
                     f"console script: {argv0}")
    # `python -P -m revl` (PYTHONSAFEPATH) and `python -P -m revl.lsp` are the
    # safe `-m` shapes; `sys.flags.safe_path` is the canonical signal CPython
    # sets for both spellings.
    if safe_path:
        return Check("invocation", OK, None,
                     "python -P -m revl (PYTHONSAFEPATH)")
    # The unsafe shape: `python -m revl` without `-P`. `argv[0]` is the
    # interpreter's path, so the diagnostic points at the call the operator
    # actually made, and tells them the three ways to close the window.
    return Check("invocation", WARN, None,
                 f"`{Path(sys.executable).name} -m revl` puts the CWD at "
                 "sys.path[0] (issue #317) — use `revl` (the console script, "
                 "installed by `setup.sh`), or `python -P -m revl` "
                 "(PYTHONSAFEPATH)")


def check_python(prober: Prober) -> Check:
    """The python backend: the interpreter running doctor. Always OK — it is the
    host. (cordis-py, the py runtime, is a separate line below.)"""
    version = ".".join(str(n) for n in sys.version_info[:3])
    return Check("python backend", OK, version, sys.executable,
                 tier="py", available=True)


def _tool_check(prober: Prober, name: str, argv: list[str],
                tier: str | None = None,
                missing_hint: str = "") -> tuple[Check, ProbeResult]:
    """Shared skeleton for a `<tool> --version`-style probe. Returns a Check
    plus the raw ProbeResult so a caller can layer a version-floor test on top
    (Node, Java). MISSING when the tool is absent or does not answer."""
    exe = argv[0]
    if prober.which(exe) is None:
        hint = f" — {missing_hint}" if missing_hint else ""
        return Check(name, MISSING, None, f"{exe} not on PATH{hint}", tier), \
            ProbeResult(found=False)
    result = prober.run(argv)
    if result.timed_out:
        return Check(name, WARN, None, f"{exe} did not answer in time", tier), result
    if not result.ok:
        return Check(name, MISSING, None,
                     f"{exe} on PATH but `{' '.join(argv[1:]) or exe}` failed", tier), \
            result
    return Check(name, OK, _first_version(result.text), result.text.splitlines()[0]
                 if result.text else "", tier, available=True), result


def check_typescript(prober: Prober) -> Check:
    """The ts backend: Node, and a version floor. Node older than 23.6 cannot
    strip `.ts` types natively, so the runner would fail on its first import;
    that is a WARN (present but too old), distinct from MISSING."""
    check, result = _tool_check(
        prober, "typescript backend (node)", ["node", "--version"], tier="ts",
        missing_hint=f"install Node >= {MIN_NODE[0]}.{MIN_NODE[1]}")
    if check.status is not OK:
        return check
    version = _major_minor(check.version)
    if version is not None and version < MIN_NODE:
        return Check(check.name, WARN, check.version,
                     f"Node {check.version} is too old — needs "
                     f">= {MIN_NODE[0]}.{MIN_NODE[1]} for native .ts stripping",
                     tier="ts", available=False)
    check.detail = f"node {check.version}; runner placement_runner.ts"
    return check


def check_rust(prober: Prober) -> Check:
    """The rust backend: cargo (the build/resolve driver) and, for the banner,
    rustc. cargo present is the availability gate; cordis-rs resolution is left
    to the smoke test so doctor stays fast (no `cargo generate-lockfile` here)."""
    check, _ = _tool_check(
        prober, "rust backend (cargo)", ["cargo", "--version"], tier="rust",
        missing_hint="install a Rust toolchain (https://rustup.rs)")
    if check.status is OK:
        rustc = prober.run(["rustc", "--version"])
        if rustc.ok:
            check.detail = f"cargo {check.version}; {rustc.text.splitlines()[0]}"
    return check


def check_java(prober: Prober) -> Check:
    """The java backend: a working JDK whose javac accepts the emitter's release.

    macOS ships a `javac` shim that errors until a real JDK is installed, so
    being on PATH is not enough — the probe must see it answer. A JDK older than
    the emitter's target (`--release 21`) is present-but-unusable: a WARN naming
    the required version, exactly the JDK-mismatch case this project has hit."""
    javac = _resolve_javac(prober)
    if javac is None:
        return Check("java backend (JDK)", MISSING, None,
                     "no working JDK found (javac that answers -version); "
                     f"install a JDK >= {JAVA_RELEASE}", tier="java")
    result = prober.run([javac, "-version"])
    version = _first_version(result.text)
    major = _major_minor(version)
    if major is not None and major[0] < JAVA_RELEASE:
        return Check("java backend (JDK)", WARN, version,
                     f"JDK {version} is too old — the emitter needs "
                     f">= {JAVA_RELEASE} (found {major[0]})", tier="java")
    return Check("java backend (JDK)", OK, version,
                 f"{result.text.splitlines()[0] if result.text else javac}",
                 tier="java", available=True)


def _resolve_javac(prober: Prober) -> str | None:
    """A javac that actually answers `-version`, preferring an explicitly
    configured JDK, then PATH. A lightweight echo of revl.run_java's resolver:
    doctor only needs *a* working javac to read a version off, not the full
    candidate sweep the runner does."""
    import os  # noqa: PLC0415 — only doctor's java path needs it
    candidates: list[str] = []
    for env in ("JAVA21_HOME", "JAVA_HOME"):
        home = os.environ.get(env)
        if home:
            candidates.append(str(Path(home) / "bin" / "javac"))
    on_path = prober.which("javac")
    if on_path:
        candidates.append(on_path)
    for javac in candidates:
        result = prober.run([javac, "-version"])
        if result.ok:
            return javac
    return None


def check_go(prober: Prober) -> Check:
    """The go backend. `go` reports its version via the `go version` subcommand,
    not a `--version` flag, so the probe uses that form."""
    return _tool_check(
        prober, "go backend", ["go", "version"], tier="go",
        missing_hint="install Go (https://go.dev/dl)")[0]


def check_wasm(prober: Prober) -> Check:
    """The wasm backend: wasmtime (the substrate), plus the Component Model
    tooling (wasm-tools). wasm-tools absent is a WARN on an otherwise-OK tier —
    the module runs, only the component tooling is missing."""
    check, _ = _tool_check(
        prober, "wasm backend (wasmtime)", ["wasmtime", "--version"], tier="wasm",
        missing_hint="install wasmtime (https://wasmtime.dev)")
    if check.status is not OK:
        return check
    tools = prober.run(["wasm-tools", "--version"]) if prober.which("wasm-tools") \
        else ProbeResult(found=False)
    if tools.ok:
        check.detail = f"wasmtime {check.version}; {tools.text.splitlines()[0]}"
    else:
        # Present-but-incomplete: wasmtime runs, Component Model tooling is gone.
        return Check(check.name, WARN, check.version,
                     f"wasmtime {check.version} OK, but wasm-tools "
                     "(Component Model) is not on PATH", tier="wasm",
                     available=True)
    return check


def check_wasm_tools(prober: Prober) -> Check:
    """wasm-tools on its own line too, since it is called out in the roadmap as
    the Wasm Component Model tooling."""
    return _tool_check(
        prober, "wasm Component Model (wasm-tools)", ["wasm-tools", "--version"],
        missing_hint="cargo install wasm-tools")[0]


def check_cordis_py(prober: Prober) -> Check:
    """The cordis-py runtime, resolvable by the interpreter that boots py
    processes (this one). Absent it, py runs and placements skip with a reason —
    a WARN, not a MISSING error, because the compiler itself is fine without it.

    When it *is* resolvable, report the exact binding a reproduction has to pin:
    which copy of ``cordis`` loads (its on-disk origin) and, when it carries
    distribution metadata, its version. This is the "exact cordis bindings" the
    reproducible-workflow issue (#724) calls out — the same fact appears in the
    toolchain-resolution map so two boxes can diff it directly."""
    if not prober.module_available("cordis"):
        return Check("cordis-py runtime", WARN, None,
                     "'cordis' not importable — set up backends/python "
                     "(sh backends/python/setup.sh)")
    version = prober.dist_version("cordis")
    origin = prober.module_origin("cordis")
    if origin is not None:
        detail = f"loaded from {origin}"
        if version is None:
            detail += " (no distribution version stamp)"
    else:
        detail = "importable by the running interpreter"
    return Check("cordis-py runtime", OK, version, detail)


def check_mcp_runtime(prober: Prober, backends_dir: Path) -> Check:
    """What `revl mcp serve` will do on this interpreter (issue #1692): serve
    every verb (cordis importable), re-execute under the repository's runtime
    venv (that venv can import cordis), or serve with the runtime verbs refused
    by name. The last is a WARN that names them, so a benchmark or an agent
    learns it before the first call rather than one failed verb at a time."""
    from .mcp.runtime_gate import GATE_PROBE, RUNTIME_VERBS  # noqa: PLC0415 - lazy

    if prober.module_available("cordis"):
        return Check("mcp server runtime", OK, None,
                     "every MCP verb is available under this interpreter")
    from ._paths import venv_python  # noqa: PLC0415

    venv = venv_python(backends_dir / "python" / ".venv")
    if prober.run([str(venv), *GATE_PROBE]).ok:
        return Check("mcp server runtime", OK, None,
                     f"`revl mcp serve` re-executes under {venv}, which can "
                     "import cordis")
    return Check("mcp server runtime", WARN, None,
                 f"`revl mcp serve` would refuse {len(RUNTIME_VERBS)} verbs "
                 f"({', '.join(sorted(RUNTIME_VERBS))}): no cordis here and no "
                 f"runtime venv at {venv}. Fix: sh "
                 f"{backends_dir / 'python' / 'setup.sh'}")


def check_mcp_client_config(prober: Prober, backends_dir: Path) -> Check:
    """Whether an MCP client can be pointed at `revl mcp serve` (issue #2281):
    some interpreter has to import both revl and cordis, and
    `revl mcp serve --print-config` prints a block naming it. Same candidates,
    same probe (no inherited PYTHONPATH) and same source-checkout fallback as
    that command, so the two cannot disagree."""
    from .mcp import print_config  # noqa: PLC0415 - lazy

    options = print_config.candidates(backends_dir / "python")
    found = print_config.resolve(
        options, lambda argv: prober.run(argv).ok,
        checkout_pythonpath(prober, backends_dir))
    if found is not None:
        python, env = found
        how = (f", with `env` PYTHONPATH={env['PYTHONPATH']}" if env else "")
        return Check("mcp client config", OK, None,
                     f"`revl mcp serve --print-config` names {python}, which "
                     f"imports revl and cordis{how}")
    return Check("mcp client config", WARN, None,
                 "no interpreter imports both revl and cordis with no PYTHON* "
                 f"environment (PYTHONPATH, PYTHONHOME) (tried "
                 f"{', '.join(str(p) for p in options)}), so "
                 "`revl mcp serve --print-config` has nothing to name. Fix: sh "
                 f"{backends_dir / 'python' / 'setup.sh'}")


def _package_json_version(prober: Prober, path: Path) -> str | None:
    """The ``version`` field of a JS package's ``package.json`` at *path*, read
    off disk (never launching node), or None if it is unreadable or malformed."""
    text = prober.read_text(path)
    if not text:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def check_cordis_ts(prober: Prober, backends_dir: Path) -> Check:
    """The cordis-ts runtime — installed under the typescript backend's
    node_modules, the same location the ts driver checks. Report its pinned
    version (read from the package's own ``package.json``) so the exact ts
    binding is on the record for a reproduction, not just its path."""
    cordis = backends_dir / "typescript" / "node_modules" / "cordis"
    if not prober.is_dir(cordis):
        return Check("cordis-ts runtime", WARN, None,
                     "not installed (backends/typescript/node_modules/cordis "
                     "missing) — run `npm install` there")
    version = _package_json_version(prober, cordis / "package.json")
    return Check("cordis-ts runtime", OK, version, f"installed at {cordis}")


def check_mtls(prober: Prober) -> Check:
    """mTLS support: the network seam is Python `ssl` (a mutual-auth
    SSLContext), and minting loopback test certs needs the openssl CLI. `ssl`
    is stdlib, so the OK case is normal; a missing openssl CLI is a WARN because
    only the throwaway-cert path needs it, not the transport itself."""
    if not prober.module_available("ssl"):
        return Check("mTLS support", MISSING, None,
                     "the Python `ssl` module is unavailable")
    if prober.which("openssl") is None:
        return Check("mTLS support", WARN, None,
                     "ssl OK, but the openssl CLI (loopback test-cert minting) "
                     "is not on PATH")
    result = prober.run(["openssl", "version"])
    return Check("mTLS support", OK, _first_version(result.text),
                 f"ssl + {result.text.splitlines()[0] if result.ok else 'openssl'}")


def check_otel(prober: Prober) -> Check:
    """OpenTelemetry export is an optional extra (`pip install '.[otel]'` from a
    checkout). Its absence is the normal base install, so MISSING here reads as
    'not enabled', a WARN-level fact rather than an error."""
    if prober.module_available("opentelemetry"):
        version = None
        try:
            from importlib.metadata import version as _v  # noqa: PLC0415
            version = _v("opentelemetry-api")
        except Exception:  # noqa: BLE001
            pass
        return Check("OpenTelemetry (revl[otel])", OK, version, "SDK importable")
    return Check("OpenTelemetry (revl[otel])", WARN, None,
                 "optional extra not installed "
                 "(pip install '.[otel]' from a checkout)")


def check_stdlib_version(prober: Prober) -> Check:
    """The stdlib version stamp (roadmap item 389).

    Reports the version this compiler expects and, crucially, warns when the
    stdlib the import resolver would actually LOAD carries a different stamp —
    the drift a consumer's vendored byte-copy falls into (the item-104
    `value_is_object` case). ``prober`` is unused: this check reads files, not
    tools, but keeps the uniform signature so ``diagnose`` treats it like any
    other check.
    """
    from .stdlib_version import (  # noqa: PLC0415 — lazy, no import-time cost
        EXPECTED_STDLIB_VERSION,
        check_drift,
        read_stamp,
        resolve_loaded_stdlib_dir,
    )

    loaded_dir = resolve_loaded_stdlib_dir()
    drift = check_drift(loaded_dir, EXPECTED_STDLIB_VERSION)
    if drift is None:
        return Check("stdlib version stamp", OK, EXPECTED_STDLIB_VERSION,
                     "loaded stdlib matches the version this compiler expects")
    loaded = read_stamp(loaded_dir) or "unstamped"
    return Check("stdlib version stamp", WARN, EXPECTED_STDLIB_VERSION,
                 f"{drift} (loaded {loaded} from {loaded_dir})")


def check_approval_wal(prober: Prober) -> Check:
    """Where the approval WAL will actually be written, and whether it is
    DURABLE (issue #289).

    The gate's authority is recorded in the WAL, and the WAL directory resolves
    at runtime from the environment (``REVL_WAL_DIR`` / ``XDG_STATE_HOME`` /
    HOME). When no durable candidate can be created and written — a read-only or absent HOME
    — it falls back to the process tempdir, which the OS may clear at any time.
    That used to happen silently; it is a warning at the call site now, and this
    is the same fact where an operator goes to ask "is this set up correctly".

    ``prober`` is unused (this reads the environment and the filesystem, not a
    tool) but keeps the uniform signature. Resolving CREATES the directory, the
    same one the next session would create — the honest probe of "can this be
    written" is to write it.
    """
    from .wal import resolve_wal_dir  # noqa: PLC0415 — lazy, no import-time cost

    try:
        resolution = resolve_wal_dir()
    except Exception as exc:  # noqa: BLE001 — a probe never crashes the report
        return Check("approval WAL durability", WARN, None,
                     f"could not resolve the WAL directory: {exc}")
    return Check("approval WAL durability",
                 OK if resolution.durable else WARN, None, resolution.summary())


# ------------------------------------------------------ checkout PYTHONPATH
#
# A source checkout is not installed: `src/revl`, the cordis-py clone and the
# python backend directory (`emit`, `runtime`) each have to be on the path of
# whatever interpreter boots a composition. Doctor prints that path as one
# copy-pasteable line instead of leaving it to be rediscovered from an import
# error.

#: `backends/python/setup.sh` clones cordis-py here (relative to that directory)
#: unless `CORDIS_PY` names another clone. Mirrored, not imported: the script is
#: the source of truth, doctor only has to land on the same directory.
CORDIS_CLONE_ENV = "CORDIS_PY"
CORDIS_CLONE_DEFAULT = ".cordis-py"


def _cordis_src(prober: Prober, backends_dir: Path,
                env: dict[str, str]) -> tuple[Path, bool]:
    """``(cordis-py's ``src`` directory, whether cordis was found there)``.

    Order: the clone `setup.sh` makes (honouring its ``CORDIS_PY`` override, a
    relative one resolved against ``backends/python`` as the script does), then
    wherever the running interpreter already imports ``cordis`` from. Absent
    both, the first is returned as the *expected* location."""
    python_dir = backends_dir / "python"
    clone = Path(env.get(CORDIS_CLONE_ENV) or CORDIS_CLONE_DEFAULT)
    if not clone.is_absolute():
        clone = python_dir / clone
    expected = clone / "src"
    if prober.is_dir(expected / "cordis"):
        return expected, True
    origin = prober.module_origin("cordis")
    if origin is not None:
        # `<src>/cordis/__init__.py` (or the package directory itself): the
        # `src` that holds the package is two levels up from the file, one up
        # from the directory.
        path = Path(origin)
        return (path.parent.parent if path.name.endswith(".py")
                else path.parent), True
    return expected, False


def checkout_pythonpath(prober: Prober, backends_dir: Path,
                        env: dict[str, str] | None = None) -> dict | None:
    """The PYTHONPATH a source checkout needs to boot a composition, or None
    when this revl is an installed wheel (``backends/`` packaged inside the
    module, no ``src/revl`` beside it).

    Entries, in order: ``<revl>/src``, cordis-py's ``src`` (the clone
    ``backends/python/setup.sh`` makes, or wherever ``cordis`` already imports
    from), and ``<revl>/backends/python``. When cordis is not there the line is
    still complete (the path is where setup.sh will put it) and carries a
    comment saying so and how to fetch it."""
    env = os.environ if env is None else env
    repo = backends_dir.parent
    if not (prober.is_dir(repo / "src" / "revl")
            and prober.is_dir(backends_dir / "python")):
        return None
    cordis, found = _cordis_src(prober, backends_dir, env)
    entries = [str(repo / "src"), str(cordis), str(backends_dir / "python")]
    line = "export PYTHONPATH=" + shlex.quote(os.pathsep.join(entries))
    fetch = f"sh {backends_dir / 'python' / 'setup.sh'}"
    if not found:
        line += f"  # cordis-py not found, expected at {cordis}; fetch it: {fetch}"
    return {"pythonpath": entries, "export": line,
            "cordis": {"found": found, "path": str(cordis),
                       "fetch": None if found else fetch}}


# --------------------------------------------------------------- diagnose


def diagnose(prober: Prober | None = None,
             backends_dir: Path | None = None) -> Report:
    """Build the full report. Pure over the injected prober, so the whole thing
    is deterministically testable without touching the host's real tools."""
    prober = prober or Prober()
    if backends_dir is None:
        backends_dir = Path(__file__).resolve().parents[2] / "backends"

    version = revl_version()
    checks = [
        check_compiler(prober, version),
        check_invocation(prober),
        check_python(prober),
        check_typescript(prober),
        check_rust(prober),
        check_java(prober),
        check_go(prober),
        check_wasm(prober),
        check_wasm_tools(prober),
        check_cordis_py(prober),
        check_cordis_ts(prober, backends_dir),
        check_mcp_runtime(prober, backends_dir),
        check_mcp_client_config(prober, backends_dir),
        check_mtls(prober),
        check_otel(prober),
        check_stdlib_version(prober),
        check_approval_wal(prober),
    ]
    return Report(version, checks,
                  checkout=checkout_pythonpath(prober, backends_dir))


# ------------------------------------------------------------- needs (#3443)
#
# `revl doctor FILES...` resolves the packages every extern declares with
# `needs { py: [...], ts: [...] }`, one Check row per package, so a missing
# package is found before a run instead of at the first call. py resolves in
# this interpreter (the one `revl run` boots the py tier in); ts walks up from
# the file to the nearest `node_modules/<package>/package.json`.

_CMP = re.compile(r"\s*(\^|~=|~|>=|<=|==|!=|>|<|=)?\s*v?([0-9][0-9A-Za-z.*+-]*)\s*")


def _release(version: str) -> tuple[int, ...]:
    """The numeric release of a version: `1.10.0rc1` -> (1, 10, 0)."""
    out = []
    for part in re.split(r"[.+-]", version):
        m = re.match(r"\d+", part)
        if not m:
            break
        out.append(int(m.group()))
        if m.group() != part:
            break
    return tuple(out)


def _pad(a: tuple[int, ...], n: int) -> tuple[int, ...]:
    return a + (0,) * (n - len(a))


def _wanted(want: str) -> tuple[tuple[int, ...], bool]:
    """The numeric prefix a clause writes and whether it ends in a wildcard:
    `1.4.*` -> ((1, 4), True), `1.x` -> ((1,), True), `1.2` -> ((1, 2), False)."""
    out: list[int] = []
    for part in want.split("+")[0].split("."):
        if part in ("*", "x", "X"):
            return tuple(out), True
        m = re.match(r"\d+", part)
        if not m:
            break
        out.append(int(m.group()))
        if m.group() != part:
            break
    return tuple(out), False


def _bump(w: tuple[int, ...]) -> tuple[int, ...]:
    """The first release past every version `w` prefixes: (1, 2) -> (1, 3)."""
    return w[:-1] + (w[-1] + 1,)


# A pre-release tag: PEP 440 `a`/`b`/`rc`/`dev` after a digit, or a semver
# `-tag` before any `+build`.
_PRE = re.compile(r"(?i)\d(a|b|c|rc|alpha|beta|pre|preview|dev)\d*\b|\.dev\d*")


def _is_pre(version: str) -> bool:
    core = version.split("+")[0]
    return bool(_PRE.search(core)) or "-" in core.lstrip("v")


def _suffix(version: str) -> str:
    """What follows the numeric release, local part dropped: `1.4.5.post1` ->
    `post1`, `1.4.5+local` -> ``. Exact equality compares it too."""
    core = version.strip().lstrip("vV").split("+")[0]
    return re.sub(r"^\d+(\.\d+)*", "", core).lstrip(".-_").lower()


def _one_clause(op: str, want: str, have: tuple[int, ...],
                version: str = "") -> bool:
    w, wild = _wanted(want)
    if not w:
        # `*` or `x`: any version (and `!= *` none).
        return op != "!="
    n = max(len(w), len(have), 3)
    h, wp = _pad(have, n), _pad(w, n)
    prefix = h[:len(w)] == w
    if op == "^":
        # semver caret: fixed up to the left-most non-zero written component
        # (`^1.2.3` fixes 1, `^0.2.3` fixes 0.2, `^0.0.3` fixes 0.0.3, `^0.x` 0).
        lead = next((i for i, x in enumerate(w) if x), len(w) - 1)
        return h >= wp and h[:lead + 1] == w[:lead + 1]
    if op == "~=":
        # PEP 440: `~=1.4.5` is `>= 1.4.5, == 1.4.*`.
        keep = max(len(w) - 1, 1)
        return h >= wp and h[:keep] == w[:keep]
    if op == "~":
        # semver: `~1.2.3` and `~1.2` fix major.minor, `~1` the major.
        keep = min(len(w), 2)
        return h >= wp and h[:keep] == w[:keep]
    if op in ("", "="):
        # a bare or `=` version is a semver X-range when partial or wild:
        # `1`, `1.x` and `1.2` admit every release they prefix.
        return (prefix if (wild or len(w) < 3)
                else h == wp and _suffix(version) == _suffix(want))
    if op in ("==", "!="):
        # PEP 440: `== 1.4.*` is a prefix match; `== 1.2` without a wildcard
        # is 1.2.0 exactly (zero padding), and `== 1.4.5` is not 1.4.5.post1.
        match = prefix if wild else (h == wp and _suffix(version) == _suffix(want))
        return match if op == "==" else not match
    if wild:
        # `<= 1.x` is `< 2`, `> 1.x` is `>= 2`; `>= 1.x` and `< 1.x` read
        # the padded lower bound.
        top = _pad(_bump(w), n)
        return {">=": h >= wp, ">": h >= top, "<=": h < top, "<": h < wp}[op]
    return {">=": h >= wp, ">": h > wp, "<=": h <= wp, "<": h < wp}[op]


def version_satisfies(version: str, spec: str, tier: str = "py") -> bool | None:
    """Whether `version` satisfies `spec`, or None when the spec cannot be read.

    Covers the comparators a declaration writes in practice on both tiers
    (`>=`, `>`, `<=`, `<`, `==`, `!=`, `~=`, `^`, `~`, a bare version, the
    wildcards `*` and `x`), joined by `,` or spaces (all must hold) and `||`
    (any group). On ts (npm semver) a pre-release satisfies a range only when
    the range itself names a pre-release; on py an installed pre-release is
    compared like any release, as PEP 440 accepts one already present.
    Epochs (`1!2.0`) are not handled."""
    have = _release(version)
    if not have:
        return None
    groups = []
    for group in spec.split("||"):
        group = re.sub(r"(\^|~=|~|>=|<=|==|!=|>|<|=)\s+", r"\1", group.strip())
        clauses = [c for c in re.split(r"[,\s]+", group) if c]
        if not clauses:
            return None
        parsed = []
        for clause in clauses:
            if clause in ("*", "x", "X"):
                parsed.append(("", clause))
                continue
            m = _CMP.fullmatch(clause)
            if not m:
                return None
            parsed.append((m.group(1) or "", m.group(2)))
        groups.append(all(_one_clause(op, want, have, version) for op, want in parsed))
    if tier == "ts" and _is_pre(version) and not any(_is_pre(w) for w in re.split(r"[\s,|]+", spec)
                                     if re.match(r"[\^~<>=!v]*\d", w)):
        return False
    return any(groups)


def _needs_subject(ext: str, pkg: dict) -> str:
    extra = " ".join(x for x in (pkg.get("dist"), pkg.get("spec")) if x)
    label = f"`{pkg['module']}`" + (f" (`{extra}`)" if extra else "")
    return f"`{ext}` needs {label}"


def _check_py_need(prober: Prober, ext: str, pkg: dict) -> Check:
    name = f"needs {ext} py: {pkg['module']}"
    subject = _needs_subject(ext, pkg)
    # Never import the package: `find_spec("pkg.sub")` imports `pkg` (runs its
    # `__init__`), and a check before a run must not run the code it checks.
    # A top-level `find_spec` only locates, so a dotted name is probed by its
    # top-level package and the row says the submodule was not probed.
    top = pkg["module"].split(".")[0]
    if not prober.module_available(top):
        return Check(name, MISSING, None, f"{subject} on py: not installed")
    found = ("module found" if top == pkg["module"] else
             f"package `{top}` found (submodule `{pkg['module']}` not probed)")
    dist, spec = pkg.get("dist"), pkg.get("spec")
    version = prober.dist_version(dist) if dist else None
    if spec is None:
        return Check(name, OK, version, found)
    if version is None:
        return Check(name, MISSING, None,
                     f"{subject} on py: `{dist}` has no installed version")
    ok = version_satisfies(version, spec)
    if ok is None:
        return Check(name, WARN, version, f"{subject} on py: cannot read `{spec}`")
    if not ok:
        return Check(name, MISSING, version,
                     f"{subject} on py: found {version}, which `{spec}` excludes")
    return Check(name, OK, version, f"{found}; {dist} {version} satisfies {spec}")


def _check_ts_need(prober: Prober, ext: str, pkg: dict, base: Path) -> Check:
    name = f"needs {ext} ts: {pkg['module']}"
    subject = _needs_subject(ext, pkg)
    text = None
    for d in [base, *base.parents]:
        text = prober.read_text(d / "node_modules" / pkg["module"] / "package.json")
        if text is not None:
            break
    if text is None:
        return Check(name, MISSING, None, f"{subject} on ts: not installed")
    try:
        version = json.loads(text).get("version")
    except (ValueError, AttributeError):
        version = None
    spec = pkg.get("spec")
    if spec is None:
        return Check(name, OK, version, "package found")
    if not isinstance(version, str):
        return Check(name, MISSING, None,
                     f"{subject} on ts: its package.json has no version")
    ok = version_satisfies(version, spec, "ts")
    if ok is None:
        return Check(name, WARN, version, f"{subject} on ts: cannot read `{spec}`")
    if not ok:
        return Check(name, MISSING, version,
                     f"{subject} on ts: found {version}, which `{spec}` excludes")
    return Check(name, OK, version, f"package found; {version} satisfies {spec}")


def check_needs(prober: Prober, ir: dict, tiers, base: Path) -> list[Check]:
    """One Check per package every extern of `ir` declares, on the tiers in
    `tiers` (the ones this box can run). A tier the box cannot run is one WARN
    row per extern instead, so an unchecked declaration is never silent."""
    out: list[Check] = []
    for ext in ir.get("externs") or []:
        for tier, pkgs in (ext.get("needs") or {}).items():
            if tier not in tiers:
                out.append(Check(f"needs {ext['name']} {tier}", WARN, None,
                                 f"the {tier} tier is not available here, so its "
                                 f"{len(pkgs)} declared package(s) are unchecked"))
                continue
            for pkg in pkgs:
                out.append(_check_py_need(prober, ext["name"], pkg) if tier == "py"
                           else _check_ts_need(prober, ext["name"], pkg, base))
    return out


def needs_report(files: list[str], prober: Prober, report: Report) -> list[Check]:
    """Compile each file and check its declared packages against the tiers
    `report` says are runnable (py always: it is the interpreter doctor runs in)."""
    from .compiler import compile_files  # noqa: PLC0415 - lazy, keeps doctor light
    tiers = {"py"}
    if any(c.name == "typescript backend (node)" and c.status is OK
           for c in report.checks):
        tiers.add("ts")
    checks: list[Check] = []
    for f in files:
        ir = compile_files([f])
        checks.extend(check_needs(prober, ir, tiers, Path(f).resolve().parent))
    return checks


# ----------------------------------------------------------------- smoke
#
# A per-tier end-to-end smoke test: compile the trivial program to the tier and
# (where a runner exists) boot it once. Only tiers whose toolchain is available
# are run; a MISSING tier is reported as skipped-because-unavailable, never a
# failure.


def _tier_availability(report: Report) -> dict[str, tuple[bool, str]]:
    """tier -> (available, reason-if-not), read off the checks that gate it."""
    out: dict[str, tuple[bool, str]] = {}
    for check in report.checks:
        if check.tier is None:
            continue
        # cordis-py additionally gates the py tier's actual boot.
        available = check.available
        reason = check.detail if not available else ""
        out[check.tier] = (available, reason)
    py = out.get("py")
    cordis_ok = any(c.name == "cordis-py runtime" and c.status is OK
                    for c in report.checks)
    if py is not None and not cordis_ok:
        out["py"] = (False, "cordis-py runtime not resolvable")
    ts = out.get("ts")
    cordis_ts_ok = any(c.name == "cordis-ts runtime" and c.status is OK
                       for c in report.checks)
    if ts is not None and ts[0] and not cordis_ts_ok:
        out["ts"] = (False, "cordis-ts runtime not installed")
    return out


def run_smoke(report: Report, prober: Prober | None = None,
              runner=None, tiers: list[str] | None = None,
              timeout: int = SMOKE_TIMEOUT) -> list[Smoke]:
    """Run the smoke test for every available tier. `runner(tier, timeout)` is
    the injectable boot step (defaults to a real `revl run --once` subprocess),
    returning a ProbeResult; a MISSING tier is skipped with its reason."""
    prober = prober or Prober()
    runner = runner or _default_smoke_runner
    tiers = tiers or ["py", "ts", "rust", "java", "go", "wasm"]
    availability = _tier_availability(report)

    results: list[Smoke] = []
    for tier in tiers:
        available, reason = availability.get(tier, (False, "tier not diagnosed"))
        if not available:
            results.append(Smoke(tier, SKIPPED,
                                 reason or "toolchain unavailable"))
            continue
        result = runner(tier, timeout)
        if result.timed_out:
            results.append(Smoke(tier, FAIL, f"smoke timed out (> {timeout}s)"))
        elif result.ok:
            results.append(Smoke(tier, PASS, "compiled and booted (--once)"))
        else:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            results.append(Smoke(tier, FAIL,
                                 detail[-1] if detail else "boot failed"))
    return results


def _default_smoke_runner(tier: str, timeout: int) -> ProbeResult:
    """Boot the trivial program on `tier` via a real `revl run --once`
    subprocess, under this same interpreter. Success is exit 0 — the driver
    exits nonzero on a residue failure or a skip-with-reason, so the exit code
    is the honest signal without parsing markers."""
    import tempfile  # noqa: PLC0415

    prober = Prober()
    with tempfile.TemporaryDirectory() as tmp:
        program = Path(tmp) / "smoke.rvl"
        program.write_text(SMOKE_PROGRAM, encoding="utf-8")
        argv = [sys.executable, "-m", "revl", "run", str(program),
                "--backend", tier, "--once"]
        # stdin closed (empty): the REPL hits EOF and the once round-trip runs.
        return prober.run(argv, timeout=timeout, stdin="")


# ---------------------------------------------------------------- rendering


_STATUS_LABEL = {OK: "OK", WARN: "WARN", MISSING: "MISSING"}
_SMOKE_LABEL = {PASS: "PASS", FAIL: "FAIL", SKIPPED: "SKIP"}


def render_text(report: Report) -> str:
    """The human table: one aligned row per check, then the smoke section."""
    lines = [f"revl doctor — compiler {report.revl_version}", ""]
    width = max((len(c.name) for c in report.checks), default=0)
    for check in report.checks:
        label = _STATUS_LABEL.get(check.status, check.status.upper())
        version = f" {check.version}" if check.version else ""
        detail = f"  {check.detail}" if check.detail else ""
        lines.append(f"  [{label:<7}] {check.name:<{width}}{version}{detail}")

    resolved = resolution(report)
    lines.append("")
    lines.append("toolchain resolution (pin these to reproduce a run):")
    rwidth = max(len(name) for name in resolved)
    for name, version in resolved.items():
        lines.append(f"  {name:<{rwidth}}  {version if version else '-'}")

    if report.smoke:
        lines.append("")
        lines.append("smoke test (compile + boot --once, available tiers only):")
        twidth = max(len(s.tier) for s in report.smoke)
        for smoke in report.smoke:
            label = _SMOKE_LABEL.get(smoke.outcome, smoke.outcome.upper())
            detail = f"  {smoke.detail}" if smoke.detail else ""
            lines.append(f"  [{label:<7}] {smoke.tier:<{twidth}}{detail}")

    if report.checkout:
        lines.append("")
        lines.append("source checkout: to boot a composition from it with "
                     "another interpreter, run")
        lines.append(f"  {report.checkout['export']}")

    counts = _counts(report)
    lines.append("")
    lines.append(f"  {counts['ok']} OK, {counts['warn']} WARN, "
                 f"{counts['missing']} MISSING"
                 + (f"; smoke {counts['smoke_pass']} pass / "
                    f"{counts['smoke_fail']} fail / "
                    f"{counts['smoke_skipped']} skipped"
                    if report.smoke else ""))
    return "\n".join(lines)


def _counts(report: Report) -> dict[str, int]:
    return {
        "ok": sum(1 for c in report.checks if c.status is OK),
        "warn": sum(1 for c in report.checks if c.status is WARN),
        "missing": sum(1 for c in report.checks if c.status is MISSING),
        "smoke_pass": sum(1 for s in report.smoke if s.outcome is PASS),
        "smoke_fail": sum(1 for s in report.smoke if s.outcome is FAIL),
        "smoke_skipped": sum(1 for s in report.smoke if s.outcome is SKIPPED),
    }


# The pieces whose exact versions a reproduction must pin, paired with the check
# each is read from. The order is stable so the resolution reads identically on
# every box — an operator or an automation can diff two resolutions line for line.
_RESOLUTION_SOURCES: tuple[tuple[str, str], ...] = (
    ("revl", "compiler (revl)"),
    ("python", "python backend"),
    ("stdlib", "stdlib version stamp"),
    ("cordis-py", "cordis-py runtime"),
    ("cordis-ts", "cordis-ts runtime"),
    ("node", "typescript backend (node)"),
    ("cargo", "rust backend (cargo)"),
    ("javac", "java backend (JDK)"),
    ("go", "go backend"),
    ("wasmtime", "wasm backend (wasmtime)"),
    ("wasm-tools", "wasm Component Model (wasm-tools)"),
)


def resolution(report: Report) -> dict[str, str | None]:
    """The reproducible toolchain resolution (roadmap item 461, issue #724): a
    normalized ``{component: version}`` map an operator or agent captures on one
    box and diffs against another to find the drift that broke a reproduction.

    Reproducing behavior has repeatedly needed the *exact* compiler / runtime /
    cordis bindings, and until now those facts were scattered across the per-row
    ``detail`` strings — readable, but not diffable. This gathers the same data
    into one stable, greppable place. A component that is absent (or importable
    but unversioned) resolves to ``null`` — an explicit "not pinned here", still
    a fact worth diffing, never an omitted key."""
    by_name = {c.name: c for c in report.checks}
    out: dict[str, str | None] = {}
    for key, check_name in _RESOLUTION_SOURCES:
        check = by_name.get(check_name)
        out[key] = check.version if check is not None else None
    return out


def to_json(report: Report) -> dict:
    """The machine-readable form for an agent calling `revl doctor --json`."""
    return {
        "revl_version": report.revl_version,
        "checks": [
            {"name": c.name, "status": c.status, "version": c.version,
             "detail": c.detail, "tier": c.tier}
            for c in report.checks
        ],
        "smoke": [
            {"tier": s.tier, "outcome": s.outcome, "detail": s.detail}
            for s in report.smoke
        ],
        "resolution": resolution(report),
        "checkout": report.checkout,
        "summary": _counts(report),
    }


# ------------------------------------------------------------------- verb


def doctor_command(args) -> int:
    """`revl doctor` — diagnose every tier and dependency, then smoke-test the
    available ones. Always exits 0: reporting the gaps is the job, so a missing
    or failing tier is a line in the report, never a nonzero exit."""
    report = diagnose()
    files = list(getattr(args, "files", None) or [])
    if files:
        from .errors import RevlError, RevlErrors  # noqa: PLC0415
        try:
            report.checks.extend(needs_report(files, Prober(), report))
        except (RevlError, RevlErrors) as exc:
            print(f"revl doctor: cannot check the declared packages: {exc}",
                  file=sys.stderr)
            return 1
    if not getattr(args, "no_smoke", False):
        timeout = getattr(args, "smoke_timeout", None) or SMOKE_TIMEOUT
        report.smoke = run_smoke(report, timeout=timeout)

    if getattr(args, "json", False):
        print(json.dumps(to_json(report), indent=2))
    else:
        print(render_text(report))
    return 0
