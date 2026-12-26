"""`revl run --placement`: launch a composition split across processes.

The placement file (TOML/JSON) assigns each component to a named process, and
each process declares its `backend`:

    [config.PgDatabase]
    url = "postgres://primary:5432/app"

    [processes.provider]
    components = ["PgDatabase"]          # backend defaults to "py"

    [processes.consumer]
    backend = "rust"                     # or "py" | "node" | "ts" | "java" | "go"
    components = ["UserCache"]
    probe = ["cache.put('alice', '42')", "cache.get('alice')"]

The conductor compiles the `.rvl`, checks that the runtimes the placement asks
for are actually installed (the preflight — a missing runtime is one
diagnostic here, not one traceback per child), works out the seams from the IR
(which key each process provides, which it requires from another), assigns a
Unix socket per provider, and spawns one runner per process wired so a key
required across a process boundary is served on one side and proxied on the
other. This is the manifest-driven form of what demo/bridge_pypy.py did by
hand (docs/interop-bridge.md §5: the broker is a placement map plus per-backend
proxy/stub).

Each seam is described to *both* sides from the IR: the consumer's spec carries
the proxy's method list, the provider's carries the same list as the stub's
allowlist, so the served surface is exactly the operations the `service`
declares (G8; docs/interop-bridge.md §3 "Trust model" for what that does and
does not buy).

Backends and their runners:
- py   -> src/revl/_process_runner.py            (cordis-py; reactive)
- node -> backends/typescript/placement_runner.ts (cordis-ts; reactive)
          `ts` is accepted as an alias for `node` (the manifest names the
          runtime the process boots on; every other surface calls the tier
          `ts`), so a placement file reads the same everywhere
- rust -> backends/rust/placement_runner          (cordis-rs; reactive; the
          proxy/stub/dispatch table is emitted per composition by
          backends/rust/emit.py, so it both consumes and serves)
- java -> backends/java/placement/{Real,}PlacementRunner (real cordis4j on a
          JDK 21 when present — reactive, generic reflection proxy — else the
          in-repo stub runtime, which crosses but does not withdraw)
- go   -> backends/go/placement_runner (cordis-go; reactive; the
          proxy/stub/dispatch table is emitted per composition by
          backends/go/emit.py, so it both consumes and serves)
"""

from __future__ import annotations

import _thread
import hashlib
import importlib.util
import ipaddress
import json
import os
import posixpath
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import _childproc
from ._paths import backends_root, stdlib_root, venv_python
from .activation import local_prereqs
from .attest import canonical_hash
from .deploy import (ADMISSION_PEER_BOUND, ADMISSION_SEALED,
                     ADMISSION_UNVERIFIED, REPLAY_WINDOW_PEERS,
                     REPLAY_WINDOW_PER_PEER, SeamAdmission,
                     render_seam_admissions)
from .compiler import compile_files
from .composition import unfit_config
from .distribute import distributability
from .errors import RevlError
from .peer_offer import PlacementSlot, offer_admission, offer_eligible
from .refusal import refusals
from .resources import PRIMITIVE_TYPE_NAMES, _STRUCTURAL_HEADS, resource_base
from .tee_attestation import TeeError, TeeRequirement, TdxPolicy
from .typecheck import FN_HEAD, parse_type
from .estop import (HALTED_LINE, LATCH_ENV, TIERS_WITH_ESTOP, latch_path,
                    read_latch)
from . import placement_wal
from . import sandbox_runtime as _sb
from .sandbox_runtime import resolve_driver as resolve_sandbox_driver
from .sandbox_runtime import _OCI_ARCH_UNAME, accepted_uname

KNOWN_BACKENDS = ("py", "node", "ts", "rust", "java", "go")

# Every seam call carries a deadline (docs/seam-deadlines.md): a cross-process
# round-trip against a wedged provider must not block its consumer forever, so
# each proxied seam gets a per-operation deadline default. This is the
# composition-wide fallback (seconds); the placement file overrides it per
# process (`seam_deadline`) or per operation (`[processes.<p>.seam_deadlines]`).
DEFAULT_SEAM_DEADLINE = 30.0

# The TypeScript tier is `node` in the placement manifest (the process runs
# on the Node runtime) but `ts` on every other surface (run.py, `revl test`,
# the README, the conformance matrix). Both spellings are accepted; `ts` is
# canonicalized to `node` at the manifest edge so the rest of the conductor
# keys on one name.
_BACKEND_ALIASES = {"ts": "node"}


def _canonical_backend(name: str) -> str:
    return _BACKEND_ALIASES.get(name, name)


# --------------------------------------------------------------------------
# network placement (roadmap item 56): a seam may name a machine (host:port)
# instead of a local process. Transport is TCP + mutual TLS; identity per
# process derives from the operator model (item 55). docs/network-placement.md.
# --------------------------------------------------------------------------


def seam_latency_ms(host: str, port: int, samples: int = 5,
                    timeout: float = 1.0) -> float | None:
    """A **real** per-seam latency number for a network seam: the median TCP
    connect round-trip to ``host:port``, in milliseconds. This is the concrete
    figure that replaces the audit's abstract "chatty and latency-bound" note
    once a seam actually points at a machine. Returns None when the endpoint is
    not reachable (the provider is not up yet), so the caller can fall back to a
    configured RTT class."""
    rtts: list[float] = []
    for _ in range(max(1, samples)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        start = time.perf_counter()
        try:
            sock.connect((host, port))
        except OSError:
            sock.close()
            continue
        rtts.append((time.perf_counter() - start) * 1000.0)
        try:
            sock.close()
        except OSError:
            pass
    if not rtts:
        return None
    rtts.sort()
    return round(rtts[len(rtts) // 2], 3)


def _san_entry(host: str) -> str:
    """A SAN clause for `host`: `IP:` for a dotted/colon literal, else `DNS:`."""
    return f"IP:{host}" if host[:1].isdigit() or ":" in host else f"DNS:{host}"


def generate_seam_certs(out_dir: Path, identities, hosts=("127.0.0.1", "localhost")) -> dict:
    """Mint a throwaway CA and one leaf cert per identity for a **loopback**
    network placement — self-signed *test* material only, never real keys
    (docs/network-placement.md). Every leaf carries the same SAN set (so any
    process verifies any other by host) and both ``serverAuth`` and
    ``clientAuth`` EKUs, because over mTLS each process is both a provider and a
    consumer. Uses the ``openssl`` CLI (no extra Python dependency).

    Returns ``{identity: {"cert","key","ca","identity"}}``.
    """
    if shutil.which("openssl") is None:
        raise RuntimeError(
            "generate_test_certs needs the openssl CLI on PATH to mint loopback "
            "test certificates; install it, or supply explicit cert/key/ca paths "
            "under each process's [tls]")
    out_dir.mkdir(parents=True, exist_ok=True)
    ca_key, ca_crt = out_dir / "seam_ca.key", out_dir / "seam_ca.crt"

    def _openssl(args: list[str]) -> None:
        result = _childproc.run(["openssl", *args], capture_output=True)
        if result.returncode:
            raise RuntimeError(f"openssl {args[0]} failed:\n{result.stderr.strip()}")

    # Every extension is spelled out, never left to the openssl build's
    # defaults: those differ between OpenSSL 3.0 and 3.6, and a verifier that
    # sets VERIFY_X509_STRICT (Python 3.13's `ssl.create_default_context`)
    # refuses a CA with no keyUsage and a leaf with no authority key id.
    ca_cnf = out_dir / "seam_ca.cnf"
    ca_cnf.write_text(
        "[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ca_ext\n"
        "[dn]\nCN=revl-seam-ca\n"
        "[ca_ext]\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n",
        encoding="utf-8")
    _openssl(["req", "-x509", "-newkey", "ec",
              "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
              "-keyout", str(ca_key), "-out", str(ca_crt),
              "-days", "1", "-config", str(ca_cnf)])
    ext = out_dir / "seam_leaf.ext"
    san = ",".join(_san_entry(h) for h in hosts)
    ext.write_text(
        f"subjectAltName={san}\nextendedKeyUsage=serverAuth,clientAuth\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n",
        encoding="utf-8")
    material: dict[str, dict] = {}
    for identity in sorted(set(identities)):
        key = out_dir / f"seam_{identity}.key"
        csr = out_dir / f"seam_{identity}.csr"
        crt = out_dir / f"seam_{identity}.crt"
        _openssl(["req", "-newkey", "ec",
                  "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                  "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={identity}"])
        _openssl(["x509", "-req", "-in", str(csr), "-CA", str(ca_crt),
                  "-CAkey", str(ca_key), "-CAcreateserial", "-out", str(crt),
                  "-days", "1", "-extfile", str(ext)])
        material[identity] = {"cert": str(crt), "key": str(key),
                              "ca": str(ca_crt), "identity": identity}
    return material


def _operator_identities(profile_path: str) -> set[str]:
    """The operator tokens a profile declares — a *read-only* reuse of the item
    55 identity model (`src/revl/mcp/operator.py`). When a placement names an
    ``operator_profile``, every network process's identity must be one of these
    tokens, so a seam is attributable to a declared operator, not an ad-hoc
    string."""
    from .mcp.operator import load_profile  # noqa: PLC0415 — read-only reuse of item 55

    return set(load_profile(profile_path).operators)

# Tiers whose consumer bridge can SEAL an item-118 correlation envelope. The
# python bridge and `typescript/bridge.ts` implement it (the ts side seals the
# same HMAC over the same canonical envelope bytes, proven end to end against
# the real py guard in tests/test_ts_correlation_seal.py); the go bridge and
# `PlacementRunner.java` still take no `correlation` parameter at all, so a
# consumer on those tiers cannot produce one. A provider is only guarded when
# every one of its local consumers is listed here (roadmap 421 F8). Add a tier
# here in the same change that teaches its bridge to seal, never before.
#
# Spelled `node`, not `ts`: `_canonical_backend` folds the `ts` alias to `node`
# at the manifest edge, and this set is compared against those canonical names.
_CORRELATION_SEALING_TIERS = frozenset({"py", "node"})

_BACKENDS_DIR = backends_root()
_TS_DIR = _BACKENDS_DIR / "typescript"
_RUST_RUNNER = _BACKENDS_DIR / "rust" / "placement_runner"
_JAVA_DIR = _BACKENDS_DIR / "java"
_GO_DIR = _BACKENDS_DIR / "go"
_GO_RUNNER = _GO_DIR / "placement_runner"
_PROBE_RE = re.compile(r"^\s*(\w+)\.(\w+)\((.*)\)\s*$")


def _interactive() -> bool:
    """Whether a live placement should hold an interactive swap REPL rather
    than just waiting for Ctrl-C. A seam a test can pin without a real TTY."""
    return sys.stdin.isatty()


def _load_placement(path: str) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    if path.endswith(".json"):
        return json.loads(text)
    import tomllib  # noqa: PLC0415  stdlib, py3.11+

    return tomllib.loads(text)


_EMIT_MODULES: dict = {}


def backend_emit_module(backend: str, root=None):
    """The `backends/<backend>/emit.py` module, loaded from its own path and
    cached. `root` is the `backends/` directory to read it from, by default
    `backends_root()`; a caller that keeps its own root (`bundle`, and the
    plan-time dry-run below) passes it so a repointed root is honoured.

    Every backend directory ships a module named `emit`, so a bare `import
    emit` answers with whichever directory sat first on `sys.path` (issue
    #1449). A caller that needs a backend's *algorithm* rather than its output
    — `placement._snake` reusing the rust emitter's component-name conversion
    (issue #2200) — gets the very module the tier's emitter runs as, so there
    is one implementation and not two that can drift.

    The module is bound under the unique name `revl_<backend>_emit` and reused
    from `sys.modules` when that name already holds this path, so every loader
    in the process shares ONE module object. The cache is keyed by the resolved
    path, so two checkouts in one process never alias each other's emitter.
    Only the default tree's file takes the shared name: a `root` that resolves
    to another file is bound under `revl_<backend>_emit_<path hash>`, so it
    never displaces the module the default tree's other loaders (and
    `backends/wasm/canonical.py`) reuse by name (issue #2204).

    This lives here, in the placement layer, and NOT in `revl._paths`:
    `_paths` is on the compile graph (`compiler.py` imports it), and a
    path-loading call in a compile-reachable module makes the affected-test
    selector (`tools/affected_tests.py`) add an edge from it to every `revl.*`
    module any `backends/**/*.py` file imports. `placement` is off that graph,
    so its loader edge is never expanded.
    """
    root = backends_root() if root is None else Path(root)
    path = (root / backend / "emit.py").resolve()
    module = _EMIT_MODULES.get(path)
    if module is None:
        import importlib.util  # noqa: PLC0415

        name = f"revl_{backend}_emit"
        if path != (backends_root() / backend / "emit.py").resolve():
            name += "_" + hashlib.sha256(str(path).encode()).hexdigest()[:12]
        bound = Path(getattr(sys.modules.get(name), "__file__", "") or "")
        if bound.resolve() == path:
            module = sys.modules[name]
        else:
            if not path.is_file():
                raise ImportError(f"no `emit` module for the {backend} backend at {path}")
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                raise ImportError(f"no `emit` module for the {backend} backend at {path}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[name] = module
        _EMIT_MODULES[path] = module
    return module


def _snake(name: str) -> str:
    """PascalCase component name -> snake_case cordis-rs plugin fn name, by
    CALLING backends/rust/emit.py's own conversion rather than re-deriving it
    (issue #2200).

    There used to be two algorithms here: this module split before every
    capital (`KVStore` -> `k_v_store`) while the emitter inserted a separator
    only after a lowercase letter or digit (`KVStore` -> `kvstore`). The
    emitter's spelling is the one that counts — it is the `pub fn` name and the
    plugin-table key the rust runner looks a component up by (`_revl_load`) —
    so a consecutive-capital component was placed under a name the runner does
    not have, and the runner skipped it silently. The spec is the side that had
    to move, and it now takes the emitter's function itself.
    """
    return backend_emit_module("rust")._snake(name)


def _process_placements(ir: dict, own: list) -> dict:
    """`key -> [{component, realm}]` for every provision this process's own
    components make, with the realm an `isolate` publishes it in (None for the
    shared realm).

    Issue #1567: the go, rust and node placement runners and the JDK-17 stub
    java runner (`PlacementRunner`) resolved a served or probed key in the
    shared realm only, so an isolated provider could be neither served over a
    seam nor probed. They now resolve each key from this map in the py tier's
    `resolve_key` order: the shared realm when the key is provided there, else
    its one isolated realm, and a key isolated in two or more realms is refused
    by name. The real-cordis4j runner keeps the contexts its components
    isolate into itself (`RealPlacementRunner.Realms`, issue #1581) and does
    not read this map; its `resolveKey` has the same order and refusal."""
    by_name = {c.get("name"): c for c in ir.get("components") or []}
    out: dict = {}
    for name in own:
        comp = by_name.get(name) or {}
        isolate = comp.get("isolate") or {}
        for key in comp.get("provides") or {}:
            out.setdefault(key, []).append({"component": name, "realm": isolate.get(key)})
    return out


def _parse_probe(expr: str, ir: dict | None = None) -> dict:
    """`key.method('a', 41)` -> {"key","method","args"} for the rust and go
    runners, whose probes are structured rather than eval'd strings.

    Issue #1559: every argument used to be sent as a STRING, so a go
    consumer's `ops.run(41)` decoded `"41"` into an `int64`, failed silently
    and ran with 0. Each argument is now a typed JSON value: the literal's own
    type (a quoted string, `true`/`false`, an integer, a float), converted to
    the parameter type the operation declares in `ir` when that type is a
    scalar. A literal that cannot be that type is refused by name, never
    passed on to be misread."""
    match = _PROBE_RE.match(expr)
    if not match:
        raise RuntimeError(f"cannot parse probe {expr!r} (use key.method('a', 41))")
    key, method, arg_str = match.groups()
    tokens = _probe_tokens(expr, arg_str)
    types = _probe_param_types(ir, key, method) if ir is not None else None
    args = []
    for i, token in enumerate(tokens):
        declared = types[i] if types is not None and i < len(types) else None
        args.append(_probe_arg(expr, token, declared))
    return {"key": key, "method": method, "args": args}


def _probe_tokens(expr: str, arg_str: str) -> list[tuple[str, bool]]:
    """Split a probe's argument list on top-level commas. Each token is
    `(text, quoted)`; a quoted string may hold commas."""
    tokens: list[tuple[str, bool]] = []
    i, n = 0, len(arg_str)
    while i < n:
        while i < n and arg_str[i] in " \t":
            i += 1
        if i >= n:
            break
        if arg_str[i] in "'\"":
            quote, j = arg_str[i], i + 1
            while j < n and arg_str[j] != quote:
                j += 1
            if j >= n:
                raise RuntimeError(f"probe {expr!r}: unterminated string argument")
            tokens.append((arg_str[i + 1:j], True))
            i = j + 1
        else:
            j = i
            while j < n and arg_str[j] != ",":
                j += 1
            tokens.append((arg_str[i:j].strip(), False))
            i = j
        while i < n and arg_str[i] in " \t":
            i += 1
        if i < n:
            if arg_str[i] != ",":
                raise RuntimeError(f"probe {expr!r}: expected `,` between arguments")
            i += 1
    return tokens


def _probe_param_types(ir: dict, key: str, method: str) -> list | None:
    """The declared parameter types of `key.method`, read off the service the
    composition binds `key` to (provided or required), or None."""
    services = ir.get("services") or {}
    for comp in ir.get("components") or []:
        for table in ("provides", "requires"):
            service = (comp.get(table) or {}).get(key)
            if service is None:
                continue
            decl = ((services.get(service) or {}).get("methods") or {}).get(method)
            if decl is not None:
                return [p.get("type") for p in decl.get("params") or []]
    return None


def _probe_arg(expr: str, token: tuple[str, bool], declared) -> object:
    text, quoted = token
    if quoted:
        value: object = text
    elif text in ("true", "false"):
        value = text == "true"
    elif re.fullmatch(r"-?\d+", text):
        value = int(text)
    elif re.fullmatch(r"-?(\d+\.\d*|\.\d+)([eE][-+]?\d+)?|-?\d+[eE][-+]?\d+", text):
        value = float(text)
    else:
        value = text
    kind = str(declared).strip() if declared is not None else None
    try:
        if kind in ("Int", "Int32"):
            if isinstance(value, bool) or not re.fullmatch(r"-?\d+", str(value).strip()):
                raise ValueError
            return int(str(value).strip())
        if kind == "Float":
            if isinstance(value, bool):
                raise ValueError
            return float(value)
        if kind == "Bool":
            if isinstance(value, bool):
                return value
            if str(value) in ("true", "false"):
                return str(value) == "true"
            raise ValueError
        if kind == "Str":
            return value if isinstance(value, str) else (
                ("true" if value else "false") if isinstance(value, bool) else str(value))
    except ValueError:
        raise RuntimeError(
            f"probe {expr!r}: argument {text!r} is not a {kind}, the type the "
            f"operation declares for it") from None
    return value


# --------------------------------------------------------------------------
# per-component tier placement (roadmap item 363): the `[tiers]` surface
# --------------------------------------------------------------------------
#
# A composition declares which backend tier each component emits to, in the
# placement manifest, with no `.rvl` source change (docs/interop-bridge.md
# "the broker is manifest data"; item 119 "read off the placement toml"):
#
#     default_tier = "py"
#     [tiers]
#     HotWorker = "rust"
#     [config.HotWorker]
#     threads = 4
#
# The conductor expands `[tiers]` into the equivalent synthesized `[processes]`
# topology — one process per distinct declared tier — and proceeds through the
# EXISTING conductor unchanged (placed map, seams, proxies, stub allowlists,
# preflight, capability/realm checks, per-tier builds). A cross-tier component
# communicates over the existing cross-process seam (generated proxy/stub over
# UDS/mTLS, canonical value-copy encoding, G8 allowlist, seam deadline,
# peer-death-as-withdrawal); two components on different tiers are in different
# processes by construction, so there is no in-process cross-tier FFI to build.


def expand_tiers(placement: dict, component_names) -> tuple[dict, str | None]:
    """Expand a `[tiers]` / `default_tier` manifest into the equivalent
    synthesized `[processes]` topology (one `tier_<backend>` process per
    distinct declared tier, grouping every component by its tier; a component
    absent from `[tiers]` takes `default_tier`, itself defaulting to ``py``).

    Returns ``(expanded_placement, None)`` on success or
    ``(placement, diagnostic)`` on a refusal. A manifest with neither
    ``[tiers]`` nor ``default_tier`` is returned **unchanged** — the classic
    hand-written `[processes]` form is byte-identical downstream, so the whole
    feature is a no-op then (the item's additivity guarantee).
    """
    tiers = placement.get("tiers")
    default_tier = placement.get("default_tier")
    # item 411: the `[tiers]`-form `[sandbox]` sugar table assigns a component
    # to its own isolation boundary. It shares the top-level `sandbox` key with
    # the `[sandbox.needs]` table (form-independent, consumed by the gate later),
    # so split the two: every non-`needs` key is a component -> sandbox-table
    # assignment. A manifest with no tier/sandbox sugar is returned unchanged.
    sandbox_tbl = placement.get("sandbox") or {}
    if not isinstance(sandbox_tbl, dict):
        return placement, ('`[sandbox]` must be a table (component sandbox '
                           'assignments and/or a `needs` sub-table)')
    sandbox_needs = sandbox_tbl.get("needs")
    sandbox_assign = {k: v for k, v in sandbox_tbl.items() if k != "needs"}
    if tiers is None and default_tier is None and not sandbox_assign:
        return placement, None  # classic [processes] form, untouched
    if placement.get("processes"):
        both = "[tiers]" if (tiers is not None or default_tier is not None) else "[sandbox]"
        if sandbox_assign and both != "[sandbox]":
            both = "[tiers]/[sandbox]"
        return placement, (
            f"a placement declares both a per-component {both} sugar table and an "
            "explicit `[processes]` topology — they are two spellings of the "
            "same placement and mutually exclusive in one file; keep the sugar "
            "table for one-process-per-tier/sandbox, or `[processes]` for a "
            "hand-written topology (addresses, TLS identities, probes, "
            "per-process deadlines, and per-process `[processes.<p>.sandbox]`)")
    if tiers is not None and not isinstance(tiers, dict):
        return placement, '`[tiers]` must be a table of `Component = "backend"`'
    tiers = tiers or {}
    default_tier = default_tier or "py"
    known_names = set(component_names)
    unknown = sorted(c for c in tiers if c not in known_names)
    if unknown:
        return placement, (
            f"[tiers] names unknown component(s): {', '.join(unknown)} "
            f"(known: {', '.join(sorted(known_names))})")
    unknown_sb = sorted(c for c in sandbox_assign if c not in known_names)
    if unknown_sb:
        return placement, (
            f"[sandbox] names unknown component(s): {', '.join(unknown_sb)} "
            f"(known: {', '.join(sorted(known_names))})")
    # validate every declared tier before synthesizing: wasm is refused with a
    # redirect (no wasm placement runner on the substrate), an unknown name is
    # named. The default_tier is validated once (it applies to every component
    # absent from [tiers]).
    for cname, backend in [("<default_tier>", default_tier),
                           *tiers.items()]:
        raw = str(backend)
        canon = _canonical_backend(raw)
        if raw == "wasm" or canon == "wasm":
            who = ("default_tier" if cname == "<default_tier>"
                   else f"component {cname!r}")
            return placement, (
                f"{who} is placed on the `wasm` tier, which is not a placement "
                "tier: no wasm placement runner, bridge client, or stub exists "
                "on the substrate (a wasm placement runner is a separately "
                "designed follow-on). Place native components on `rust` or `go`.")
        if canon not in KNOWN_BACKENDS:
            who = ("default_tier" if cname == "<default_tier>"
                   else f"component {cname!r}")
            return placement, (
                f"{who} is placed on unknown tier {raw!r} "
                f"(known: {', '.join(KNOWN_BACKENDS)})")
    # group NON-sandboxed components by their declared (or default) tier,
    # deterministically; a `[sandbox]`-listed component is split OUT into its
    # own synthesized process below (item 411). The tier a sandboxed component
    # runs on is still its `[tiers]` entry (or the default); isolation is a
    # fourth placement dimension composed WITH the tier, not a replacement.
    by_tier: dict[str, list[str]] = {}
    for cname in component_names:
        if cname in sandbox_assign:
            continue
        backend = _canonical_backend(str(tiers.get(cname, default_tier)))
        by_tier.setdefault(backend, []).append(cname)
    processes: dict[str, dict] = {}
    for backend in sorted(by_tier):
        processes[f"tier_{backend}"] = {
            "backend": backend, "components": list(by_tier[backend])}
    # each sandboxed component gets its own `sandbox_<component>` process
    # carrying the sandbox table verbatim (validated + normalized in
    # run_placement, uniformly with the `[processes.<p>.sandbox]` form).
    for cname in component_names:
        if cname not in sandbox_assign:
            continue
        backend = _canonical_backend(str(tiers.get(cname, default_tier)))
        processes[f"sandbox_{cname}"] = {
            "backend": backend, "components": [cname],
            "sandbox": sandbox_assign[cname]}
    # a top-level `probe` list drives the default-tier (control-plane) process:
    # the [tiers] form has no named process for the author to attach probes to,
    # and a cross-seam probe originates from the orchestrating control plane.
    probe = placement.get("probe")
    if probe:
        control = f"tier_{_canonical_backend(str(default_tier))}"
        if control in processes:
            processes[control]["probe"] = list(probe)
        else:
            # F5: every component is tiered off the default, so no default-tier
            # control-plane process was synthesized to carry the probe. Dropping
            # it silently would boot, probe NOTHING, and exit 0 — a seam
            # verification that is a no-op green. Refuse instead of vanishing.
            return placement, (
                f"a top-level `probe` is declared, but no process runs on the "
                f"default tier {default_tier!r}: every component is placed on "
                f"another tier, so there is no default-tier control plane to "
                f"attach the probe to (a cross-seam probe originates from the "
                f"orchestrating control plane). Keep at least one component on "
                f"the default tier, or move to an explicit `[processes]` "
                f"topology and attach `probe` to the process you mean to run it.")
    expanded = {k: v for k, v in placement.items()
                if k not in ("tiers", "default_tier", "probe", "sandbox")}
    expanded["processes"] = processes
    # keep the `[sandbox.needs]` table for the plan-time gate (it is
    # form-independent: an extern's needs do not depend on where it runs). The
    # sandbox ASSIGNMENTS have been consumed into the synthesized processes.
    if sandbox_needs is not None:
        expanded["sandbox"] = {"needs": sandbox_needs}
    return expanded, None


# --------------------------------------------------------------------------
# capability-enforced sandbox placement (roadmap item 411, Slice 1)
# --------------------------------------------------------------------------
#
# Isolation is a FOURTH per-process placement dimension over the 363 seam: a
# process may declare an isolation boundary (`wasm-cell` | `container` |
# `microvm`) and an OS capability envelope (`fs`, `net`) it confines the
# process to. Slice 1 is the STATIC surface: parse the manifest tables, refuse
# at plan time (the advisory needs gate + the fail-closed unmappable-need
# refusal + the cell opaque-residue refusal), narrow each sandboxed process's
# spec to its own config so a sibling's secret never enters the boundary, and
# print the envelope + effective reach in the boot summary and `revl audit`.
#
# Slice 1 does NOT launch a real jail: a sandboxed process still boots on the
# ordinary runner (the isolation is declared + gated but not yet ENFORCED). The
# runtime driver (launch/canary/transport/approval seam, the container/microVM/
# wasm-cell rungs) is Slice 2. Every refusal and every printed line below is
# real; only the enforcing boundary is deferred. A placement with no sandbox
# surface is byte-identical throughout (the 342/363/396 additivity discipline).

_ISOLATION_RUNGS = ("wasm-cell", "container", "microvm")
# The envelope vocabulary is fs and net, and ONLY fs and net (the design's
# surface section): the derived flags confine what the process reaches on the
# network and the filesystem; env, exec, ipc and device authority have no
# fs/net analogue and are NOT confined by item 411. A `[sandbox.needs]` entry
# naming a resource outside this vocabulary is a plan-time refusal, never a
# silently unenforced grant.
_ENVELOPE_RESOURCES = ("fs", "net")


def _normalize_sandbox_table(sb) -> tuple[dict | None, str | None]:
    """Validate one `sandbox` table (either `[processes.<p>.sandbox]` or a
    `[tiers]`-form `[sandbox]` assignment) and return `(normalized, None)` or
    `(None, diagnostic)`. Both envelope keys default to DENY: no `fs` key means
    no mount is granted, no `net` key means `net = "none"`."""
    if not isinstance(sb, dict):
        return None, "a sandbox table must be a mapping (isolation, image, fs, net)"
    iso = sb.get("isolation")
    if iso not in _ISOLATION_RUNGS:
        return None, (f"`isolation` must be one of "
                      f"{', '.join(repr(r) for r in _ISOLATION_RUNGS)} "
                      f"(got {iso!r})")
    net = sb.get("net", "none")
    if net not in ("none", "all"):
        return None, (f'`net` must be "none" or "all" (got {net!r}); a host '
                      "allowlist is a named follow-on, not a Slice-1 spelling")
    fs = sb.get("fs", [])
    if not isinstance(fs, list):
        return None, "`fs` must be a list of `path` or `path:mode` mount strings"
    fs = [str(m) for m in fs]
    for mount in fs:
        mount_err = _bad_fs_path(_parse_mount(mount)[0], f"mount {mount!r}")
        if mount_err:
            return None, mount_err
    image = sb.get("image")
    if iso in ("container", "microvm") and not image:
        return None, (f"the {iso!r} rung needs an `image` (pin by digest; the "
                      "image is trusted input at the level of the placement file)")
    # cell: the `fs`/`net` keys bind nothing a wasm instance could use (its
    # confinement is a generated import set, not an OS grant), so a NON-DEFAULT
    # value under a cell is refused as unmappable rather than accepted as
    # decoration (the isolation-ladder honesty paragraph).
    if iso == "wasm-cell" and (net != "none" or fs):
        return None, ("the `wasm-cell` rung takes no fs/net OS envelope; its "
                      "confinement is a generated import set (no_extern plus the "
                      "seam-only imports), so `fs`/`net` bind nothing here; "
                      "remove them, or use the `container` rung for an OS envelope")
    # item 411 (mixed-arch): the OPTIONAL OCI `platform` string. It is an OS-rung
    # concept — the runtime runs the container of that arch under emulation or a
    # native node — so a cell (in-process, no OS boundary) cannot carry one. The
    # arch must be one the in-sandbox canary can CONFIRM by `uname -m`; a
    # platform the driver could not verify from inside is refused at plan time
    # rather than trusted, the same discipline as every other envelope clause.
    platform = sb.get("platform")
    if platform is not None:
        platform = str(platform)
        if iso == "wasm-cell":
            return None, ("the `wasm-cell` rung takes no `platform`: it runs "
                          "in-process, not as a container of some arch; remove "
                          "it, or use the `container` rung for a mixed-arch "
                          "component")
        if accepted_uname(platform) is None:
            return None, (
                f"`platform` must be an OCI `os/arch[/variant]` string with an "
                f"arch this driver can confirm in-sandbox by `uname -m` "
                f"({', '.join(sorted(_OCI_ARCH_UNAME))}); got {platform!r}")
    return {"isolation": iso, "image": image, "fs": fs, "net": net,
            "platform": platform}, None


def _parse_need(resource: str) -> tuple[str, str | None, str | None]:
    """Parse one `[sandbox.needs]` resource string. Returns `(kind, path, mode)`:
    `("net", None, None)`, `("fs", path, mode)` (mode defaults to "ro"), or
    `("?", resource, None)` for anything outside the fs/net vocabulary (`env`,
    `exec`, `ipc`, devices); the fail-closed unmappable case."""
    parts = resource.split(":")
    if parts[0] == "net" and len(parts) == 1:
        return "net", None, None
    if parts[0] == "fs" and len(parts) >= 2:
        path = parts[1]
        mode = parts[2] if len(parts) >= 3 and parts[2] else "ro"
        return "fs", path, mode
    return "?", resource, None


def _parse_mount(mount: str) -> tuple[str, str]:
    """`/scratch:rw` -> ("/scratch", "rw"); `/data` -> ("/data", "ro")."""
    parts = mount.split(":")
    path = parts[0]
    mode = parts[1] if len(parts) >= 2 and parts[1] else "ro"
    return path, mode


def _canonical_fs_path(path: str) -> str | None:
    """The one canonical spelling of an absolute mount/need path, or `None` when
    the string is not one at all (roadmap 422 F5).

    `posixpath.normpath` folds `.` and `..` lexically and collapses repeated
    separators, except that POSIX reserves a leading exactly-double slash, which
    `normpath` preserves and which no mount ever means, so it is folded here.
    A relative path has no canonical form at this layer (relative to WHAT? the
    conductor's cwd is not a thing the envelope can bind) and comes back `None`,
    which every caller reads as fail-closed."""
    if not path or not path.startswith("/"):
        return None
    canonical = posixpath.normpath(path)
    while canonical.startswith("//"):
        canonical = canonical[1:]
    return canonical


def _bad_fs_path(path: str, what: str) -> str | None:
    """A diagnostic when `what`'s path is not already its canonical spelling,
    or None when it is (roadmap 422 F5).

    Refused rather than silently normalized, in BOTH directions, because the two
    directions are wrong in different ways and neither is what the author meant.
    A traversing NEED (`fs:/scratch/../../etc/shadow`) reads as covered by a
    `/scratch:rw` mount while the same file spelled `/etc/shadow` is refused, so
    normalizing silently would leave the author believing the gate had checked
    the spelling they wrote. A traversing MOUNT (`/scratch/..`) is worse the
    other way: it denotes `/`, so silently normalizing it would hand the runtime
    the whole filesystem from a line that reads like a scratch grant.

    The message names the canonical spelling, which is the nearest allowed
    space: an author who meant the traversal writes the destination out, and one
    who did not sees immediately that the two differ (item 274)."""
    canonical = _canonical_fs_path(path)
    if canonical is None:
        return (f"{what} names {path!r}, which is not an absolute path; an "
                f"fs mount and an fs need are both absolute host paths "
                f"(`/scratch`, `/scratch:rw`), there is no directory for a "
                f"relative one to be relative to")
    if canonical != path:
        return (f"{what} names {path!r}, which is not its canonical spelling: "
                f"it denotes {canonical!r}. Write {canonical!r}, so the mount "
                f"list and the needs table say what they grant and reach, a "
                f"`.`/`..`/`//` spelling is compared LITERALLY here, which is "
                f"how `/scratch/../../etc/shadow` read as covered by a "
                f"`/scratch:rw` mount")
    return None


def _fs_covers(mounts: list[str], path: str, mode: str) -> bool:
    """Does the envelope's mount list grant `path` at `mode`? A mount covers a
    path it equals or is a prefix of; `rw` is needed for a `rw` need, `ro`
    suffices for a `ro` need.

    Both sides are canonicalized first (roadmap 422 F5). This used to be a raw
    string prefix test, so `/scratch/../../etc/shadow` was COVERED by a
    `/scratch:rw` mount while the direct `/etc/shadow` spelling was refused -
    bounded while Slice 1 launches no jail and the needs gate is advisory, but
    this function is what Slice 2 inherits for deriving real mounts. The
    spellings are refused where they enter (`_normalize_sandbox_table` for a
    mount, `sandbox_capability_gate` for a need), and canonicalized again here
    so the coverage test is sound for a caller that reaches it another way.

    The two sides fail closed differently, on purpose. A non-canonical NEED is
    canonicalized and then tested, which can only narrow coverage (the path it
    denotes is the path that must be granted). A non-canonical MOUNT covers
    NOTHING, because canonicalizing it could only WIDEN the grant, and a
    defense-in-depth pass must never be the thing that widens one.

    Lexical, not resolved: no symlink on the target host is followed, and this
    layer cannot follow one (the planning host need not even have the paths).
    The ENVELOPE the runtime binds remains the security boundary; this gate
    stays advisory, as the item-411 design says."""
    want = _canonical_fs_path(path)
    if want is None:
        return False
    for mount in mounts:
        mpath, mmode = _parse_mount(mount)
        canonical = _canonical_fs_path(mpath)
        if canonical is None or canonical != mpath:
            continue
        prefix = canonical.rstrip("/")
        covers_path = want == canonical or want.startswith(prefix + "/")
        covers_mode = mmode == "rw" or mode != "rw"
        if covers_path and covers_mode:
            return True
    return False


def _need_covered(kind: str, path: str | None, mode: str | None, env: dict) -> bool:
    """Is a parsed need covered by the normalized envelope `env`?"""
    if kind == "net":
        return env.get("net") == "all"
    if kind == "fs":
        return _fs_covers(env.get("fs") or [], path or "", mode or "ro")
    return False  # unmappable; handled as a refusal by the caller


# ---------------------------------------------------------------------------
# attested-TEE placement (roadmap item 475, issue #827)
# ---------------------------------------------------------------------------
#
# A placement file may DEMAND that a process run inside an approved enclave, and
# the demand is a word in the placement vocabulary rather than prose:
#
#     [processes.worker.attest]
#     requires = "attested_tee"          # the only word this surface knows
#     bundle = "<64 hex>"                # the approved bundle's content hash
#     measurements = ["<hex digest>"]    # one per permitted enclave build
#     region = "eu-west"                 # the permitted region (or `regions`)
#     outbound_network = "forbidden"     # the only posture this item defines
#     max_age_s = 120                    # optional: the proof's freshness window
#     nonce = "<challenge>"              # optional: else one is minted here
#
# A TDX quote is refused unless the table states what it demands of the quote
# beyond MRTD (the runtime registers, TCB and quoting enclave); the keys below
# spell that demand, and `accept_mrtd_only` is the explicit narrower choice.
# A SEV-SNP report is refused unless the table states the TCB floor for the
# report's processor generation (`sev_min_tcb` for Milan and Genoa,
# `sev_turin_min_tcb` for Turin); `0` is the explicit "any TCB":
#
#     runtime_measurements = [["<rtmr0>", "<rtmr1>", "<rtmr2>", "<rtmr3>"]]
#     accept_mrtd_only = true            # only when the registers are not compared
#     min_tee_tcb_svn = "<32 hex>"       # optional TDX TCB floor
#     min_qe_svn = 3                     # optional quoting-enclave SVN floor
#     min_pce_svn = 3                    # optional PCE SVN floor
#     qe_mr_signers = ["<64 hex>"]       # optional permitted QE signers
#     qe_mr_enclaves = ["<64 hex>"]      # optional permitted QE images
#     sev_min_tcb = 0x7316000000000104   # SEV-SNP TCB floor for a Milan or Genoa
#                                        # report: microcode 0x73, SNP 0x16, TEE
#                                        # 0x01, bootloader 0x04 (bytes 7, 6, 1,
#                                        # 0; 2 to 5 are reserved, must be zero)
#     sev_turin_min_tcb = 0x7300000016010402
#                                        # the same for a Turin report: microcode
#                                        # 0x73, SNP 0x16, TEE 0x01, bootloader
#                                        # 0x04, FMC 0x02 (bytes 7, 3, 2, 1, 0; 4
#                                        # to 6 are reserved, must be zero)
#
# This surface PARSES into the `TeeRequirement` that `tee_attestation.py` already
# defines and is checked by the `tee_admits` it already has: there is no second
# implementation of "attested" here, only a second way to spell the demand, so
# the two spellings cannot drift into two answers. What this surface adds is
# shape (an unknown word, an unknown key, a missing bundle, a permitted set that
# is not a list are each refused by name, so a placement cannot be spelled into
# one that demands nothing) and the plan-time verdict: a placement whose demand
# this build cannot satisfy is refused rather than run unattested
# (`tee_placement_diagnostic`). docs/design/475-attested-tee-placement.md.

TEE_WORD_ATTESTED = "attested_tee"
#: The words `requires` accepts. One today: the item's own word.
TEE_REQUIREMENT_WORDS = (TEE_WORD_ATTESTED,)
#: Every key `[processes.<p>.attest]` knows. An unknown one is refused by name,
#: so a typo cannot silently drop a demand (`DEPLOY_KEYS`, item 118).
ATTEST_KEYS = ("requires", "bundle", "measurements", "region", "regions",
               "outbound_network", "max_age_s", "nonce",
               "runtime_measurements", "accept_mrtd_only", "min_tee_tcb_svn",
               "min_qe_svn", "min_pce_svn", "qe_mr_signers", "qe_mr_enclaves",
               "sev_min_tcb", "sev_turin_min_tcb")
#: The subset of keys that spells a :class:`~revl.tee_attestation.TdxPolicy`;
#: a table carrying any of them states one.
_ATTEST_TDX_KEYS = ("runtime_measurements", "accept_mrtd_only", "min_tee_tcb_svn",
                    "min_qe_svn", "min_pce_svn", "qe_mr_signers", "qe_mr_enclaves")
#: `region` and `regions` are the singular and plural of ONE fact, so a table
#: carrying both is ambiguous and refused rather than resolved by a rule.
_ATTEST_REGION_KEYS = ("region", "regions")


def _attest_text_list(raw: dict, process: str, key: str) -> tuple[list[str] | None, str | None]:
    """`[processes.<p>.attest].<key>` as a list of strings, or a diagnostic."""
    spelled = raw.get(key)
    if not isinstance(spelled, (list, tuple)):
        return None, (f"process {process!r} [attest]: `{key}` must be a list of "
                      f"strings, got {spelled!r}")
    bad = [v for v in spelled if not isinstance(v, str)]
    if bad:
        return None, (f"process {process!r} [attest]: every `{key}` entry must be "
                      f"a string, got {bad!r}")
    return list(spelled), None


def _attest_bool(raw: dict, process: str, key: str) -> tuple[bool, str | None]:
    """`[processes.<p>.attest].<key>` as a boolean, or a diagnostic."""
    spelled = raw.get(key)
    if not isinstance(spelled, bool):
        return False, (f"process {process!r} [attest]: `{key}` must be a boolean, "
                       f"got {spelled!r}")
    return spelled, None


def _attest_int(raw: dict, process: str, key: str) -> tuple[int | None, str | None]:
    """`[processes.<p>.attest].<key>` as an integer, or a diagnostic. A TOML
    integer is not a boolean here even though Python's `bool` is an `int`."""
    spelled = raw.get(key)
    if not isinstance(spelled, int) or isinstance(spelled, bool):
        return None, (f"process {process!r} [attest]: `{key}` must be an integer, "
                      f"got {spelled!r}")
    return spelled, None


def _attest_rtmrs(raw: dict, process: str
                  ) -> tuple[list[tuple[str, str, str, str]] | None, str | None]:
    """`runtime_measurements` as a list of four-value register quadruples."""
    spelled = raw.get("runtime_measurements")
    if not isinstance(spelled, (list, tuple)):
        return None, (f"process {process!r} [attest]: `runtime_measurements` must "
                      f"be a list of RTMR quadruples, got {spelled!r}")
    entries: list[tuple[str, str, str, str]] = []
    for index, entry in enumerate(spelled):
        if not isinstance(entry, (list, tuple)) or len(entry) != 4:
            return None, (
                f"process {process!r} [attest]: `runtime_measurements` entry "
                f"{index} must be a list of exactly four register values (RTMR0 "
                f"through RTMR3), got {entry!r}")
        if any(not isinstance(value, str) for value in entry):
            return None, (
                f"process {process!r} [attest]: every `runtime_measurements` entry "
                f"must be a list of strings, got {entry!r}")
        entries.append((entry[0], entry[1], entry[2], entry[3]))
    return entries, None


def parse_tee_requirement(placement: dict, process: str, *,
                          nonce: str | None = None,
                          ) -> tuple[TeeRequirement | None, str | None]:
    """The attested-TEE requirement `[processes.<process>.attest]` states, as the
    typed :class:`~revl.tee_attestation.TeeRequirement` that `tee_attestation.py`
    verifies against.

    Returns `(requirement, None)` when the table is present and well-formed,
    `(None, diagnostic)` when it is malformed (the placement surface reports
    refusals, it does not raise), and `(None, None)` when the process declares no
    `[attest]` table at all — the pre-item-475 behaviour, byte for byte.

    The one thing this surface decides that the typed requirement does not is the
    CHALLENGE. A placement that spells `nonce` pins it; a caller may pass one
    (`nonce=`); failing both, one is minted here, because an attestation that
    answers no challenge of the verifier's choosing is evidence of nothing in
    particular. The minted value is why :func:`render_tee_requirement` always
    writes the `nonce` back out: parse -> render -> parse is then stable.

    Only SHAPE is judged here. Whether the named measurements, region, posture
    and window amount to a requirement at all is `TeeRequirement.__post_init__`'s
    call, and its refusal is re-raised as this surface's diagnostic, so the rule
    has exactly one home."""
    processes = placement.get("processes")
    if not isinstance(processes, dict):
        return None, None
    entry = processes.get(process)
    if not isinstance(entry, dict):
        return None, None
    raw = entry.get("attest")
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, (f"process {process!r}: `attest` must be a table of "
                      f"attested-TEE requirements, got {raw!r}")

    unknown = sorted(k for k in raw if k not in ATTEST_KEYS)
    if unknown:
        known = ", ".join(repr(k) for k in ATTEST_KEYS)
        return None, (f"process {process!r} [attest]: unknown key(s) "
                      f"{', '.join(repr(k) for k in unknown)}; the attested-TEE "
                      f"surface knows {known}")

    word = raw.get("requires")
    if word is None:
        return None, (f"process {process!r} [attest]: no `requires` word; a table "
                      f"that demands nothing is refused rather than silently "
                      f"dropped (expected `requires = {TEE_WORD_ATTESTED!r}`)")
    if word not in TEE_REQUIREMENT_WORDS:
        known = ", ".join(repr(w) for w in TEE_REQUIREMENT_WORDS)
        return None, (f"process {process!r} [attest]: `requires` must be {known}; "
                      f"got {word!r}. The placement vocabulary knows no other "
                      f"requirement word, and an unrecognized one is refused "
                      f"rather than ignored.")

    spelled_regions = [k for k in _ATTEST_REGION_KEYS if k in raw]
    if len(spelled_regions) > 1:
        return None, (f"process {process!r} [attest]: `region` and `regions` are "
                      f"the same fact spelled twice; a table carrying both is "
                      f"refused rather than resolved")
    if "regions" in raw:
        regions, problem = _attest_text_list(raw, process, "regions")
        if problem:
            return None, problem
    else:
        region = raw.get("region")
        if not isinstance(region, str):
            return None, (f"process {process!r} [attest]: `region` must be a "
                          f"region name, got {region!r}")
        regions = [region]

    measurements, problem = _attest_text_list(raw, process, "measurements")
    if problem:
        return None, problem

    tdx: TdxPolicy | None = None
    if any(key in raw for key in _ATTEST_TDX_KEYS):
        tdx_fields: dict = {}
        if "runtime_measurements" in raw:
            entries, problem = _attest_rtmrs(raw, process)
            if problem:
                return None, problem
            tdx_fields["runtime_measurements"] = frozenset(entries)
        if "accept_mrtd_only" in raw:
            accept, problem = _attest_bool(raw, process, "accept_mrtd_only")
            if problem:
                return None, problem
            tdx_fields["accept_mrtd_only"] = accept
        if "min_tee_tcb_svn" in raw:
            floor = raw["min_tee_tcb_svn"]
            if not isinstance(floor, str):
                return None, (f"process {process!r} [attest]: `min_tee_tcb_svn` "
                              f"must be a hex string, got {floor!r}")
            tdx_fields["min_tee_tcb_svn"] = floor
        for key in ("min_qe_svn", "min_pce_svn"):
            if key in raw:
                floor, problem = _attest_int(raw, process, key)
                if problem:
                    return None, problem
                tdx_fields[key] = floor
        for key in ("qe_mr_signers", "qe_mr_enclaves"):
            if key in raw:
                values, problem = _attest_text_list(raw, process, key)
                if problem:
                    return None, problem
                tdx_fields[key] = frozenset(values)
        try:
            tdx = TdxPolicy(**tdx_fields)
        except TeeError as error:
            return None, f"process {process!r} [attest]: {error}"

    sev_floors: dict[str, int | None] = {"sev_min_tcb": None,
                                         "sev_turin_min_tcb": None}
    for key in sev_floors:
        if key in raw:
            sev_floors[key], problem = _attest_int(raw, process, key)
            if problem:
                return None, problem

    challenge = raw.get("nonce")
    if challenge is None:
        challenge = nonce if nonce is not None else secrets.token_urlsafe(32)

    optional = {k: raw[k] for k in ("outbound_network", "max_age_s") if k in raw}
    try:
        requirement = TeeRequirement(bundle=raw.get("bundle"),
                                     measurements=frozenset(measurements),
                                     nonce=challenge,
                                     regions=frozenset(regions),
                                     tdx=tdx, **sev_floors,
                                     **optional)
    except TeeError as error:
        return None, f"process {process!r} [attest]: {error}"
    return requirement, None


def render_tee_requirement(requirement: TeeRequirement, *,
                           process: str = "worker") -> str:
    """The `[processes.<process>.attest]` table a requirement is spelled by: the
    inverse of :func:`parse_tee_requirement`, so a placement file can be printed
    back out and re-parsed into the same requirement. `region` is written for the
    one region the placement spelling names and `regions` for several."""
    lines = [f"[processes.{process}.attest]",
             f"requires = {json.dumps(TEE_WORD_ATTESTED)}",
             f"bundle = {json.dumps(requirement.bundle)}",
             "measurements = [" + ", ".join(
                 json.dumps(m) for m in sorted(requirement.measurements)) + "]"]
    regions = sorted(requirement.regions)
    if len(regions) == 1:
        lines.append(f"region = {json.dumps(regions[0])}")
    else:
        lines.append("regions = [" + ", ".join(json.dumps(r) for r in regions) + "]")
    lines.append(f"outbound_network = {json.dumps(requirement.outbound_network)}")
    lines.append(f"max_age_s = {requirement.max_age_s!r}")
    if requirement.tdx is not None:
        policy = requirement.tdx
        if policy.runtime_measurements:
            lines.append("runtime_measurements = [" + ", ".join(
                "[" + ", ".join(json.dumps(value) for value in entry) + "]"
                for entry in sorted(policy.runtime_measurements)) + "]")
        if policy.accept_mrtd_only:
            lines.append("accept_mrtd_only = true")
        if policy.min_tee_tcb_svn:
            lines.append(f"min_tee_tcb_svn = {json.dumps(policy.min_tee_tcb_svn)}")
        if policy.min_qe_svn:
            lines.append(f"min_qe_svn = {policy.min_qe_svn!r}")
        if policy.min_pce_svn:
            lines.append(f"min_pce_svn = {policy.min_pce_svn!r}")
        for name in ("qe_mr_signers", "qe_mr_enclaves"):
            values = getattr(policy, name)
            if values:
                lines.append(f"{name} = [" + ", ".join(
                    json.dumps(value) for value in sorted(values)) + "]")
    if requirement.sev_min_tcb is not None:
        lines.append(f"sev_min_tcb = {requirement.sev_min_tcb!r}")
    if requirement.sev_turin_min_tcb is not None:
        lines.append(f"sev_turin_min_tcb = {requirement.sev_turin_min_tcb!r}")
    lines.append(f"nonce = {json.dumps(requirement.nonce)}")
    return "\n".join(lines) + "\n"


def process_placement_slot(placement: dict, process: str, *,
                           nonce: str | None = None,
                           ) -> tuple[PlacementSlot | None, str | None]:
    """The slot a placement file describes for ONE process, as the
    :class:`~revl.peer_offer.PlacementSlot` a dispatcher fills, or
    `(None, None)` when the file describes none.

    A process with no `[attest]` table yields nothing rather than an empty
    demand, so "declares no requirement" cannot be confused with "declares a
    requirement that admits everything" — the second is refused at parse time.
    The demand lands in the slot's `attested_tee` field, which `offer_eligible`
    already checks against evidence the peer cannot author. The permitted
    region is deliberately NOT copied into the slot's asserted `regions`: the
    region is checked against the attestation, not against the peer's word."""
    requirement, problem = parse_tee_requirement(placement, process, nonce=nonce)
    if problem:
        return None, problem
    if requirement is None:
        return None, None
    return PlacementSlot(attested_tee=requirement), None


def admit_peer_for_process(placement: dict, process: str, offer: dict, *,
                           offer_key, attester_key=None, root=None,
                           require_hardware_root: bool = False,
                           tee_ledger=None,
                           now=None, nonce: str | None = None,
                           ) -> tuple[bool, str]:
    """Does `offer` satisfy what the placement file demands of `process`?
    Returns `(admitted, reason)`, never raising.

    This is the whole dispatcher-facing seam: the placement's demand is parsed
    into the slot `peer_offer.offer_eligible` already reads, and the verdict is
    that function's verdict — `tee_admits`, fail-closed — so an attested
    placement refuses a non-attesting peer by the verifier the demand was always
    meant to reach, not by a second check written for this surface. A malformed
    table is refused in the same `(False, reason)` shape.

    A process that declares no requirement is admitted on the pool's own terms:
    the slot it is checked against is the empty :class:`PlacementSlot`, which
    demands nothing and consumes no challenge — the pre-item-475 behaviour.

    `root` is the attestation root the evidence is verified against (a
    `tee_quote.HardwareRoot` holding keys the operator pinned, which the peer does
    not hold); `attester_key` is the pre-root spelling and selects the development
    symmetric-MAC verifier, which is not an attestation root. Both are passed
    through untouched, because the verdict on them belongs to `tee_admits` and not
    to this surface: `require_hardware_root=True` reaches the same gate. There is
    deliberately no placement-FILE key for a root. A root is operator
    configuration, it is what makes the demand mean anything, and a file a
    composition author edits is the wrong place to name it."""
    slot, problem = process_placement_slot(placement, process, nonce=nonce)
    if problem:
        return False, f"placement: {problem}"
    if slot is None:
        slot = PlacementSlot()
    return offer_eligible(offer, slot, offer_key, attester_key=attester_key,
                          root=root,
                          require_hardware_root=require_hardware_root,
                          tee_ledger=tee_ledger, now=now)


def admit_run_for_process(placement: dict, process: str, offer: dict, *,
                          offer_key, enclave_key, attester_key=None, root=None,
                          require_hardware_root: bool = False,
                          require_bound_receipt_key: bool = True,
                          tee_ledger=None,
                          now=None, nonce: str | None = None,
                          ):
    """:func:`admit_peer_for_process` for the whole run: the admission AND the
    path the process's result must come back through. Returns
    `(run, reason)` with a `peer_offer.AttestedRun` on admission and `(None,
    reason)` on every refusal, never raising.

    The admission is the same verdict `admit_peer_for_process` reaches, through
    the same `offer_eligible` gates, so the two surfaces cannot disagree about
    whether a peer may run the process. What this adds is the OTHER half of what
    the placement demanded: an attested placement receives a result only when
    that result arrives with a receipt signed by the admitted enclave and bound
    to the challenge this admission issued. `run.accept_result(receipt, result)`
    is that gate, and it is the only way a result enters.

    A process with no `[attest]` table is refused rather than handed a run. The
    delivery gate is meaningful only because an attestation decided which peer,
    which bundle and which challenge the result is bound to; a process that
    demanded nothing has none of those, and returning a run that checked a
    result against nothing would read as a guarantee this surface cannot make.
    `admit_peer_for_process` is the entry point for those."""
    slot, problem = process_placement_slot(placement, process, nonce=nonce)
    if problem:
        return None, f"placement: {problem}"
    if slot is None:
        return None, (f"placement: process {process!r} declares no `[attest]` "
                      f"table, so it demands no attested TEE and there is no "
                      f"attested run for a result to arrive through")
    return offer_admission(offer, slot, offer_key, enclave_key=enclave_key,
                           attester_key=attester_key, root=root,
                           require_hardware_root=require_hardware_root,
                           require_bound_receipt_key=require_bound_receipt_key,
                           tee_ledger=tee_ledger, now=now)


def tee_placement_diagnostic(placement: dict, *, nonce: str | None = None) -> str | None:
    """The plan-time verdict on the attested-TEE placement surface, or `None`
    when the placement makes no such demand.

    A malformed `[attest]` table is refused by name. A WELL-FORMED `requires =
    "attested_tee"` is refused too, and that refusal is the point of this
    function: this build places a process on the planning host and has no peer
    transport and no attester root, so nothing can produce the evidence the
    demand is checked against. Running it anyway would be an unattested run of an
    attested placement — the one outcome the demand exists to forbid — so the
    demand is refused rather than ignored, and the refusal names the processes
    that asked for it."""
    processes = placement.get("processes")
    if not isinstance(processes, dict):
        return None
    demanded: list[str] = []
    for name in sorted(processes):
        requirement, problem = parse_tee_requirement(placement, name, nonce=nonce)
        if problem:
            return problem
        if requirement is not None:
            demanded.append(name)
    if not demanded:
        return None
    names = ", ".join(repr(n) for n in demanded)
    return (f"process(es) {names} require an attested TEE (`requires = "
            f"{TEE_WORD_ATTESTED!r}`), but this build places a process on the "
            f"planning host and has no peer transport and no attester root, so "
            f"nothing can produce the enclave evidence the demand is checked "
            f"against; an attested placement is refused rather than run "
            f"unattested")


def _component_reach(ir: dict) -> dict[str, set]:
    """`{component: {reached extern name, ...}}`, `*` included for the opaque
    residue (a first-class-dispatched reach no name bounds). This is the same
    authoritative G8/G4 boundary walk `revl audit` uses; reused here so the
    sandbox gate partitions the exact reach the audit prints, with no second
    walk to drift (the `_boundary` surface, `__main__._boundary`)."""
    from .boundary import _boundary  # noqa: PLC0415 — lazy, avoids an import cycle
    surface = _boundary(ir)
    return {name: {e["name"] for e in (stats.get("externs") or [])}
            for name, stats in surface.items()}


def _envelope_str(env: dict) -> str:
    """`net=none fs=none` / `net=all fs=/scratch:rw`; the one-line envelope. A
    mixed-arch process appends ` arch=<platform>`; without a `platform` the
    string is byte-identical to the pre-mixed-arch spelling."""
    fs = env.get("fs") or []
    base = f"net={env.get('net', 'none')} fs={','.join(fs) if fs else 'none'}"
    platform = env.get("platform")
    return f"{base} arch={platform}" if platform else base


def _reach_descriptor(pname: str, sandboxes: dict, backends: dict) -> str:
    """How a provider process's reach reads on a seam-served line: its envelope
    if it is sandboxed, else `full host reach` (an unsandboxed process runs with
    the conductor's ambient authority)."""
    backend = backends.get(pname, "py")
    if pname in sandboxes:
        env = sandboxes[pname]
        return f"{pname}[{backend}, {env['isolation']}: {_envelope_str(env)}]"
    return f"{pname}[{backend}, unsandboxed: full host reach]"


def sandbox_seam_roles(pname: str, processes: dict, requires: dict,
                       provides: dict, owner: dict, backends: dict,
                       remote_specs: dict, default_deadline) -> list[dict]:
    """The cross-boundary seams of a sandboxed process, one directed edge per
    (key, peer) with each side's ROLE, backend, and per-process seam deadline
    (item 411 T1). This is the plan-layer input the sandbox gate turns into a
    relay-mtls transport descriptor and its per-precondition refusals: the
    item-56 role rule (a provider is py, a consumer is py/node) and the item-54
    deadline rule (every participant's deadline is non-null), restated as
    sandbox-gate preconditions naming the offending seam instead of the blanket
    "seam-free only" refusal. A seam-free process yields `[]` and the gate is
    byte-identical to before. `owner[key]` is the local provider; a key with no
    local owner but a `[remotes]` entry is a sandboxed consumer dialing another
    composition (whose provider serves item-56 mTLS, hence py, and whose
    deadline this placement cannot see)."""

    def deadline(p: str):
        return processes[p].get("seam_deadline", default_deadline)

    edges: list[dict] = []
    # this process as PROVIDER: every other process that consumes a key it owns.
    for key in provides.get(pname, {}):
        if owner.get(key) != pname:
            continue
        for consumer in processes:
            if consumer == pname:
                continue
            if key in requires.get(consumer, {}) and key not in provides.get(consumer, {}):
                edges.append({
                    "key": key, "self_role": "provider", "remote": False,
                    "provider": pname, "provider_backend": backends.get(pname, "py"),
                    "provider_deadline": deadline(pname),
                    "consumer": consumer, "consumer_backend": backends.get(consumer, "py"),
                    "consumer_deadline": deadline(consumer)})
    # this process as CONSUMER: every key it requires from someone else.
    for key in requires.get(pname, {}):
        if key in provides.get(pname, {}):
            continue
        prov = owner.get(key)
        if prov is not None:
            edges.append({
                "key": key, "self_role": "consumer", "remote": False,
                "provider": prov, "provider_backend": backends.get(prov, "py"),
                "provider_deadline": deadline(prov),
                "consumer": pname, "consumer_backend": backends.get(pname, "py"),
                "consumer_deadline": deadline(pname)})
        elif key in (remote_specs or {}):
            edges.append({
                "key": key, "self_role": "consumer", "remote": True,
                "provider": f"remote {key!r}", "provider_backend": "py",
                "provider_deadline": None,
                "consumer": pname, "consumer_backend": backends.get(pname, "py"),
                "consumer_deadline": deadline(pname)})
    edges.sort(key=lambda e: (e["key"], e["provider"], e["consumer"]))
    return edges


def sandbox_seam_participants(sandboxes: dict, processes: dict, requires: dict,
                              provides: dict, owner: dict, backends: dict,
                              remote_specs: dict, default_deadline) -> set[str]:
    """Every process on a cross-boundary sandbox seam (item 411 T2): each
    sandboxed process that shares a seam with a sibling, and the host-side peer
    on the other end of that seam. BOTH ends need a conductor-minted seam
    identity, because the seam rides item-56 TCP+mTLS across the boundary once
    T3 lands and mTLS authenticates each peer to the other — a sandboxed
    provider and the host-side consumer that dials it, or a host-side provider
    and the sandboxed consumer it serves.

    The `remote '<key>'` pseudo-peer of a sandboxed consumer that dials another
    composition is NOT here: that provider runs its own placement and serves
    its own certificate material (item 151). A seam-free sandbox contributes
    nothing, so a placement with no cross-boundary sandbox seam yields an empty
    set and mints nothing."""
    participants: set[str] = set()
    for pname in sandboxes:
        for edge in sandbox_seam_roles(pname, processes, requires, provides,
                                       owner, backends, remote_specs, default_deadline):
            participants.add(edge["provider"])
            participants.add(edge["consumer"])
    # the `remote '<key>'` provider pseudo-name never denotes a local process.
    return {p for p in participants if p in processes}


def mint_sandbox_seam_certs(cert_root: Path, participants, identity_of) -> dict:
    """Per-boot mTLS material for every sandbox-seam participant (item 411 T2),
    laid out so each process's OWN view holds only its leaf certificate, its
    private key, and the CA certificate — never the CA key, never a sibling's
    key. One throwaway CA is shared (the peers must verify one another against
    it); the leaves are minted under `cert_root`, then each process's three
    files are copied into `cert_root/<pname>/`, which is the only directory the
    sandbox driver mounts for that process.

    These are the conductor's per-boot seam identities, minted with the same
    trust as the per-boot correlation secret, NOT the operator-opted-in
    `generate_test_certs` loopback material (docs/network-placement.md). Returns
    ``{pname: {"cert","key","ca","identity","dir"}}``; raises ``RuntimeError``
    when the ``openssl`` CLI is absent, which the caller turns into a refusal."""
    wanted = {identity_of(p) for p in participants}
    minted = generate_seam_certs(cert_root, wanted)
    out: dict[str, dict] = {}
    for pname in sorted(participants):
        ident = identity_of(pname)
        material = minted[ident]
        pdir = cert_root / pname
        pdir.mkdir(parents=True, exist_ok=True)
        leaf, key, ca = pdir / "seam.crt", pdir / "seam.key", pdir / "seam_ca.crt"
        shutil.copyfile(material["cert"], leaf)
        shutil.copyfile(material["key"], key)
        shutil.copyfile(material["ca"], ca)
        out[pname] = {"cert": str(leaf), "key": str(key), "ca": str(ca),
                      "identity": ident, "dir": str(pdir)}
    return out


# The provider listen port every sandboxed provider binds inside its own
# namespace (docs/design/411-seam-transport.md, "The decision"): the namespace
# holds nothing but the relay, so a single fixed port is unambiguous.
_SANDBOX_PROVIDER_PORT = 9443
# The relay allocates one listener port per row from this base, deterministically
# over the sorted seam set, so the table (and the boot summary) are reproducible.
_RELAY_PORT_BASE = 15000


def _unique_sandbox_seams(sandboxes: dict, processes: dict, requires: dict,
                          provides: dict, owner: dict, backends: dict,
                          remote_specs: dict, default_deadline) -> list[dict]:
    """The de-duplicated directed seams that touch a sandboxed process, one per
    (key, provider, consumer). `sandbox_seam_roles` yields each edge twice (from
    each end's vantage); this folds them to one canonical row and drops the
    `remote '<key>'` pseudo-provider (its transport lives in another
    composition, not this relay). Sorted for determinism."""
    seen: dict[tuple, dict] = {}
    for pname in sorted(sandboxes):
        for e in sandbox_seam_roles(pname, processes, requires, provides, owner,
                                    backends, remote_specs, default_deadline):
            if e.get("remote"):
                continue
            key = (e["key"], e["provider"], e["consumer"])
            if key not in seen:
                seen[key] = e
    return [seen[k] for k in sorted(seen)]


def sandbox_relay_table(placement_id: str, sandboxes: dict, processes: dict,
                        requires: dict, provides: dict, owner: dict,
                        backends: dict, remote_specs: dict,
                        default_deadline) -> dict:
    """The conductor-owned relay's forwarding table for one placement (item 411
    T3), derived PURELY from the seam graph so it is reviewable and testable
    without a daemon. Returns::

        {"rows": [ {id, listen:{port|publish}, target:"name:port", direction},
                   ... ],
         "consumer_endpoints": {(consumer, key): {"via": ...}},
         "networks": {pname: network_name}}

    Each row is one direction of one seam (the three cases in the design):

    * **sandboxed provider, host-side consumer** — the relay PUBLISHES a host
      loopback port and forwards it to `<provider>:9443` on the provider's
      network; the consumer dials `127.0.0.1:<host-port>`.
    * **sandboxed consumer, host-side provider** — the relay listens on the
      consumer's network and forwards to `host.docker.internal:<provider-port>`;
      the consumer dials `<relay>:<port>`.
    * **both sandboxed** — the relay listens on the consumer's network and
      forwards to `<provider>:9443` on the provider's network.

    Sandboxed endpoints are addressed by the process NAME (a network alias the
    driver installs), never the random container name."""
    relay = _sb_relay_name(placement_id)
    edges = _unique_sandbox_seams(sandboxes, processes, requires, provides,
                                  owner, backends, remote_specs, default_deadline)
    networks = {p: _sb_network_name(placement_id, p) for p in sorted(sandboxes)}
    rows: list[dict] = []
    consumer_endpoints: dict[tuple, dict] = {}
    port = _RELAY_PORT_BASE
    for e in edges:
        prov, cons, key = e["provider"], e["consumer"], e["key"]
        prov_sb, cons_sb = prov in sandboxes, cons in sandboxes
        rid = f"{key}:{prov}->{cons}"
        if prov_sb and not cons_sb:
            # host-side consumer dials 127.0.0.1:<published>; relay forwards to
            # the sandboxed provider by network alias.
            rows.append({"id": rid, "listen": {"publish": port},
                         "target": f"{prov}:{_SANDBOX_PROVIDER_PORT}",
                         "direction": "sandboxed-provider"})
            consumer_endpoints[(cons, key)] = {
                "via": "loopback", "host": "127.0.0.1", "port": port}
        elif cons_sb and not prov_sb:
            # sandboxed consumer dials <relay>:<port>; relay forwards to the host
            # provider via host.docker.internal.
            rows.append({"id": rid, "listen": {"port": port, "network": networks[cons]},
                         "target": f"host.docker.internal:{port}",
                         "direction": "sandboxed-consumer"})
            consumer_endpoints[(cons, key)] = {
                "via": "relay", "host": relay, "port": port}
        else:  # both sandboxed
            rows.append({"id": rid,
                         "listen": {"port": port, "network": networks[cons]},
                         "target": f"{prov}:{_SANDBOX_PROVIDER_PORT}",
                         "direction": "both-sandboxed"})
            consumer_endpoints[(cons, key)] = {
                "via": "relay", "host": relay, "port": port}
        port += 1
    return {"rows": rows, "consumer_endpoints": consumer_endpoints,
            "networks": networks, "relay": relay}


# The conductor's approval listener port and the relay-row port base for the
# approval channel (item 411 T5), kept disjoint from the seam-row range so a
# placement's relay table never collides an approval row with a seam row.
_APPROVAL_LISTEN_PORT = 16000
_APPROVAL_RELAY_PORT_BASE = 16001


def sandbox_class_c_processes(ir: dict, sandboxes: dict, processes: dict,
                              provides: dict) -> set[str]:
    """The sandboxed processes that can RAISE a class-(c) operation (item 246),
    so only they get an approval row (item 411 T5). A class-(c) crossing is one
    the operator must approve; a sandboxed process that reaches none needs no
    channel out. Uses the same `ClassMap` fold the runtime consent path uses
    (`distill.class_c_capabilities`), over every (key, method) the process
    serves, and is guarded so a fold that cannot classify never breaks a
    placement — it simply does not add a row."""
    try:
        from .mcp.approval import ClassMap  # noqa: PLC0415 - lazy, avoids cycle
        cmap = ClassMap(ir)
    except Exception:  # pragma: no cover - approval surface absent
        return set()
    out: set[str] = set()
    for pname in sorted(sandboxes):
        for key, iface in (provides.get(pname) or {}).items():
            methods = _iface_methods(ir, iface)
            for method in methods:
                try:
                    reach = cmap.classify_call(key, method)
                except Exception:  # pragma: no cover - unclassifiable call
                    reach = None
                if reach and reach.get("classC"):
                    out.add(pname)
                    break
            if pname in out:
                break
    return out


def _iface_methods(ir: dict, iface) -> list[str]:
    """The method names of a service interface named by a seam's provided type,
    for the class-(c) reach walk. Best-effort: an interface the IR does not name
    yields the empty list (no row, never a crash)."""
    services = (ir or {}).get("services") or {}
    svc = services.get(iface) if isinstance(services, dict) else None
    if isinstance(svc, dict):
        methods = svc.get("methods") or svc.get("emissions") or []
        return [m if isinstance(m, str) else m.get("name") for m in methods
                if (isinstance(m, str) or m.get("name"))]
    return []


def sandbox_approval_rows(placement_id: str, class_c_procs, networks: dict) -> dict:
    """The approval-across-boundary channel's relay rows and served endpoint
    (item 411 T5). For every sandboxed process that can raise a class-(c)
    operation, one relay row carries an `approval` key from inside the sandbox
    to the conductor's own mTLS listener at the host bind address: the request
    reaches the operator VIA the conductor, never by a direct escape.

    Returns ``{"listen_port", "rows": [...], "endpoints": {pname: {host, port}}}``
    where `listen_port` is the conductor's approval listener, each row forwards a
    per-process relay listener to `host.docker.internal:<listen_port>`, and each
    endpoint is what the sandboxed process's spec dials (`<relay>:<port>`). A
    process with no class-(c) reach contributes nothing."""
    relay = _sb_relay_name(placement_id)
    rows: list[dict] = []
    endpoints: dict[str, dict] = {}
    port = _APPROVAL_RELAY_PORT_BASE
    for pname in sorted(class_c_procs):
        net = networks.get(pname) or _sb_network_name(placement_id, pname)
        rows.append({"id": f"approval:{pname}",
                     "listen": {"port": port, "network": net},
                     "target": f"host.docker.internal:{_APPROVAL_LISTEN_PORT}",
                     "direction": "approval"})
        endpoints[pname] = {"host": relay, "port": port}
        port += 1
    return {"listen_port": _APPROVAL_LISTEN_PORT, "rows": rows,
            "endpoints": endpoints}


def _sb_network_name(placement_id: str, pname: str) -> str:
    return _sb.seam_network_name(placement_id, pname)


def _sb_relay_name(placement_id: str) -> str:
    return _sb.relay_container_name(placement_id)


def _new_relay_manager(placement_id: str, image: str):
    """The conductor-owned relay manager for one placement (item 411 T3). A
    seam is a factory so a plan-layer test can substitute a manager that
    resolves no runtime (and so establishes nothing), the same way
    `resolve_sandbox_driver` is patched — the live relay only runs where a real
    container runtime does."""
    return _sb.SeamRelayManager(placement_id, image)


def _establish_seam_transport(manager, tmp, relay_plan: dict, approval_plan: dict,
                              sandboxes: dict, seam_ctx: dict) -> str | None:
    """Bring up the per-process seam networks and the one conductor-owned relay
    (item 411 T3), and populate `seam_ctx[pname]` with the seam network and the
    seam-only canary targets each sandboxed process's preflight needs. Returns a
    diagnostic on the first step that cannot complete (the caller tears down and
    refuses), or None once the transport is up. Docker-gated: with no runtime
    the manager's calls short-circuit and the driver loop refuses at its own
    docker resolution, so nothing here half-establishes."""
    docker = manager._resolve_docker()  # noqa: SLF001 - intentional gate read
    if docker is None:
        # no runtime: leave seam_ctx empty; the per-process driver.preflight
        # refuses at docker resolution with its own diagnostic.
        return None
    # 1. one --internal network per sandboxed process.
    for pname in sorted(sandboxes):
        _net, err = manager.create_network(pname)
        if err:
            return err
    # 2. the derived table (seam rows + approval rows), mounted read-only.
    table_path = Path(tmp) / "seam_relay_table.json"
    table_path.write_text(
        json.dumps({"rows": relay_plan["rows"] + approval_plan["rows"]}),
        encoding="utf-8")
    # 3. the host bind address the relay reaches host-side listeners on.
    bind_host, err = manager.probe_host_bind()
    if err:
        return err
    # 4. start the relay on the default bridge, then attach it to every network.
    err = manager.start_relay(str(table_path), bind_host)
    if err:
        return err
    for pname in sorted(sandboxes):
        err = manager.connect_relay(manager.network_for(pname))
        if err:
            return err
    # 5. per-process canary context: the seam targets the process dials (relay
    #    listeners on its own network) and the isolation target the relay proved
    #    open from bridge but the sandbox must NOT reach.
    relay = relay_plan["relay"]
    iso_port = _RELAY_PORT_BASE
    iso = manager.relay_bridge_target(iso_port)
    for pname in sorted(sandboxes):
        targets: list[tuple[str, int]] = []
        for (cons, _key), ep in relay_plan["consumer_endpoints"].items():
            if cons == pname and ep.get("via") == "relay":
                targets.append((ep["host"], ep["port"]))
        appr = approval_plan["endpoints"].get(pname)
        if appr:
            targets.append((appr["host"], appr["port"]))
        seam_ctx[pname] = {
            "seam_network": manager.network_for(pname),
            "seam_canary_targets": targets,
            "seam_isolation_target": iso,
            "seam_relay": relay,
        }
    return None


def process_tag(pname: str, processes: dict, backends: dict, sandboxes: dict) -> str:
    """The boot-summary tag for one process. A non-sandboxed process is
    byte-identical to the pre-411 tag (`p[backend]=[comps]`); a sandboxed one
    carries its rung + envelope (`p[py, container: net=none fs=none]=[comps]`)."""
    backend = backends.get(pname) or _canonical_backend(
        (processes.get(pname) or {}).get("backend", "py"))
    comps = ",".join((processes.get(pname) or {}).get("components") or [])
    if pname in sandboxes:
        env = sandboxes[pname]
        return f"{pname}[{backend}, {env['isolation']}: {_envelope_str(env)}]=[{comps}]"
    return f"{pname}[{backend}]=[{comps}]"


def sandbox_capability_gate(ir: dict, processes: dict, sandboxes: dict,
                            needs: dict, requires: dict, provides: dict,
                            owner: dict) -> str | None:
    """The item-411 Slice-1 plan-time gate. Returns a diagnostic for the first
    refusal, or None. Runs before anything spawns, next to the 119/363 gates.

    Two refusals, plus a cell carve-out (the design's "Capability enforcement
    and the plan-time gate"):

    * **fail-closed unmappable need**: a `[sandbox.needs]` entry (consulted for
      a reached host-rooted capability) naming a resource outside the fs/net
      envelope vocabulary (`env`, `exec`, ...) is refused naming the entry and
      the unmappable need. This is the one hard gate in Slice 1: the envelope
      cannot enforce it, so it is never silently ignored.
    * **advisory declared-need vs grant**: a reached host-rooted capability
      whose DECLARED needs are not covered by the envelope is refused naming the
      component, capability, need and missing grant. This borrows item 119's
      refusal shape and claims 119's authority for NEITHER: the needs side is an
      unverified authorial claim (G8 keeps the bodies opaque), so admission here
      is advisory and the ENVELOPE, not this gate, is the security boundary. A
      missing/understated entry defaults to "needs nothing" and is admitted.
    * **cell opaque residue**: `*` (a first-class-dispatched reach) under a
      `wasm-cell` is refused: the cell's confinement is a generated import set,
      and an opaque reach has no representable import. On the container/microVM
      rungs `*` is a REPORT (the envelope binds it regardless), not a refusal.
    """
    if not sandboxes:
        return None
    reach = _component_reach(ir)
    for pname in processes:
        if pname not in sandboxes:
            continue
        env = sandboxes[pname]
        rung = env["isolation"]
        for cname in processes[pname].get("components") or []:
            host_rooted = reach.get(cname, set())
            for cap in sorted(c for c in host_rooted if c != "*"):
                declared = needs.get(cap)
                if declared is None:
                    continue  # advisory default: "needs nothing", admitted
                for resource in declared:
                    kind, path, mode = _parse_need(str(resource))
                    if kind == "?":
                        return (
                            f"[sandbox.needs] entry {cap!r} names {str(resource)!r}, "
                            f"which the sandbox envelope cannot enforce: the envelope "
                            f"vocabulary is fs and net only (env, exec, ipc and device "
                            f"authority are not confined by item 411). Remove the "
                            f"entry, or express the need as an fs/net resource "
                            f"(`net`, `fs:/path:rw`).")
                    # roadmap 422 F5: the spelling is refused before it is
                    # compared, because the comparison is LITERAL. A traversing
                    # need read as covered by a mount that does not grant the
                    # file it denotes, which is the wrong direction for a gate.
                    if kind == "fs":
                        path_err = _bad_fs_path(
                            path or "",
                            f"[sandbox.needs] entry {cap!r} names "
                            f"{str(resource)!r}, whose fs path")
                        if path_err:
                            return path_err
                    if not _need_covered(kind, path, mode, env):
                        grant = (f'net = "{env["net"]}"' if kind == "net"
                                 else (f"fs = [{', '.join(repr(m) for m in env['fs'])}]"
                                       if env["fs"] else "fs = [] (no covering mount)"))
                        want = "net" if kind == "net" else str(resource)
                        grant_hint = 'net = "all"' if kind == "net" else "fs = [...]"
                        return (
                            f"component {cname!r} cannot run in sandbox {pname!r}: "
                            f"capability {cap!r} needs {want}, but the sandbox grants "
                            f"{grant}; grant it ([processes.{pname}.sandbox] "
                            f"{grant_hint}), "
                            f"serve it across the seam instead, or move the component "
                            f"out of the sandbox")
            if "*" in host_rooted and rung == "wasm-cell":
                return (
                    f"component {cname!r} reaches `*` (an opaque, first-class-"
                    f"dispatched host surface) but is placed in the `wasm-cell` "
                    f"sandbox {pname!r}: a cell's confinement is a generated import "
                    f"set and an opaque reach has no representable import. Use the "
                    f"`container` rung, whose runtime envelope binds an opaque body "
                    f"regardless.")
    return None


def _crossing_type_fault(tname: str | None, types: dict, resources: set,
                         path: str, seen: frozenset) -> tuple[str, str, str] | None:
    """The first structural fault in a crossing type, walking every record field
    and variant-case payload transitively (item 411 T4). Returns
    ``(path, offending_type, kind)`` where `kind` is:

    * ``"resource"`` — the walk reached an `extern acquire` handle (a live
      resource whose lifetime is tied to the providing activation). Such a value
      crosses a seam only by PROXY, and a proxy cannot follow the seam across an
      isolation boundary the way it does a same-host UDS: the confined peer holds
      no reference the host process could stand behind. `path` names where the
      handle sits (``"Conn.sock"`` for a `record Conn { sock: Sock }`), or the
      type itself when it is the top-level crossing type.
    * ``"unresolved"`` — a nominal type the walk cannot resolve to a primitive, a
      builtin carrier, a declared record/variant, or a known handle. Type
      aliases are inlined before this layer, so a name that is none of those is a
      genuine gap, and a value the plan cannot prove copyable must not be assumed
      to cross a boundary: fail closed.

    ``None`` when the type crosses cleanly by value-copy. A function type is not
    this check's concern (the seam already refuses a non-async contract). The
    `seen` set breaks a recursive type (`type Tree = { kids: List[Tree] }`)."""
    head, args = parse_type(tname)
    if head is None or head == FN_HEAD:
        return None
    if head in resources:
        return (path or head, head, "resource")
    if head in PRIMITIVE_TYPE_NAMES:
        return None
    if head in _STRUCTURAL_HEADS:
        for arg in args:
            fault = _crossing_type_fault(arg, types, resources, path, seen)
            if fault:
                return fault
        return None
    spec = types.get(head) if isinstance(types, dict) else None
    if not isinstance(spec, dict):
        return (path or head, head, "unresolved")
    if head in seen:  # a self-referential type: it resolves, so it is clean here
        return None
    seen = seen | {head}
    if spec.get("kind") == "record":
        for field, ftype in (spec.get("fields") or {}).items():
            sub = f"{path}.{field}" if path else f"{head}.{field}"
            fault = _crossing_type_fault(ftype, types, resources, sub, seen)
            if fault:
                return fault
    elif spec.get("kind") == "variant":
        for case in spec.get("cases") or []:
            payload = case.get("payload")
            if not payload:
                continue
            sub = f"{path}.{case.get('name')}" if path else f"{head}.{case.get('name')}"
            fault = _crossing_type_fault(payload, types, resources, sub, seen)
            if fault:
                return fault
    return None


def sandbox_crossing_check(ir: dict, sandboxes: dict, processes: dict,
                           requires: dict, provides: dict, owner: dict,
                           backends: dict, remote_specs: dict | None = None,
                           default_deadline=DEFAULT_SEAM_DEADLINE) -> str | None:
    """The item-411 T4 structural crossing-type walk. Returns a diagnostic for
    the first refusal, or None. Runs next to `sandbox_capability_gate`, before
    anything spawns; a no-op when no process is sandboxed (`sandboxes == {}`).

    The 363 boundary check (`distribute.cross_tier_boundary_check`) already
    refuses a resource handle NAMED at the top of a seam signature. This is the
    stronger rule the isolation boundary needs: for a seam that touches a
    SANDBOXED process, walk the crossing type STRUCTURALLY — into every record
    field and variant arm, transitively — and refuse on any embedded handle
    (naming the field path, identically to the top-level case) or on a type it
    cannot resolve. A resource can no more cross an isolation boundary two
    records deep than at the surface, and the confined peer cannot serve a proxy
    back the way a co-located process can. The same seam on an UNSANDBOXED
    placement is untouched (the 363 verdict, whatever it is, stands)."""
    if not sandboxes:
        return None
    services = (ir or {}).get("services") or {}
    types = (ir or {}).get("types") or {}
    resources = resource_base((ir or {}).get("externs"))
    edges = _unique_sandbox_seams(sandboxes, processes, requires, provides, owner,
                                  backends, remote_specs or {}, default_deadline)
    for edge in edges:
        key = edge["key"]
        consumer, provider = edge["consumer"], edge["provider"]
        iface = (requires.get(consumer, {}) or {}).get(key) \
            or (provides.get(provider, {}) or {}).get(key)
        svc = services.get(iface) if isinstance(services, dict) else None
        if not isinstance(svc, dict):
            continue
        confined = provider if provider in sandboxes else consumer
        for method, spec in sorted((svc.get("methods") or {}).items()):
            crossing = [(p.get("name"), p.get("type"))
                        for p in spec.get("params") or []]
            if spec.get("returns"):
                crossing.append(("(return)", spec["returns"]))
            for slot, tname in crossing:
                fault = _crossing_type_fault(tname, types, resources, "", frozenset())
                if not fault:
                    continue
                fpath, offending, kind = fault
                where = (f"{iface}.{method} {slot}" if slot != "(return)"
                         else f"{iface}.{method} return")
                if kind == "resource":
                    depth = (f" (at {fpath})" if fpath != offending else "")
                    return (
                        f"seam {key!r} crosses the sandbox boundary of process "
                        f"{confined!r} carrying a resource handle: {where} is "
                        f"{tname!r}, which embeds the handle type {offending!r}"
                        f"{depth}. A handle's lifetime is bound to the providing "
                        f"activation, so it crosses a seam by proxy, and a proxy "
                        f"cannot follow the seam across an isolation boundary. "
                        f"Serve only value-typed operations across a sandbox seam, "
                        f"or move {confined!r} out of the sandbox.")
                return (
                    f"seam {key!r} crosses the sandbox boundary of process "
                    f"{confined!r} carrying an unresolvable type: {where} is "
                    f"{tname!r}, whose component {offending!r} (at "
                    f"{fpath or offending}) resolves to no primitive, builtin "
                    f"carrier, declared record/variant, or known handle. The plan "
                    f"cannot prove it copies cleanly across the boundary, so it is "
                    f"refused rather than assumed safe.")
    return None


def render_sandbox_summary(processes: dict, sandboxes: dict, reach: dict,
                           needs: dict, requires: dict, provides: dict,
                           owner: dict, backends: dict,
                           achieved: dict | None = None) -> list[str]:
    """The per-sandboxed-process boot-summary / audit lines: the envelope-scope
    note, the opaque-reach report, the seam-served keys with each provider's
    reach, the claimed-vouched externs, the net=none egress note, and the
    ENFORCEMENT line. Empty for a placement with no sandbox (additivity).

    `achieved` (item 411 Slice 2) is the per-process record the runtime driver
    returns once it has established the boundary and its in-sandbox canary has
    confirmed it. Given one, the enforcement line reports the rung actually
    ACHIEVED plus the canary's evidence, so what the composition is running
    under is auditable rather than inferred from the manifest. Without one (the
    static `revl audit --placement` view, which launches nothing) it reports
    which rungs have a runtime driver at all — and therefore which placements
    `revl run` would refuse on this build."""
    lines: list[str] = []
    for pname in processes:
        if pname not in sandboxes:
            continue
        env = sandboxes[pname]
        comps = processes[pname].get("components") or []
        host_rooted: set = set()
        for cname in comps:
            host_rooted |= reach.get(cname, set())
        lines.append(f"  sandbox {pname}: envelope confines fs+net only; "
                     f"env/exec/ipc unenforced")
        if "*" in host_rooted:
            lines.append("    reach * (opaque host surface), bounded only by the envelope")
        # seam-served keys: required by this process, owned by ANOTHER process
        seam_keys = sorted(k for k in requires.get(pname, {})
                           if k not in provides.get(pname, {})
                           and owner.get(k) not in (None, pname))
        if seam_keys:
            pad = " " * len("    seam-served: ")
            for i, key in enumerate(seam_keys):
                head = "    seam-served: " if i == 0 else pad
                lines.append(f"{head}{key} -> "
                             f"{_reach_descriptor(owner[key], sandboxes, backends)}")
        vouched = sorted(c for c in host_rooted if c != "*" and c in needs)
        if vouched:
            lines.append("    vouched self-contained (claimed, unverified): "
                         + ", ".join(vouched))
        lines.append(f"    note: net={env['net']} bounds this process's own egress, "
                     f"not the reach of its seam-served providers")
        lines.extend(_enforcement_lines(pname, env, (achieved or {}).get(pname)))
    return lines


def _enforcement_lines(pname: str, env: dict, achieved: dict | None) -> list[str]:
    """The item-411 Slice-2 enforcement rows for one sandboxed process."""
    rung = env["isolation"]
    if achieved:
        lines = [f"    enforcement: rung {rung} ACHIEVED via {achieved['runtime']} "
                 f"(image {achieved.get('image')!r})"]
        for note in achieved.get("evidence") or []:
            lines.append(f"      canary: {note}")
        host = achieved.get("host_mounts") or []
        if host:
            # the mounts the DRIVER adds so the confined process can be the
            # runner at all (its own sources, and the conductor's runtime when
            # the image does not carry one). They widen what the body can read
            # beyond the declared envelope, read-only, so they are named here
            # rather than left to be discovered.
            lines.append("      note: driver-added read-only mounts, outside the "
                         "declared envelope: " + ", ".join(p for p, _ in host))
        return lines
    if resolve_sandbox_driver(rung) is None:
        return [f"    enforcement: NONE — rung {rung} has no runtime driver in this "
                f"build, so `revl run --placement` REFUSES this placement rather "
                f"than running {pname} unconfined (every ladder rung — wasm-cell, "
                f"container, microvm — now resolves a driver)"]
    return [f"    enforcement: rung {rung} has a runtime driver; `revl run "
            f"--placement` establishes the boundary at boot, verifies it with an "
            f"in-sandbox canary, and refuses if it cannot"]


def render_seam_transport_summary(sandboxes: dict, relay_plan: dict,
                                  approval_plan: dict) -> list[str]:
    """The item 411 T3/T5 boot-summary lines: the relay's forwarding table, the
    approval channel, and the net posture, stated so no summary can quietly
    overclaim (design "The net posture, honestly" and the fourth residue).

    Empty when there is no cross-boundary sandbox seam (a seam-free sandbox or a
    non-sandbox placement is byte-identical to before T3)."""
    rows = relay_plan.get("rows") or []
    appr_rows = approval_plan.get("rows") or []
    if not rows and not appr_rows:
        return []
    lines = [f"  sandbox seam transport (item 411 T3): relay-mtls over a "
             f"conductor-owned relay {relay_plan.get('relay')!r} on per-process "
             f"--internal networks; the relay forwards ciphertext and holds no key"]
    for row in rows:
        listen = row["listen"]
        where = (f"publish 127.0.0.1:{listen['publish']}" if "publish" in listen
                 else f"{listen.get('network')}:{listen['port']}")
        lines.append(f"    relay {row['id']}: {where} -> {row['target']} "
                     f"({row['direction']})")
    # the loopback-vs-0700 caveat, said out loud (design, third residue).
    if rows:
        lines.append("    note: a sandbox seam is a loopback network seam with "
                     "cryptographic admission (mTLS + peers + correlation guard), "
                     "not the 0700-dir reachability a UDS seam has")
    # the net posture, per sandboxed process — `all` reads as `all`.
    for pname in sorted(sandboxes):
        posture = sandboxes[pname].get("net", "none")
        if posture == "all":
            lines.append(f"    posture {pname}: net=all — on the default bridge "
                         f"too; the relay carries the seam but narrows NOTHING")
        else:
            lines.append(f"    posture {pname}: net=none — egress is the relay's "
                         f"listeners on this process's network and nothing else")
    if appr_rows:
        lines.append(f"  approval-across-boundary channel (item 411 T5): "
                     f"{len(appr_rows)} sandboxed process(es) with class-(c) "
                     f"operations reach the operator via the conductor's approval "
                     f"listener (port {approval_plan.get('listen_port')}), not a "
                     f"direct escape")
        for row in appr_rows:
            listen = row["listen"]
            lines.append(f"    approval {row['id']}: {listen.get('network')}:"
                         f"{listen['port']} -> {row['target']}")
    return lines


def sandbox_audit_view(ir: dict, placement: dict) -> tuple[list[str], str | None]:
    """`revl audit --placement`: the sandbox envelope + per-key reach + claimed-
    vouched list for a placement, computed off the same reach walk the gate and
    boot summary use. Returns `(lines, None)` or `([], diagnostic)`. Empty lines
    (no diagnostic) when the placement declares no sandbox."""
    expanded, err = expand_tiers(
        placement, [c["name"] for c in ir.get("components") or []])
    if err:
        return [], err
    processes = expanded.get("processes") or {}
    needs = (expanded.get("sandbox") or {}).get("needs") or {}
    sandboxes: dict[str, dict] = {}
    for pname, pconf in processes.items():
        sb = pconf.get("sandbox")
        if sb is None:
            continue
        normalized, sb_err = _normalize_sandbox_table(sb)
        if sb_err:
            return [], f"process {pname!r} [sandbox]: {sb_err}"
        sandboxes[pname] = normalized
    if not sandboxes:
        return [], None
    components = {c["name"]: c for c in ir.get("components") or []}

    def _merged(cnames, which):
        out: dict[str, str] = {}
        for cname in cnames:
            out.update((components.get(cname) or {}).get(which) or {})
        return out

    requires = {p: _merged(pc.get("components") or [], "requires")
                for p, pc in processes.items()}
    provides = {p: _merged(pc.get("components") or [], "provides")
                for p, pc in processes.items()}
    owner = {key: p for p, keys in provides.items() for key in keys}
    backends = {p: _canonical_backend(pc.get("backend", "py"))
                for p, pc in processes.items()}
    reach = _component_reach(ir)
    lines = ["sandbox placement (item 411): envelope confines fs+net only "
             "(env/exec/ipc/devices unenforced); the envelope, not the needs "
             "table, is the security boundary"]
    for pname in processes:
        if pname in sandboxes:
            lines.append("  " + process_tag(pname, processes, backends, sandboxes))
    lines.extend(render_sandbox_summary(
        processes, sandboxes, reach, needs, requires, provides, owner, backends))
    return lines, None


# --------------------------------------------------------------------------
# live swap: admission gate (roadmap §23, `revl swap <component> --to <backend>`)
# --------------------------------------------------------------------------


def _seam_model(candidate: dict, component: str, backend: str,
                from_backend: str | None, fallback: dict | None = None):
    """The two-process topology a seam decision is made over: `component` alone
    in its own process on `backend`, everything else in the process it is
    reached FROM, on `from_backend` (default `py`). Returns the four maps the
    plan-time gates take — ``(requires, provides, owner, backends)`` — so the
    swap gate and the boot re-admission below decide over the SAME model,
    built once.

    Every key the moving half provides and the rest requires (outbound), and
    every key the rest provides and the moving half requires (inbound), is a
    cross-process seam in this model; a key a half both provides and requires
    is served locally and the gates skip it.
    """
    cand_comps = candidate.get("components") or []
    moving = next((c for c in cand_comps
                   if c.get("name") == component), fallback) or {}
    move_provides = moving.get("provides") or {}
    move_requires = moving.get("requires") or {}
    rest_provides: dict[str, str] = {}
    rest_requires: dict[str, str] = {}
    for other in cand_comps:
        if other.get("name") == component:
            continue
        rest_provides.update(other.get("provides") or {})
        rest_requires.update(other.get("requires") or {})
    model_provides = {"__moving__": dict(move_provides), "__rest__": rest_provides}
    model_requires = {"__moving__": dict(move_requires), "__rest__": rest_requires}
    model_owner = {k: "__moving__" for k in move_provides}
    model_owner.update({k: "__rest__" for k in rest_provides})
    model_backends = {"__moving__": backend, "__rest__": from_backend or "py"}
    return model_requires, model_provides, model_owner, model_backends


def _seam_gate_version() -> dict:
    """The gate SURFACE this conductor admitted with, stamped onto every
    Seam-2-eligible seam so the receiving process can compare it against its own
    before trusting a re-admission (item 337 seam identity,
    `_process_runner._gate_surface_compatible`). The conductor compiles once, so
    this one reference surface admitted every crossing regardless of the tier it
    is placed on. Lazily imported to match the module's other cross-seam calls
    and to keep `revl.gate` off the import path of a conductor that never seams."""
    from revl import gate  # noqa: PLC0415
    return gate.gate_version()


def seam_readmission(files, running_ir: dict, component: str, backend: str,
                     from_backend: str | None = None):
    """Re-admit `component` AS IT ALREADY IS, on the tier it is already placed
    on, against the running manifest. Returns ``(candidate_ir, None)`` when the
    seam is admissible or ``(None, diagnostic)`` when it is refused. This is the
    question a CONSUMER asks at boot before it wires a proxy to a provider
    another process already hosts (item 337 Seam 2, `_process_runner.
    _boot_wiring_decision`).

    It is deliberately NOT `swap_admission`. A swap asks "may this component be
    MOVED to that tier", and its extra outbound refusal — a sync `fn`/`emission`
    the swap would re-point a LIVE consumer's call site across — is a
    relocation-only hazard: at a cutover an in-address-space call site becomes a
    cross-process one under a running consumer. At boot nothing moves and
    nothing is re-pointed. The provider is already on its tier, the seam already
    exists, the conductor already planned it, and the consumer's call sites were
    compiled against that seam from the start. Asking the swap question there
    refused seams the conductor deliberately sanctions — a same-tier py<->py
    value-typed seam whose service happens to be address-space-bound is
    permitted by `cross_tier_boundary_check` by construction ("the sync REPORT
    half stays cross-tier only"), and the cross-tier form is permitted-and-
    reported, never refused.

    So the boot seam asks EXACTLY what the conductor answered when it planned
    the placement: recompile against the running manifest (the structural
    G2/G3 half `swap_admission` also runs) and then run the conductor's own
    plan-time seam gate, `cross_tier_boundary_check`, over the seam's topology.
    A resource crossing and a `cache`-split crossing are refused, tier-
    agnostically; a sync crossing is permitted, exactly as at plan time. The
    report lines are dropped here: the conductor already printed them once, and
    a consumer re-deriving them would double every advisory.

    The honest limit, named rather than smuggled past: the model lumps every
    non-provider component into one "rest" process, so a key the real placement
    serves locally between two co-located components is modelled as a seam.
    That is the same approximation `swap_admission` already commits to, and it
    can only refuse MORE than the conductor did, never less.
    """
    try:
        candidate = compile_files(list(files), manifest=running_ir,
                                  replacing=(component,))
    except RevlError as exc:
        return None, str(exc)

    running_comp = next((c for c in running_ir.get("components") or []
                         if c.get("name") == component), None)
    if running_comp is None:
        return None, (f"{component!r} is not a component of the running "
                      f"composition (nothing to re-admit at this seam)")

    model_requires, model_provides, model_owner, model_backends = _seam_model(
        candidate, component, backend, from_backend, fallback=running_comp)
    problem, _report = cross_tier_boundary_check(
        candidate, model_requires, model_provides, model_owner, model_backends,
        candidate.get("services") or {})
    if problem is not None:
        return None, problem
    return candidate, None


def swap_admission(files, running_ir: dict, component: str, backend: str,
                   from_backend: str | None = None, config: dict | None = None):
    """Admit a candidate provider for `component`, re-hosted on `backend`,
    against the *running* manifest. Returns ``(candidate_ir, None)`` when the
    swap is admissible, or ``(None, diagnostic)`` when it is refused — in which
    case the caller must leave the running composition untouched (no blip).

    Two guarantees, both read off the IR with no runtime:

    * **structural compatibility** — recompiling the candidate with
      ``manifest=running_ir, replacing=(component,)`` links it *against the
      running composition* (the same admission gate a py-tier hot-swap uses).
      Every running consumer's call site was checked against the old interface
      and is never recompiled, so a candidate that drops or narrows an
      operation a consumer still calls is refused here with a guarantee-naming
      diagnostic (G2/G3, `differs from the running manifest in a way that
      breaks <consumer>`).
    * **the seam is crossable, in both directions.** A tier swap moves the
      component into its own process, so every seam between it and the rest of
      the composition becomes cross-process, INBOUND and OUTBOUND alike. A
      resource-type return cannot cross a process seam by copy in either
      direction, so a resource crossing on the services the component provides
      (consumed by a component staying behind) OR on the services it requires
      (from a component staying behind) is refused, through the same tier-
      agnostic predicate the plan-time gate uses (`resource_crossing_refusal`).
      The outbound side additionally refuses a re-pointed sync `fn`/`emission`:
      an existing consumer's live call site is re-pointed across the new seam and
      only a transport-safe (async, value-typed) service survives that re-point.
      All of this is decided before anything is booted, and `do_swap` re-runs the
      real plan-time gate (`cross_tier_boundary_check` + `tier_capability_gate`)
      over the post-swap topology, so the swap-vs-plan parity is actual and
      symmetric rather than prose.

    A pure tier swap (same source, new backend) satisfies the first trivially;
    the check still runs, because passing it *is* the cross-tier guarantee.
    """
    try:
        candidate = compile_files(list(files), manifest=running_ir,
                                  replacing=(component,))
    except RevlError as exc:
        return None, str(exc)
    # issue #4253: an edit can retype a field, so the placement's table for the
    # component is held to the candidate's declarations
    unfit = unfit_config(candidate, {component: (config or {}).get(component)},
                         "<placement>",
                         {component} if _canonical_backend(backend) == "node" else ())
    if unfit is not None:
        return None, str(unfit)

    running_comp = next((c for c in running_ir.get("components") or []
                         if c.get("name") == component), None)
    if running_comp is None:
        return None, (f"{component!r} is not a component of the running "
                      f"composition (nothing to swap)")

    # Model the post-swap topology as two processes: the moving component alone
    # (it goes to its own process on `backend`, v1 scope) and everything staying
    # behind. Every seam between the two halves becomes cross-process, in BOTH
    # directions: the services the component PROVIDES that another consumes
    # (outbound) and the services it REQUIRES from a component staying behind
    # (inbound). A resource handle cannot cross a process seam by copy either
    # way, so refuse a resource crossing on EITHER side through the SAME shared
    # predicate the plan-time gate uses (`resource_crossing_refusal`), keeping
    # the swap-vs-plan parity actual and symmetric rather than a private loop
    # that only walked the provides side.
    model_requires, model_provides, model_owner, model_backends = _seam_model(
        candidate, component, backend, from_backend, fallback=running_comp)
    resource_problem = resource_crossing_refusal(
        candidate, model_requires, model_provides, model_owner, model_backends)
    if resource_problem is not None:
        return None, resource_problem

    # The provides side (outbound) additionally refuses a re-pointed SYNC/emission
    # service: an existing consumer's live call site is re-pointed across the new
    # seam, and only a transport-safe (async, value-typed) service survives that
    # re-point. The inbound side is a FRESH successor wiring (no live re-point),
    # so a sync inbound seam is permitted here exactly as the plan-time gate
    # permits (and reports) a cross-tier sync seam.
    provided = running_comp.get("provides") or {}
    consumed_services = set()
    for other in running_ir.get("components") or []:
        if other.get("name") == component:
            continue
        for service in (other.get("requires") or {}).values():
            consumed_services.add(service)

    verdicts = distributability(candidate)
    for key, service in provided.items():
        if service not in consumed_services:
            continue
        verdict = (verdicts.get(service) or {}).get("verdict")
        if verdict and verdict != "transport-safe":
            reasons = ", ".join((verdicts.get(service) or {}).get("reasons") or [])
            return None, (
                f"cannot swap {component!r} to the {backend} tier: service "
                f"`{service}` (key {key!r}) is address-space-bound"
                + (f" ({reasons})" if reasons else "")
                + " — a tier swap re-points it across a process seam, and only "
                  "a transport-safe (async, value-typed) service crosses "
                  "cleanly (docs/interop-bridge.md §4)")

    return candidate, None


# --------------------------------------------------------------------------
# per-slice provider selection (roadmap §59, verified canary)
# --------------------------------------------------------------------------
#
# A canary is the gradual form of a swap: run predecessor and successor at once
# and split traffic by a *designated slice*. The mechanism is realms/instances
# (item 10), because G2 forbids two providers of one key in *one* realm — so a
# second (canary) provider of a key can only live in a *different* realm. That
# is exactly what makes a slice a clean unit: the canary provider serves one
# realm's keys and, by G2, cannot reach into any sibling realm. These functions
# pick the provider that serves a designated slice, and the remainder a promote
# would then swap — pure reads off the linked IR, no runtime.


def _realm_of(entry: dict, key: str) -> str:
    from .lower import SHARED_REALM  # noqa: PLC0415 — avoid a top-level cycle
    return (entry.get("isolate") or {}).get(key, SHARED_REALM)


def slice_realms(ir: dict) -> list[str]:
    """Every named (non-shared) realm the composition declares, sorted. Each is
    a candidate canary slice — a tenant, a sandbox, a test realm (Def. 28)."""
    from .lower import SHARED_REALM  # noqa: PLC0415
    entries = (ir.get("manifest") or {}).get("components") or []
    found: set[str] = set()
    for entry in entries:
        found |= {r for r in (entry.get("isolate") or {}).values()
                  if r != SHARED_REALM}
    return sorted(found)


def slice_providers(ir: dict, realm: str) -> dict[str, str]:
    """`{key: provider}` for every provision served *into* `realm` — the
    provider set that a canary designates for this slice. G2 makes each
    `(key, realm)` unique, so this map is single-valued by construction."""
    out: dict[str, str] = {}
    for entry in (ir.get("manifest") or {}).get("components") or []:
        for key in entry.get("provides") or []:
            if _realm_of(entry, key) == realm:
                out[key] = entry["name"]
    return dict(sorted(out.items()))


def slice_partition(ir: dict, realm: str) -> dict:
    """Split the composition into the designated canary slice and the remainder
    a *promote* (item 23's swap) would then have to move.

    Returns ``{"realm", "providers", "members", "remainderRealms",
    "remainderProviders"}``. ``members`` are the components isolating any key
    into the slice (in load order); ``providers`` are the ones that *provide*
    into it — the processes a canary boots. ``remainderProviders`` are the same
    keys' providers in every sibling realm: promote = swap each of those to the
    canary's generation once the evidence says go.
    """
    from .lower import SHARED_REALM  # noqa: PLC0415
    entries = {e["name"]: e for e in (ir.get("manifest") or {}).get("components") or []}
    load_order = (ir.get("manifest") or {}).get("loadOrder") or list(entries)

    def in_realm(name: str, r: str) -> bool:
        return r in {v for v in (entries[name].get("isolate") or {}).values()
                     if v != SHARED_REALM}

    members = [n for n in load_order if n in entries and in_realm(n, realm)]
    providers = slice_providers(ir, realm)

    # the same keys, served in every OTHER realm — what a promote must swap
    slice_keys = set(providers)
    remainder_realms = [r for r in slice_realms(ir) if r != realm]
    remainder_providers: dict[str, dict[str, str]] = {}
    for other in remainder_realms:
        served = {k: p for k, p in slice_providers(ir, other).items()
                  if k in slice_keys}
        if served:
            remainder_providers[other] = served

    return {
        "realm": realm,
        "providers": providers,
        "members": members,
        "remainderRealms": remainder_realms,
        "remainderProviders": remainder_providers,
    }


# --------------------------------------------------------------------------
# capability/realm-aware host placement (roadmap item 119)
# --------------------------------------------------------------------------
#
# Item 56/149/151 gave placement a *backend* (which tier) and a *network seam*
# (which machine). This dimension is which HOST by capability and realm: a host
# (process) may declare the capabilities it offers/permits and the realm it is
# pinned to, and a component is refused on a host that lacks a capability it
# needs or that is pinned to a realm the component does not belong to. Both are
# read off the placement toml (no `.rvl` source change) and the realms already
# in the IR (`isolate`, item 10/56). The whole dimension is opt-in: a component
# that requires no capability and isolates into no named realm is never
# constrained, so a placement that declares neither validates trivially and is
# byte-identical to today (docs/capability-realm-placement.md).


def _offered_capabilities(pconf: dict) -> set[str]:
    """The capabilities a host (process) declares it offers/permits, from
    `[processes.<p>] capabilities = ["net", "db"]`. A process with no
    `capabilities` key offers none — a component that needs a capability must
    land on a host that lists it."""
    return {str(c) for c in (pconf.get("capabilities") or [])}


def _required_capabilities(placement: dict) -> dict[str, set[str]]:
    """`{component: {capability, ...}}` from the placement's `[capabilities]`
    table (a flat map, `PgDatabase = ["db"]`). This is the placement-layer
    spelling of "this component reaches host code that needs a permit"; it adds
    no `.rvl` grammar."""
    out: dict[str, set[str]] = {}
    for cname, caps in (placement.get("capabilities") or {}).items():
        out[cname] = {str(c) for c in (caps or [])}
    return out


def _component_realms(entry: dict) -> set[str]:
    """The named (non-shared) realms a manifest component entry isolates any key
    into — the realms the component *belongs to* (item 56's isolate dimension).
    A component that isolates nothing (or only into the shared realm) belongs to
    no named realm and is realm-unconstrained."""
    from .lower import SHARED_REALM  # noqa: PLC0415 — avoid a top-level cycle
    return {r for r in (entry.get("isolate") or {}).values() if r != SHARED_REALM}


def capability_realm_diagnostic(processes: dict, ir: dict,
                                required_caps: dict[str, set[str]]) -> str | None:
    """Validate capability- and realm-consistent placement; return a diagnostic
    for the first violation, or None when every component sits on a host that
    offers the capabilities it requires and whose declared realm (if any) is
    consistent with the realms the component belongs to.

    Two rules, both pure reads off the toml + IR, checked before anything spawns:

    * **capability** — a component that requires capability `c` (via the
      `[capabilities]` table) may be placed only on a host whose
      `capabilities` list includes `c`. A host that offers a strict superset is
      fine; one missing any needed capability is refused.
    * **realm** — a host may pin itself to a realm (`[processes.<p>] realm =
      "tenant_a"`). A component placed on a pinned host must belong to no realm
      other than that one: a component isolating a key into a *foreign* named
      realm is refused. A shared/unisolated component belongs to no named realm
      and rides on any host; an *unpinned* host constrains no component. This is
      the placement-time form of G2's per-(key, realm) disjointness — it keeps a
      realm-isolated component off a host that carries a different realm.
    """
    entries = {e["name"]: e for e in (ir.get("manifest") or {}).get("components") or []}
    for pname, pconf in processes.items():
        offered = _offered_capabilities(pconf)
        host_realm = pconf.get("realm")
        for cname in pconf.get("components") or []:
            missing = sorted((required_caps.get(cname) or set()) - offered)
            if missing:
                have = ", ".join(sorted(offered)) or "no capabilities"
                return (
                    f"component {cname!r} requires capability "
                    f"{', '.join(repr(m) for m in missing)} but is placed on host "
                    f"{pname!r}, which offers {have} — a component may run only on a "
                    f"host that offers every capability it needs (add it to "
                    f"[processes.{pname}] capabilities, or move {cname!r} to a host "
                    "that offers it)")
            if host_realm is not None:
                foreign = sorted(_component_realms(entries.get(cname) or {}) - {str(host_realm)})
                if foreign:
                    return (
                        f"component {cname!r} isolates a key into realm "
                        f"{foreign[0]!r} but is placed on host {pname!r}, which is "
                        f"pinned to realm {str(host_realm)!r} — a realm-isolated "
                        "component must stay on a host consistent with its realm "
                        "(G2's per-(key, realm) disjointness at placement time)")
    return None


# ---------------------------------------------------------------------------
# general placement constraints (first slice: `memory_mib`, `outbound_network`)
# ---------------------------------------------------------------------------
#
# Any process may state what it needs of the target it is placed on, and a
# target may declare the capacity it has. Both are placement-file data:
#
#     [targets.edge]
#     memory_mib = 4096                  # the capacity this target DECLARES
#
#     [processes.worker]
#     components = ["Worker"]
#     target = "edge"                    # the declared target it is placed on
#
#     [processes.worker.constraints]
#     memory_mib = 2048                  # checked against the target at plan time
#     outbound_network = "forbidden"     # checked against the placement at plan time
#
# Both are checked before anything spawns, and a constraint the target cannot
# report is refused rather than assumed met: a `memory_mib` demand on a process
# that names no target, or whose target declares no `memory_mib`, is refused.
# The memory figure is a DECLARED capacity, the way `[[processes.<p>.devices]]`
# `memory_mib` is (docs/model-scheduling.md); nothing measures it at run time.
# `outbound_network = "forbidden"` is refused on a process the placement itself
# gives a network: the `net` capability (offered, or required by a component
# placed there), a sandbox granting `net = "all"`, a network `address` it serves
# at, or a key it consumes from a process served at an `address`.
# docs/capability-realm-placement.md lists every placement constraint word.

#: Every key `[processes.<p>.constraints]` knows; an unknown one is refused by
#: name, so a typo cannot silently drop a constraint.
CONSTRAINT_KEYS = ("memory_mib", "outbound_network")
#: Every key `[targets.<t>]` knows: the capacity a target declares.
TARGET_CAPACITY_KEYS = ("memory_mib",)
#: The words `outbound_network` accepts.
OUTBOUND_NETWORK_WORDS = ("forbidden", "allowed")
#: The capability name that bears the network (`[capabilities]`, item 119).
NETWORK_CAPABILITY = "net"


def _positive_mib(value) -> bool:
    """A MiB figure is a positive integer; a TOML boolean is not one."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _network_bearers(pname: str, pconf: dict, processes: dict, ir: dict,
                     required_caps: dict[str, set[str]]) -> list[str]:
    """Why the placement gives process `pname` a network, one reason each;
    empty when it gives it none."""
    reasons: list[str] = []
    if NETWORK_CAPABILITY in _offered_capabilities(pconf):
        reasons.append(f"it offers the `{NETWORK_CAPABILITY}` capability")
    placed = list(pconf.get("components") or [])
    needing = sorted(c for c in placed
                     if NETWORK_CAPABILITY in (required_caps.get(c) or set()))
    if needing:
        reasons.append(f"component(s) {', '.join(needing)} placed there require "
                       f"the `{NETWORK_CAPABILITY}` capability")
    sandbox = pconf.get("sandbox")
    if isinstance(sandbox, dict) and sandbox.get("net") == "all":
        reasons.append('its [sandbox] grants net = "all"')
    if pconf.get("address"):
        reasons.append("it serves a network seam at its `address`")
    components = {c["name"]: c for c in ir.get("components") or []}
    needed: set[str] = set()
    for cname in placed:
        needed.update((components.get(cname) or {}).get("requires") or {})
    for other in sorted(processes):
        oconf = processes[other] or {}
        if other == pname or not oconf.get("address"):
            continue
        served: set[str] = set()
        for cname in oconf.get("components") or []:
            served.update((components.get(cname) or {}).get("provides") or {})
        keys = sorted(needed & served)
        if keys:
            reasons.append(f"it consumes {', '.join(keys)} from process "
                           f"{other!r} over a network seam")
    return reasons


def placement_constraint_diagnostic(placement: dict, ir: dict) -> str | None:
    """The plan-time verdict on `[targets]` and `[processes.<p>.constraints]`:
    a diagnostic naming the first unsatisfied constraint, the process and the
    target, or `None`. A placement that declares neither is a no-op here."""
    processes = placement.get("processes")
    if not isinstance(processes, dict):
        return None
    targets = placement.get("targets")
    if targets is None:
        targets = {}
    if not isinstance(targets, dict):
        return "placement `[targets]` must be a table of named targets"
    for tname in sorted(targets):
        capacity = targets[tname]
        if not isinstance(capacity, dict):
            return f"[targets.{tname}] must be a table, got {capacity!r}"
        unknown = sorted(set(capacity) - set(TARGET_CAPACITY_KEYS))
        if unknown:
            return (f"[targets.{tname}] has unknown key(s) "
                    f"{', '.join(repr(k) for k in unknown)}; a target declares "
                    f"{', '.join(TARGET_CAPACITY_KEYS)}")
        if "memory_mib" in capacity and not _positive_mib(capacity["memory_mib"]):
            return (f"[targets.{tname}] `memory_mib` must be a positive integer, "
                    f"got {capacity['memory_mib']!r}")
    required_caps = _required_capabilities(placement)
    for pname in sorted(processes):
        pconf = processes[pname] or {}
        tname = pconf.get("target")
        if tname is not None and (not isinstance(tname, str) or tname not in targets):
            known = ", ".join(sorted(targets)) or "none"
            return (f"process {pname!r} names target {tname!r}, which no "
                    f"[targets] table declares (declared: {known})")
        raw = pconf.get("constraints")
        if raw is None:
            continue
        if not isinstance(raw, dict):
            return f"process {pname!r} `constraints` must be a table, got {raw!r}"
        unknown = sorted(set(raw) - set(CONSTRAINT_KEYS))
        if unknown:
            return (f"process {pname!r} [constraints]: unknown key(s) "
                    f"{', '.join(repr(k) for k in unknown)}; this build reads "
                    f"{', '.join(CONSTRAINT_KEYS)}. A misspelled constraint is "
                    f"refused rather than ignored")
        if "memory_mib" in raw:
            want = raw["memory_mib"]
            if not _positive_mib(want):
                return (f"process {pname!r} [constraints]: `memory_mib` must be "
                        f"a positive integer, got {want!r}")
            if tname is None:
                return (f"process {pname!r} constrains memory_mib = {want} but "
                        f"names no `target`, so no declared capacity can satisfy "
                        f"it; a constraint no target reports is refused rather "
                        f"than assumed met")
            have = targets[tname].get("memory_mib")
            if have is None:
                return (f"process {pname!r} constrains memory_mib = {want} but "
                        f"its target {tname!r} declares no memory_mib; a "
                        f"constraint the target cannot report is refused rather "
                        f"than assumed met (add memory_mib to [targets.{tname}])")
            if want > have:
                return (f"process {pname!r} constrains memory_mib = {want} but "
                        f"its target {tname!r} declares memory_mib = {have}; "
                        f"place it on a target that declares at least {want}")
        if "outbound_network" in raw:
            word = raw["outbound_network"]
            if not isinstance(word, str) or word not in OUTBOUND_NETWORK_WORDS:
                return (f"process {pname!r} [constraints]: `outbound_network` "
                        f"must be one of "
                        f"{', '.join(repr(w) for w in OUTBOUND_NETWORK_WORDS)}, "
                        f"got {word!r}")
            if word == "forbidden":
                reasons = _network_bearers(pname, pconf, processes, ir,
                                           required_caps)
                if reasons:
                    return (f"process {pname!r} constrains outbound_network = "
                            f"'forbidden' but this placement gives it a "
                            f"network: {'; '.join(reasons)}")
    return None


def _plan_time_residency(files, processes: dict,
                         providers_path: str | None, ir=None) -> tuple:
    """What each host that wrote `prefer resident` already holds, as
    `({host: {role: device}}, refusal)` (item 515, issue #1189, the second
    half of §11.6 item 1).

    The scheduler has ranked by residency since item 2118 and had no caller
    that gave it one; this is that caller. It is off unless `--providers`
    names the bindings AND an arm this placement schedules wrote the clause,
    because a host that ranks nothing must not be planned against a server it
    does not otherwise need - so a composition that does not use `prefer
    resident` makes no request and is scheduled exactly as it was.

    A server that cannot be asked is a refusal, not a default. A host whose
    arm opted in is planned against what it holds, and planning it against
    nothing would silently undo the preference the author wrote.

    The configuration is checked against the placement (`bind_for_run`, the
    check `_model_host_plan` makes) BEFORE any server is asked, so a binding
    the placement refuses (an `on_device` role bound to an off-device URL, a
    role the program does not declare, an unset credential) is refused
    without being sent a request or a credential. `ir` is the compiled
    program; it is compiled from `files` when not given.
    """
    if not providers_path:
        return {}, None
    from . import model_schedule  # noqa: PLC0415 - loaded only at plan time
    from . import providers as _p  # noqa: PLC0415
    if not model_schedule.residency_wanted(files, processes):
        return {}, None
    wanted = model_schedule.residency_candidates(files, processes)
    try:
        if ir is None:
            ir = compile_files(files)
        _p.bind_for_run(ir, files, providers_path)
        config = _p.load_config(providers_path)
        return _p.plan_time_residency(config, wanted), None
    except (_p.ProviderConfigError, _p.PlacementRefused, _p.ProviderError,
            RevlError) as exc:
        return {}, str(exc)
    except OSError as exc:
        return {}, f"cannot read provider configuration: {exc}"


def _model_schedules(files, processes: dict,
                     residency: dict | None = None) -> tuple[str | None, dict]:
    """Schedule the routed model actions onto each host's declared devices
    (item 515, `revl.model_schedule`). Prints the decision, one line per
    placement, and returns `(refusal, {host: spec entry})`. The entry is what
    the host's child is handed under `model_schedule.SPEC_KEY`; a host with
    no routed model action has none, so its spec is unchanged.

    `residency` is `{host: {role: device}}` for what each host already holds
    at plan time, as `model_schedule.resident_roles()` reads it off a live
    provision and `revl.providers.plan_time_residency()` asks a server for. It
    reaches the decision only through an arm that wrote `prefer resident`, so
    passing it cannot reorder an arm that did not opt in, and passing none is
    the written order every caller had before. `run_placement` is the caller
    that passes it, from `_plan_time_residency()` above; `model_binding_view`
    and `_successor_model_schedule` pass none, so what they compute is
    unchanged."""
    from . import model_schedule  # noqa: PLC0415 - loaded only at plan time
    try:
        schedules = model_schedule.placement_schedules(files, processes,
                                                       residency)
    except model_schedule.ScheduleRefusal as exc:
        return str(exc), {}
    for host in schedules:
        backend = _canonical_backend(processes[host.host].get("backend", "py"))
        if backend not in model_schedule.READING_TIERS:
            return (f"host `{host.host}` routes model action(s) and is placed on "
                    f"the {backend} tier, whose process runner does not read a "
                    f"model schedule; a schedule its child never reads is a "
                    f"decision nothing enforces, so the placement is refused. "
                    f"Place the component on a "
                    f"{' or '.join(model_schedule.READING_TIERS)} process "
                    f"(item 515, docs/model-scheduling.md)"), {}
    for host in schedules:
        for line in host.lines():
            print(f"  {line}", flush=True)
    for line in model_schedule.binding_lines(
            model_schedule.binding_manifest(schedules)):
        print(f"  {line}", flush=True)
    return None, {host.host: model_schedule.handoff(host) for host in schedules}


def _model_host_plan(ir, files, providers_path: str, processes: dict,
                     requires: dict, model_handoffs: dict) -> tuple:
    """Check `--providers` against a placement (item 515 S2). Returns
    `(refusal, {model key: service}, {process: managed roles it loads})`.

    Refused here, before anything spawns: a configuration the program's
    placement forbids (the same check `revl run --providers` makes); a model
    key required on a tier with no model host; a process that would load a
    managed role with no model schedule to say where; and a scheduled device
    the role's binding names no load options for.
    """
    from . import providers as _p  # noqa: PLC0415 - loaded only when asked
    try:
        hosts = _p.bind_for_run(ir, files, providers_path)
        config = _p.load_config(providers_path)
    except (_p.ProviderConfigError, _p.PlacementRefused, _p.ProviderError,
            RevlError) as exc:
        return str(exc), {}, {}
    except OSError as exc:
        return f"cannot read provider configuration: {exc}", {}, {}
    served = _p.model_keys(ir)
    loads: dict[str, list[str]] = {}
    for pname, pconf in processes.items():
        keys = sorted(k for k in requires[pname] if k in served)
        if not keys:
            continue
        backend = _canonical_backend(pconf.get("backend", "py"))
        if backend != "py":
            return (f"process `{pname}` requires model key(s) "
                    f"{', '.join(keys)} and is on the {backend} tier; "
                    f"--providers binds model hosts on the py tier only"), {}, {}
        managed = sorted({role for key in keys for role in hosts[key]._revl_roles()
                          if role and config.binding(role).managed})
        entry = model_handoffs.get(pname)
        if managed and entry is None:
            return (f"process `{pname}` would load model role(s) "
                    f"{', '.join(managed)}, which revl loads itself, but no "
                    f"model action is scheduled on it, so nothing says which "
                    f"device to load them on. Route the action with `route "
                    f"model` and declare the host's devices "
                    f"(docs/model-scheduling.md)"), {}, {}
        resident = (entry or {}).get("schedule", {}).get("resident") or {}
        for role in managed:
            device = resident.get(role)
            if device is None:
                continue
            binding = config.binding(role)
            if binding.device_options(device) is None:
                return (f"host `{pname}`: the model schedule places role "
                        f"`{role}` on device `{device}`, and its "
                        f"{binding.provider} binding in {config.source} names "
                        f"no load options for `{device}` (it names "
                        f"{', '.join(binding.device_names())}). The member is "
                        f"loaded only where the schedule placed it; add "
                        f"`devices.{device}` to the binding"), {}, {}
        if managed:
            loads[pname] = managed
    return None, served, loads


def model_binding_view(files, placement: dict) -> tuple[list[str], str | None]:
    """`revl audit --placement`: each model role's binding per host and the
    bindings digest (item 515 S5), computed by the same scheduler the
    conductor runs. `(lines, None)`, or `([], diagnostic)` when the placement
    cannot be scheduled. Empty lines for a composition with no routed model
    action, so its audit output is unchanged."""
    from . import model_schedule  # noqa: PLC0415
    try:
        names = _component_names(files)
    except RevlError as exc:
        # A composition DOCUMENT argument (item 439) is not a module and is
        # not read here; say so rather than failing an audit that worked.
        return [f"model bindings (item 515): not computed, the arguments do "
                f"not parse as modules ({exc})"], None
    expanded, err = expand_tiers(placement, names)
    if err:
        return [], err
    try:
        schedules = model_schedule.placement_schedules(
            files, expanded.get("processes") or {})
    except model_schedule.ScheduleRefusal as exc:
        return [], str(exc)
    manifest = model_schedule.binding_manifest(schedules)
    if manifest is None:
        return [], None
    return (["model bindings (item 515): each role's device per host, as "
             "declared and scheduled; not evidence of what a provider loaded"]
            + ["  " + line for line in model_schedule.binding_lines(manifest)],
            None)


def _component_names(files) -> list[str]:
    from . import model_schedule  # noqa: PLC0415
    program = model_schedule.composition_program(files)
    return [c.name for c in program.components]


def _successor_model_schedule(files, old_spec: dict, succ: str, component: str,
                             to_backend: str) -> tuple[dict | None, str | None]:
    """The model schedule a swap successor is handed (item 515), as
    `(spec entry or None, refusal or None)`. Scheduled against the devices the
    predecessor's host declared; None when the component routes no model
    action."""
    from . import model_schedule  # noqa: PLC0415
    devices = (old_spec.get("modelSchedule") or {}).get("devices")
    try:
        decided = model_schedule.placement_schedules(
            files, {succ: {"components": [component], "devices": devices}})
    except model_schedule.ScheduleRefusal as exc:
        return None, str(exc)
    if not decided:
        return None, None
    if _canonical_backend(to_backend) not in model_schedule.READING_TIERS:
        return None, (f"component {component!r} routes model action(s) and "
                      f"the {to_backend} tier's runner does not read a model "
                      f"schedule (item 515)")
    return model_schedule.handoff(decided[0]), None


def _successor_providers(old_spec: dict, managed: list, component: str,
                         to_backend: str) -> tuple[str | None, str | None]:
    """The `providers` entry a swap successor is handed (item 515 S2), as
    `(configuration path or None, refusal or None)`.

    The boot path serves a model key in the process that requires it and gives
    that process no proxy for it, so a successor without this entry would have
    nothing bound to the key. It is carried as-is, with two refusals. A
    successor off the py tier cannot bind a model host (the boot path refuses
    the same placement). A managed role cannot cross a swap, because provisions
    are per process: the successor would load the member, and the
    predecessor's teardown would then unload it from under the successor."""
    path = old_spec.get("providers")
    if path is None:
        return None, None
    backend = _canonical_backend(to_backend)
    if backend != "py":
        return None, (f"component {component!r} requires model key(s) served "
                      f"in-process by --providers, and the {to_backend} tier "
                      f"binds no model host; --providers binds them on the py "
                      f"tier only")
    if managed:
        return None, (f"component {component!r} loads model role(s) "
                      f"{', '.join(managed)}, which revl loads itself; a "
                      f"provision belongs to one process, so the "
                      f"predecessor's teardown would unload the member the "
                      f"successor loaded. Restart the placement to move it")
    return path, None


# --------------------------------------------------------------------------
# named-instance placement (roadmap item 10 — the placement horizon)
# --------------------------------------------------------------------------
#
# `[processes.<p>] instances = ["Spawner/name", ...]` is the placement-file
# spelling of item 10's named horizon: a placement keys on an instance ADDRESS
# (`Spawner/name` — the `as "<name>"` a `spawn` declares, unique within its
# spawner) rather than only on a template component. This slice is the STATIC
# surface: parse the `instances` lists, validate each address against the
# manifest's `named_instances` index (surfaced by slice 2), and refuse a
# malformed / unknown / double-placed address at plan time — a typo is one
# diagnostic before anything spawns, not a silent runtime no-op.
#
# It makes no location claim the runtime honours YET: landing an instance in
# the named process rather than its spawner's is the cross-tier runtime port
# that CONSUMES this index (reference tier first, then the other five), under
# the standing constraint that no tier's spawn lowering bakes "same process"
# into its shape. The placement is RECORDED + gated here and the honour is
# deferred, exactly the item-411 Slice-1 discipline. A placement with no
# `instances` key validates trivially and is byte-identical to today
# (docs/design-v2-instances.md).


def _named_instance_addresses(ir: dict) -> dict[str, dict]:
    """`{"Spawner/name": record}` for every named instance the manifest
    enumerates (slice 2's `manifest["named_instances"]`). The address is
    `spawner/name`: the (spawner, name) pair the manifest keys on — unique
    within a spawner, may recur across spawners — spelled with a `/` so a
    placement file can name one instance. A composition with no `as "<name>"`
    spawn has no `named_instances` key and yields an empty map."""
    out: dict[str, dict] = {}
    for rec in (ir.get("manifest") or {}).get("named_instances") or []:
        out[f"{rec['spawner']}/{rec['name']}"] = rec
    return out


def named_instance_placement_diagnostic(processes: dict, ir: dict) -> str | None:
    """Validate `[processes.<p>] instances = ["Spawner/name", ...]` against the
    named instances the composition declares; return a diagnostic for the first
    violation, or None. Three pure reads off the toml + the manifest index,
    made once before anything spawns:

    * **malformed address** — an entry that is not a `Spawner/name` string.
    * **unknown address** — an address no `spawn … as "<name>"` in the
      composition declares (a typo caught here, not a silent runtime no-op).
    * **double placement** — one instance address named by two processes; an
      address is a single instance and lands in one place.

    A placement with no `instances` key returns None (a no-op). The instance is
    NOT required to co-locate with its spawner — placing it elsewhere is the
    whole point of the horizon; only the runtime honour of that placement is
    deferred (docs/design-v2-instances.md)."""
    known = _named_instance_addresses(ir)
    placed: dict[str, str] = {}
    for pname, pconf in processes.items():
        for raw in (pconf.get("instances") or []):
            addr = str(raw)
            if "/" not in addr or addr.startswith("/") or addr.endswith("/"):
                return (
                    f"process {pname!r} names instance {addr!r}, which is not a "
                    f"`Spawner/name` address — a placed instance is spelled "
                    f'"<SpawnerComponent>/<name>" (the `as "<name>"` address the '
                    f"spawn declares)")
            if addr not in known:
                have = ", ".join(repr(a) for a in sorted(known)) or "no named instances"
                return (
                    f"process {pname!r} names instance {addr!r}, which the "
                    f'composition does not declare — a placed instance must be a '
                    f'`spawn … as "<name>"` the composition spawns (known: {have})')
            if addr in placed:
                return (
                    f"instance {addr!r} is placed in both {placed[addr]!r} and "
                    f"{pname!r} — a named instance is a single instance and lands "
                    f"in one process")
            placed[addr] = pname
    return None


def placed_named_instances(processes: dict) -> dict[str, str]:
    """`{address: process}` for every instance a placement assigns — the
    substrate the boot summary reports and the deferred runtime port consumes.
    Assumes `named_instance_placement_diagnostic` has already validated the
    addresses (so no double placement)."""
    return {
        str(addr): pname
        for pname, pconf in processes.items()
        for addr in (pconf.get("instances") or [])
    }


def colocation_advice(processes: dict, placed: dict, ir: dict) -> list[str]:
    """Realm co-location opportunities: any named realm whose components are
    split across more than one host carries at least one same-realm seam that
    pinning the realm to a single host would remove (item 56's realm dimension).

    Advisory only — returns human-readable lines and changes no placement. The
    conductor prints them only when the placement sets `report_colocation =
    true`, so default runs are byte-identical. Conservative by construction: it
    never moves a component, it only names where a realm-affinity co-location
    could drop a seam."""
    entries = {e["name"]: e for e in (ir.get("manifest") or {}).get("components") or []}
    realm_hosts: dict[str, set[str]] = {}
    for cname, host in placed.items():
        for realm in _component_realms(entries.get(cname) or {}):
            realm_hosts.setdefault(realm, set()).add(host)
    lines: list[str] = []
    for realm in sorted(realm_hosts):
        hosts = realm_hosts[realm]
        if len(hosts) > 1:
            lines.append(
                f"realm {realm!r} spans hosts {', '.join(sorted(hosts))}; co-locating "
                "its components on one host removes a same-realm seam")
    return lines


# --------------------------------------------------------------------------
# preflight: fail with a diagnostic instead of spawning children that die
# --------------------------------------------------------------------------


def _cordis_py_installed() -> bool:
    """Is cordis-py importable by the interpreter that will run py processes?

    Named (rather than inlined) so a test can force the missing case: py
    children are spawned as ``sys.executable -m revl._process_runner``, so the
    conductor's own import environment is exactly the children's."""
    try:
        return importlib.util.find_spec("cordis") is not None
    except (ImportError, ValueError):  # pragma: no cover — a broken install
        return False


def _rerun_hint(files, placement_path: str, once: bool) -> str:
    """The same command, under the backend venv — copy-pasteable verbatim.

    The first form (`revl run …`) is the documented happy path: the
    `backends/python/setup.sh` install puts the `revl` console script on
    PATH for the venv, and the script entry point is window-free (issue
    #317 / #336). The second is the absolute-interpreter fallback for
    callers that always run a venv's `python` by its full path; it still
    works because `drop_cwd_entry` scrubs the `-m`-injected working
    directory at entry. Both lines are copy-pasteable as-is.
    """
    venv = venv_python(_BACKENDS_DIR / "python" / ".venv")
    parts = ["revl", "run", *[str(f) for f in files],
             "--placement", placement_path]
    if once:
        parts.append("--once")
    head = " ".join(parts)
    parts_venv = [str(venv), "-m", "revl", "run", *[str(f) for f in files],
                  "--placement", placement_path]
    if once:
        parts_venv.append("--once")
    return f"{head}   # or, with the venv's interpreter explicitly:  {' '.join(parts_venv)}"


def _preflight(backends_used: set[str], files, placement_path: str, once: bool) -> str | None:
    """The runtime check `revl run` does, done once before anything is spawned.

    Without it a missing runtime surfaces as one raw traceback per child
    process (`ModuleNotFoundError` from the runner), which says nothing about
    how to fix it. Returns an error message, or None when every backend the
    placement asks for can actually start."""
    if "py" in backends_used and not _cordis_py_installed():
        backend_dir = _BACKENDS_DIR / "python"
        return ("the cordis-py runtime is not installed ('cordis' missing).\n"
                f"       py-placed processes are spawned as {sys.executable},\n"
                "       which has no cordis — each would die with ModuleNotFoundError.\n"
                f"       set it up:  sh {backend_dir / 'setup.sh'}\n"
                f"       then run it under that interpreter:  {_rerun_hint(files, placement_path, once)}")
    if "node" in backends_used:
        if shutil.which("node") is None:
            return ("node is not on PATH, but this placement puts a process on the node backend.\n"
                    "       install Node (>= 22, for --experimental-strip-types), then re-run.")
        if not (_TS_DIR / "node_modules" / "cordis").is_dir():
            return ("the cordis-ts runtime is not installed (backends/typescript/node_modules/cordis missing).\n"
                    f"       set it up:  (cd {_TS_DIR} && npm install)")
    if "java" in backends_used and shutil.which("java") is None and _find_jdk21() is None:
        return ("java is not on PATH, but this placement puts a process on the java backend.\n"
                "       install a JDK (21 for the reactive cordis4j runtime, 17 for the stub),\n"
                "       or point JAVA21_HOME at one.")
    if "rust" in backends_used and shutil.which("cargo") is None:
        return ("cargo is not on PATH, but this placement puts a process on the rust backend.\n"
                "       install a Rust toolchain (https://rustup.rs), then re-run.")
    if "go" in backends_used and shutil.which("go") is None:
        return ("go is not on PATH, but this placement puts a process on the go backend.\n"
                "       install a Go toolchain (>= 1.25, https://go.dev/dl), then re-run.")
    return None


# --------------------------------------------------------------------------
# per-backend build steps (done once, before spawning)
# --------------------------------------------------------------------------


def _names_in(node, acc: set, bound: frozenset = frozenset()) -> set:
    """Every extern/fn/reference name reachable in an IR subtree — enough to
    tell whether a component's body reaches a given extern (an extern or
    top-level-fn call is a `{"kind": "fn", "name": "<extern>"}` node; a bare
    reference an `{"kind": "name", "id": ...}` or `{"kind": "var", "name":
    ...}`).

    Kind-aware over parameter binders (item 363 hardening F6): a method or
    lambda PARAMETER shadows any same-named extern within its body, so a bare
    reference whose name is a bound parameter does NOT count as reaching that
    extern. Otherwise a component whose method merely has a parameter spelled
    like a `@py`-only extern would be dragged into a native slice and refused
    blaming the innocent component. This is sound because the lowerer has
    already resolved scope: a `{"kind": "fn", ...}` extern call never names a
    shadowed local (a call to a param lowers to a `call` over a `name`/`var`),
    so extern/fn calls are always counted; only bare `name`/`var` references are
    filtered by the parameter set. Non-parameter binders (let/for/match) are
    left over-inclusive — the safe direction, never dropping a reached extern."""
    if isinstance(node, dict):
        kind = node.get("kind")
        # a method/lambda introduces its parameters as binders for its body
        params = node.get("params")
        inner = (bound | {p for p in params if isinstance(p, str)}
                 if isinstance(params, list) else bound)
        if kind in ("name", "var"):
            ref = node.get("id") if kind == "name" else node.get("name")
            if isinstance(ref, str) and ref not in bound:
                acc.add(ref)
        else:
            for field in ("name", "id"):
                value = node.get(field)
                if isinstance(value, str) and value not in bound:
                    acc.add(value)
        for value in node.values():
            _names_in(value, acc, inner)
    elif isinstance(node, list):
        for value in node:
            _names_in(value, acc, bound)
    return acc


def ts_safe_ir(ir: dict) -> dict:
    """The slice of a composition the TypeScript tier can emit (roadmap item
    144, Path A).

    A cross-tier placement compiles ONE composition and hands the *same* IR to
    every process's emitter; but a provider that lives on the py tier — the
    `Gate` compiler service is the motivating case — reaches host code through a
    `@py`-only extern (`compile_files`, which has no TypeScript spelling), and
    the ts emitter rightly refuses an extern with no `@ts` body
    (backends/typescript/emit.py::_emit_ts_externs). The consumer never needs
    that body: it reaches the provider through a **bridge proxy** (spec
    `proxies`, installed by backends/typescript/placement_runner.ts), which
    speaks the service interface over the seam. So the node module needs the
    *interface*, not the remote `@py` implementation.

    This drops exactly the un-emittable part: every extern the ts emitter
    refuses (`_ts_unemittable_externs` — no `@ts` body AND no `@ts ref`), and
    every component (or top-level fn) whose body reaches one. Services, types
    and ts-safe components are kept verbatim — a composition with no such
    extern is returned byte-identical, so existing node placements are
    unaffected. The dropped provider still runs, on its own (py) process; the
    node process consumes it as a proxy.

    The `@ts ref` half of that predicate is item 225. Classifying by `bodies`
    alone counted a `= @ts ref` extern — empty `bodies`, populated `refs` — as
    un-emittable, when it is precisely an extern the ts tier CAN spell: the
    emitter turns it into a lazy import thunk (backends/typescript/emit.py,
    item 396 option B). So this deleted, and `tier_capability_gate` refused,
    every component reaching one, which is why no node placement ever carried a
    `spec.refs` entry and the runner's deploy-contract hash check had nothing
    to verify.
    """
    externs = ir.get("externs") or []
    unemittable = _ts_unemittable_externs(ir)
    if not unemittable:
        return ir

    def reaches_unemittable(carrier) -> bool:
        return bool(_names_in(carrier, set()) & unemittable)

    out = dict(ir)
    out["externs"] = [e for e in externs if e.get("name") not in unemittable]
    out["components"] = [c for c in ir.get("components") or []
                         if not reaches_unemittable(c)]
    out["functions"] = [f for f in ir.get("functions") or []
                        if not reaches_unemittable(f)]
    return out


def placement_slice(ir: dict, kept) -> dict:
    """The slice of a linked composition a process hosts (roadmap item 363,
    the general form of `ts_safe_ir`). Keep the `kept` components, every
    service and type declaration, and every top-level fn and extern REACHED
    from a kept component (transitively through kept fns); drop the rest.

    Two load-bearing properties, each an exit test:

    * **Additive.** A process that hosts every component gets the full IR back
      byte-identical (the guard below), so a single-process placement — and
      every all-same-tier placement — builds exactly today's artifact.
    * **Unblocking.** A `@py`-only extern reached only by py-placed components
      never reaches the rust/go emitter, so a composition whose control plane
      touches a `@py` extern can still place its hot worker on rust. This is
      `ts_safe_ir`'s job done once, uniformly, by placement declaration instead
      of per-tier body inference; `ts_safe_ir` stays as a second ts-specific
      filter applied after this slice.

    Reachability reuses the deliberately over-inclusive `_names_in` name walk
    (it never drops an extern a kept component still reaches). A shared pure fn
    reached from both sides of a seam is kept in BOTH slices — correct (pure
    code has no home process), and exactly where the item-385 cross-tier
    byte-equality discipline bites.
    """
    all_names = {c.get("name") for c in ir.get("components") or []}
    kept = {k for k in kept if k in all_names}
    if kept >= all_names:
        return ir  # hosts everything -> the whole document, byte-identical
    components = [c for c in ir.get("components") or [] if c.get("name") in kept]
    kept_functions, kept_externs = reached_declarations(ir, components)
    out = dict(ir)
    out["components"] = components
    out["functions"] = kept_functions
    out["externs"] = kept_externs
    return out


def reached_declarations(ir: dict, components) -> tuple[list, list]:
    """The top-level fns and externs the given `components` REACH, as
    `(functions, externs)` in the document's own order.

    This is the one definition of "reached" for a placement slice and for
    anything else that must ask the same question of a composition (the
    behavior-block digest, `revl.behavior_blocks`): the over-inclusive
    `_names_in` name walk, taken to a fixpoint through the fns it reaches, so a
    shared helper chain is followed and an extern a component still reaches is
    never dropped. `components` is a subset of `ir["components"]`; the whole
    document is not required, so a one-component file asks the same question as a
    multi-component one and gets only what that component reaches.
    """
    functions = ir.get("functions") or []
    externs = ir.get("externs") or []
    reachable: set = set()
    for comp in components:
        _names_in(comp, reachable)
    # fixpoint: a kept fn may reach further fns/externs (a shared helper chain)
    changed = True
    while changed:
        changed = False
        for fn in functions:
            if fn.get("name") in reachable:
                before = len(reachable)
                _names_in(fn, reachable)
                changed = changed or len(reachable) != before
    return ([f for f in functions if f.get("name") in reachable],
            [e for e in externs if e.get("name") in reachable])


def seam_typing(ir: dict, key_services: dict) -> dict:
    """The declared types a node process needs to decode a seam value (issue
    #1566): for each key it serves or proxies, each method's parameter types
    and return type, plus the document's type table for the nested fields.

    The wire carries an `Int` as a JSON number (docs/interop-bridge.md,
    "Canonical value encoding"), which JSON.parse turns into a JS `number`,
    while the ts tier's `Int` is a `bigint`. Nothing on the wire says which
    numbers are `Int`s, so the node runner converts by the declared types it
    is handed here (`bridge.ts` `decodeAs`). Only node specs carry this, so
    every other tier's spec is unchanged."""
    services = ir.get("services") or {}
    signatures: dict = {}
    for key, service in sorted(key_services.items()):
        table = {}
        for method, spec in ((services.get(service) or {}).get("methods") or {}).items():
            spec = spec or {}
            table[method] = {
                "names": [(p or {}).get("name") for p in spec.get("params") or []],
                "params": [(p or {}).get("type") for p in spec.get("params") or []],
                "returns": spec.get("returns"),
            }
        signatures[key] = table
    return {"signatures": signatures, "types": ir.get("types") or {}}


class IntConfigRefusal(RuntimeError):
    """A config value the node runner cannot carry exactly (issue #4017)."""


def _int_paths(value, type_name, types: dict, path: list, out: list,
               where: str) -> None:
    """Append `[path, "digits"]` for every `Int` inside `value`, walked by its
    declared type (`List`, `Opt`, `Map`, a record). A variant that can hold an
    `Int` is refused, naming the field: its payload is not walked here."""
    from .typecheck import parse_type
    head, args = parse_type(type_name)
    if value is None:
        return
    if head == "Int":
        if isinstance(value, int) and not isinstance(value, bool):
            out.append([list(path), str(value)])
        return
    if head in ("List", "Set") and len(args) == 1 and isinstance(value, list):
        for index, item in enumerate(value):
            _int_paths(item, args[0], types, path + [index], out, where)
        return
    if head == "Opt" and len(args) == 1:
        _int_paths(value, args[0], types, path, out, where)
        return
    if head == "Map" and len(args) == 2 and isinstance(value, dict):
        for key, item in value.items():
            _int_paths(item, args[1], types, path + [key], out, where)
        return
    spec = types.get(head) if isinstance(head, str) else None
    if isinstance(spec, dict) and spec.get("kind") == "record" and isinstance(value, dict):
        for fname, ftype in (spec.get("fields") or {}).items():
            if fname in value:
                _int_paths(value[fname], ftype, types, path + [fname], out, where)
        return
    if isinstance(spec, dict) and spec.get("kind") == "variant" and \
            _holds_int(type_name, types, set()):
        raise IntConfigRefusal(
            f"{where} is declared {type_name}, a variant that can hold an Int, "
            "and the ts tier cannot carry an Int inside a variant config value "
            "exactly; declare the field without the variant or run it on py")


def _holds_int(type_name, types: dict, seen: set) -> bool:
    from .typecheck import parse_type
    head, args = parse_type(type_name)
    if head == "Int":
        return True
    if any(_holds_int(a, types, seen) for a in args):
        return True
    spec = types.get(head) if isinstance(head, str) else None
    if not isinstance(spec, dict) or head in seen:
        return False
    seen.add(head)
    if spec.get("kind") == "record":
        return any(_holds_int(t, types, seen)
                   for t in (spec.get("fields") or {}).values())
    return any(_holds_int(t, types, seen)
               for case in spec.get("cases") or []
               for t in _case_types(case))


def _case_types(case) -> list:
    payload = (case or {}).get("payload")
    if isinstance(payload, str):
        return [payload]
    if isinstance(payload, dict):
        return list(payload.values())
    if isinstance(payload, list):
        return [p.get("type") if isinstance(p, dict) else p for p in payload]
    return []


def int_config_text(ir: dict, config: dict) -> dict:
    """Where each component's config holds an `Int`, with its decimal text,
    for a node process (issue #4017): `{component: [[path, "digits"], ...]}`,
    `path` being the field name then the list indices and map/record keys
    down to the value.

    The spec's `config` reaches node through JSON.parse, which turns an `Int`
    into a JS `number`: past 2^53 it is rounded (`1e+26`), and below it is
    still a `number` where the ts tier's `Int` is a `bigint`. The runner sets
    each listed path to `BigInt(text)`, so every `Int` arrives exact by the
    field's declared type, whichever door filled it (`--env`, a composition
    row, the host table), at any depth of a `List`, `Opt`, `Map` or record.
    `config` itself is unchanged, so every other tier's spec is too. Raises
    `IntConfigRefusal`, naming the field, for a variant that can hold an
    `Int`, rather than boot it with a different value than py."""
    types = ir.get("types") or {}
    out: dict = {}
    for comp in ir.get("components") or []:
        values = config.get(comp.get("name")) or {}
        paths: list = []
        for field in comp.get("config") or []:
            fname = field.get("name")
            if fname in values:
                _int_paths(values[fname], field.get("type"), types, [fname],
                           paths, f'config field "{fname}" of {comp["name"]}')
        if paths:
            out[comp["name"]] = paths
    return out


def host_ref_pins(ir: dict, own, files) -> dict:
    """The three host-module pin keys a placement spec carries for a process
    hosting the components `own` (item 396 option B / 410).

    * `refRoot` — the user root compile tree a non-stdlib `@ts ref` resolves
      and hash-checks against;
    * `stdlibRefRoot` — the install tree a stdlib-origin ref resolves against
      (the runner self-derives this one, but the spec states it);
    * `refs` — the per-ref hash-check list the node runner walks BEFORE it
      imports the emitted module, so a host module that changed since compile
      refuses the boot instead of running host code.

    Built for the components the process actually hosts, not for the whole
    composition: a process must not hash-check the refs of an extern its slice
    never reaches (F4).  Harmless for non-node backends, which ignore the keys.

    ONE function, called by the boot path AND by `do_swap`'s successor. A swap
    re-hosts a component in a NEW process, and a spec key that carries a
    security property must survive that or the guarantee only reads "held until
    the first swap". The pins are read off the SAME running `ir` the tier
    artifact is emitted from (`ensure_backend` slices this very document), so
    they always describe the bytes the process is about to load — never a
    re-hash of whatever is on disk at swap time, which would bless a host
    module that changed since the composition was compiled.
    """
    own_externs = {e.get("name")
                   for e in placement_slice(ir, set(own)).get("externs") or []}
    return {
        "refRoot": (os.path.dirname(os.path.abspath(str(files[0])))
                    if files else ""),
        "stdlibRefRoot": str(stdlib_root().parent),
        "refs": [
            {"extern": e.get("name"), "path": r["path"],
             "sha256": r["sha256"],
             **({"root": r["root"]} if r.get("root") else {})}
            for e in ir.get("externs") or []
            if e.get("name") in own_externs
            for r in [(e.get("refs") or {}).get("ts")] if r is not None
        ],
    }


# per-backend emitter modules, imported lazily for the plan-time capability
# dry-run. Every emitter is pure-python codegen (stdlib only), so the gate
# needs no tier toolchain — a fn-typed component placed on java is refused at
# plan time with the emitter's own tier-limit message, never a javac stderr.
_EMIT_GATE_PATHS = {
    "py": _BACKENDS_DIR / "python" / "emit.py",
    "node": _TS_DIR / "emit.py",
    "rust": _BACKENDS_DIR / "rust" / "emit.py",
    "go": _GO_DIR / "emit.py",
    "java": _JAVA_DIR / "emit.py",
}


class PlanRefusal(RuntimeError):
    """A tier REFUSED a slice at plan time: an answer, carrying the refusing
    tier's own sentence.

    A `RuntimeError` subclass because that is what every caller of this module's
    build path already catches, and because the gate's own node-arm refusal
    (`_dryrun_emit`) has always been spelled as one. Its job is to be a type the
    gate can name in an `except` clause, so that an emitter FAULT is no longer
    indistinguishable from a tier limit (issue #1406): the gate used to catch
    `Exception`, so `'NoneType' object has no attribute 'get'` out of a buggy
    emitter was reported to the author as "component 'X' cannot be placed on the
    `rust` tier", sending them to rewrite a program that was never the problem.
    """


def _emit_gate_module(backend: str):
    """The tier's emitter for the dry-run: the one module every loader in the
    process shares (`backend_emit_module`), so its `EmitError` is the class the
    tier's other callers catch (issue #2204)."""
    path = _EMIT_GATE_PATHS[backend]
    return backend_emit_module(path.parent.name, root=path.parent.parent)


def _ts_unemittable_externs(ir: dict) -> set[str]:
    """Externs the ts emitter cannot spell — the ones `ts_safe_ir` deletes (and
    every component reaching one with them).

    THE predicate, in one place, mirroring the emitter's own two-arm decision in
    `backends/typescript/emit.py::_emit_ts_externs`:

      * `"ts" in refs and "ts" not in bodies` -> a lazy import thunk (item 396
        option B). EMITTABLE.
      * `"ts" in bodies`                      -> the verbatim body. EMITTABLE.
      * neither                               -> `EmitError`. Un-emittable.

    Item 225: this used to test `bodies` alone, so a `= @ts ref` extern (empty
    `bodies`, populated `refs`) fell in the un-emittable arm and every component
    reaching one was refused the node tier at plan time — the reason the item
    396(B) / 410 host-module pin check in `placement_runner.ts` had never once
    run with a pin to verify. Keep this function the single definition: a second
    copy of the test is exactly how the two drifted from the emitter.
    """
    return {e.get("name") for e in ir.get("externs") or []
            if "ts" not in (e.get("bodies") or {})
            and "ts" not in (e.get("refs") or {}) and e.get("name")}


def _dryrun_emit(backend: str, sliced: dict) -> None:
    """Run `backend`'s emitter over `sliced` via the SAME entry point the real
    build uses for that tier, and let its tier-limit `EmitError` propagate. The
    emitters ARE the capability oracle (docs/conformance.md): each tier limit
    lives as a named refusal at emit time, so dry-running the emit keeps the
    gate exactly as strong as the real refusal set with no second list to drift
    (the design's recommended shape).

    Two per-tier alignments the initial cut got wrong:

    * **go** — the build runs `emit_placement` (item 363's `_emit_v3_placement`
      + interop bridge), but the gate ran `emit`, which for an ir_version-3 doc
      with any top-level fn/type/extern routes to `_emit_v3_go` and DROPS the
      components. Every tier limit in the component/bridge codegen path escaped
      the gate and surfaced as a raw "go emit failed" RuntimeError AFTER the
      gate said yes — the exact failure stage-3 exists to eliminate (F2). rust,
      node and java already agree with their builds via `emit`.
    * **node** — the build (and this dry-run) narrows through `ts_safe_ir`,
      which DELETES any component reaching a ts-unemittable extern rather than
      refusing it, so a node-placed dirty component would be silently omitted
      from the artifact while the spec still lists it (a boot crash, F3). Diff
      the placed component set against `ts_safe_ir`'s output and REFUSE at plan
      time, naming the component + the extern it reaches. An extern with a
      `@ts ref` is NOT such an extern (item 225): it emits as a lazy import
      thunk, so a component reaching one is admitted here and the node runner
      hash-checks the ref against its compile-time pin before importing it."""
    module = _emit_gate_module(backend)
    if backend == "node":
        placed_comps = {c.get("name") for c in sliced.get("components") or []}
        safe = ts_safe_ir(sliced)
        kept_comps = {c.get("name") for c in safe.get("components") or []}
        dropped = placed_comps - kept_comps
        if dropped:
            unemittable = _ts_unemittable_externs(sliced)
            by_name = {c.get("name"): c for c in sliced.get("components") or []}
            details = []
            for cname in sorted(n for n in dropped if n is not None):
                reached = sorted(_names_in(by_name.get(cname) or {}, set())
                                 & unemittable)
                reach_str = ", ".join(reached) or "a py-only extern"
                details.append(f"{cname} (reaches {reach_str})")
            raise PlanRefusal(
                "a node-placed component reaches a `@py`-only extern (no `@ts` "
                "body and no `@ts ref`), which the ts tier cannot emit: "
                + "; ".join(details)
                + " — a py-only provider must stay on the py tier and be reached "
                "across the seam as a bridge proxy (place it on `py`, give the "
                "extern a `@ts` body, or point it at a host module with "
                "`= @ts ref sym from \"...\"`)")
    # A tier limit is an ANSWER and becomes a `PlanRefusal`; anything else the
    # emitter raises is a FAULT and propagates with its traceback intact (issue
    # #1406). `refusals(module)` is THIS module object's own `EmitError` -- the
    # class is defined inside each dynamically loaded `emit.py`, so there is
    # none to name here and two loads of the same file give two unrelated
    # classes.
    try:
        if backend == "node":
            module.emit(safe)
        elif backend == "go":
            module.emit_placement(sliced, "emitted")
        else:  # py, rust, java
            module.emit(sliced)
    except refusals(module) as refusal:
        raise PlanRefusal(str(refusal)) from refusal


def tier_capability_gate(ir: dict, placed: dict, backends: dict) -> str | None:
    """Refuse, at plan time, a component placed on a tier that cannot emit it,
    naming the component, the tier, and the tier's own reason — never a raw
    toolchain error (roadmap item 363, stage 3).

    Mechanism: dry-run each tier's placement slice through its emitter before
    anything spawns. On a refusal, attribution re-emits single-component
    sub-slices to name the culprit (bounded work, only on the failure path).
    `py` is skipped — it is the reference tier and refuses no construct that
    compiled — so a placement using only `py` processes runs no gate and is
    byte-identical.
    """
    # components hosted on each compiled tier, in load order for a stable slice
    by_backend: dict[str, list[str]] = {}
    order = [c.get("name") for c in ir.get("components") or []]
    for cname in order:
        backend = backends.get(placed.get(cname))
        if backend and backend != "py":
            by_backend.setdefault(backend, []).append(cname)
    for backend, comps in by_backend.items():
        # `PlanRefusal` and nothing wider (issue #1406). `_dryrun_emit` raises it
        # for a tier limit and lets an emitter FAULT through untouched, so a bug
        # inside an emitter is no longer rendered as this program's fault: it
        # keeps its traceback and reaches whoever can fix it.
        try:
            _dryrun_emit(backend, placement_slice(ir, set(comps)))
        except PlanRefusal as whole:
            culprit, reason = None, str(whole).strip()
            for cname in comps:
                try:
                    _dryrun_emit(backend, placement_slice(ir, {cname}))
                except PlanRefusal as single:
                    culprit, reason = cname, str(single).strip()
                    break
            named = f"component {culprit!r}" if culprit else "a component"
            return (
                f"{named} cannot be placed on the `{backend}` tier: {reason}\n"
                f"       (place it on a tier that supports the construct, or "
                f"keep it on the default tier; the `{backend}` emitter is the "
                f"capability oracle — docs/conformance.md)")
    return None


def resource_crossing_refusal(ir: dict, requires: dict, provides: dict,
                              owner: dict, backends: dict) -> str | None:
    """Refuse a resource-type value crossing ANY cross-process seam, TIER-
    AGNOSTIC (Finding A). Returns a diagnostic naming the service, method and
    resource, or None.

    A resource type (an `extern acquire` return, or any record/variant that
    carries one transitively — `_resource_taint`) cannot cross a PROCESS
    boundary by copy: its lifetime is tied to a fiber in the providing process,
    so a copy is a dead handle detached from its undo/teardown contract. That is
    true whether the two processes run on the SAME backend (py<->py) or on
    different tiers. The refusal therefore runs on every cross-process seam the
    conductor wires, not only the cross-tier ones — the same seams the
    proxy/serve construction loop in `run_placement` builds.

    Only a CROSS-PROCESS crossing is refused. A resource shared WITHIN one
    process is fine: a key a process both requires and provides is served
    locally (`key in provides[consumer]`) and skipped here, so two components
    co-located in one process pass a handle in memory, ungated. A key with no
    local owner is a remote seam (item 151), a separate composition reached by
    address; there is no local provider to gate here.

    The refusal keys on the STRUCTURED `resources` kind from `distributability`,
    not on the substring of a human reason string — a wording change to the
    reason cannot silently disarm it (item 363 F1). The closure in
    `_resource_taint` makes it fire for a handle NESTED in a user record or a
    variant case payload, and the signature-level scan resolves a closed
    generic argument (`ConnG[Socket]`), so a renamed/wrapped handle is caught
    too.
    """
    verdicts = distributability(ir)
    for consumer, keys in requires.items():
        for key, service in keys.items():
            if key in provides.get(consumer, {}):
                continue  # served locally in-process, not a seam
            host = owner.get(key)
            if host is None:
                continue  # a remote seam (item 151) has no local owner to gate
            # host != consumer here (a locally-served key was skipped above), so
            # this key genuinely crosses a process boundary; refuse a resource
            # crossing it regardless of whether the tiers match.
            resource_hits = (verdicts.get(service) or {}).get("resources") or []
            if resource_hits:
                resource_reasons = [
                    f"{h['method']}: resource type {h['type']} crosses"
                    for h in resource_hits]
                same_tier = backends.get(host) == backends.get(consumer)
                boundary = (
                    f"same-tier process {host!r} -> {consumer!r} on "
                    f"{backends.get(consumer)}" if same_tier else
                    f"tier boundary {backends.get(consumer)} <- {backends.get(host)}")
                return (
                    f"service `{service}` (key {key!r}) crosses the {boundary} "
                    f"but is address-space-bound: {', '.join(resource_reasons)}. "
                    "An OWNED resource handle's bracket lives in the providing "
                    "process (item 308); it cannot cross a process seam by copy "
                    "(same tier or across tiers) — a copy is a dead handle "
                    "detached from its undo/teardown contract — and a witnessed "
                    "rollback across a seam is out of scope (parity with the "
                    "`revl swap` gate, docs/interop-bridge.md §3-4).")
    return None


def cache_crossing_refusal(ir: dict, requires: dict, provides: dict,
                           owner: dict) -> str | None:
    """Refuse a `cache`-declaring seam method split across a PROCESS boundary
    (roadmap item 310, §invalidated_by scope). Returns a diagnostic naming the
    service, method and split, or None.

    "Ordered by the same WAL" presumes ONE WAL: the item-310 entry store is
    per-session and single-process. A composition placed across processes has
    each child firing its own extern crossings locally, where no shared WAL
    orders an `invalidated_by` crossing against an entry held in another process
    — a per-process private cache with cross-process invalidation traffic is
    exactly the stale-read bug the freshness clause exists to prevent. Until the
    federation surface lands, a distributed placement refuses `cache` on any
    method the placement splits from its invalidating crossings, at admission,
    next to the resource-crossing refusal. The same composition placed in ONE
    process admits (this check only fires on a cross-process seam)."""
    services = ir.get("services") or {}
    for consumer, keys in requires.items():
        for key, service in keys.items():
            if key in provides.get(consumer, {}):
                continue  # served locally in-process, not a seam
            host = owner.get(key)
            if host is None:
                continue  # a remote seam (item 151) has no local owner to gate
            methods = (services.get(service) or {}).get("methods") or {}
            cached = sorted(m for m, spec in methods.items()
                            if (spec or {}).get("cache"))
            if cached:
                return (
                    f"service `{service}` (key {key!r}) declares `cache` on "
                    f"{', '.join(cached)} but is split across a process seam "
                    f"({host!r} -> {consumer!r}). The item-310 entry store is "
                    "single-process and WAL-ordered; a per-process private cache "
                    "with cross-process invalidation traffic is the stale-read "
                    "bug `invalidated_by` exists to prevent. Cross-composition "
                    "invalidation is the federation surface (unshipped) — place "
                    "the cache-declaring method in one process, or drop `cache` "
                    "(item 310, §invalidated_by scope).")
    return None


def cross_tier_boundary_check(ir: dict, requires: dict, provides: dict,
                              owner: dict, backends: dict,
                              services: dict) -> tuple[str | None, list[str]]:
    """Plan-time checks over the cross-process seams the conductor creates
    (roadmap item 363, stage 4; Finding A follow-up). Two halves with different
    tier scope:

    * **Refuse** a resource-type crossing, TIER-AGNOSTIC, via
      `resource_crossing_refusal`. A handle cannot cross a process seam by copy
      whether or not the two processes share a backend, so this half runs on
      SAME-TIER seams too (Finding A: the same-tier short-circuit below used to
      let a handle cross two py processes ungated). This is parity with the
      `revl swap` gate (`placement.py` `swap_admission`).
    * **Report** a sync (address-space-bound-for-async-reasons) crossing, CROSS-
      TIER only. A sync `fn`/`emission` behind a cross-tier seam is permitted
      (today's cross-process placements permit it and pay the blocking round-
      trip) but NAMED — a hot worker behind a sync seam is a performance lie the
      author should see before wondering where the native speedup went. A
      same-tier sync seam is unchanged from today (no report line).

    Returns ``(diagnostic_or_None, report_lines)``.
    """
    problem = resource_crossing_refusal(ir, requires, provides, owner, backends)
    if problem is not None:
        return problem, []
    problem = cache_crossing_refusal(ir, requires, provides, owner)
    if problem is not None:
        return problem, []
    verdicts = distributability(ir)
    lines: list[str] = []
    for consumer, keys in requires.items():
        for key, service in keys.items():
            if key in provides.get(consumer, {}):
                continue  # served locally, not a seam
            host = owner.get(key)
            if host is None:
                continue  # a remote seam (item 151) has no local owner
            if backends.get(host) == backends.get(consumer):
                continue  # same-tier seam: no sync report (byte-identical today)
            verdict = verdicts.get(service) or {}
            reasons = verdict.get("reasons") or []
            if verdict.get("verdict") == "address-space-bound":
                lines.append(
                    f"  seam {consumer}.{key} ({backends.get(consumer)} <- "
                    f"{backends.get(host)}): service `{service}` is "
                    f"address-space-bound ({', '.join(reasons)}) — permitted, "
                    "but each call is a blocking cross-tier round-trip")
    return None, lines


def process_graph(requires: dict, provides: dict, owner: dict,
                  remote_keys=()) -> dict[str, set[str]]:
    """The quotient of the component dependency DAG by the placement partition:
    one node per process, one edge ``consumer -> host`` per proxied key.

    This is the same relation the spec loop in `run_placement` turns into
    `spec["proxies"]`: a process proxies every key it requires and does not
    itself provide, and the proxy's target is the process that owns the key.
    A key served in-process is not an edge (no proxy, no socket), and neither
    is a key with no local owner.

    `remote_keys` is excluded deliberately: a `[remotes.<key>]` provider is a
    *separate composition* on its own placement (item 151), reached by address
    alone. Its boot order is not this composition's to reason about, and this
    graph must not pretend to see it.
    """
    edges: dict[str, set[str]] = {p: set() for p in requires}
    for consumer, keys in requires.items():
        for key in keys:
            if key in (provides.get(consumer) or {}):
                continue                      # served locally: no proxy at all
            if key in remote_keys:
                continue                      # another composition (item 151)
            host = owner.get(key)
            if host is None or host == consumer:
                continue                      # unprovided: its own refusal
            edges[consumer].add(host)
    return edges


def _find_process_cycle(edges: dict) -> list[str] | None:
    """The first cycle in `edges` as ``[n0, n1, ..., n0]``, or None.

    The same coloured DFS `_link` runs over components one level down, walked
    in sorted order so the reported cycle is deterministic for a given
    placement rather than dependent on TOML key order.
    """
    state: dict[str, int] = {}
    stack: list[str] = []
    found: list[str] | None = None

    def visit(node: str) -> bool:
        nonlocal found
        state[node] = 1
        stack.append(node)
        for succ in sorted(edges.get(node, ())):
            if state.get(succ) == 1:
                found = stack[stack.index(succ):] + [succ]
                return True
            if state.get(succ, 0) == 0 and visit(succ):
                return True
        stack.pop()
        state[node] = 2
        return False

    for node in sorted(edges):
        if state.get(node, 0) == 0 and visit(node):
            return found
    return None


def process_cycle_refusal(requires: dict, provides: dict, owner: dict,
                          placed: dict, components: dict,
                          remote_keys=(), placement_path: str = "") -> str | None:
    """Refuse a placement whose PROCESS graph has a cycle. Returns a diagnostic
    naming the cycle and the proxied key that closes each hop, or None.

    G3 proves the COMPONENT graph acyclic. Placement then quotients that graph
    by a process partition, and **a quotient of a DAG can contain a cycle**:
    four components in two disjoint chains, split crosswise, give two processes
    that each require a key the other provides while the component graph stays
    a pair of disjoint edges. G3 passes and `loadOrder` is produced.

    The boot order is what makes a process edge a *wait* edge.
    `_process_runner.run` is three steps in this order: (1) wire every proxy
    for keys provided by other processes, (2) activate this process's own
    components, (3) serve the keys other processes need. A process therefore
    connects to all of its providers *before it starts listening*, so on a
    cycle every process blocks in step 1 and none reaches step 3.
    `bridge._connect`'s docstring states the assumption this breaks — the retry
    loop "makes start order irrelevant", which is true of a DAG of processes
    and false of a cycle. The failure is bounded (100 attempts at 50 ms, then a
    `ConnectionError`) rather than eternal, so the composition dies at boot
    instead of wedging; it is still a composition that admits and cannot run.

    This **refuses** rather than warns, and the reason is that the check is
    exact: the graph is finite, wholly derived from the placement, and there is
    no approximation anywhere in it, so it has no false positives. Promoting
    this one shape while a general liveness analysis stays warn-only is the
    per-shape rule in `docs/design/438-petri-reachability.md` §9, not an
    exception to it — and §8.1 is this function.

    Two scoping decisions, recorded rather than left implicit:

    * **`remote` seams are excluded** (`process_graph`): a `[remotes.<key>]`
      provider is a separate composition on its own placement (item 151),
      reached by address; this graph cannot see it and must not pretend to.
    * **The check is on the PARTITION, not on the code.** The same components
      in a different partition are fine, so the refusal names the placement
      file and the processes, never the components' authors.
    """
    edges = process_graph(requires, provides, owner, remote_keys)
    cycle = _find_process_cycle(edges)
    if cycle is None:
        return None

    def _requirers(pname: str, key: str) -> str:
        names = sorted(c for c, home in placed.items()
                       if home == pname and key in (components.get(c, {}).get("requires") or {}))
        return ", ".join(names) or pname

    def _providers(pname: str, key: str) -> str:
        names = sorted(c for c, home in placed.items()
                       if home == pname and key in (components.get(c, {}).get("provides") or {}))
        return ", ".join(names) or pname

    hops: list[str] = []
    for consumer, host in zip(cycle, cycle[1:]):
        keys = sorted(k for k in requires.get(consumer) or {}
                      if k not in (provides.get(consumer) or {})
                      and k not in remote_keys and owner.get(k) == host)
        for key in keys[:4]:
            hops.append(f"  {consumer} proxies `{key}` from {host}  "
                        f"(required by {_requirers(consumer, key)}, "
                        f"provided by {_providers(host, key)})")
        if len(keys) > 4:
            hops.append(f"  ... and {len(keys) - 4} further key(s) on the same hop")

    where = f" in {placement_path}" if placement_path else ""
    return (
        "process cycle: " + " -> ".join(cycle) + "\n"
        + "\n".join(hops) + "\n"
        "  a process wires every proxy before it serves, so none of these ever\n"
        "  listens and each dies on its connect timeout.\n"
        f"  this is a property of the PARTITION{where}, not of the components:\n"
        "  the component graph is acyclic (G3 passed) and a quotient of a DAG\n"
        "  can still have a cycle. `[remotes]` keys are excluded — a remote\n"
        "  provider is a separate composition on its own placement (item 151).\n"
        "  fix: co-locate one of the two chains in a single process, or split\n"
        "  the partition along the component DAG instead of across it.")


def _tier_emitter(name: str, path) -> object:
    """Load a backend `emit.py` and hand the CALLER the module object.

    The caller keeps it because `EmitError` is a class on the module OBJECT: a
    second `exec_module` produces a different class, and an `except` against it
    would not catch the instance the first module raised (issue #1406). One
    function so the three build steps below load an emitter the same way, and so
    a test can substitute a refusing or a faulting emitter for any of them.

    Deliberately NOT `backend_emit_module` (issue #2204): its three callers load
    the java and go emitters, which hold module-global render state (java's
    `_RECORD_MODE`, `_SECRET_MODE` and ui tables, go's `_V3_MODE` and
    `_COMP_NEEDS_*` flags), and each build has always taken a fresh module of
    them, so two builds on two threads never touch the same globals. The shared
    loader's module is safe to reuse one emit after another, since each
    `emit()` restores its state on exit, but not from two threads at once. If a
    build step for a stateless tier is ever added, take it from
    `backend_emit_module` instead."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _emit_ts_module(ir: dict, tmp: Path) -> str:
    """Emit the cordis-ts module for node processes into backends/typescript/
    _gen/ so its `../runtime.ts` / `cordis` imports resolve.

    The IR is first narrowed to the tier-emittable slice (`ts_safe_ir`): a
    py-only provider (e.g. the `Gate` compiler service) is dropped here and
    reached as a bridge proxy instead, so the ts emitter never sees a `@py`
    extern it cannot spell (roadmap item 144).

    `test` blocks are left out of the module, as the py run path leaves them
    inert: the emitter imports vitest for any test, and `it(...)` outside a
    vitest worker throws before boot, so a file carrying in-file tests could
    not be part of a running composition (issue #3626). `revl test --backend ts`
    does not come through here and still emits them."""
    gen = _TS_DIR / "_gen"
    gen.mkdir(exist_ok=True)
    ir_json = tmp / "ir.json"
    runnable = dict(ts_safe_ir(ir))
    runnable.pop("tests", None)
    ir_json.write_text(json.dumps(runnable), encoding="utf-8")
    result = _childproc.run([sys.executable, str(_TS_DIR / "emit.py"), str(ir_json)],
                            capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"TS emit failed:\n{result.stderr.strip()}")
    module = gen / f"mod_{tmp.name}.ts"
    module.write_text(result.stdout, encoding="utf-8")
    return str(module)


def _build_java(ir: dict, tmp: Path) -> str:
    """Emit revl/Components.java and compile it + the stubs + PlacementRunner
    into a classes dir; return that dir (the `java -cp` classpath)."""
    out = tmp / "java_out"
    out.mkdir()
    gen = tmp / "java_gen" / "revl"
    gen.mkdir(parents=True)
    emit_module = _tier_emitter("revl_java_emit", _JAVA_DIR / "emit.py")
    # issue #1406: a java tier limit is an answer, and the callers of this
    # function report a `RuntimeError` as one (`abort(str(exc))` in the
    # conductor, `error: could not build ...` in `revl run`). An `EmitError` is a
    # `ValueError`, so before this it escaped every one of those catches as a
    # traceback. An emitter FAULT is not caught and still does.
    try:
        components = emit_module.emit(ir)
    except refusals(emit_module) as refusal:
        raise RuntimeError(f"java emit failed:\n{refusal}") from refusal
    (gen / "Components.java").write_text(components, encoding="utf-8")

    stubs = [str(p) for p in (_JAVA_DIR / "stubs").rglob("*.java")]
    # Estop.java carries the operator E-Stop seam (item 443, issue #122): the
    # latch reader, the in-flight registry and the halt inventory the runner's
    # accept/dispatch seams and idle watcher consult. Compiled alongside the
    # runner (it is pure JDK, no cordis4j).
    estop = str(_JAVA_DIR / "placement" / "Estop.java")
    compile_runner = _childproc.run(
        ["javac", "--release", "17", "-d", str(out), *stubs, estop,
         str(_JAVA_DIR / "placement" / "PlacementRunner.java")],
        capture_output=True,
    )
    if compile_runner.returncode:
        raise RuntimeError(f"javac (runner) failed:\n{compile_runner.stderr.strip()}")
    compile_components = _childproc.run(
        ["javac", "-parameters", "--release", "17", "-cp", str(out), "-d", str(out), str(gen / "Components.java")],
        capture_output=True,
    )
    if compile_components.returncode:
        raise RuntimeError(f"javac (components) failed:\n{compile_components.stderr.strip()}")
    return str(out)


# Issue #2199: the native runners build from a staged copy of their source,
# keyed by a hash of everything that goes into the build, so the source tree is
# only read and two compositions never share a binary. These keep the staging
# root bounded on a dev machine: the most recent _STAGED_KEEP keys stay, and a
# key used within _STAGED_MIN_AGE seconds is never removed (a concurrent build
# may be using it).
_STAGED_KEEP = 8
_STAGED_MIN_AGE = 600.0
# A staged key is the 16-hex prefix of a sha256 (`_content_key`). Pruning only
# ever touches names of this shape, so anything else sharing a stage root
# survives.
_STAGED_KEY = re.compile(r"[0-9a-f]{16}")


def _content_key(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(b"\0" + name.encode("utf-8") + b"\0" + files[name])
    return digest.hexdigest()[:16]


def _write_if_changed(dest: Path, data: bytes) -> None:
    """Write atomically, and not at all when the bytes are already there (so
    the build tool sees no new mtime). Same-key stagers in other threads or
    processes write the same bytes; os.replace makes the last one win whole."""
    if dest.exists() and dest.read_bytes() == data:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, part = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(part, dest)
    except BaseException:
        Path(part).unlink(missing_ok=True)
        raise


def _stage_tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        _write_if_changed(root / rel, data)
    os.utime(root)  # mark the key as recently used, for _prune_staged


def _prune_staged(stage_root: Path, current: str, extra=lambda key: (),
                  keep: int | None = None, min_age: float | None = None) -> list[str]:
    """Remove all but the `keep` most recently used keys under `stage_root`.
    Never the one just built, never one used within `min_age` seconds. `extra`
    names further paths that belong to a key (the rust binary and its cargo
    artifacts live in the target dir, not in the staged crate). Returns the
    removed keys. Only key-shaped names (`_STAGED_KEY`) are considered."""
    keep = _STAGED_KEEP if keep is None else keep
    min_age = _STAGED_MIN_AGE if min_age is None else min_age
    if not stage_root.is_dir():
        return []
    entries = sorted((p for p in stage_root.iterdir()
                      if p.is_dir() and _STAGED_KEY.fullmatch(p.name)),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    now = time.time()
    removed = []
    for entry in entries[keep:]:
        if entry.name == current or now - entry.stat().st_mtime < min_age:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        for path in extra(entry.name):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        removed.append(entry.name)
    return removed


def _rust_runner_target_dir() -> Path:
    """The cargo target dir the rust runner builds into: `CARGO_TARGET_DIR` when
    set, else the runner's own (gitignored) `target/`. It is shared on purpose,
    so the cordis-rs dependency graph is compiled once; cargo's own lock on the
    target dir serializes concurrent builds, and every composition gets its own
    binary name inside it (see `_build_rust`)."""
    override = os.environ.get("CARGO_TARGET_DIR")
    return Path(override) if override else _RUST_RUNNER / "target"


def _rust_runner_sources() -> dict[str, bytes]:
    """The committed runner crate as staged files: the manifest made its own
    workspace root (so the copy builds wherever the target dir is) and every
    source file. components.rs is the committed golden here; a build replaces
    it with the composition's emission."""
    manifest = (_RUST_RUNNER / "Cargo.toml").read_text(encoding="utf-8") + "\n[workspace]\n"
    src = _RUST_RUNNER / "src"
    files = {f"src/{p.relative_to(src).as_posix()}": p.read_bytes() for p in sorted(src.rglob("*.rs"))}
    return {"Cargo.toml": manifest.encode("utf-8"), **files}


def rust_runner_lock_manifest() -> Path:
    """Stage the runner crate where its Cargo.lock is resolved, outside the
    source tree, and return its manifest. `rust_runtime_reason` resolves here,
    and `_build_rust` copies the resulting lock into every staged crate, so a
    new composition never re-resolves and every key builds the same versions.

    The lock dir is named by a hash of the manifest, so a dependency change
    gets a fresh lock instead of a stale one that `--locked` would refuse."""
    sources = _rust_runner_sources()
    manifest_key = _content_key({"Cargo.toml": sources["Cargo.toml"]})
    lock_dir = _rust_runner_target_dir() / f"revl-runner-lock-{manifest_key}"
    _stage_tree(lock_dir, sources)
    return lock_dir / "Cargo.toml"


def rust_generate_lockfile(manifest: Path, *, offline: bool) -> "subprocess.CompletedProcess[str]":
    """Run `cargo generate-lockfile` on `manifest`: the resolver only, no build."""
    flags = ["--offline"] if offline else []
    return _childproc.run(["cargo", "generate-lockfile", *flags,
                           "--manifest-path", str(manifest)],
                          capture_output=True)


def _rust_runner_lock() -> bytes:
    """The runner's Cargo.lock, produced once in the lock dir (offline first,
    as `rust_runtime_reason` does) when nothing has resolved it yet."""
    manifest = rust_runner_lock_manifest()
    lock = manifest.parent / "Cargo.lock"
    if not lock.exists():
        for offline in (True, False):
            resolved = rust_generate_lockfile(manifest, offline=offline)
            if resolved.returncode == 0:
                break
        else:
            raise RuntimeError(f"cargo generate-lockfile (rust runner) failed:\n"
                               f"{resolved.stderr.strip()}")
    return lock.read_bytes()


def _stage_rust_runner(components: str, target_dir: Path) -> tuple[Path, str]:
    """Copy the runner crate, with this composition's components.rs and the
    runner's Cargo.lock, to a directory named by the hash of its whole content,
    and give its binary a name carrying the same hash. Returns (crate dir,
    binary name).

    Identical inputs land on the same crate and the same binary (cargo then has
    nothing to do); different inputs never share either. The committed crate in
    the source tree is only read."""
    files = _rust_runner_sources()
    files["src/components.rs"] = components.encode("utf-8")
    files["Cargo.lock"] = _rust_runner_lock()
    key = _content_key(files)
    binary = f"revl_placement_runner_{key}"
    manifest = files["Cargo.toml"].decode("utf-8")
    renamed = manifest.replace('name = "revl_placement_runner"\npath',
                               f'name = "{binary}"\npath')
    if renamed == manifest:
        raise RuntimeError("rust runner Cargo.toml: no [[bin]] revl_placement_runner to rename")
    files["Cargo.toml"] = renamed.encode("utf-8")
    crate = target_dir / "revl-runner-crates" / key
    _stage_tree(crate, files)
    return crate, binary


def _rust_key_artifacts(target_dir: Path):
    debug = target_dir / "debug"
    def artifacts(key: str):
        name = f"revl_placement_runner_{key}"
        yield from debug.glob(f"{name}*")
        yield from (debug / "deps").glob(f"{name}-*")
        yield from (debug / "incremental").glob(f"{name}-*")
    return artifacts


def _build_rust(ir: dict, tmp: Path) -> str:
    """Emit the runner's components.rs (proxies/stub/plugin table) from the
    running IR, then cargo build. Regenerating per composition is what makes the
    rust runner general; for user_cache it reproduces the committed module.

    The build never writes the source tree (issue #2199). The committed
    `src/components.rs` is a golden that tools/regen_goldens.py's rust target
    owns (issue #1288), and before this the build rewrote it in place and put it
    back afterwards: two concurrent builds raced on it and on the one shared
    `target/debug/revl_placement_runner`, and a killed run left the checkout
    dirty. Now `_stage_rust_runner` copies the crate with the emitted module to
    a content-hashed directory under the target dir and names the binary after
    the same hash, so each composition has its own binary and identical inputs
    reuse it. `--locked` holds every key to the one resolved Cargo.lock."""
    ir_json = tmp / "rust_ir.json"
    ir_json.write_text(json.dumps(ir), encoding="utf-8")
    emitted = _childproc.run([sys.executable, str(_BACKENDS_DIR / "rust" / "emit.py"), str(ir_json)],
                             capture_output=True)
    if emitted.returncode:
        raise RuntimeError(f"rust emit failed:\n{emitted.stderr.strip()}")
    target_dir = _rust_runner_target_dir()
    crate, binary = _stage_rust_runner(emitted.stdout, target_dir)
    build = _childproc.run(["cargo", "build", "--locked", "--manifest-path", str(crate / "Cargo.toml"),
                            "--target-dir", str(target_dir)],
                           capture_output=True)
    if build.returncode:
        raise RuntimeError(f"cargo build (rust runner) failed:\n{build.stderr.strip()}")
    _prune_staged(crate.parent, crate.name, _rust_key_artifacts(target_dir))
    return str(target_dir / "debug" / binary)


def _go_runner_stage_root() -> Path:
    """Where go runner builds are staged: `REVL_GO_RUNNER_STAGE` when set, else
    the runner's gitignored `staged/`. Keys live in its `revl-go-runner/`
    subdir, so a shared root keeps its other contents."""
    override = os.environ.get("REVL_GO_RUNNER_STAGE")
    return Path(override) if override else _GO_RUNNER / "staged"


def _go_runner_sources() -> dict[str, bytes]:
    """The committed go runner module as staged files: go.mod, go.sum and every
    non-test .go file, without the per-composition `emitted` package and
    without any staging output."""
    files = {name: (_GO_RUNNER / name).read_bytes() for name in ("go.mod", "go.sum")}
    for path in sorted(_GO_RUNNER.rglob("*.go")):
        rel = path.relative_to(_GO_RUNNER)
        if rel.parts[0] in ("emitted", "staged") or path.name.endswith("_test.go"):
            continue
        files[rel.as_posix()] = path.read_bytes()
    return files


def _build_go(ir: dict, tmp: Path) -> str:
    """Emit the go runner's `emitted` package (the ordinary module + the interop
    bridge: proxy/stub/dispatch + runner entry points) from the running IR, then
    `go build`. Regenerating per composition is what makes the go runner general
    — cordis-go services are static Go interfaces, so generality is codegen, not
    a runtime-generic proxy (the same shape the rust runner takes).

    Like the rust runner (issue #2199), the build never writes the source tree:
    the module and the emitted package are staged to a directory named by the
    hash of their content, and the binary carries the same hash, so two
    compositions never share one and identical inputs reuse it."""
    emit_module = _tier_emitter("revl_go_emit", _GO_DIR / "emit.py")
    # A go tier limit becomes the one-diagnostic `RuntimeError` every caller
    # already reports. Narrowed from `except Exception` for issue #1406: that
    # catch also swallowed an emitter FAULT into the same sentence, so a bug in
    # the go emitter read as a property of the author's program.
    try:
        source = emit_module.emit_placement(ir, "emitted")
    except refusals(emit_module) as refusal:
        raise RuntimeError(f"go emit failed:\n{refusal}") from refusal
    # emit_placement concatenates gen.go and bridge_gen.go with a form-feed
    # sentinel so each file carries its own import block.
    module_src, bridge_src = source.split("\f", 1)
    files = _go_runner_sources()
    # the toolchain is a build input too: a go upgrade gets a new key
    version = _childproc.run(["go", "version"], capture_output=True)
    files["emitted/gen.go"] = module_src.encode("utf-8")
    files["emitted/bridge_gen.go"] = bridge_src.encode("utf-8")
    key = _content_key({**files, "\0go version": version.stdout.encode("utf-8")})
    stage = _go_runner_stage_root() / "revl-go-runner" / key
    _stage_tree(stage / "src", files)
    os.utime(stage)
    binary = stage / f"revl_placement_runner_{key}"
    if not binary.exists():
        fd, part = tempfile.mkstemp(dir=stage, prefix=f".{binary.name}.", suffix=".part")
        os.close(fd)
        try:
            build = _childproc.run(["go", "build", "-o", part, "."],
                                   cwd=str(stage / "src"), capture_output=True)
            if build.returncode:
                raise RuntimeError(f"go build (go runner) failed:\n{build.stderr.strip()}")
            os.replace(part, binary)
        finally:
            Path(part).unlink(missing_ok=True)
    _prune_staged(stage.parent, key)
    return str(binary)


def _find_jdk21() -> str | None:
    """bin dir of a JDK 21 (real cordis4j needs 21), or None."""
    home = os.environ.get("JAVA21_HOME")
    if home and (Path(home) / "bin" / "java").exists():
        return str(Path(home) / "bin")
    for candidate in ("/opt/homebrew/opt/openjdk@21/bin", "/usr/lib/jvm/temurin-21-jdk/bin"):
        if (Path(candidate) / "java").exists():
            return candidate
    java = shutil.which("java")
    if java:
        version = _childproc.run([java, "-version"], capture_output=True).stderr
        if 'version "21' in version or "version 21" in version:
            return str(Path(java).resolve().parent)
    return None


def _find_cordis4j_classes() -> str | None:
    """A compiled cordis4j-core classes dir (REVL_CORDIS4J_CLASSES or the cached
    checkout the java verifier builds), or None to fall back to the stub runtime."""
    env = os.environ.get("REVL_CORDIS4J_CLASSES")
    if env and Path(env).is_dir():
        return env
    cached = _JAVA_DIR / ".cordis4j-classes"
    return str(cached) if cached.is_dir() else None


def _build_java_real(ir: dict, tmp: Path, jdk_bin: str, cordis_classes: str) -> str:
    """Compile RealPlacementRunner + the emitted module against the real cordis4j
    (JDK 21); return the classes dir. The reactive runtime gives peer-death-as-
    withdrawal, unlike the stub path."""
    out = tmp / "java_real_out"
    out.mkdir()
    gen = tmp / "java_real_gen" / "revl"
    gen.mkdir(parents=True)
    emit_module = _tier_emitter("revl_java_emit", _JAVA_DIR / "emit.py")
    try:                                       # issue #1406, as in `_build_java`
        components = emit_module.emit(ir)
    except refusals(emit_module) as refusal:
        raise RuntimeError(f"java emit failed:\n{refusal}") from refusal
    (gen / "Components.java").write_text(components, encoding="utf-8")
    compile_result = _childproc.run(
        [str(Path(jdk_bin) / "javac"), "-parameters", "--release", "21", "-cp", cordis_classes, "-d", str(out),
         str(_JAVA_DIR / "placement" / "Estop.java"),
         str(_JAVA_DIR / "placement" / "RealPlacementRunner.java"), str(gen / "Components.java")],
        capture_output=True,
    )
    if compile_result.returncode:
        raise RuntimeError(f"javac (real cordis4j) failed:\n{compile_result.stderr.strip()}")
    return str(out)


# --------------------------------------------------------------------------
# teardown
# --------------------------------------------------------------------------


# The hang BACKSTOP, in seconds: how long the conductor keeps waiting after a
# child has been asked to stop and has still not said `DOWN`. It is not a
# teardown budget -- the wait below is on the child's own DOWN line -- so it is
# only ever reached by a child that is genuinely wedged. Operators with a
# legitimately long unwind raise it with `REVL_TEARDOWN_GRACE=<seconds>`.
_TEARDOWN_GRACE = 30.0
# The most a `REVL_TEARDOWN_GRACE` may ask for, a day. A larger value is clamped
# to it, here and in the go, rust and ts runners alike, so both sides of a
# teardown read the same number (issue #2356).
_TEARDOWN_GRACE_MAX = 86400.0
# Once a child HAS said DOWN its unwind is complete and proven; all that is
# outstanding is its own exit (a flush, a socket close), which is bounded.
_TEARDOWN_EXIT_GRACE = 5.0
# How long to let the conductor's reader thread catch up after a child has
# exited, before concluding that no `DOWN` line is coming (issue 265). The
# child prints `DOWN` and exits microseconds later, but `is_down` is fed by a
# SEPARATE pump thread, so `proc.poll()` can go non-None while that line is
# still sitting unread in the pipe. Without this wait, widening the stranded
# check to "exited without DOWN" would accuse a cleanly-unwound child. It is
# paid only when `DOWN` has not been seen yet, and it is draining a pipe that
# is already at EOF, so it is generous rather than tuned.
_TEARDOWN_DOWN_READ_GRACE = 2.0


def _teardown_grace() -> float:
    raw = os.environ.get("REVL_TEARDOWN_GRACE")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _TEARDOWN_GRACE
        if value > 0:
            return min(value, _TEARDOWN_GRACE_MAX)
    return _TEARDOWN_GRACE


def _stop_all(children: dict, is_down=None, grace: float | None = None) -> list[str]:
    """Stop every child and wait for it to finish unwinding.

    children: name -> (proc, stop_mode). rust holds on stdin (close it to
    stop gracefully); py/node/java tear down on SIGTERM.

    THE WAIT IS ON THE CHILD'S OWN `DOWN` LINE (issue 239), not on a wall
    clock. `[<name>] DOWN` is the runner's own statement that its LIFO unwind
    ran over every registered entry (G7) and its no-residue proof printed (R4),
    and every tier's runner prints it (py, ts, rust, go, java). A wall-clock
    budget is a proxy for that event, and a bad one: it scales with the machine
    rather than with the teardown, which is how a consumer with a map inverse
    and a residue proof to run lost a five-second race on a slow CI runner
    while the provider next to it, with strictly less to do, finished.

    `grace` survives as a HANG BACKSTOP so a wedged child can never hang the
    conductor forever -- the kill exists for a reason. Because it is no longer
    racing an ordinary teardown it is generous, and, the half that matters,
    tripping it is REPORTED.

    WHAT IS REPORTED IS "IT EXITED WITHOUT EVER SAYING DOWN" (issue 265), not
    "we had to SIGKILL it". Which signal ended a child says nothing about
    whether its unwind completed; the `DOWN` line is the only thing that does.
    A child that dies on the SIGTERM above -- the runner losing the window
    between `UP` and its own signal handler, a hard crash inside the unwind, an
    external `kill` -- already has `proc.poll() is not None` by the time this
    looks, and the old check let it out through the same `continue` as a child
    that walked every entry and printed its residue proof. That is exactly the
    silence issue 239 exists to break, arriving through the one door 246 left
    open: G7 (LIFO teardown completeness) and R4 (no residue) both violated,
    neither reported, conductor rc 0.

    So: this returns the name of every child that exited before saying DOWN,
    however it died. Such a child is `halted` in item 443's sense -- its entries
    are stranded (registered, not run, not dropped) and its residue is UNKNOWN
    -- and the caller must say so. Neither a kill nor a silent death is a clean
    exit.
    """
    if grace is None:
        grace = _teardown_grace()

    def said_down(name: str) -> bool:
        return is_down is not None and bool(is_down(name))

    def settled_down(name: str) -> bool:
        """`said_down`, but only after the reader has had its chance.

        Called once a child has EXITED, where a bare `said_down` would race the
        conductor's pump thread: the runner prints `DOWN` and returns from
        `main` microseconds later, so the process can be reaped before the line
        it just wrote has been read. Returns immediately in the common case
        (the line is already in) and waits a bounded, generous moment
        otherwise -- the pipe is at EOF, so the reader is not waiting on the
        child for anything. NOT used on the kill path below, which has already
        spent the whole of `grace` polling `said_down` and needs no further
        benefit of the doubt.
        """
        if said_down(name):
            return True
        if is_down is None:
            return False
        limit = time.monotonic() + _TEARDOWN_DOWN_READ_GRACE
        while time.monotonic() < limit:
            time.sleep(0.02)
            if said_down(name):
                return True
        return False

    for proc, stop_mode in children.values():
        if proc.poll() is not None:
            continue
        try:
            if stop_mode == "stdin":
                proc.stdin.close()
            else:
                proc.terminate()
        except OSError:
            pass
    # ONE shared deadline for the group: the children were asked to stop
    # concurrently and unwind concurrently, so n children must not buy n * grace
    # of conductor hang.
    deadline = time.monotonic() + grace
    stranded: list[str] = []
    for name, (proc, _stop_mode) in children.items():
        exit_by: float | None = None
        while proc.poll() is None:
            now = time.monotonic()
            if exit_by is None and said_down(name):
                exit_by = now + _TEARDOWN_EXIT_GRACE
            if now >= (deadline if exit_by is None else exit_by):
                break
            time.sleep(0.02)
        if proc.poll() is not None:
            # It is gone without our having to kill it -- which says nothing
            # about whether it UNWOUND (issue 265). Only `DOWN` says that.
            if not settled_down(name):
                stranded.append(name)
            continue
        proc.kill()
        try:
            proc.wait(timeout=_TEARDOWN_EXIT_GRACE)
        except subprocess.TimeoutExpired:
            pass
        if not said_down(name):
            # Killed before it could say DOWN: what it had already unwound, and
            # what it still owes, are both unknown from here.
            stranded.append(name)
    return stranded


def _stranded_teardown_report(names: list[str]) -> str:
    """What the conductor says about a child that exited mid-teardown.

    Deliberately the E-Stop verdict's vocabulary (`_render_estop` in
    `cli/change.py`), because it is the same epistemic position: the unwind
    stopped part-way, so entries are STRANDED and residue is UNKNOWN. Nothing
    here is a new word for an old state.
    """
    listed = ", ".join(names)
    plural = "es" if len(names) > 1 else ""
    return (
        f"error: teardown HALTED -- {len(names)} process{plural} exited "
        f"before saying DOWN: {listed}\n"
        "  The unwind was cut mid-flight. The LIFO walk did not reach every\n"
        "  registered entry (G7) and no no-residue proof printed (R4), so every\n"
        "  entry those processes still held is STRANDED -- registered, not run,\n"
        "  not dropped -- and their residue is UNKNOWN. This run did NOT tear\n"
        "  down cleanly, whatever the trace above got as far as printing.\n"
        "  Reconcile a durable run with `revl recover --wal <file>`. If the\n"
        "  teardown is legitimately slow rather than wedged, give it room with\n"
        f"  REVL_TEARDOWN_GRACE=<seconds> (currently {_teardown_grace():g}).\n"
    )


# --- the operator E-Stop, conductor half (item 443, docs/design/443-estop.md)
#
# Every stop the CONDUCTOR had was cooperative: `_stop_all` asks each child to
# unwind and waits on its own `DOWN` line, which is the child's statement that
# its LIFO walk covered every registered entry (G7) and its no-residue proof
# printed (R4). That is right for a composition fault and wrong for an operator
# emergency, where two hundred brackets are two hundred more chances for the
# runaway to cross the boundary again.
#
# The halt below is the other verdict. It runs NO inverse, waits for NO `DOWN`,
# and earns no residue proof. What it buys with that is bounded latency; what
# it owes in exchange is the accounting, which is why `_estop_halt_report` names
# every component individually rather than printing one line about the group.
_ESTOP_HALT_WINDOW = 2.0


def _estop_halt_window() -> float:
    """How long a LATCH-HONORING child gets to name its inventory before the
    conductor kills it anyway.

    This is not a teardown grace and must never grow into one. By the time it
    starts, the child's own crossing seams are already refusing (that is what
    honoring the latch means), so the window buys the INVENTORY — the list of
    stranded entries and the at-most-one ambiguous crossing — and nothing else.
    A child that misses it is killed and reported as residue UNKNOWN, which is
    strictly better than a halt that waits."""
    raw = os.environ.get("REVL_ESTOP_HALT_WINDOW")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _ESTOP_HALT_WINDOW
        if value >= 0:
            return value
    return _ESTOP_HALT_WINDOW


def _halt_all(children: dict, backends: dict, has_inventory,
              window: float | None = None) -> dict:
    """Halt every child NOW. Returns pname -> disposition tag.

    Two populations, and the split is the honest part:

      * a child on a tier with NO E-Stop seam (`node`/`ts` until #769, and
        `wasm`, which is reported statically rather than honoring) is SIGKILLed
        immediately, because a kill is the only halt that exists for it. It may
        have dispatched a crossing microseconds before it died and nothing
        recorded that, so its residue is UNKNOWN;
      * a child on a latch-honoring tier is already refusing new crossings at
        its own seams by the time we get here, so it is given a BOUNDED window
        to print its in-flight inventory, then killed regardless.

    No child is asked to unwind and none is waited on for `DOWN`. A `DOWN`
    line would be a teardown, and a teardown is the thing this verb exists not
    to do."""
    if window is None:
        window = _estop_halt_window()
    disposition: dict[str, str] = {}
    honoring: list[str] = []
    for name, (proc, _stop_mode) in children.items():
        if _canonical_backend(backends.get(name, "py")) in TIERS_WITH_ESTOP:
            # Including one that has ALREADY exited: a child that read the
            # latch itself halts and dies on its own, and its inventory may
            # still be in the pipe. `poll()` is not evidence of anything here.
            honoring.append(name)
            continue
        if proc.poll() is not None:
            disposition[name] = "exited"
            continue
        proc.kill()
        disposition[name] = "killed-no-seam"
    deadline = time.monotonic() + window
    while honoring and time.monotonic() < deadline:
        if all(has_inventory(n) for n in honoring):
            break
        time.sleep(0.02)
    for name in honoring:
        proc = children[name][0]
        still_running = proc.poll() is None
        if still_running:
            proc.kill()
        if not has_inventory(name):
            disposition[name] = "killed-silent"
        else:
            # A child that read the latch itself halts and then dies where it
            # stands, with no teardown; one that named its inventory but is
            # still up gets the kill. The report says which, because "it
            # stopped itself" and "we had to shoot it" are different facts.
            disposition[name] = ("halted-then-killed" if still_running
                                 else "halted-self-exit")
    for proc, _stop_mode in children.values():
        try:
            proc.wait(timeout=_TEARDOWN_EXIT_GRACE)
        except (subprocess.TimeoutExpired, OSError):
            pass
    return disposition


def _placed_components(processes: dict, components: dict) -> tuple[dict, str | None]:
    """`(component -> process, problem)`: every component in exactly one process."""
    placed: dict[str, str] = {}
    for pname, pconf in processes.items():
        for cname in pconf.get("components") or []:
            if cname not in components:
                return placed, f"process {pname!r} lists unknown component {cname!r}"
            if cname in placed:
                return placed, (f"component {cname!r} is placed in both "
                                f"{placed[cname]!r} and {pname!r}")
            placed[cname] = pname
    unplaced = [c for c in components if c not in placed]
    if unplaced:
        return placed, f"components not placed in any process: {', '.join(unplaced)}"
    return placed, None


def _unfit_placed(ir: dict, config: dict, where: str, placed: dict,
                  processes: dict) -> object:
    """`unfit_config` over a placement. ts reads a variant in its own form, so
    a tag is not judged for what a node process loads (an extern may be)."""
    native = {c for c, p in placed.items()
              if _canonical_backend(processes[p].get("backend", "py")) == "node"}
    if native:
        native |= {e["name"] for e in ir.get("externs") or []}
    return unfit_config(ir, config, where, native)


def _estop_halt_report(record: dict, latch: str, roster: dict,
                       backends: dict, disposition: dict,
                       inventories: dict) -> str:
    """What the operator is owed after hitting the button.

    A halt that leaves silent residue is worse than no halt, so this names
    every component left un-torn-down and every outstanding obligation,
    including the ones it CANNOT name — a tier with no E-Stop seam reports
    `UNKNOWN` here rather than being quietly omitted.

    `roster` is the LIVE composition at halt time — `pname -> {"components":
    [...]}` for exactly the processes `_halt_all` acted on — and NOT the
    placement file's `[processes]` table. The two differ after a `revl swap`,
    and in both directions: the file does not name the synthesized successor
    (`<component>__t<n>`) this halt just killed, and it still names the
    predecessor that unwound cleanly on the cutover, minutes earlier and with
    a no-residue proof. Reporting off the file would therefore omit the one
    process that holds residue and invent residue for one that holds none.
    """
    lines = ["", "E-STOP ENGAGED — the placement is HALTED, not torn down",
             f"  latch     {latch}",
             f"  reason    {record.get('reason') or 'operator halt'}",
             f"  operator  {record.get('operator') or 'unknown'}",
             "",
             "  Nothing was unwound. No inverse ran, no compensation ran,",
             "  nothing was discharged, and no process earned a `DOWN` line.",
             "  G7's LIFO completeness is VACUOUS under the `halted` verdict",
             "  (nothing replays) and R4's no-residue proof does NOT hold. The",
             "  counterpart claim is the inverse one: all residue, all of it",
             "  reported here.", ""]

    rows: list[tuple[str, str, str, str]] = []
    for pname in roster:
        tier = _canonical_backend(backends.get(pname, "py"))
        tag = disposition.get(pname, "killed-silent")
        inv = inventories.get(pname) or {}
        if tag == "exited":
            note = "already exited before the halt — it is not this halt's residue"
        elif tag in ("halted-self-exit", "halted-then-killed"):
            stranded = len(inv.get("stranded") or [])
            ambiguous = len(inv.get("inFlight") or [])
            ending = ("and died where it stood" if tag == "halted-self-exit"
                      else "and was then killed")
            note = (f"HALTED at its own crossing seams (no new crossing "
                    f"dispatched) {ending}; {stranded} entr"
                    f"{'y' if stranded == 1 else 'ies'} STRANDED, "
                    f"{ambiguous} crossing{'' if ambiguous == 1 else 's'} AMBIGUOUS")
        elif tag == "killed-no-seam":
            note = (f"SIGKILLed at once: the {tier} tier has NO E-Stop seam, so "
                    f"it kept dispatching crossings until it died — residue UNKNOWN")
        else:
            note = (f"SIGKILLed after {_estop_halt_window():g}s without naming an "
                    f"inventory — residue UNKNOWN")
        for cname in (roster[pname].get("components") or []) or ["(no components)"]:
            rows.append((cname, pname, tier, note))
    lines.append(f"  components left UN-TORN-DOWN ({len(rows)}):")
    width = max((len(r[0]) for r in rows), default=1)
    for cname, pname, tier, note in rows:
        lines.append(f"    {cname:<{width}}  process {pname}  tier {tier}")
        lines.append(f"    {'':<{width}}  {note}")

    residue: list[str] = []
    unknown: list[str] = []
    for pname in roster:
        tier = _canonical_backend(backends.get(pname, "py"))
        tag = disposition.get(pname, "killed-silent")
        if tag == "exited":
            continue
        if tag in ("halted-self-exit", "halted-then-killed"):
            inv = inventories.get(pname) or {}
            for entry in list(inv.get("inFlight") or []) + list(inv.get("stranded") or []):
                residue.append(
                    f"    {pname}/{entry.get('component') or '?'}  "
                    f"{entry.get('kind')}  {entry.get('method') or '-'}  "
                    f"outcome {entry.get('outcome')}"
                    + (f"  [seq {entry['seq']}]" if entry.get("seq") is not None else ""))
            if not (inv.get("inFlight") or inv.get("stranded")):
                residue.append(f"    {pname}  (nothing was registered — no residue)")
        else:
            unknown.append(
                f"    {pname}  UNKNOWN  the {tier} tier named no inventory; "
                f"whatever it held is still held and still owed")
    lines.append("")
    lines.append(f"  outstanding residue ({len(residue) + len(unknown)} lines, "
                 f"{len(unknown)} of them UNKNOWN):")
    lines.extend(residue + unknown)
    if not (residue or unknown):
        lines.append("    (none)")
    lines.extend([
        "",
        "  Every handle those processes held — descriptors, pool connections,",
        "  leases — went away with the process, not with an inverse: nothing",
        "  that had an external effect was undone. That is the trade the",
        "  button makes (docs/design/443-estop.md).",
        "",
        "  The instance is DEAD; there is no resume (item 443, open question 3).",
        "  Reconcile with: revl recover --wal <file>",
        "  Read the durable inventory with: revl estop --report --wal <file>",
    ])
    return "\n".join(lines)


def _placement_tables(placement: dict, ir: dict, seat_env):
    """`(placement, config, problem)`: the tier-expanded placement and the
    per-component config tables every spec is cut from. `seat_env` is the run's
    `--env` step (issue #4035), or None without `--env`; it runs only on a
    placement that expanded."""
    placement, problem = expand_tiers(placement, [c["name"] for c in ir.get("components") or []])
    config = placement.get("config") or {}
    if seat_env and not problem:
        config, problem = seat_env(ir, config)
    return placement, config, problem


def run_placement(files, placement_path: str, once: bool = False,
                  estop_latch: str | None = None, wal: str | None = None,
                  providers: str | None = None, seat_env=None) -> int:
    # item 443: the operator E-Stop. `--estop-latch FILE` (or the ambient
    # REVL_ESTOP_LATCH) arms it; UNARMED is the default, and a placement that
    # never arms one runs byte-identically to the pre-443 conductor — no
    # watcher thread, no latch read, no change to any teardown path.
    estop_latch = latch_path(estop_latch)
    # issue #3198: resolve the composition roots HERE, in the conductor. A
    # container-sandboxed process re-compiles these exact paths inside its
    # boundary, and the driver mounts the files themselves rather than the
    # directories that hold them; absolute roots are what let that compile
    # resolve with the conductor's working directory unmounted.
    files = [os.path.abspath(str(f)) for f in files]
    compile_report: dict = {}
    try:
        ir = compile_files(files, report=compile_report)
    except RevlError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    # issue #3198: the exact FILES a container-sandboxed body may read to
    # re-compile its own composition: the roots plus every file that compile
    # read from disk (`use` dependencies, and every host file a ref, asset or
    # body read). The driver mounts each one read-only on its own; no directory
    # is mounted, so the body cannot read beside them (the envelope never
    # granted that).
    sandbox_files = sorted({os.path.abspath(str(f)) for f in files}
                           | set(compile_report.get("disk_reads") or {})
                           | set(compile_report.get("host_file_reads") or ()))

    placement = _load_placement(placement_path)
    # item 363: a `[tiers]` / `default_tier` manifest declares a backend tier
    # per component and is expanded here into the equivalent synthesized
    # `[processes]` topology (one process per distinct tier). A classic
    # `[processes]` manifest is returned unchanged, so everything below runs
    # identically and is byte-identical for existing placements.
    placement, config, problem = _placement_tables(placement, ir, seat_env)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1
    processes = placement.get("processes") or {}
    # composition-wide seam-deadline default; a process may override it, and a
    # process may set per-operation deadlines (docs/seam-deadlines.md).
    default_deadline = placement.get("seam_deadline", DEFAULT_SEAM_DEADLINE)
    if not processes:
        print("error: placement has no [processes]", file=sys.stderr)
        return 1

    components = {c["name"]: c for c in ir.get("components") or []}

    # issue #4253: a config value the field cannot take is refused here too,
    # before any process is spawned
    placed, problem = _placed_components(processes, components)
    problem = problem or _unfit_placed(ir, config, placement_path, placed, processes)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1

    # runtimes before processes: an unrunnable backend is a diagnostic here,
    # not a traceback per child a second later (an unknown backend name is
    # reported by the spec loop below, so it is not preflighted).
    backends_used = {_canonical_backend(pconf.get("backend", "py"))
                     for pconf in processes.values()} & set(KNOWN_BACKENDS)
    problem = _preflight(backends_used, files, placement_path, once)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 3

    def merged(cnames, which):  # union of components' provides/requires (key -> service)
        out: dict[str, str] = {}
        for cname in cnames:
            out.update(components[cname].get(which) or {})
        return out

    provides = {p: merged(pc.get("components") or [], "provides") for p, pc in processes.items()}
    requires = {p: merged(pc.get("components") or [], "requires") for p, pc in processes.items()}
    owner = {key: p for p, keys in provides.items() for key in keys}
    methods = {name: list((svc.get("methods") or {}).keys()) for name, svc in (ir.get("services") or {}).items()}
    # `async fn` operations must forward across a seam as awaitables, so a
    # chained async provide (`async fn hit(k) = cache.get(k)`) that emits
    # `await cache.get(k)` resolves the cross-seam value instead of awaiting a
    # bare str (item 331). Read the async subset off the service declaration.
    async_methods = {
        name: [m for m, spec in (svc.get("methods") or {}).items() if spec.get("async")]
        for name, svc in (ir.get("services") or {}).items()
    }
    key_service: dict[str, str] = {}
    for comp in components.values():
        key_service.update(comp.get("provides") or {})
        key_service.update(comp.get("requires") or {})
    # key -> the component (in THIS composition) that provides it. Seam 2 (item
    # 337) stamps this onto every same-composition proxy entry below, so the
    # consuming process can re-admit its provider against its own manifest at
    # boot without any new transport.
    key_component: dict[str, str] = {}
    for cname, comp in components.items():
        for key in (comp.get("provides") or {}):
            key_component[key] = cname
    load_order = (ir.get("manifest") or {}).get("loadOrder") or [c["name"] for c in ir["components"]]
    # §46: the manifest entries carry the G3 inject/provides structure the
    # per-process activation DAG is reconstructed from (docs/parallel-activation.md).
    manifest_entries = (ir.get("manifest") or {}).get("components") or []

    # 0700 by construction (mkdtemp), so the sockets under it are reachable
    # by this user only; removed again in the `finally` below.
    tmp = Path(tempfile.mkdtemp(prefix="revl_placement_"))
    sockets = {p: str(tmp / f"{p}.sock") for p in processes}

    def abort(message: str, code: int = 1) -> int:
        """Report and bail out without leaving the placement dir behind."""
        print(f"error: {message}", file=sys.stderr)
        shutil.rmtree(tmp, ignore_errors=True)
        return code

    # --- capability/realm-aware host placement (item 119): a host may declare
    # the capabilities it offers and the realm it is pinned to; a component is
    # refused on a host that lacks a capability it needs or that is pinned to a
    # foreign realm. Both come from the placement toml + the realms already in
    # the IR — no `.rvl` source change. Purely additive: a placement that
    # declares neither validates trivially and is byte-identical (below is a
    # no-op then). docs/capability-realm-placement.md.
    required_caps = _required_capabilities(placement)
    unknown_caps = sorted(c for c in required_caps if c not in components)
    if unknown_caps:
        return abort(f"[capabilities] names unknown component(s): {', '.join(unknown_caps)} "
                     f"(known: {', '.join(sorted(components))})")
    cap_realm_problem = capability_realm_diagnostic(processes, ir, required_caps)
    if cap_realm_problem:
        return abort(cap_realm_problem)

    # --- named-instance placement (item 10, the placement horizon): a process
    # may name instance ADDRESSES (`instances = ["Spawner/name", ...]`) it hosts,
    # validated as a pure read against the manifest's `named_instances` index. A
    # malformed / unknown / double-placed address is one diagnostic here, before
    # anything spawns. Additive: a placement with no `instances` key is a no-op
    # (docs/design-v2-instances.md). Runtime honour is the deferred cross-tier
    # port; the placement is recorded + gated here.
    inst_problem = named_instance_placement_diagnostic(processes, ir)
    if inst_problem:
        return abort(inst_problem)

    # --- sandbox placement (item 411, Slice 1): a process may declare an
    # isolation boundary + fs/net envelope, either as `[processes.<p>.sandbox]`
    # (validated here) or via the `[tiers]`-form `[sandbox]` sugar (already
    # split into `sandbox_<component>` processes by expand_tiers, carrying the
    # raw table; normalized here uniformly). The `[sandbox.needs]` table is
    # form-independent. Purely additive: a placement with no sandbox surface
    # builds `sandboxes = {}` and every 411 step below is a no-op.
    sandboxes: dict[str, dict] = {}
    for pname, pconf in processes.items():
        sb_raw = pconf.get("sandbox")
        if sb_raw is None:
            continue
        normalized, sb_err = _normalize_sandbox_table(sb_raw)
        if sb_err:
            return abort(f"process {pname!r} [sandbox]: {sb_err}")
        sandboxes[pname] = normalized
    sandbox_needs = (placement.get("sandbox") or {}).get("needs") or {}

    # --- attested-TEE placement (item 475, issue #827): a process may DEMAND
    # that it run inside an approved enclave (`[processes.<p>.attest]` with
    # `requires = "attested_tee"`), a word in the placement vocabulary rather
    # than prose. A malformed table is refused by name here, and so is a
    # well-formed demand this build cannot satisfy: the conductor places a
    # process on the planning host, so it can produce no enclave evidence and
    # must refuse rather than run an attested placement unattested. Purely
    # additive: a placement with no `[attest]` table is a no-op here.
    tee_problem = tee_placement_diagnostic(placement)
    if tee_problem:
        return abort(tee_problem)

    # --- general placement constraints (`memory_mib`, `outbound_network`):
    # refused before anything spawns; a no-op without them (see the helper).
    constraint_problem = placement_constraint_diagnostic(placement, ir)
    if constraint_problem:
        return abort(constraint_problem)

    # --- plan-time residency (item 515, issue #1189 §11.6 item 1): a host
    # whose arm wrote `prefer resident` is scheduled against what its server
    # reports holding NOW, which is what makes that clause rank instead of
    # merely declaring. Read only when `--providers` names the bindings AND an
    # arm this placement schedules opted in, so a placement that does not use
    # the clause asks no server and schedules exactly as it did. A server that
    # cannot be asked is a refusal here, before anything spawns.
    residency, residency_problem = _plan_time_residency(files, processes,
                                                        providers, ir)
    if residency_problem:
        return abort(residency_problem)

    # --- model scheduling (item 515, slice S4): a process may declare the
    # devices it offers (`[[processes.<p>.devices]]`), and every routed model
    # action of a component placed there is scheduled onto one of its declared
    # candidates. No candidate fitting is a refusal here, before anything
    # spawns. A composition with no `route model` block schedules nothing and
    # prints nothing (docs/model-scheduling.md).
    model_problem, model_handoffs = _model_schedules(files, processes,
                                                     residency)
    if model_problem:
        return abort(model_problem)

    # --- model hosts (item 515 S2, over issue #1461's adapters): with
    # `--providers FILE`, a key whose service is a model service and that no
    # component provides is served INSIDE each process that requires it, by a
    # model host loading its managed roles on the devices just scheduled. The
    # configuration is checked here, before anything spawns. Without the flag
    # nothing changes: such a key is still "provided by no process".
    model_served: dict = {}
    model_loads: dict = {}
    if providers:
        model_problem, model_served, model_loads = _model_host_plan(
            ir, files, providers, processes, requires, model_handoffs)
        if model_problem:
            return abort(model_problem)

    if placement.get("report_colocation"):
        for advice in colocation_advice(processes, placed, ir):
            print(f"  co-location: {advice}", flush=True)

    # --- network placement (item 56): a seam whose provider process declares an
    # `address` crosses TCP + mutual TLS instead of a local UDS. Identity per
    # process comes from the operator model (item 55). Every other seam stays a
    # local UDS (default, no cert; full back-compat). docs/network-placement.md.
    addresses: dict[str, tuple[str, int, float | None]] = {}
    identities: dict[str, str] = {}
    explicit_tls: dict[str, dict] = {}
    # item 118 §1.4b: the identities a NETWORK provider declares may call it.
    # `None` means "not declared", which is a different thing from `[]`
    # ("only this placement's own consumers") — see the validation below.
    declared_peers: dict[str, list[str]] = {}
    for pname, pconf in processes.items():
        addr = pconf.get("address")
        if addr:
            if addr.get("host") is None or addr.get("port") is None:
                return abort(f"process {pname!r} `address` needs both host and port")
            addresses[pname] = (str(addr["host"]), int(addr["port"]), addr.get("rtt_ms"))
        praw = pconf.get("peers")
        if praw is not None:
            if not isinstance(praw, list) or any(not isinstance(x, str) for x in praw):
                return abort(f"process {pname!r} `peers` must be a list of identity "
                             "strings (the mTLS identities allowed to call this "
                             "network seam)")
            declared_peers[pname] = [str(x) for x in praw]
        tconf = pconf.get("tls") or {}
        if tconf.get("identity"):
            identities[pname] = str(tconf["identity"])
        if tconf.get("cert"):
            missing = [k for k in ("key", "ca", "identity") if not tconf.get(k)]
            if missing:
                return abort(f"process {pname!r} [tls] gives `cert` but not {', '.join(missing)}")
            explicit_tls[pname] = {"cert": tconf["cert"], "key": tconf["key"],
                                   "ca": tconf["ca"], "identity": tconf["identity"]}

    # --- effect-correlation guard (item 118 S1 / roadmap 421 F8): every local
    # UDS seam gets a `revl.deploy.CorrelationGuard` the way bridge.py's own
    # `peer_identity()` docstring says it should, namely "a correlation guard
    # authenticates the peer by its own per-process secret alone". Each process
    # gets a peer identity (its declared [tls] identity when it has one, the
    # same item-55 identity a network process presents, else its own process
    # name, unique within this placement) and a fresh per-process secret; the
    # conductor is the only party that ever holds every secret at once, same as
    # it is for TLS key material. Scoped to LOCAL sockets only: a network
    # provider (`[processes.*].address`) may also be reachable by an item-151
    # remote consumer this placement never enumerates, so wiring a guard there
    # from this table alone could refuse a legitimate caller it knows nothing
    # about; that stays a follow-on, not a regression this fix can introduce.
    correlation_identity = {pname: identities.get(pname, pname) for pname in processes}
    correlation_secret = {pname: secrets.token_bytes(32) for pname in processes}
    composition_id = canonical_hash(ir)

    def _network_correlation(pname: str) -> dict:
        """item 118 §1.4b: what a NETWORK consumer stamps on every crossing —
        its own item-55 identity (the same one its certificate carries) and the
        composition it is scoped to, and NO SECRET.

        There is nothing to distribute, which is the whole point: the receiving
        `TransportReplayGuard` scopes dedup by the identity the mTLS handshake
        proved and only reads `composition_id`/`generation`/`idempotency_key`
        off this envelope. A consumer in another composition, under another
        conductor, stamps the same shape from its own certificate and is
        deduplicated exactly the same way — no key it cannot hold, so no
        legitimate caller refused."""
        return {"composition_id": composition_id,
                "peer_identity": correlation_identity[pname]}
    # provider -> the local (UDS) consumers of its keys, mirroring exactly the
    # branch below that assigns `entry["socket"]` (never a network or remote
    # entry), so the two stay in lockstep by construction.
    uds_consumers: dict[str, set[str]] = {}
    for _cname in processes:
        for _key in requires.get(_cname, {}):
            if _key in provides.get(_cname, {}):
                continue
            _host = owner.get(_key)
            if _host is None or _host in addresses:
                continue
            uds_consumers.setdefault(_host, set()).add(_cname)

    # --- two-composition topology (item 151): a `[remotes.<key>]` names a seam
    # whose provider lives in a *separate* composition, on its own placement —
    # item 56's stated non-goal made reachable ("the provider runs its own
    # placement on its own machine"; docs/network-placement.md "Non-goals"). This
    # composition declares only `service <service>` (the interface) and reaches
    # the provider **by address alone**: it never names the provider component,
    # never shares its IR, and — the point of the decoupling — its own IR never
    # carries the provider's `@py` externs (e.g. the `compile_files` gate). So a
    # remote seam is a network seam with no local owner, wired straight to the
    # declared machine over the same TCP+mTLS transport (docs/network-path.md).
    services = ir.get("services") or {}
    remote_specs: dict[str, dict] = {}
    for key, rconf in (placement.get("remotes") or {}).items():
        rhost, rport, rservice = rconf.get("host"), rconf.get("port"), rconf.get("service")
        if rhost is None or rport is None:
            return abort(f"remote {key!r} needs both host and port")
        if not rservice:
            return abort(f"remote {key!r} needs a `service` (the interface it reaches)")
        if rservice not in services:
            return abort(f"remote {key!r} names service {rservice!r}, which this "
                         "composition does not declare — a consumer reaches a "
                         "remote only through a `service` it holds the interface for")
        if key in owner:
            return abort(f"remote {key!r} is also provided by local process "
                         f"{owner[key]!r}; a key is either local or remote, not both")
        if not any(key in requires[p] and key not in provides[p] for p in processes):
            return abort(f"remote {key!r} is required by no process in this placement")
        # SNI for the mTLS handshake: it must match a SAN on the remote's leaf.
        # Defaults to the host, but a loopback IP is not a legal TLS servername
        # (node refuses `servername: 127.0.0.1`), so a remote on an IP host names
        # the DNS SAN its cert carries (`server_hostname = "localhost"`).
        remote_specs[key] = {"service": rservice, "host": str(rhost),
                             "port": int(rport), "rtt_ms": rconf.get("rtt_ms"),
                             "server_hostname": str(rconf.get("server_hostname", rhost))}

    # --- the process graph must be acyclic (roadmap item 171,
    # docs/design/438-petri-reachability.md §5.2/§8.1). G3 proved the COMPONENT
    # graph acyclic; the partition above quotients that graph, and a quotient of
    # a DAG can have a cycle. `_process_runner.run` wires every proxy before it
    # serves, so a cycle of processes is a cycle of boot-time waits and nothing
    # ever listens. Checked here, once `owner` and `remote_specs` are both known
    # (a `[remotes]` key is another composition and is excluded), and before any
    # TLS material is minted or any child is spawned — a `revl plan`-time
    # refusal rather than five seconds into a boot.
    problem = process_cycle_refusal(requires, provides, owner, placed, components,
                                    remote_keys=set(remote_specs),
                                    placement_path=placement_path)
    if problem:
        return abort(problem)

    # which processes take part in a network seam (as provider or consumer)?
    network_processes: set[str] = set(addresses)  # a provider serves remotely
    # network provider -> the consumers of its keys that live in THIS placement.
    # These are the only callers a network provider can enumerate: an item-151
    # cross-composition consumer holds only an address and never appears here,
    # which is exactly why the peer set has to be DECLARED and cannot be derived.
    net_consumers: dict[str, set[str]] = {}
    for pname in processes:
        for key in requires[pname]:
            if key in provides[pname]:
                continue
            if owner.get(key) in addresses:
                network_processes.add(pname)          # this consumer crosses TCP
                network_processes.add(owner[key])     # to that provider
                net_consumers.setdefault(owner[key], set()).add(pname)
            elif key in remote_specs:
                network_processes.add(pname)          # this consumer dials a remote

    # identity per process (item 55): every network process must name one, and —
    # when an operator profile is configured — it must be a declared operator.
    profile_path = placement.get("operator_profile")
    allowed_identities: set[str] | None = None
    if profile_path:
        try:
            allowed_identities = _operator_identities(profile_path)
        except (RevlError, OSError, ValueError) as exc:
            return abort(f"cannot load operator_profile {profile_path!r}: {exc}")
    for pname in sorted(network_processes):
        if pname not in identities:
            return abort(
                f"process {pname!r} takes part in a network seam but declares no "
                f'identity — add [processes.{pname}.tls] identity = "..." (a '
                "network seam must present a per-process identity; item 56)")
        if allowed_identities is not None and identities[pname] not in allowed_identities:
            return abort(
                f"process {pname!r} identity {identities[pname]!r} is not a declared "
                f"operator in {profile_path!r} (identity per process is issued by "
                "the operator model, item 55)")
        if processes[pname].get("seam_deadline", default_deadline) is None:
            return abort(
                f"process {pname!r} takes part in a network seam but its "
                "seam_deadline is null — a network round-trip needs a deadline "
                "(item 54); set seam_deadline or leave it at the default")
        # The two sides of a network seam ship on different runners, so the
        # backend rule is per-role, not blanket (item 149):
        #   * the *provider* (the process that declares an `address` and serves
        #     its keys over the mTLS listener) runs `asyncio.start_server` +
        #     mutual TLS — that serve side is py-only in this cut, so a network
        #     provider must be py;
        #   * the *consumer* only dials that listener. The py runner and the
        #     node/ts runner both speak the TCP+mTLS *client* now
        #     (backends/typescript/bridge.ts::makeProxy grew a network endpoint),
        #     so a node/ts consumer is allowed over the network path. The
        #     rust/go/java runners still read only the local `socket` form, so a
        #     network consumer on those tiers is still refused.
        pbackend = _canonical_backend(processes[pname].get("backend", "py"))
        is_network_provider = pname in addresses
        if is_network_provider and pbackend != "py":
            return abort(
                f"process {pname!r} serves a network seam (it declares an "
                f"`address`) but is on the {pbackend} backend — the TCP+mTLS "
                "listener (item 56) is py-only in this cut; a network *provider* "
                "must be a py process")
        if not is_network_provider and pbackend not in ("py", "node"):
            return abort(
                f"process {pname!r} consumes a network seam but is on the "
                f"{pbackend} backend — the TCP+mTLS client ships on the py and "
                "node/ts runners (item 149); the rust/go/java runners read only "
                "the local `socket` form, so put the consumer on py or node/ts, "
                "or give it a local UDS seam")

    # --- item 118 §1.4b: the peer plane a TCP+mTLS seam CAN carry.
    #
    # `CorrelationGuard` (the UDS seam's guard) authenticates a caller by a
    # per-boot secret this conductor minted and handed to its own children. A
    # network provider may also be dialled by an item-151 cross-composition
    # consumer running under a DIFFERENT conductor, which can never hold that
    # secret, so demanding a sealed envelope over the network refuses the
    # legitimate caller rather than the stranger. What mTLS does prove — with a
    # CA-signed key, per session — is WHO is calling; what was missing is a
    # closed set to check that against, because `CERT_REQUIRED` against a shared
    # CA answers every identity that CA ever signed. `peers` is that set.
    #
    # It is DECLARED, never derived: this placement cannot enumerate the
    # consumers that live in other compositions, and a set derived from the ones
    # it can see would lock them out. The declared list is unioned with this
    # placement's own network consumers of the provider so an operator naming an
    # external peer does not have to restate the local ones (and cannot lock
    # them out by forgetting). An explicit empty list is therefore meaningful:
    # "only this composition's own consumers".
    peer_allowlist: dict[str, tuple[str, ...]] = {}
    for pname in sorted(declared_peers):
        if pname not in addresses:
            return abort(
                f"process {pname!r} declares `peers` but no `address` — a peer "
                "allowlist is the admission check on a network (TCP+mTLS) seam's "
                "mTLS peer identity; a local UDS seam is admitted by the item-118 "
                "correlation guard instead, whose peer set is derived, not declared")
        if allowed_identities is not None:
            for ident in declared_peers[pname]:
                if ident not in allowed_identities:
                    return abort(
                        f"process {pname!r} allows peer identity {ident!r}, which is "
                        f"not a declared operator in {profile_path!r} (identity per "
                        "process is issued by the operator model, item 55)")
    for pname in sorted(addresses):
        if pname not in declared_peers:
            continue
        admissible = set(declared_peers[pname])
        admissible |= {identities[q] for q in net_consumers.get(pname, set())}
        if not admissible:
            return abort(
                f"process {pname!r} declares `peers = []` and no process in this "
                "placement consumes its keys over the network, so no caller could "
                "ever be admitted — name the identities that may call it, or drop "
                "`peers` and accept the reported UNVERIFIED admission level")
        peer_allowlist[pname] = tuple(sorted(admissible))

    # certificate material for every network identity: minted loopback *test*
    # certs when `generate_test_certs`, else the explicit paths each [tls] gave.
    certs: dict[str, dict] = {}
    if network_processes:
        want = {identities[p] for p in network_processes}
        if placement.get("generate_test_certs"):
            hosts = tuple(sorted({h for h, _, _ in addresses.values()}
                                 | {"127.0.0.1", "localhost"}))
            try:
                minted = generate_seam_certs(tmp / "certs", want, hosts)
            except RuntimeError as exc:
                return abort(str(exc))
            certs = {p: minted[identities[p]] for p in network_processes}
        else:
            for p in sorted(network_processes):
                if p not in explicit_tls:
                    return abort(
                        f"process {p!r} is on a network seam but supplies no TLS "
                        f"material — give [processes.{p}.tls] cert/key/ca/identity, or "
                        "set generate_test_certs = true for loopback test certs")
                certs[p] = explicit_tls[p]

    def _sni(host: str, tls: dict) -> str:
        # SNI (TLS servername) must be a DNS name: node — and RFC 6066 — refuse
        # an IP literal as a servername even when the leaf carries it as an IP
        # SAN, so a loopback address handed through raw fails the handshake
        # (item 152; the same trap the [remotes] path already dodges). An
        # explicit [tls] server_hostname wins; else an IP host names the DNS SAN
        # the minted certs always carry ("localhost"); a real DNS host is used
        # as-is.
        if tls.get("server_hostname"):
            return str(tls["server_hostname"])
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host
        return "localhost"

    def _serve_endpoint(pname: str) -> dict:
        host, port, _ = addresses[pname]
        return {"host": host, "port": port,
                "tls": {**certs[pname], "server_hostname": _sni(host, certs[pname])}}

    def _proxy_endpoint(consumer: str, host_proc: str) -> tuple[dict, float | None]:
        host, port, rtt = addresses[host_proc]
        return ({"host": host, "port": port,
                 "tls": {**certs[consumer], "server_hostname": _sni(host, certs[consumer])}}, rtt)

    # (consumer, key, host, port, configured_rtt) for the latency report below
    net_seams: list[tuple[str, str, str, int, float | None]] = []
    # item 118 §1.4b: the peer-admission level each serving process ACHIEVED,
    # reported by the conductor below. Built in the spec loop so it can only say
    # what was actually wired into a spec.
    seam_admissions: list[SeamAdmission] = []

    # base specs (backend-neutral)
    specs: dict[str, dict] = {}
    backends: dict[str, str] = {}
    # item 337 seam identity: the gate SURFACE that admitted these components.
    # The conductor compiled once, so every crossing was admitted by this one
    # reference gate; each Seam-2-eligible proxy carries it, and the receiving
    # process refuses a crossing whose declared gate `api` differs from its own
    # (`_process_runner._gate_surface_compatible`) so two ends that do not cover
    # the same surface never trust each other's agreement. On a homogeneous py
    # fleet both ends share one install, so this matches and changes nothing.
    seam_gate_version = _seam_gate_version()
    # item 337 Seam 2: a proxy entry's "backend" names its PROVIDER's tier,
    # which may be a process not yet reached by the per-process loop below (it
    # builds `backends` incrementally, in `processes` insertion order, while it
    # ALSO builds that same process's proxies against every OTHER process's
    # backend). Populate `backends` for every process up front so a proxy
    # entry can always resolve its provider's tier regardless of declaration
    # order; the per-process loop's own assignment below is then just a
    # harmless re-affirmation (and still owns the backend validation/abort).
    for _pname, _pconf in processes.items():
        _backend = _canonical_backend(_pconf.get("backend", "py"))
        if _backend in KNOWN_BACKENDS:
            backends[_pname] = _backend
    for pname, pconf in processes.items():
        backend = _canonical_backend(pconf.get("backend", "py"))
        if backend == "wasm" or pconf.get("backend") == "wasm":
            return abort(f"process {pname!r} is on the `wasm` tier, which is not a "
                         "placement tier: no wasm placement runner, bridge client, "
                         "or stub exists on the substrate (a wasm placement runner "
                         "is a separately designed follow-on). Place native "
                         "components on `rust` or `go`.")
        if backend not in KNOWN_BACKENDS:
            return abort(f"process {pname!r} has unsupported backend {pconf.get('backend')!r} "
                         f"({', '.join(KNOWN_BACKENDS)})")
        backends[pname] = backend
        # this process's seam-deadline default + optional per-operation map. Each
        # proxy carries them so a wedged provider breaches the deadline as a
        # distinguishable SeamDeadline rather than blocking the consumer forever.
        p_deadline = pconf.get("seam_deadline", default_deadline)
        p_deadlines = {m: float(s) for m, s in (pconf.get("seam_deadlines") or {}).items()}
        proxies: dict[str, dict] = {}
        for key, service in requires[pname].items():
            if key in provides[pname] or key in model_served:
                continue
            host = owner.get(key)
            if host is None and key not in remote_specs:
                return abort(f"key {key!r} required by {pname!r} is provided by no process")
            entry = {"methods": methods.get(service, []), "service": service,
                     "async_methods": async_methods.get(service, []),
                     "deadline": p_deadline}
            if key in remote_specs:
                # a remote seam (item 151): the provider is a *separate*
                # composition on its own placement, reached by address alone.
                # The consumer presents its own mTLS identity/CA (certs[pname])
                # and verifies the remote against the same CA — the shared trust
                # root two independent placements agree on out of band; there is
                # no local process to own the key. Deliberately NO
                # `component`/`backend` here: this key is not a component of
                # THIS composition's `running_ir`, so it is not Seam-2 eligible
                # (design doc 337, "Seam 3: the remote handoff" — a different,
                # deferred seam with its own trust-anchor requirement).
                rs = remote_specs[key]
                entry["endpoint"] = {"host": rs["host"], "port": rs["port"],
                                     "tls": {**certs[pname],
                                             "server_hostname": rs["server_hostname"]}}
                entry["latency_ms"] = rs["rtt_ms"]
                entry["remote"] = True
                entry["correlation"] = _network_correlation(pname)
                net_seams.append((pname, key, rs["host"], rs["port"], rs["rtt_ms"]))
            elif host in addresses:
                # a network seam: point the proxy at the machine over TCP+mTLS,
                # and record its latency class (the configured RTT; the conductor
                # also measures a real number once the provider is up, below).
                endpoint, rtt = _proxy_endpoint(pname, host)
                entry["endpoint"] = endpoint
                entry["latency_ms"] = rtt
                ehost, eport, _ = addresses[host]
                net_seams.append((pname, key, ehost, eport, rtt))
                # item 337 Seam 2: this is still the SAME composition, just
                # network-distributed, so the consumer holds its provider's
                # source (`spec["files"]`) and can re-admit it at boot.
                entry["component"] = key_component.get(key)
                entry["backend"] = backends.get(host)
                entry["gate_version"] = seam_gate_version
                entry["correlation"] = _network_correlation(pname)
            else:
                entry["socket"] = sockets[host]
                # item 337 Seam 2: the provider's admissible identity, so the
                # consuming process can re-admit it against its own running
                # manifest before wiring the proxy (`_process_runner.py`,
                # `_boot_wiring_decision`) — the landed repoint seam
                # (`swap_admission`) moved one event earlier, no new transport.
                entry["component"] = key_component.get(key)
                entry["backend"] = backends.get(host)
                entry["gate_version"] = seam_gate_version
                # item 118 S1 / roadmap 421 F8: what THIS consumer needs to seal
                # a correlation envelope on every call, namely its own identity
                # and secret, plus the composition it is scoped to. The
                # provider's matching secret table is built below from
                # `uds_consumers`.
                entry["correlation"] = {
                    "composition_id": composition_id,
                    "peer_identity": correlation_identity[pname],
                    "secret": correlation_secret[pname].hex(),
                }
            if p_deadlines:
                entry["deadlines"] = dict(p_deadlines)
            proxies[key] = entry
        serve_keys = [k for k in provides[pname] if any(k in requires[q] and q != pname for q in processes)]
        if pname in addresses:
            # a network provider serves its full provided surface — remote
            # consumers live in other placements and are not enumerable here.
            serve_keys = list(provides[pname])
        own = [c for c in load_order if placed.get(c) == pname]
        # F4: a process gets only the config of the components IT hosts, and only
        # the `@ts ref` hash-checks for the externs ITS slice reaches — never the
        # whole [config] table (a `[config.ControlPlane] db_url = "...secret..."`
        # must not be delivered to a tier that hosts no reader of it) nor every
        # extern's refs (a node process must not hash-check refs for externs it
        # does not host). A process hosting every component gets the full slice
        # back, so a single-process placement is byte-identical.
        own_config = {c: config[c] for c in own if c in config}
        spec = {
            "name": pname,
            "backend": backend,
            "files": [str(f) for f in files],
            "components": own,
            # §46: the intra-process dependency edges, reconstructed from the
            # compiler's G3 inject/provides structure (not discovered at
            # runtime). The runner activates independent branches concurrently
            # and serializes only along these edges. Cross-process edges are
            # already resolved as proxies before local activation, so they are
            # (correctly) absent here. docs/parallel-activation.md. That
            # resolution is what makes the PROCESS graph a boot-order wait
            # relation of its own, which is why `process_cycle_refusal` above
            # has already proved it acyclic (item 171).
            "depends": local_prereqs(manifest_entries, subset=own),
            "config": own_config,
            "provides": list(provides[pname]),
            "proxies": proxies,
            "probe": pconf.get("probe") or [],
            # item 396 option B / 410: the two host-ref roots the node runner
            # joins a `@ts ref` against, plus the per-ref hash-check list. 396(B)
            # set NEITHER under placement (a pre-existing gap for user refs); 410
            # fixes it for the stdlib kind (self-derived by the runner too) and in
            # passing for the user kind. Built by `host_ref_pins`, which the swap
            # path calls too so the pins survive a re-host (see `do_swap`).
            **host_ref_pins(ir, own, files),
        }
        if backend == "node":
            # issue #1566: the declared types the node runner decodes seam
            # values by (an `Int` arrives as a JSON number and must become a
            # `bigint`). Absent on every other tier's spec.
            key_services = dict(provides[pname])
            key_services.update({k: e["service"] for k, e in proxies.items()})
            spec["typing"] = seam_typing(ir, key_services)
            try:
                spec["intConfig"] = int_config_text(ir, own_config)
            except IntConfigRefusal as exc:
                return abort(str(exc), 2)
        if pname in model_handoffs:
            # item 515: this host's model schedule, re-derived and installed
            # by the child before any component activates. Absent for a host
            # that routes no model action, so its spec is unchanged.
            spec["modelSchedule"] = model_handoffs[pname]
        model_keys_here = sorted(k for k in requires[pname] if k in model_served)
        if model_keys_here:
            # item 515 S2: the child binds these keys to model hosts from the
            # same configuration, checked again there, and loads each managed
            # role on this host's scheduled device before anything activates.
            spec["providers"] = str(Path(providers).resolve())
        if serve_keys:
            # `methods` is the stub's allowlist: the operations the *service
            # declaration* admits for each exported key, read off the IR. The
            # stub refuses anything else, so the served surface is exactly the
            # enumerable one (G8), matching what the proxy side forwards.
            serve_spec = {
                "keys": serve_keys,
                "methods": {k: methods.get(provides[pname][k], []) for k in serve_keys},
            }
            if pname in addresses:
                serve_spec["endpoint"] = _serve_endpoint(pname)
                # item 118 §1.4b: the closed peer set, when the placement
                # declared one. Names only — no secret crosses a composition
                # boundary, which is what lets this hold where the correlation
                # guard cannot.
                # item 118 §1.4b: freshness, keyed on the identity the mTLS
                # handshake proved. Installed on EVERY network seam, with or
                # without an allowlist, because it holds no secret and so
                # refuses no legitimate caller: a crossing that carries no
                # idempotency key is dispatched exactly as before, and a
                # cross-composition consumer under another conductor stamps the
                # same unsealed envelope from its own certificate.
                serve_spec["replay"] = {"per_peer": REPLAY_WINDOW_PER_PEER,
                                        "max_peers": REPLAY_WINDOW_PEERS}
                window = (f"replays refused per proven identity over a bounded "
                          f"window ({REPLAY_WINDOW_PER_PEER} keyed crossings x "
                          f"{REPLAY_WINDOW_PEERS} peers); a crossing declaring no "
                          "idempotency key is not deduplicated")
                allow = peer_allowlist.get(pname)
                if allow:
                    serve_spec["peers"] = list(allow)
                    seam_admissions.append(SeamAdmission(
                        provider=pname, transport="tcp+mtls",
                        level=ADMISSION_PEER_BOUND,
                        detail="mTLS peer identity checked against the declared "
                               f"`peers` allowlist, and {window}. NOT sealed: an "
                               "off-placement peer cannot hold this boot's "
                               "correlation secret, so the envelope is "
                               "authenticated by the transport, not by an HMAC",
                        peers=allow))
                else:
                    seam_admissions.append(SeamAdmission(
                        provider=pname, transport="tcp+mtls",
                        level=ADMISSION_UNVERIFIED,
                        detail="mTLS proves WHICH identity is calling and "
                               f"{window}, but this placement declares no "
                               "`peers`, so every identity the shared CA signed "
                               f"is answered — add [processes.{pname}] "
                               "peers = [...] to close it"))
            else:
                serve_spec["socket"] = sockets[pname]
                # item 118 S1 / roadmap 421 F8: the secret table this provider
                # runs its `CorrelationGuard` on, one entry per LOCAL consumer of
                # these keys (`uds_consumers`, built above in lockstep with the
                # `entry["socket"]` branch). Never built for a network provider,
                # which may also answer an item-151 remote consumer this table
                # cannot enumerate.
                # A guard is installed ONLY when every local consumer of this
                # provider runs on a tier that actually SEALS a correlation.
                # Sealing is implemented in the python bridge alone today; the
                # ts, go and java bridges have no `correlation` parameter at
                # all, so a consumer on one of those tiers sends a pre-118
                # envelope and the guard refuses it as `malformed-envelope`.
                # Installing the guard in front of a caller that cannot satisfy
                # it does not harden the seam, it breaks it: that regressed the
                # py-java placement smoke. Same rule as the network case above,
                # namely never build a guard on an assumption that does not hold
                # for every caller it will judge.
                peers = uds_consumers.get(pname) or set()
                if peers and all(backends.get(q) in _CORRELATION_SEALING_TIERS
                                 for q in peers):
                    serve_spec["correlation"] = {
                        "composition_id": composition_id,
                        "peers": {correlation_identity[q]: correlation_secret[q].hex()
                                 for q in sorted(peers)},
                    }
                    seam_admissions.append(SeamAdmission(
                        provider=pname, transport="uds",
                        level=ADMISSION_SEALED,
                        detail="every caller authenticated by its own per-process "
                               "secret and replay-checked",
                        peers=tuple(sorted(correlation_identity[q] for q in peers))))
                elif peers:
                    unsealing = sorted({str(backends.get(q)) for q in peers}
                                       - set(_CORRELATION_SEALING_TIERS))
                    seam_admissions.append(SeamAdmission(
                        provider=pname, transport="uds",
                        level=ADMISSION_UNVERIFIED,
                        detail="a consumer runs on a tier whose bridge cannot seal "
                               f"a correlation envelope ({', '.join(unsealing)}), so "
                               "no guard is installed and any caller that reaches "
                               "the socket is answered"))
            spec["serve"] = serve_spec
        specs[pname] = spec

    import revl  # noqa: PLC0415
    src_dir = str(Path(revl.__file__).resolve().parents[1])
    # keep the inherited PYTHONPATH, but drop empty entries: an empty entry is
    # the *current directory* on the child's sys.path, which would let a stray
    # module in CWD shadow a real one.
    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([src_dir, *inherited])}
    if estop_latch:
        # The py child finds the latch here (`runtime.estop_latch_path`), so its
        # crossing seams refuse from the instant an operator arms it — the same
        # rendezvous single-process `revl run --estop-latch` uses. A child on a
        # tier with no E-Stop seam inherits the variable and ignores it, which
        # is exactly why `_halt_all` kills that population instead.
        env[LATCH_ENV] = estop_latch

    # per-backend build steps, done lazily and cached: the initial placement
    # builds every backend it uses, and a later `revl swap ... --to <backend>`
    # reuses those or builds a new target on demand (booting the candidate
    # provider in its own process on the target tier — roadmap §23 step 1).
    cleanup: list[str] = []
    built: dict[str, object] = {}

    def _backend_slice(backend: str, extra=()) -> dict:
        """The IR a tier's emitter sees: the placement slice of every component
        hosted on that backend (item 363). `extra` names a component being
        swapped onto the tier live, so its successor build contains it. A tier
        that hosts every component gets the full IR back byte-identical, so an
        existing (single-tier or all-same-tier) placement builds today's
        artifact unchanged."""
        comps = {c for c, p in placed.items() if backends.get(p) == backend}
        comps |= set(extra)
        return placement_slice(ir, comps)

    def ensure_backend(backend: str, extra=(), rebuild: bool = False) -> None:
        if backend in built and not rebuild:
            return
        sliced = _backend_slice(backend, extra)
        if backend == "node":
            module = _emit_ts_module(sliced, tmp)
            cleanup.append(module)
            built["node"] = module
        elif backend == "rust":
            built["rust"] = _build_rust(sliced, tmp)
        elif backend == "go":
            built["go"] = _build_go(sliced, tmp)
        elif backend == "java":
            java21_bin = _find_jdk21()
            cordis_classes = _find_cordis4j_classes()
            if java21_bin and cordis_classes:
                built["java"] = ("real", _build_java_real(sliced, tmp, java21_bin, cordis_classes),
                                 java21_bin, cordis_classes)
            else:
                built["java"] = ("stub", _build_java(sliced, tmp), None, None)
        else:  # py needs no build step
            built["py"] = True

    def adapt_spec(spec: dict, backend: str) -> None:
        """Backend-specific spec shaping, applied just before the spec is
        written. Kept identical to what the initial spawn loop always did."""
        if backend == "node":
            spec["module"] = built["node"]
            spec["placements"] = _process_placements(ir, spec["components"])
        elif backend == "rust":
            # issue #1567: each provision names the snake_case plugin the
            # runner's `_revl_isolate_ctx` knows it by, beside the component.
            spec["placements"] = {
                key: [{**p, "plugin": _snake(p["component"])} for p in at]
                for key, at in _process_placements(ir, spec["components"]).items()}
            spec["components"] = [_snake(c) for c in spec["components"]]
            spec["probe"] = [_parse_probe(p, ir) for p in spec["probe"]]
        elif backend == "go":
            # go keeps PascalCase component names (RevlLoad switches on them);
            # only probes are structured rather than eval'd strings.
            spec["probe"] = [_parse_probe(p, ir) for p in spec["probe"]]
            spec["placements"] = _process_placements(ir, spec["components"])
        elif backend == "java":
            spec["module"] = "revl.Components"
            iface_keys = (set(spec["proxies"]) | set(spec.get("serve", {}).get("keys", []))
                          | set(spec["provides"]))
            spec["ifaces"] = {k: f"revl.Components${key_service[k]}"
                              for k in iface_keys if k in key_service}
            spec["placements"] = _process_placements(ir, spec["components"])

    def command_for(backend: str, spec_file: Path) -> tuple[list, dict | None, str]:
        if backend == "node":
            return ["node", str(_TS_DIR / "placement_runner.ts"), str(spec_file)], None, "term"
        if backend == "rust":
            return [built["rust"], str(spec_file)], None, "stdin"
        if backend == "go":
            return [built["go"], str(spec_file)], None, "term"
        if backend == "java":
            mode, out, java21_bin, cordis_classes = built["java"]
            if mode == "real":
                cp = f"{cordis_classes}{os.pathsep}{out}"
                return [str(Path(java21_bin) / "java"), "-cp", cp, "RealPlacementRunner",
                        str(spec_file)], None, "term"
            return ["java", "-cp", out, "PlacementRunner", str(spec_file)], None, "term"
        return [sys.executable, "-m", "revl._process_runner", str(spec_file)], env, "term"

    # --- tier-capability gate (item 363, stage 3): a component placed on a
    # tier that cannot emit it is refused HERE, at plan time, with a diagnostic
    # naming the component + tier + the tier's own reason — never a raw
    # toolchain error after a partial spawn. The emitters are the oracle
    # (dry-run per slice); wasm was already refused at expansion.
    cap_problem = tier_capability_gate(ir, placed, backends)
    if cap_problem:
        return abort(cap_problem)

    # --- cross-process boundary checks (item 363, stage 4; Finding A): refuse a
    # resource-type crossing on EVERY cross-process seam, tier-agnostic (parity
    # with the swap gate; a handle cannot cross a process seam and a witnessed
    # rollback across a seam is out of scope) — including same-tier py<->py
    # seams, which the earlier cross-tier-only check let a handle cross ungated.
    # The sync (address-space-bound) REPORT half stays cross-tier only: a
    # same-tier value-typed seam is still byte-identical to today.
    # --- sandbox crossing-type walk (item 411 T4): for a seam that crosses a
    # SANDBOXED process's isolation boundary, walk the crossing type structurally
    # (every record field and variant arm, transitively) and refuse an embedded
    # resource handle — naming the field path — or an unresolvable type. Runs
    # BEFORE the tier-agnostic 363 check so a sandboxed seam gets this stronger,
    # path-naming, fail-closed verdict (a handle two records deep can no more
    # cross an isolation boundary than at the surface, and this rule is
    # independent of where the 363 fix lands). A no-op with no sandbox; an
    # UNSANDBOXED seam is untouched and keeps the 363 verdict below.
    crossing_problem = sandbox_crossing_check(
        ir, sandboxes, processes, requires, provides, owner, backends,
        remote_specs, default_deadline)
    if crossing_problem:
        return abort(crossing_problem)

    boundary_problem, boundary_report = cross_tier_boundary_check(
        ir, requires, provides, owner, backends, services)
    if boundary_problem:
        return abort(boundary_problem)
    for advice in boundary_report:
        print(advice, flush=True)

    # --- sandbox placement gate (item 411, Slice 1): the fail-closed
    # unmappable-need refusal + the advisory declared-need-vs-envelope refusal +
    # the cell opaque-residue refusal, all before anything spawns. A no-op when
    # the placement declares no sandbox (`sandboxes == {}`).
    sandbox_problem = sandbox_capability_gate(
        ir, processes, sandboxes, sandbox_needs, requires, provides, owner)
    if sandbox_problem:
        return abort(sandbox_problem)

    try:
        for backend in backends.values():
            ensure_backend(backend)
    except (RevlError, RuntimeError, OSError) as exc:
        return abort(str(exc))

    for pname, spec in specs.items():
        adapt_spec(spec, backends[pname])
        if estop_latch and _canonical_backend(backends[pname]) in TIERS_WITH_ESTOP:
            # In the SPEC as well as the environment: a sandboxed process (item
            # 411) is wrapped by a driver that need not forward the conductor's
            # environment, and an emergency stop that a confined process cannot
            # see is not an emergency stop.
            spec["estopLatch"] = estop_latch

    # issue #1477: `--wal FILE` writes one WAL per process and an index at FILE
    # naming them, for `revl recover --wal FILE`. Armed before anything spawns,
    # so a crash at any later point leaves an index recover can read.
    wal_run = None
    if wal:
        problem = placement_wal.wal_problem(processes, backends, sandboxes)
        if problem:
            return abort(problem)
        try:
            wal_run = placement_wal.arm(wal, processes, backends, specs)
        except (placement_wal.PlacementIndexError, OSError) as exc:
            return abort(str(exc))

    # --- sandbox seam identities (item 411 T2): the conductor mints a per-boot
    # mTLS leaf + key for every process on a CROSS-BOUNDARY sandbox seam, so a
    # seam that must cross the isolation boundary (once T3 carries it) is
    # authenticated by a certificate this conductor issued, not by the per-boot
    # correlation secret a UDS uses. Minted BEFORE the driver loop, because the
    # driver mounts each process's own leaf into its narrowed placement-directory
    # view. Identity defaults to the process name; under an `operator_profile`
    # item 55's attribution rule holds, so each participant must declare a [tls]
    # identity that is a declared operator, refused otherwise. A placement with
    # no cross-boundary sandbox seam mints nothing (byte-identical to before).
    seam_participants = sandbox_seam_participants(
        sandboxes, processes, requires, provides, owner, backends,
        remote_specs, default_deadline)
    sandbox_seam_certs: dict[str, dict] = {}
    if seam_participants:
        if profile_path:
            for p in sorted(seam_participants):
                if p not in identities:
                    return abort(
                        f"process {p!r} is on a cross-boundary sandbox seam but "
                        f"declares no identity, and the placement names an "
                        f"operator_profile — add [processes.{p}.tls] identity = "
                        f'"..." (a sandbox seam is attributable to a declared '
                        f"operator, item 55)")
                if allowed_identities is not None and identities[p] not in allowed_identities:
                    return abort(
                        f"process {p!r} identity {identities[p]!r} is not a declared "
                        f"operator in {profile_path!r}, but it is on a cross-boundary "
                        f"sandbox seam whose identity is issued by the operator model "
                        f"(item 55)")

        def _seam_identity(p: str) -> str:
            return identities.get(p, p)
        try:
            sandbox_seam_certs = mint_sandbox_seam_certs(
                tmp / "sandbox_certs", seam_participants, _seam_identity)
        except RuntimeError as exc:
            return abort(str(exc))

    # --- sandbox seam transport (item 411 T3): the per-process seam-only
    # networks and the one conductor-owned relay that carries item-56 TCP+mTLS
    # across the container boundary. Derived PURELY from the seam graph here (a
    # reviewable table); the networks/relay are ESTABLISHED by the manager below
    # only when there is at least one cross-boundary sandbox seam. A placement
    # with no sandbox seam builds an empty plan and touches none of this
    # (byte-identical to before T3).
    placement_id = Path(tmp).name.replace("revl_placement_", "")[:12] or "plc"
    relay_plan = sandbox_relay_table(
        placement_id, sandboxes, processes, requires, provides, owner,
        backends, remote_specs, default_deadline)
    class_c_procs = (sandbox_class_c_processes(ir, sandboxes, processes, provides)
                     if sandboxes else set())
    approval_plan = sandbox_approval_rows(
        placement_id, class_c_procs, relay_plan["networks"])
    relay_manager: _sb.SeamRelayManager | None = None

    # --- sandbox runtime driver (item 411, Slice 2): ESTABLISH each declared
    # isolation boundary before anything spawns, or refuse the placement.
    #
    # There is no third outcome here on purpose. A rung with no driver, a
    # missing container runtime, an unresolvable image, a backend with no
    # in-boundary runner form, a seam that cannot cross the boundary, or a boot
    # canary that cannot CONFIRM the confinement from inside all abort. A
    # sandbox that quietly degraded to an ordinary process would leave the rest
    # of the composition trusting a body nothing confines, which is strictly
    # worse than a placement that declared no sandbox at all.
    sandbox_drivers: dict = {}
    sandbox_achieved: dict[str, dict] = {}

    # item 411 T3: establish the seam transport BEFORE any sandbox canary runs,
    # because the seam-only canary connects to the relay's listeners and only
    # confirms once the relay is up on the process's network. Only when there is
    # at least one cross-boundary sandbox seam (relay rows); a seam-free sandbox
    # or a non-sandbox placement skips this entirely. Fail-closed: any step that
    # cannot complete tears down and refuses, never a sandbox on --network=none
    # with a seam that silently cannot cross.
    seam_ctx: dict[str, dict] = {}
    relay_rows = relay_plan["rows"] + approval_plan["rows"]
    if relay_rows:
        relay_image = next((sandboxes[p].get("image") for p in sorted(sandboxes)
                            if sandboxes[p].get("image")), None)
        relay_manager = _new_relay_manager(placement_id, str(relay_image))
        est_err = _establish_seam_transport(
            relay_manager, tmp, relay_plan, approval_plan, sandboxes, seam_ctx)
        if est_err:
            relay_manager.teardown()
            return abort(f"sandbox seam transport refused (item 411 T3): {est_err}")

    for pname in processes:
        if pname not in sandboxes:
            continue
        env = sandboxes[pname]
        driver = resolve_sandbox_driver(env["isolation"])
        if driver is None:
            return abort(
                f"process {pname!r} declares the {env['isolation']!r} isolation "
                f"rung, which has no runtime driver in this build. The boundary "
                f"cannot be established, and a declared isolation is never "
                f"downgraded to an unconfined process — the placement refuses. "
                f"Every ladder rung (wasm-cell, container, microvm) resolves a "
                f"driver, so this names an unknown rung; use one of those.")
        spec = specs[pname]
        # item 411 T2: the driver mounts this process's OWN spec file, not the
        # whole placement directory, so the file has to exist before the boot
        # canary probes the mount. `spawn` rewrites the same path at launch.
        spec_path = tmp / f"{pname}.spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        ctx = {
            "backend": backends[pname],
            "seam_dir": str(tmp),
            # item 411 T2: the narrowed placement-directory view — this process's
            # own spec and its own seam identity (leaf/key/CA cert), never the
            # whole directory that holds every sibling's key.
            "spec_path": str(spec_path),
            "seam_tls": sandbox_seam_certs.get(pname),
            "seam_keys": sorted(set(spec.get("proxies") or {})
                                | set((spec.get("serve") or {}).get("keys") or [])),
            # item 411 T1: the seam ROLES (provider/consumer, peer, peer backend,
            # per-participant deadline) the gate turns into a relay-mtls transport
            # descriptor and its per-precondition refusals.
            "seams": sandbox_seam_roles(pname, processes, requires, provides,
                                        owner, backends, remote_specs,
                                        default_deadline),
            "files": sandbox_files,
            # item 411 T3: the per-process seam network and the seam-only canary
            # targets (empty for a seam-free sandbox — the ordinary net canary
            # runs then). Established above only when there is a cross-boundary
            # sandbox seam.
            **seam_ctx.get(pname, {}),
        }
        achieved, sb_err = driver.preflight(pname, env, ctx)
        if sb_err:
            for started in sandbox_drivers.values():
                started.teardown()
            if relay_manager is not None:
                relay_manager.teardown()
            return abort(f"sandbox refused (item 411): {sb_err}")
        achieved["_env"] = env
        sandbox_drivers[pname] = driver
        sandbox_achieved[pname] = achieved

    summary = "  ".join(process_tag(p, processes, backends, sandboxes) for p in processes)
    print(f"placement: {summary}", flush=True)
    _instance_placement = placed_named_instances(processes)
    if _instance_placement:
        # item 10, the placement horizon: the addresses the placement assigns,
        # validated above. Reported honestly as RECORDED — the runtime honour
        # (landing the instance in the named process rather than its spawner's)
        # is the deferred cross-tier port, so today the instance still lands in
        # its spawner's process; the line never reads as an enforced move.
        detail = ", ".join(f"{a} -> {p}" for a, p in sorted(_instance_placement.items()))
        print(f"  named-instance placement (item 10, horizon): {detail} "
              "(recorded + validated at plan time; runtime honour is the deferred "
              "cross-tier port — the instance still lands in its spawner's process "
              "today)", flush=True)
    if sandboxes:
        # item 411: the envelope + effective reach per sandboxed process (the
        # per-key seam-served provider reach, the opaque residue, the
        # claimed-vouched externs, and the net=none egress note), so `net=none`
        # is never readable as a total-egress claim — plus, since Slice 2, the
        # rung actually ACHIEVED and the in-sandbox canary's evidence for it.
        # Every ladder rung now has a driver above: wasm-cell verifies the cell
        # substrate and microVM (item 411 T6) verifies the KVM boundary, each
        # then REFUSING its remaining component-hosting step rather than degrade,
        # never a weaker rung substituted. The microVM live boot's verification
        # on a KVM-capable lane is the last step to close its rung.
        print("  sandbox placement (item 411, Slice 2): isolation ESTABLISHED by "
              "a runtime driver and verified in-sandbox; a rung that cannot be "
              "established refuses the placement", flush=True)
        reach = _component_reach(ir)
        for line in render_sandbox_summary(
                processes, sandboxes, reach, sandbox_needs,
                requires, provides, owner, backends, sandbox_achieved):
            print(line, flush=True)
        # item 411 T3/T5: the relay's forwarding table and the net posture, so
        # the transport is auditable rather than assumed, and `net = "all"` plus
        # a seam reads as `all` and nothing narrower (the design's fourth residue).
        for line in render_seam_transport_summary(
                sandboxes, relay_plan, approval_plan):
            print(line, flush=True)
    if "java" in built:
        note = ("real cordis4j (reactive)" if built["java"][0] == "real"
                else "stub (non-reactive; set REVL_CORDIS4J_CLASSES + a JDK 21 for reactive withdrawal)")
        print(f"  java runtime: {note}", flush=True)
    if net_seams:
        print(f"  network seams (item 56): {len(net_seams)} over TCP+mTLS", flush=True)
    # item 118 §1.4b: the peer-admission level every cross-process seam actually
    # ACHIEVED — `sealed` where the caller is authenticated by its own secret and
    # replay-checked, `peer-pinned` where mTLS proved the identity and a declared
    # allowlist closed the set, and UNVERIFIED where neither holds. A seam that
    # cannot prove who may call it says so here rather than staying quiet, which
    # is `bundle.verify`'s rule applied to this plane.
    for line in render_seam_admissions(seam_admissions):
        print(line, flush=True)

    def report_network_latency() -> None:
        """Print the real per-seam latency for each network seam (item 56): the
        measured TCP RTT once the provider is up, else the configured RTT class,
        else unreachable. This is the abstract 'latency-bound' audit note made a
        number now that the seam points at a machine."""
        for consumer, key, host, port, configured in net_seams:
            measured = seam_latency_ms(host, port)
            if measured is not None:
                detail = f"RTT ~{measured:g} ms (measured)"
            elif configured is not None:
                detail = f"RTT ~{float(configured):g} ms (configured)"
            else:
                detail = "RTT unknown (provider unreachable)"
            print(f"  seam {consumer}.{key} -> tcp://{host}:{port}  {detail}", flush=True)

    # conductor-side state a live swap must keep coherent, keyed by process
    children: dict[str, tuple] = {}
    up: set[str] = set()
    repointed: set[tuple[str, str]] = set()
    down: set[str] = set()
    # issue #1477: processes that stamped their WAL's `activation-complete`
    wal_committed: set[str] = set()
    # issue 239 / 265: children that exited before they said DOWN -- by
    # SIGKILL, by the SIGTERM that asked them to stop, or by any other death.
    # Their unwind was cut mid-flight, so their residue is UNKNOWN; the
    # conductor must never report that as a clean exit. Accumulated across
    # EVERY teardown this run performs (a refused swap successor, a swapped-out
    # provider, the final teardown), because any one of them can be the one
    # that was cut.
    stranded: list[str] = []
    # item 443: pname -> the halt inventory that child printed for itself, and
    # the conductor-side halt state. `halted` is a one-shot latch: pressing the
    # button twice is not two halts.
    inventories: dict[str, dict] = {}
    halted: dict = {}
    threads: list[threading.Thread] = []
    # issue #2445: the first `[name] FATAL <detail>` line each child printed,
    # and the thread pumping each child's output (joined before a child that
    # has exited is judged, so an `UP` still in the pipe is not missed).
    fatals: dict[str, str] = {}
    pumps: dict[str, threading.Thread] = {}
    _re_repoint = re.compile(r"^\[(?P<p>[^\]]+)\] REPOINTED (?P<k>\S+) ->")

    def pump(pname: str, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            text = line.strip()
            if text == f"[{pname}] UP":
                up.add(pname)
            elif text == f"[{pname}] DOWN":
                down.add(pname)
            elif text == f"[{pname}] WAL COMMITTED":
                wal_committed.add(pname)
            elif text.startswith(f"[{pname}] FATAL "):
                fatals.setdefault(pname, text[len(f"[{pname}] FATAL "):])
            elif text.startswith(f"[{pname}] {HALTED_LINE} "):
                # item 443: the child's own in-flight inventory, printed when
                # the latch tripped its seams. It is NOT a `DOWN` line and must
                # never be read as one — the child unwound nothing.
                try:
                    inventories[pname] = json.loads(
                        text.split(" ", 2)[2])
                except (ValueError, IndexError):
                    inventories[pname] = {}
            else:
                m = _re_repoint.match(text)
                if m and m.group("p") == pname:
                    repointed.add((pname, m.group("k")))

    def spawn(pname: str, backend: str, spec: dict) -> None:
        spec_file = tmp / f"{pname}.spec.json"
        spec_file.write_text(json.dumps(spec), encoding="utf-8")
        cmd, proc_env, stop_mode = command_for(backend, spec_file)
        if pname in sandbox_drivers:
            # item 411 Slice 2: the SAME runner command, rewritten to run inside
            # the boundary the driver established and the canary confirmed above.
            cmd, proc_env = sandbox_drivers[pname].wrap(
                pname, cmd, proc_env, sandbox_achieved[pname])
        proc = _childproc.popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=proc_env,
        )
        children[pname] = (proc, stop_mode)
        thread = threading.Thread(target=pump, args=(pname, proc), daemon=True)
        thread.start()
        threads.append(thread)
        pumps[pname] = thread

    def boot_failures(names: tuple[str, ...] | None = None) -> dict[str, str]:
        """issue #2445: children that will never say `UP`, with the reason.
        `names` narrows the check to those children (the swap successor).

        A child that printed a `FATAL` line, or that has exited without saying
        `UP`, is not coming up, so waiting on it only spends the timeout. The
        reason names the runner's own error and, once it has exited, its exit
        code."""
        failed: dict[str, str] = {}
        for pname, (proc, _mode) in list(children.items()):
            if pname in up or (names is not None and pname not in names):
                continue
            code = proc.poll()
            if code is not None:
                # drain what the child printed before judging it: its `UP`
                # (or its FATAL) may still be in the pipe
                pumps[pname].join(timeout=2)
                if pname in up:
                    continue
            detail = fatals.get(pname)
            if detail is None and code is None:
                continue
            if detail is None:
                failed[pname] = f"exited with code {code} before it reported up"
            else:
                failed[pname] = detail if code is None \
                    else f"{detail} (exit code {code})"
        return failed

    def wait_for_up() -> bool:
        """Wait for every child to say `UP`; end the wait at once when one of
        them cannot (issue #2445). True only when all are up."""
        _wait_for(lambda: len(up) == len(children) or bool(boot_failures()), 60)
        return len(up) == len(children)

    def report_boot_failures(names: tuple[str, ...] | None = None) -> bool:
        """Name every child that failed to boot and what it said (only `names`
        when given: the swap successor). True when
        there was one, so the caller fails the placement. An operator halt is
        not a boot failure: it killed the children, and its own report owns
        that."""
        if halted:
            return False
        # a runner prints its FATAL line and then exits: give it a moment to
        # finish so the report can carry the exit code
        for pname in list(fatals):
            if names is not None and pname not in names:
                continue
            proc = children[pname][0] if pname in children else None
            if proc is not None and pname not in up and proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        failed = boot_failures(names)
        for pname, reason in failed.items():
            print(f"error: process {pname} failed to boot: {reason}",
                  file=sys.stderr, flush=True)
        return bool(failed)

    def _wait_for(pred, timeout: float = 60.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            if halted:
                # item 443: an operator halt outranks whatever this loop was
                # waiting for. Nothing is coming up after the button.
                return False
            time.sleep(0.05)
        return pred()

    # --- the operator E-Stop (item 443) --------------------------------------
    watch_stop = threading.Event()
    conductor_thread = threading.current_thread()

    def engage_estop(record: dict) -> None:
        """Halt the placement. One-shot: the button is idempotent.

        Order matters and is the whole design. (1) SAY IT, before anything
        that can take time, so the operator sees the halt at the instant it
        lands. (2) Stop every child — killing outright the tiers that have no
        E-Stop seam, and giving the ones that do a bounded window to name
        their inventory. (3) REPORT, naming every component left un-torn-down
        and every outstanding obligation, including the ones no tier could
        name. (4) Unblock the conductor so `revl run` actually returns.

        What it deliberately does NOT do: ask any child to unwind, wait for a
        `DOWN` line, run an inverse, or run `stop_all`. Every one of those is
        the graceful path this verb exists to bypass."""
        if halted:
            return
        halted["record"] = record
        reason = record.get("reason") or "operator halt"
        # The banner rides the interleaved TRACE on stdout, where it belongs in
        # the run's timeline; the verdict below goes to stderr, the same split
        # `_stranded_teardown_report` already uses.
        print(f"\n[conductor] E-STOP {reason} — halting {len(children)} "
              f"process(es) now, NO unwind", flush=True)
        disposition = _halt_all(children, backends, lambda n: n in inventories)
        halted["disposition"] = disposition
        # The roster the report enumerates is the composition that is actually
        # RUNNING, taken from the children `_halt_all` just acted on and the
        # live `placed` map — never the placement file's `[processes]` table.
        # After a `revl swap` the file is wrong in both directions: it does not
        # name the successor this halt just killed, and it still names the
        # predecessor that unwound with a no-residue proof on the cutover. So a
        # file-driven report would omit the process that holds residue and
        # attribute residue to one that holds none, which is the one failure
        # mode this whole verb exists to avoid.
        roster: dict[str, dict] = {pname: {"components": []} for pname in children}
        for cname, host in placed.items():
            if host in roster:
                roster[host]["components"].append(cname)
        print(_estop_halt_report(record, estop_latch, roster, backends,
                                 disposition, inventories),
              file=sys.stderr, flush=True)
        watch_stop.set()
        if conductor_thread is threading.main_thread():
            # The conductor may be parked in `input()` (the swap REPL) or in a
            # wait loop. An emergency stop that needed the main loop's
            # cooperation to be noticed would not be one, so interrupt it.
            _thread.interrupt_main()

    def estop_watch() -> None:
        while not watch_stop.wait(0.05):
            record = read_latch(estop_latch)
            if record is not None:
                engage_estop(record)
                return

    def stop_all(group: dict) -> None:
        """`_stop_all` with this conductor's DOWN tracker wired in, recording
        any child that exited before it finished unwinding."""
        for name in _stop_all(group, is_down=lambda n: n in down):
            if name not in stranded:
                stranded.append(name)

    def commit_wals() -> None:
        """issue #1477: every process is UP, so the placement's activation is
        complete. The index records the decision first, then each process
        stamps its own WAL's `activation-complete`."""
        if wal_run is None or len(up) != len(children):
            return
        placement_wal.mark_committed(wal, wal_run)
        for proc, _mode in children.values():
            proc.stdin.write(json.dumps({"op": "commit-wal"}) + "\n")
            proc.stdin.flush()
        if not _wait_for(lambda: wal_committed >= set(children), 30):
            missing = ", ".join(p for p in children if p not in wal_committed)
            print(f"warning: {missing} did not stamp its WAL's activation-complete; "
                  f"the index records the commit, and `revl recover --wal {wal}` "
                  f"completes it", file=sys.stderr, flush=True)

    swap_seq = [0]

    def do_swap(component: str, to_backend: str) -> None:
        """`revl swap <component> --to <backend>`: boot -> admit -> re-point ->
        drain + tear the old provider down, proving no residue (docs/swap.md).

        v1 scope: the swapped component must be the only one in its process
        (its process is the provider being replaced), and its provided services
        must already cross a seam. A mid-stream call is *drained* against the
        old provider (the client holds its lock across the in-flight call), not
        handed over mid-flight — that refinement is deferred (docs/swap.md)."""
        if component not in placed:
            print(f"swap refused: no component {component!r} in this placement "
                  f"(have: {', '.join(sorted(placed))})", flush=True)
            return
        if wal_run is not None:
            # issue #1477: the index names the processes the run started with;
            # a successor would write a WAL no index entry names, which no
            # recover would read.
            print(f"swap refused: this placement writes a WAL per process "
                  f"(--wal {wal}), and a successor process would write one the "
                  f"index does not name. Running composition untouched.",
                  flush=True)
            return
        to_backend = _canonical_backend(to_backend)
        if to_backend not in KNOWN_BACKENDS:
            print(f"swap refused: unknown backend {to_backend!r} "
                  f"({', '.join(KNOWN_BACKENDS)})", flush=True)
            return
        old = placed[component]
        # item 411: moving a component across an ISOLATION boundary changes the
        # security posture of a running system; an operator decision this item
        # declines to automate in v1. A swap naming a sandboxed component (or
        # targeting its process) is refused with the named gap; lifting it is a
        # follow-on with its own admission story.
        if old in sandboxes:
            env = sandboxes[old]
            print(f"swap refused (item 411): {component!r} runs in sandbox {old!r} "
                  f"({env['isolation']}: {_envelope_str(env)}); moving a component "
                  f"across an isolation boundary changes the running system's "
                  f"security posture and is not automated in v1 (a sandbox swap is "
                  f"a follow-on). Running composition untouched.", flush=True)
            return
        # item 56 / 151: a NETWORK provider's address is part of the placement
        # contract other machines hold, and a swap cannot unilaterally change
        # it. The successor is booted on a fresh local UDS under `tmp` and the
        # re-point loop below reaches only the consumers THIS conductor runs;
        # an item-56 network consumer in another process on another host, or an
        # item-151 `[remotes]` consumer in a wholly separate composition, is
        # never enumerated here and would keep dialling the TCP+mTLS address of
        # a provider this swap is about to tear down. Refusing is the honest
        # answer: serving the successor on the SAME endpoint needs an address
        # handover (cert + `peers` material carried across, and a story for the
        # window where both processes bind the port), which is a feature, not a
        # gap to paper over with a fresh socket. Refuse before anything builds
        # or boots, exactly like the sandbox gate above.
        if old in addresses:
            _nhost, _nport, _ = addresses[old]
            _remote_keys = ", ".join(sorted(provides[old])) or "(none)"
            print(f"swap refused (item 56): {component!r} is hosted in process "
                  f"{old!r}, which is a NETWORK provider — it declares "
                  f"[processes.{old}.address] and serves {_remote_keys} over "
                  f"TCP+mTLS on {_nhost}:{_nport}, not a local socket. That "
                  f"address is part of the placement contract consumers on "
                  f"OTHER machines hold (an item-56 network consumer, or an "
                  f"item-151 [remotes] consumer in a separate composition), and "
                  f"this conductor cannot enumerate them, let alone re-point "
                  f"them. A swap boots the successor on a fresh local socket, "
                  f"so it would silently cut every remote caller off the seam "
                  f"while reporting success. Re-tier a network provider by "
                  f"bringing the composition down and re-placing it with "
                  f"[processes.{old}] backend = {to_backend!r}, which keeps the "
                  f"address (and its TLS material) declared in one place. "
                  f"Running composition untouched.", flush=True)
            return

        housemates = [c for c, p in placed.items() if p == old]
        if housemates != [component]:
            others = ", ".join(c for c in housemates if c != component)
            print(f"swap refused (v1): {component!r} shares process {old!r} with "
                  f"{others}; v1 swaps a component that is alone in its process "
                  f"(docs/swap.md).", flush=True)
            return

        # --- admission gate: refuse without touching the running composition
        candidate, error = swap_admission(files, ir, component, to_backend,
                                          from_backend=backends.get(old), config=config)
        if error is not None:
            for i, text in enumerate(error.splitlines()):
                print(f"  {'swap refused:' if i == 0 else '             '} {text}", flush=True)
            print("  running composition untouched — the candidate never booted.", flush=True)
            return

        # --- re-gate the POST-SWAP topology exactly like the initial plan
        # (parity, not prose). The swap re-tiers `component` from `old`'s backend
        # onto `to_backend`; the same seam that admission modelled component-wise
        # is here re-checked over the real process placement, so the swapped
        # component's new tier is gated identically to a from-scratch plan:
        #   * tier_capability_gate: the target tier can actually emit it;
        #   * cross_tier_boundary_check: no resource crosses a seam the re-tier
        #     opens (either direction), matching the plan-time refusal.
        # Modelled on a copy of the placement maps (the component is alone in its
        # process in v1, so only its process's backend changes), so a refusal
        # here leaves the running composition untouched, nothing booted.
        post_backends = dict(backends)
        post_backends[old] = to_backend
        cap_after = tier_capability_gate(ir, placed, post_backends)
        if cap_after:
            print(f"  swap refused: {cap_after}", flush=True)
            print("  running composition untouched; the candidate never booted.", flush=True)
            return
        boundary_after, _ = cross_tier_boundary_check(
            ir, requires, provides, owner, post_backends, services)
        if boundary_after:
            print(f"  swap refused: {boundary_after}", flush=True)
            print("  running composition untouched; the candidate never booted.", flush=True)
            return

        try:
            # the successor hosts `component` alone on the target tier, so its
            # build must contain it even in a mixed-tier placement where the
            # tier's initial slice did not (item 363: builds are per component
            # set, not the shared whole-IR cache). rebuild=True re-emits the
            # tier binary including the swapped component.
            ensure_backend(to_backend, extra=(component,), rebuild=True)
        except (RevlError, RuntimeError, OSError) as exc:
            print(f"swap refused: could not build the {to_backend} tier:\n{exc}", flush=True)
            print("  running composition untouched.", flush=True)
            return

        # --- boot the successor provider on the target tier, on a new socket
        swap_seq[0] += 1
        succ = f"{component}__t{swap_seq[0]}"
        new_sock = str(tmp / f"{succ}.sock")
        old_serve = specs[old].get("serve") or {}
        serve_keys = old_serve.get("keys") or [k for k in provides[old]]
        # INVARIANT for anyone adding a key to the per-process spec above: a key
        # that carries a security property must either be CARRIED onto the
        # successor here, or the swap must REFUSE. A swap is ordinary use, not
        # an edge case, so a property that only holds until the first swap is
        # not a property. Two keys have already been through this — the
        # correlation guard (carried, 421 F8) and the host-ref pins (carried,
        # below) — and both were silently absent for a while first. A key that
        # CANNOT be carried correctly makes the swap refuse instead, the way a
        # sandboxed component is refused above (item 411).
        # `tests/test_swap_ref_pins.py::test_successor_spec_carries_every_boot_spec_key`
        # is the guard: it reads both dict literals out of this file and fails
        # when a key exists in one and not the other, so the NEXT key cannot be
        # forgotten the way these were. Add the key to both, or record it in
        # that test's exception table with a reason.
        succ_spec = {
            "name": succ,
            "backend": to_backend,
            "files": [str(f) for f in files],
            "components": [component],  # the swapped component, alone (v1 scope)
            # §46: the successor's intra-process dependency edges, COMPUTED for
            # the component set it hosts rather than assumed empty. Today it is
            # `{component: []}`, because the v1 scope rule above refuses swapping
            # a component that shares its process — but that is a fact about the
            # scope rule, not about §46, and nothing tied the two together. When
            # the scope rule relaxes to a multi-component successor this line
            # already produces the right edges instead of silently serializing
            # (or mis-parallelizing) the successor's activation.
            "depends": local_prereqs(manifest_entries, subset=[component]),
            # F4: the successor hosts `component` alone, so it gets only that
            # component's config — never the whole [config] table.
            "config": {c: config[c] for c in [component] if c in config},
            "provides": list(provides[old]),
            "proxies": {k: dict(v) for k, v in (specs[old].get("proxies") or {}).items()},
            # `probe` is EMPTY BY THE SAME RULE THE BOOT PATH APPLIES, not
            # dropped: a process runs the probes its own `[processes.<name>]`
            # entry declares (`pconf.get("probe") or []`), and the successor is
            # a synthesized process (`<component>__t<n>`) that the placement
            # file does not name. A boot of a process with no placement entry
            # would produce `[]` here too. Probes are one-shot boot smoke calls
            # that invoke real service methods; re-firing the predecessor's on a
            # cutover would perform operator-authored side effects at a moment
            # no operator asked for, and the swap has its own verification
            # (admission gate, repoint acknowledgement, drain + no-residue).
            "probe": [],
            # item 396 option B / 410: the successor's host-module pins. Built
            # by the SAME `host_ref_pins` the boot path uses — this is the whole
            # point of it being one function. Two things about the CONTENT:
            #   * scoped to `[component]`, the successor's own slice, not copied
            #     from the predecessor's spec (whose list is its PROCESS's
            #     slice; the two coincide only because of the v1 scope rule);
            #   * read off the running `ir`, which is exactly the document
            #     `ensure_backend` slices to emit the successor's tier artifact
            #     — so the pins describe the bytes this process is about to
            #     load. Re-deriving them from `swap_admission`'s freshly
            #     compiled `candidate` would instead re-hash whatever is on disk
            #     at swap time and quietly bless a host module that changed
            #     since the running composition was compiled.
            # Without this the successor booted with no refs and no `refRoot`,
            # so the node runner's deploy-contract hash check (which walks
            # `spec.refs`, `placement_runner.ts`) had nothing to walk: host
            # module integrity was verified at boot and unverified from the
            # first `revl swap` on, silently, while the swap reported success.
            **host_ref_pins(ir, [component], files),
            # The successor always serves on a LOCAL socket: a network
            # provider is refused above, so `old` is a UDS provider by
            # construction here and no network-only serve key (`endpoint`, and
            # the mTLS peer allowlist that rides with it) can be silently
            # dropped on the way across.
            "serve": {
                "socket": new_sock,
                "keys": serve_keys,
                "methods": {k: methods.get(provides[old][k], []) for k in serve_keys},
            },
        }
        if _canonical_backend(to_backend) == "node":
            # issue #1566: the same declared seam types the boot path hands a
            # node process, rebuilt for the successor's own keys.
            key_services = dict(provides[old])
            key_services.update({k: e.get("service") for k, e in succ_spec["proxies"].items()
                                 if e.get("service")})
            succ_spec["typing"] = seam_typing(ir, key_services)
            # issue #4017: the successor's `Int` config arrives exact too.
            try:
                succ_spec["intConfig"] = int_config_text(ir, succ_spec["config"])
            except IntConfigRefusal as exc:
                print(f"swap refused: {exc}", flush=True)
                print("  running composition untouched.", flush=True)
                return
        # roadmap 421 F8: carry the predecessor's correlation guard onto the
        # successor. Without this a swap SILENTLY DISARMS the seam, because the
        # successor's serve spec is built fresh from socket/keys/methods and a
        # guard that is never installed refuses nobody. "Guarded" would mean
        # "guarded until the first swap", and `revl swap` is ordinary use, not
        # an edge case. The peer table stays valid across a swap because a swap
        # re-points EXISTING consumers at a successor socket and never attaches
        # a new one, so who may call is unchanged; only where they call moves.
        # Carried only when the successor tier can actually RUN the guard: the
        # guard is built in `_process_runner.py`, so a swap onto a non-python
        # tier drops it, the same rule the boot path applies.
        # item 515: the successor gets its OWN model schedule, re-derived for
        # the component it hosts, on the devices the predecessor's host
        # declared, from the files it is about to load. Copying the
        # predecessor's entry would name the wrong host and the wrong
        # component set, so the child would refuse it at boot. A candidate
        # that no longer fits those devices, or a scheduled successor on a
        # tier that does not read a schedule, refuses the swap here instead.
        succ_model, model_refusal = _successor_model_schedule(
            files, specs[old], succ, component, to_backend)
        if model_refusal:
            print(f"swap refused: {model_refusal}", flush=True)
            print("  running composition untouched.", flush=True)
            return
        if succ_model is not None:
            succ_spec["modelSchedule"] = succ_model
        # item 515 S2: a model key the predecessor served in-process stays
        # served in-process on the successor, or the swap refuses.
        succ_providers, providers_refusal = _successor_providers(
            specs[old], model_loads.get(old, []), component, to_backend)
        if providers_refusal:
            print(f"swap refused: {providers_refusal}", flush=True)
            print("  running composition untouched.", flush=True)
            return
        if succ_providers is not None:
            succ_spec["providers"] = succ_providers
        _old_corr = old_serve.get("correlation")
        if _old_corr and to_backend in _CORRELATION_SEALING_TIERS:
            succ_spec["serve"]["correlation"] = {
                "composition_id": _old_corr["composition_id"],
                "peers": dict(_old_corr["peers"]),
            }
        # item 443: carry the operator's E-Stop latch onto the successor, for
        # the same reason and by the same rule as the correlation guard above.
        # The latch is HOW AN OPERATOR HALTS A RUNNING PLACEMENT, and `revl
        # swap` is ordinary use: a successor that quietly booted without it
        # could not be stopped by the button that armed its predecessor, so the
        # composition would be haltable only until the first swap — which is
        # not haltable. The environment alone is not enough to rely on here,
        # which is the whole reason the boot path sets this key as well: a
        # sandboxed process (item 411) is wrapped by a driver that need not
        # forward the conductor's environment, and `_process_runner` reads
        # `spec["estopLatch"]` first and the ambient variable only as a
        # fallback.
        #
        # Gated on the TARGET tier exactly as the boot path gates it: only a
        # tier with an E-Stop seam can read a latch. A swap onto a seamless
        # tier is not a silent loss of the halt — the successor simply joins
        # the population `_halt_all` SIGKILLs outright and the report names as
        # residue UNKNOWN, the same disposition it would have had if the
        # placement had booted it on that tier in the first place. So the
        # composition stays haltable across every swap; only the QUALITY of the
        # halt follows the tier, and the report says which one it got.
        if estop_latch and _canonical_backend(to_backend) in TIERS_WITH_ESTOP:
            succ_spec["estopLatch"] = estop_latch
        adapt_spec(succ_spec, to_backend)
        print(f"swap: booting {component} on the {to_backend} tier ({succ}) ...", flush=True)
        spawn(succ, to_backend, succ_spec)
        # issue #2445: the same fail-fast rule as the boot wait: a successor
        # that printed FATAL or exited without `UP` ends the wait and is named
        _wait_for(lambda: succ in up or bool(boot_failures((succ,))), 60)
        if succ not in up:
            why = "failed to boot" if report_boot_failures((succ,)) \
                else "did not come up"
            print(f"swap refused: successor {succ} {why}; tearing it back "
                  f"down; running composition untouched.", flush=True)
            sproc, smode = children.pop(succ, (None, None))
            if sproc is not None:
                stop_all({succ: (sproc, smode)})
            return

        # --- re-point every consumer of these keys onto the successor socket.
        # The command carries the successor's admissible identity (`component`,
        # `backend`) so the consumer process re-admits it against its own running
        # manifest before accepting the cutover (item 337): the seam re-runs the
        # same admission gate this conductor already passed, so a raced or
        # injected repoint can never substitute an un-admitted provider. The
        # selector is only half of it: the consumer also binds `component` to
        # `key` against its own manifest, and refuses any socket outside the
        # placement directory it was handed its own spec in — which is why
        # `new_sock` is bound HERE, under `tmp`, like every other seam socket.
        for key in serve_keys:
            for qname, qspec in specs.items():
                if qname in (old, succ):
                    continue
                if key in (qspec.get("proxies") or {}):
                    qproc = children[qname][0]
                    try:
                        qproc.stdin.write(json.dumps(
                            {"op": "repoint", "key": key, "socket": new_sock,
                             "component": component, "backend": to_backend,
                             "gate_version": _seam_gate_version()}) + "\n")
                        qproc.stdin.flush()
                    except OSError as exc:
                        print(f"swap: could not signal {qname}: {exc}", flush=True)
                        continue
                    if _wait_for(lambda: (qname, key) in repointed, 30):
                        qspec["proxies"][key]["socket"] = new_sock
                    else:
                        print(f"swap: {qname} did not acknowledge repoint of {key!r}", flush=True)

        # --- drain + tear the old provider down (LIFO inside its process), and
        # let it prove no residue, then adopt the successor into placement state
        oldproc, oldmode = children.pop(old)
        stop_all({old: (oldproc, oldmode)})
        # `stop_all` already waited on the DOWN line, so this only settles the
        # pump thread's last read. A provider that had to be killed will never
        # say it, and waiting the full ten seconds for a line that cannot come
        # is just a stall.
        if old not in stranded:
            _wait_for(lambda: old in down, 10)
        for key in serve_keys:
            owner[key] = succ
        placed[component] = succ
        provides[succ] = provides.pop(old)
        requires[succ] = requires.pop(old)
        backends[succ] = to_backend
        specs[succ] = succ_spec
        specs.pop(old, None)
        if old in stranded:
            # issue 239: the drain was cut short, so the sentence below would be
            # a lie. Say what is actually known instead.
            print(f"swap: {component} now on {to_backend} ({succ}), but the old "
                  f"provider {old} exited before it said DOWN: its unwind "
                  f"is INCOMPLETE and its residue is UNKNOWN.", flush=True)
        else:
            print(f"swap: {component} now on {to_backend} ({succ}); the old provider "
                  f"unwound with a no-residue proof above.", flush=True)

    def swap_repl() -> None:
        print("(placement up — `swap <component> --to <backend>`, `:keys`, "
              "`:q`/Ctrl-D to tear down)", flush=True)
        while True:
            try:
                line = input("swap> ").strip()
            except (EOFError, KeyboardInterrupt):
                print(flush=True)
                break
            if not line:
                continue
            if line in (":q", ":quit", ":exit"):
                break
            if line in (":keys", ":help"):
                for c, p in sorted(placed.items()):
                    print(f"  {c}  on {backends.get(p, '?')} ({p})", flush=True)
                continue
            parts = line.split()
            if parts[0] != "swap" or "--to" not in parts or len(parts) < 4:
                print("usage: swap <component> --to <backend>", flush=True)
                continue
            component = parts[1]
            to_backend = parts[parts.index("--to") + 1]
            do_swap(component, to_backend)

    for pname, spec in specs.items():
        spawn(pname, backends[pname], spec)

    if estop_latch:
        print(f"  E-Stop (item 443): armed on {estop_latch} — "
              f"`revl estop --latch {estop_latch}` halts this placement "
              f"without unwinding it", flush=True)
        threading.Thread(target=estop_watch, name="revl-estop",
                         daemon=True).start()

    rc = 0
    try:
        if once:
            wait_for_up()
            commit_wals()
            if report_boot_failures():
                rc = 1
            elif len(up) != len(children):
                missing = ", ".join(p for p in children if p not in up)
                print(f"error: processes did not come up: {missing}", file=sys.stderr)
                rc = 1
            elif net_seams:
                report_network_latency()
            stop_all(children)
        elif _interactive():
            # the wait is unconditional (issue #2445): a runner that cannot
            # boot must fail the placement, not leave a REPL on a dead child
            if wait_for_up():
                commit_wals()
                if net_seams:
                    report_network_latency()
            if report_boot_failures():
                rc = 1
            else:
                swap_repl()
        else:
            # stdin is not a tty: it may be carrying a swap SCRIPT (one
            # `swap <component> --to <backend>` / `:keys` / `:q` per line),
            # which is how the live-migration demo is driven as a scripted
            # exit test (docs/swap.md "Scripted (non-interactive) swaps").
            # Wait for every process to come up first so a scripted swap can
            # re-point a live consumer, then drive the SAME swap REPL off
            # stdin. EOF — a closed pipe, `< /dev/null`, or the last line —
            # tears the placement down, the same stdin-closed contract as
            # single-process `revl run`.
            wait_for_up()
            commit_wals()
            if report_boot_failures():
                rc = 1
            else:
                if net_seams:
                    report_network_latency()
                swap_repl()
    except KeyboardInterrupt:
        pass
    finally:
        watch_stop.set()
        # After a halt every child is already dead, so `stop_all` terminates
        # nothing and strands nothing — the graceful path becomes a no-op
        # rather than being skipped, which keeps the sandbox/tmpdir cleanup
        # below on one code path.
        stop_all(children)
        # item 411 Slice 2: `--rm` already fires on a clean exit; this is the
        # belt, so a torn-down placement never leaves a confined process (or a
        # container holding its granted mounts) behind it.
        for driver in sandbox_drivers.values():
            driver.teardown()
        # item 411 T3: the relay and every per-process seam network go with the
        # placement — relay death withdraws every sandbox seam, so no residue
        # (container, network, or published port) may survive teardown.
        if relay_manager is not None:
            relay_manager.teardown()
        for thread in threads:
            thread.join(timeout=2)
        for stale in cleanup:
            if os.path.exists(stale):
                os.unlink(stale)
        # the placement dir holds only sockets and spec files, both dead once
        # the children are; leaving it behind leaked a 0700 tmpdir per run.
        shutil.rmtree(tmp, ignore_errors=True)
    if stranded:
        # issue 239: this is the half that turns a visible failure into a silent
        # one. A child killed mid-teardown used to be indistinguishable from a
        # clean exit here, so a partial teardown passed as success.
        print(_stranded_teardown_report(stranded), file=sys.stderr)
        rc = rc or 1
    if halted:
        # item 443: an E-Stop is NEVER clean. The report above already named
        # what is owed; this is only the status that carries it out of the
        # process, so a halted placement cannot pass as a finished one.
        rc = rc or 1
    return rc
