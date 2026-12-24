"""Pipeline: source files -> parse -> check/lower -> link -> IR document."""

from __future__ import annotations

import ast
import contextlib
import contextvars
import os
import re
import textwrap
from dataclasses import dataclass, field

from . import parser as _ast
from ._paths import backends_root, relpath_or_abs, stdlib_root
from .admit_profile import AdmissionProfile
from .admit_profile import check_no_asset as _check_no_asset
from .admit_profile import check_no_extern as _check_no_extern
from .admit_profile import check_no_host_extern_reach as _check_no_host_extern_reach
from .admit_profile import enforce_document as _enforce_document
from .admit_profile import enforce_document_per_root as _enforce_document_per_root
from .admit_profile import check_running_owner as _check_running_owner
from .admit_profile import enforce_source as _enforce_source
from .realm_placeholders import bind as _bind_realm_placeholders
from . import operator_text as _operator_text
from .errors import RevlError
from .errors import note_declaring_files as _note_declaring_files
from .plain import plain as _plain
from . import gen_types as _gen_types
from .holes import refuse_admission
from .hostfile import _contained
from .hostfile import program_has_body_file as _program_has_body_file
from .hostfile import resolve_body_files as _resolve_body_files
from .hostref import program_has_asset as _program_has_asset
from .hostref import program_has_ref as _program_has_ref
from .hostref import resolve_assets as _resolve_assets
from .hostref import resolve_refs as _resolve_refs
from .lower import IR_SCHEMA_REVISIONS, IR_TOPLEVEL_FIELDS, check_and_lower
from .lower import _same_file_two_copies
from .parser import ExternDecl, FnDecl, Parser, Program, ServiceDecl, TypeDecl, parse_text
from .type_arity import check_declared_type_arity as _check_declared_type_arity
from .typecheck import (_BUILTIN_TYPE_NAMES, collect_tparams, format_type,
                        parse_type)


# issue #2547: the rule for files under `.revl/export/`, an
# `export_area.CliRule` (outside `revl.mcp`, so compiling never imports the
# server, issue #1780). It is ON by default for every compile in the process
# (one shared `CliRule`, made on first use), so the command line and every
# library caller that names a file on disk get it with no wiring of their own.
# It decides by files that exist: text compiled under a label that is not a
# file on disk compiles exactly as before (issue #2563).
# `export_rule` installs another one, or turns it off, for one context only
# (a context variable, reset on the way out even when the body raises, and
# unseen by any other thread or task): `revl.__main__.main` installs the one
# for its command (`export_area.cli_rule`, which carries `--trust-exported`),
# and only the MCP server turns it off, for `revl mcp serve` and for every
# request `mcp.server.handle` answers, because the server decides how each
# file compiles by its own path rule and `--author-trust` (#2546).
_RULE_OFF = object()
_RULE: contextvars.ContextVar = contextvars.ContextVar("revl_export_rule",
                                                       default=None)
_DEFAULT_RULE = None


def _export_rule():
    """The rule in force for this compile, or `None` when it is off."""
    global _DEFAULT_RULE
    rule = _RULE.get()
    if rule is _RULE_OFF:
        return None
    if rule is not None:
        return rule
    if _DEFAULT_RULE is None:
        from .export_area import CliRule  # noqa: PLC0415: no cycle at load

        _DEFAULT_RULE = CliRule()
    return _DEFAULT_RULE


@contextlib.contextmanager
def export_rule(rule):
    """Compile under `rule` (a `CliRule`), or with the rule off when `rule` is
    `None`, inside the `with` body only."""
    token = _RULE.set(_RULE_OFF if rule is None else rule)
    try:
        yield rule
    finally:
        _RULE.reset(token)


def _default_search_path() -> list[str]:
    """The fallback directories a `use` path is tried against when it does
    not resolve relative to the importing file (roadmap 319).

    `REVL_IMPORT_PATH` (like `PYTHONPATH`: entries joined by `os.pathsep`,
    tried in the given order) lets a consumer add its own module roots — it
    is checked first, so it can even point at a stand-in stdlib for testing.
    The revl stdlib's parent directory is appended last as the standing
    default, so a bare `use "stdlib/fs.rvl"` resolves for any consumer
    without vendoring a byte-copy of the stdlib into its own tree: the
    literal `stdlib/...` the module writes joins onto this parent to reach
    the real file.
    """
    path = []
    for entry in os.environ.get("REVL_IMPORT_PATH", "").split(os.pathsep):
        entry = entry.strip()
        if entry:
            path.append(entry)
    path.append(str(stdlib_root().parent))
    return path


#: issue #2195: the one live `_backend_python_module_names` entry, keyed by
#: the backends/python path and its `(st_mtime_ns, st_size, st_nlink)`.
_BACKEND_NAMES_CACHE: dict[tuple, frozenset[str]] = {}


def _backend_python_module_names() -> frozenset[str]:
    """Return importable top-level names from the Python backend tree, as a
    frozenset (callers only test membership).

    Inline Python in user modules must not be able to turn the runtime's
    backend search path into an undeclared host dependency.  The compiler
    checks names rather than relying on the runtime path layout, so the refusal
    also applies to generated artifacts loaded by another process.
    """
    root = backends_root() / "python"
    # issue #2195: one glob per process, not one per module per compile. The
    # set only changes when an entry of the directory does, which moves its
    # mtime, so the key is the directory and its stat: a test that points
    # `backends_root` at another tree, or adds a module to it, gets a fresh set.
    # The size and link count back up a coarse mtime clock. A stale key needs
    # an in-process edit of the installed backend tree within one clock tick,
    # which no compile does.
    try:
        st = root.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_nlink)
    except OSError:
        stamp = None
    key = (str(root), stamp)
    cached = _BACKEND_NAMES_CACHE.get(key)
    if cached is None:
        cached = frozenset(path.stem for path in root.glob("*.py")
                           if path.stem != "__init__")
        _BACKEND_NAMES_CACHE.clear()
        _BACKEND_NAMES_CACHE[key] = cached
    return cached


#: Backend modules whose trusted surface is re-exported through a revl stdlib
#: module, and the `use` a user-origin author reaches it through instead of
#: importing the backend module directly. These are the sanctioned doors the
#: refusal below points at (issue #460): the stdlib module is install-origin, so
#: its own `@py`/`@ts ref` bodies reach the backend module through the door only
#: install-origin modules have, and a user-origin consumer imports the stdlib
#: module rather than the install-tree backend module.
_STDLIB_BACKEND_DOORS: dict[str, str] = {
    "revl_shell_classify": 'use "stdlib/shell.rvl" { classify }',
    "revl_shell_host": 'use "stdlib/shell.rvl" { sh, classify }',
    "revl_fs_workspace": 'use "stdlib/fs.rvl" { resolve_within, lexists, is_dir }',
    "revl_fs_ts": 'use "stdlib/fs.rvl" { resolve_within, lexists, is_dir }',
    "revl_net": 'use "stdlib/net.rvl" { get, post_json, post_form }',
    "revl_socket": 'row @wire from "stdlib/socket.rvl" provides wire',
}


def _backend_import_hint(offender: str) -> str:
    """The actionable hint for a refused user-origin backend import.

    The old hint sent the reader to `@py ref`, which cannot reach the module it
    is about: a user-origin ref is jailed to the compile root (item 396 option
    B) and every backend module lives in the INSTALL tree, so both doors were
    shut and the suggestion cost a round of debugging (issue #460). The trusted
    surface a backend module exposes is reached through the revl stdlib, whose
    install-origin modules hold the sole sanctioned door to the install tree.
    Where the offender has such a surface, name the exact `use`; otherwise say
    what the general answer is."""
    door = _STDLIB_BACKEND_DOORS.get(offender)
    reach = (
        f"reach it through the revl stdlib instead — `{door}`"
        if door is not None
        else "expose the trusted surface you need on a revl stdlib module and "
             "reach it with `use`"
    )
    return (
        "the user @py backend-import rule refuses ambient backends/python "
        f"access. {reach}. `@py ref` cannot reach a backend module: a "
        "user-origin ref is jailed to the compile root (item 396 option B) and "
        "backend modules live in the install tree."
    )


def _py_host_bodies(program: Program) -> list:
    """Every inline `@py` body in `program`, as `(extern, body)` in source
    order. Most programs have none, and then the import check below has
    nothing to look at (issue #2195)."""
    return [(extern, body)
            for extern in program.externs
            for body in extern.bodies
            if isinstance(body, _ast.HostBody) and body.backend == "py"]


def _check_user_py_body_imports(program: Program, install_origin: bool) -> None:
    """Refuse backend imports in inline `@py` bodies from user modules.

    The guarantee is exactly this: the import STATEMENT is refused. The runtime
    module object stays reachable through `sys.modules["runtime"]`, so this is
    not a seal on runtime state (docs/threat-model.md, non-goal 1; issue
    #2344)."""
    if install_origin:
        return
    bodies = _py_host_bodies(program)
    if not bodies:
        return
    backend_names = _backend_python_module_names()
    for extern, body in bodies:
        try:
            tree = ast.parse(textwrap.dedent(body.text), mode="exec")
        except SyntaxError:
            # The Python backend reports body syntax errors at emission;
            # do not replace that diagnostic with an import-policy error.
            continue
        for node in ast.walk(tree):
            imported: list[str] = []
            if isinstance(node, ast.Import):
                imported = [alias.name.split(".", 1)[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported = [node.module.split(".", 1)[0]]
            offender = next((name for name in imported if name in backend_names), None)
            if offender is not None:
                raise RevlError(
                    program.filename,
                    body.line + max(node.lineno - 1, 0),
                    f"user-origin @py body for extern `{extern.name}` imports "
                    f"backend module `{offender}`",
                    hint=_backend_import_hint(offender),
                )


@dataclass
class _ImportBinding:
    """One name a `use` list binds in the importing file (issue #3831).

    A file's namespace is its own declarations plus these. `local` is the word
    the file writes (the alias, where one is given), `name` the word the used
    module declares, `kind` the namespace the name lives in: "value" for a fn
    or an extern, "type" for a type. The privacy pass rewrites `local`, inside
    the importing file only, to whatever spelling the declaration ends up
    with in the merged program."""
    local: str
    name: str
    used: "_LoadedModule"
    kind: str
    line: int
    path: str


@dataclass
class _LoadedModule:
    path: str
    dir: str
    program: Program
    public_fns: dict[str, FnDecl] = field(default_factory=dict)
    public_types: dict[str, TypeDecl] = field(default_factory=dict)
    public_externs: dict[str, ExternDecl] = field(default_factory=dict)
    services: dict[str, ServiceDecl] = field(default_factory=dict)
    named_fns: set[str] = field(default_factory=set)
    named_types: set[str] = field(default_factory=set)
    named_externs: set[str] = field(default_factory=set)
    named_services: set[str] = field(default_factory=set)
    aliases: dict[str, "_LoadedModule"] = field(default_factory=dict)
    # issue #3831: every fn, extern and type a `use` list binds here, in source
    # order (see `_ImportBinding`). Which module each name was imported FROM
    # (issue #1908) and the per-name aliases `{ imported as local }` (issue
    # #3455) are read from these.
    bindings: list[_ImportBinding] = field(default_factory=list)
    pure_dependencies: set[int] = field(default_factory=set)


_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _service_type_closure(module: "_LoadedModule", svc: ServiceDecl,
                          ) -> list[tuple["_LoadedModule", int]]:
    """The public types `svc`'s operations name, each as (declaring module,
    index into its `program.type_decls`), closed over the types those
    declarations name in turn (issue #1899). `module`'s own come first, in
    declaration order, so the merged table is deterministic.

    Issue #3831: a name is read where it is written. A type the service's
    module imported is the declaration its `use` named, not whichever
    same-named type the merged program holds, so it is followed into the
    module that declares it, and that declaration's own names are read
    there."""
    def declared(owner: "_LoadedModule", name: str):
        for index, decl in enumerate(owner.program.type_decls):
            if decl.name == name:
                return (owner, index) if decl.public else None
        return None

    def resolve(owner: "_LoadedModule", name: str):
        if any(decl.name == name for decl in owner.program.type_decls):
            return declared(owner, name)
        for binding in owner.bindings:
            if binding.kind == "type" and binding.local == name:
                return declared(binding.used, binding.name)
        for used in owner.aliases.values():
            if name in used.public_types:
                return declared(used, name)
        return None

    pending: list[tuple[_LoadedModule, str]] = []

    def names_in(owner: "_LoadedModule", annotation: str | None) -> None:
        pending.extend((owner, name)
                       for name in _TYPE_NAME.findall(annotation or ""))

    for method in svc.methods.values():
        for _pname, ptype in method.params:
            names_in(module, ptype)
        names_in(module, method.returns)
    seen: set[tuple[int, int]] = set()
    found: list[tuple[_LoadedModule, int]] = []
    while pending:
        hit = resolve(*pending.pop())
        if hit is None or (id(hit[0]), hit[1]) in seen:
            continue
        seen.add((id(hit[0]), hit[1]))
        found.append(hit)
        owner, index = hit
        decl = owner.program.type_decls[index]
        for fld in decl.fields or ():
            names_in(owner, fld.type)
        for case in decl.cases or ():
            names_in(owner, case.payload)
    own = sorted(index for owner, index in found if owner is module)
    return ([(module, index) for index in own]
            + [hit for hit in found if hit[0] is not module])


def escaping_use_path(path: str) -> bool:
    """Whether a `use` path names a file outside the importing directory's own
    tree: an ABSOLUTE path, or a relative one that normalises to a leading
    `..`. Purely syntactic, so the check opens and stat-s nothing. Everything
    else resolves under the importer's directory or, when nothing sits there,
    through the operator's own search path (`REVL_IMPORT_PATH`, then the
    installed stdlib), which is why `use "stdlib/str.rvl"` is never escaping.

    Shared by the MCP transport jail (`mcp.server._escaping_use`, roadmap 425
    F2) and the in-compiler admission confinement below, so the two doors
    agree on what "escaping" means."""
    if os.path.isabs(path):
        return True
    normalized = os.path.normpath(path)
    return normalized == ".." or normalized.startswith(".." + os.sep)


def _read_module_text(abs_path: str, *, raw_texts: dict[str, str] | None = None) -> str:
    """Read a `use`d module's text from disk, exactly once (issue #1779).

    `_ModuleLoader.load` reads through this and parses the text it returns, so
    the text recorded for a `use`-reached module is the text that was COMPILED
    rather than a later re-read of a path that may have moved. A module-level
    name, like `escaping_use_path`, so that a caller can patch the read without
    holding a loader: `tests/test_admission_use_confinement.py` patches it to
    prove that a confined compile consults nothing on disk, and that the
    patched seam is on the read path at all."""
    if raw_texts is None:
        with open(abs_path, encoding="utf-8") as handle:
            return handle.read()
    # Preserve the exact UTF-8 input (including line endings) for a caller
    # comparing compiles. The parser still receives its usual normalized text.
    with open(abs_path, encoding="utf-8", newline="") as handle:
        raw = handle.read()
    raw_texts[abs_path] = raw
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def _bare_use_refusal(filename: str, line: int) -> RevlError:
    """The refusal for a `use` nothing in memory answers (issue #3395): what a
    bare `compile_source` says about any `use`, and what a closed-world compile
    says about one its sources do not supply."""
    return RevlError(filename, line,
                     "`use` declarations need `modules=` (in-memory sources) or "
                     "compile_files with a real source path",
                     hint="a bare source string has no module directory from which "
                          "to resolve the import")


class _ModuleLoader:
    """Loads modules and resolves `use` with cycle detection.

    `sources` maps an absolute path to source text, so a caller can supply
    modules that exist only in memory (an agent iterating on a candidate
    before anything touches the disk). A path present there is parsed from
    the string; everything else is read from the filesystem as usual.

    `disk_relative_use` (issue #3152) keeps that filesystem fallback away from
    an in-memory importer's OWN directory. When it is False, a `use` written in
    a supplied module resolves out of `sources` and the search path only; the
    directory of the path key is not searched. The bridge gate passes False
    because its keys are paths the CALLER wrote; for the other doors the
    admitting directory is the operator's, so a relative import inside it is
    the operator's own layout.

    `closed_world` (issue #3395) makes `sources` the whole world: no module is
    read from the disk, whichever directory or search-path entry a `use` names.
    A `use` that `sources` does not answer is refused with the message the bare
    `compile_source` gives. The default False keeps the historical fallback.
    """

    def __init__(self, sources: dict[str, str] | None = None,
                 profile: AdmissionProfile | None = None,
                 profiles: dict[str, AdmissionProfile | None] | None = None,
                 operator_sources: dict[str, str] | None = None,
                 *, disk_relative_use: bool = True,
                 record_module_inputs: bool = False,
                 closed_world: bool = False,
                 unit_cache=None) -> None:
        # issue #3395: the supplied sources are the only modules there are.
        self._closed_world = closed_world
        # issue #3152: whether a `use` in an in-memory module may resolve
        # relative to that module's own (caller-named) directory on disk. True
        # is the historical behaviour and every operator door keeps it; the
        # bridge gate sets it False (see `resolve_use`).
        self._disk_relative_use = disk_relative_use
        self._cache: dict[str, _LoadedModule] = {}
        # issue #3429: the opt-in on-disk compiled units (`revl.unit_cache`);
        # None parses every module as before.
        self.unit_cache = unit_cache
        # issue #1715: the operator's own text of the files an in-memory source
        # stands in for. `None` keeps every in-memory source wholly the author's
        # (the pre-#1715 behaviour); a dict, even empty, turns the diff rule on:
        # a module read from disk is the operator's, and an in-memory module is
        # the author's only where it differs from the operator's text.
        self._operator = (None if operator_sources is None else
                          {os.path.abspath(k): v for k, v in operator_sources.items()})
        self._trusted: dict[str, tuple] = {}
        self._stack: list[str] = []
        # Keys are normalised to abspath ONCE here. Every lookup below is by
        # abspath (`has_source`, `load`), so a relative key would never match
        # and the loader would fall through to a disk read on the SAME relative
        # path — silently admitting whatever sits on disk under that name in
        # place of the text the caller submitted (`gate_service.admit` passed
        # its keys through verbatim). A caller's in-memory source now stands in
        # for the file it names however the key was spelled.
        self._sources = {os.path.abspath(k): v
                         for k, v in (sources or {}).items()}
        # roadmap 319: REVL_IMPORT_PATH + the revl stdlib, read fresh per
        # loader so a test's `monkeypatch.setenv` takes effect.
        self._search_path = _default_search_path()
        # item 396: the untrusted-author profile and the set of ROOT module
        # abspaths. The no-extern refusal and the body-file resolution/read skip
        # are ROOT-scoped (re-review F4): an imported (`use`d) module resolves
        # its body files normally, so a pre-granted module may declare externs.
        self._profile = profile
        # item 426 S4 (§9.3 Part 2): the profile is PER ROOT. `_profiles` maps a
        # root module abspath to the admission profile that root compiles under —
        # a stack layer (non-first-party) admits under `untrusted_author`, the
        # base composition and site layer (first-party) under `None`. Keyed by
        # abspath, looked up through `_profile_for`, which falls back to the
        # single `_profile` for every root not named — so a caller passing a bare
        # `profile=` (or nothing) is byte-identical to before this split.
        self._profiles: dict[str, AdmissionProfile | None] = {
            os.path.abspath(k): v for k, v in (profiles or {}).items()}
        self._root_paths: set[str] = set()
        # item 410: abspath -> the search-path ENTRY that resolved it, recorded
        # by `resolve_use` when a `use` did NOT resolve relative to its importer
        # (an install-origin module: a REVL_IMPORT_PATH entry or the stdlib
        # default). A ref declared by such a module jails to that one entry's
        # tree, never the composition's user tree. Absent -> user-origin.
        self._install_root_of: dict[str, str] = {}
        # roadmap 422 F7: every `use "stdlib/..."` in this compile that did NOT
        # land on the stdlib this compiler ships, as
        # `{"written", "resolved", "origin"}`. See `stdlib_shadow`.
        self.stdlib_shadow: list[dict] = []
        # issue #1896: each `revl gen-types` file the compile loaded, as
        # `{"file", "model", "sha256"}`, its model digest checked at load.
        self.generated_from: list[dict] = []
        # issue #1779: abspath -> the exact text this compile read from disk
        # for a USER-ORIGIN module it did not take as a root (a `use`-reached
        # module: a vendored truc's `component.rvl`). OUTSIDE the IR, by
        # construction: it is reported through `compile_files`'s `report=`
        # out-parameter, never added to the document, so IR bytes stay
        # byte-identical whether or not a caller asks for it. The text is the
        # text that was PARSED, not a later re-read: a session anchors
        # knowledge records to what it compiled (see `mcp/notes.load_vendored`).
        self.dependencies: dict[str, str] = {}
        # issue #2524: EVERY module this compile read from disk, roots and
        # install-origin modules included, mapped to the text it parsed. The
        # MCP door reads it to tell whether a compile reached a file an export
        # wrote, which `dependencies` cannot say for an install-origin path.
        self.disk_reads: dict[str, str] = {}
        # Opt-in witness for comparing two compiles. Equal file contents alone
        # do not establish that each use resolved to the same module.
        self.module_resolutions: list[tuple] | None = [] if record_module_inputs else None
        self.module_realpaths: dict[str, str] = {}
        self.module_raw_texts: dict[str, str] = {}
        # issue #3198: every NON-module host file this compile read from disk: a
        # `@backend file` body, a `ref` target, an `asset`. A container-sandboxed
        # process re-compiles its roots inside the boundary (item 337), so the
        # driver has to mount exactly these files too; they are reported through
        # `compile_files(report=)`'s `host_file_reads` key, outside the IR.
        self.host_file_reads: set[str] = set()
        # issue #2195: `(realpath(stdlib_root()), str(stdlib_root().parent))`,
        # taken once per loader instead of once per origin question.
        self._stdlib_paths: tuple[str, str] | None = None

    def _note_dependency(self, abs_path: str, text: str) -> None:
        """Record a module this compile read from disk that the caller did not
        name as a root (issue #1779).

        A root is the caller's own source: the session holds its text as an
        editable buffer already. An install-origin module (a `REVL_IMPORT_PATH`
        entry, the shipped stdlib) is not the project's: nothing about it is
        editable or a truc's, so it is not a dependency buffer either."""
        if abs_path in self._root_paths:
            return
        if self._origin_install_root(abs_path) is not None:
            return
        self.dependencies[abs_path] = text

    def _profile_for(self, abs_path: str) -> AdmissionProfile | None:
        """The admission profile the root at `abs_path` compiles under (item 426
        S4). A root named in the per-root `_profiles` map uses its own profile;
        every other path (including a non-root `use` dependency, which carries no
        profile of its own) falls back to the single `_profile`. When no per-root
        map was supplied this returns `_profile` for everything, so the split is
        invisible to a single-profile caller."""
        return self._profiles.get(abs_path, self._profile)

    def mark_roots(self, abs_paths) -> None:
        """Record the composition's root module abspaths BEFORE any load, so a
        root that is also reached as another root's `use` dependency is still
        recognised as a root when it is loaded (item 396 ordering)."""
        self._root_paths.update(abs_paths)

    def _root_dirs(self) -> list[str]:
        """The directory trees a `ref` (item 396 option B) may resolve inside:
        the directories of the composition's root compile files. The deploy-time
        import root (the py driver's appended `sys.path` entry) is derived the
        same way, so a compiled ref specifier and the driver agree."""
        return sorted({os.path.dirname(p) for p in self._root_paths})

    def _stdlib_real_and_parent(self) -> tuple[str, str]:
        """`stdlib_root()`'s realpath and its parent, computed once per loader
        (issue #2195). A loader lives for one compile, so a test that points
        `stdlib_root` at a stand-in tree before compiling still sees it."""
        if self._stdlib_paths is None:
            root = stdlib_root()
            self._stdlib_paths = (os.path.realpath(str(root)), str(root.parent))
        return self._stdlib_paths

    def stdlib_real(self) -> str:
        """`os.path.realpath(str(stdlib_root()))`, cached for this loader."""
        return self._stdlib_real_and_parent()[0]

    def _origin_install_root(self, abs_path: str) -> str | None:
        """item 410: the INSTALL ROOT a module's refs jail to, or `None` for a
        user-origin module (refs jail to `_root_dirs()`, unchanged 396(B)).

        Install-origin two ways, mirroring the design's origin classification:

        1. the module resolved through the item-319 search path (recorded by
           `resolve_use`) — its install root is that resolving ENTRY, so a
           REVL_IMPORT_PATH stand-in jails to its own entry, the stdlib default
           to `stdlib_root().parent`;
        2. its realpath is contained in `stdlib_root()` — the containment arm, so
           a stdlib module reached RELATIVELY by a sibling (relative resolution
           is primary and wins, never recorded in (1)) still classifies with its
           importer. Its install root is `stdlib_root().parent`.

        Origin DECIDES; containment of the ref TARGET never does. A user root
        file that happens to sit inside the revl checkout is still user-origin
        unless it lands in `stdlib_root()` itself.
        """
        recorded = self._install_root_of.get(abs_path)
        if recorded is not None:
            return recorded
        stdlib_real, stdlib_parent = self._stdlib_real_and_parent()
        if _contained(os.path.realpath(abs_path), stdlib_real):
            return stdlib_parent
        return None

    def _check_generated(self, abs_path: str, virtual: str | None) -> None:
        """Issue #1896: a `revl gen-types` file is refused once its model
        document no longer has the digest its header carries, and recorded
        otherwise. Only the head of a disk module is read for the header."""
        if virtual is not None:
            head = virtual
        else:
            try:
                with open(abs_path, encoding="utf-8", errors="replace") as handle:
                    head = handle.read(4096)
            except OSError:
                return
        row = _gen_types.check_generated_header(head, abs_path, self._sources,
                                                virtual is not None,
                                                reads=self.host_file_reads)
        if row is not None and row not in self.generated_from:
            self.generated_from.append(row)

    def has_source(self, path: str) -> bool:
        return os.path.abspath(path) in self._sources

    @property
    def diffs_operator_text(self) -> bool:
        return self._operator is not None

    def delta_for(self, abs_path: str, program: _ast.Program) -> _ast.Program:
        """The part of `program` its author wrote (issue #1715), which is what an
        untrusted-author profile checks. Without the diff rule that is all of
        it. With it: nothing of a module read from disk, and of an in-memory
        module every declaration that is not identical to the operator's text of
        that file."""
        if self._operator is None:
            return program
        if abs_path not in self._sources:
            return _operator_text.empty_program(program)
        operator = self._operator.get(abs_path)
        if operator is None:
            return program
        if abs_path not in self._trusted:
            self._trusted[abs_path] = (
                _operator_text.trusted_indices(self._sources[abs_path], operator,
                                               abs_path),
                _operator_text.operator_placements(operator, abs_path))
        trusted, placements = self._trusted[abs_path]
        return _operator_text.delta_program(program, trusted, placements)

    def _operator_use(self, importer_path: str, use: _ast.UseDecl) -> bool:
        """Whether the operator's own text of the importing file names this
        `use` path: then it is the operator's layout, not an author's probe."""
        if self._operator is None:
            return False
        operator = self._operator.get(os.path.abspath(importer_path))
        return operator is not None and use.path in _operator_text.operator_uses(
            operator, os.path.abspath(importer_path))

    def _exists(self, path: str) -> bool:
        if self._closed_world:
            return self.has_source(path)
        return self.has_source(path) or os.path.exists(path)

    def resolve_use(self, importer_dir: str, importer_path: str, use: _ast.UseDecl,
                    *, in_memory: bool = False) -> str:
        """Resolve a `use` path to the file it names.

        Relative-to-the-importing-file resolution is primary and unchanged:
        it is tried first and, if it exists, wins outright — a search-path
        entry never shadows a genuine local file of the same relative path
        (roadmap 319). Only when nothing sits there does the search path
        (REVL_IMPORT_PATH, then the revl stdlib) get a turn, in order.

        `in_memory` says the IMPORTER was supplied as source text rather than
        read from disk. Under an untrusted-author profile that is the admitted
        source itself (or a module handed in beside it), and its imports are
        confined BEFORE anything is stat'd — see `_confine_use`.

        Issue #3152: when `disk_relative_use` is off, an in-memory importer's
        own directory is not an import root either. A relative name resolves
        out of the sources map (a file the caller also supplied) and then the
        search path; it is never opened from beside the caller-named key. A
        module read from disk (the stdlib behind a search-path spelling) keeps
        resolving its own relative imports normally.
        """
        primary = os.path.join(importer_dir, use.path)
        importer_profile = self._profile_for(os.path.abspath(importer_path))
        if in_memory and importer_profile is not None and importer_profile.untrusted \
                and not self._operator_use(importer_path, use):
            self._confine_use(importer_path, use, primary)
        # The importer is virtual whenever it was supplied as text, including
        # the two later resolution passes that do not pass `in_memory`.
        virtual_importer = in_memory or self.has_source(importer_path)
        if virtual_importer and not self._disk_relative_use:
            if self.has_source(primary):
                self._note_resolved_use(importer_path, use.path, primary, "importer-relative")
                return primary
        elif self._exists(primary):
            self._note_resolved_use(importer_path, use.path, primary, "importer-relative")
            return primary
        for base in self._search_path:
            candidate = os.path.join(base, use.path)
            if self._exists(candidate):
                # item 410: this module resolved through the search path (a
                # REVL_IMPORT_PATH entry or the stdlib default), so it is
                # install-origin and any ref it declares jails to THIS entry's
                # tree. Record the resolving entry keyed by the module's abspath.
                #
                # `use.path` is unvalidated (the parser only rejects empty), so a
                # `..`-escaping path can join this base yet resolve OUTSIDE it.
                # Only record install-origin when the resolved file's realpath is
                # actually CONTAINED in the matching base's realpath (compare both
                # sides: the default search path does not realpath its entries).
                # An escaping `use` falls through to user-origin, so its refs jail
                # to the user root and an install-tree ref is refused by 396(B) —
                # it can no longer forge stdlib-origin.
                if _contained(os.path.realpath(candidate),
                              os.path.realpath(base)):
                    self._install_root_of.setdefault(os.path.abspath(candidate), base)
                self._note_resolved_use(importer_path, use.path, candidate, f"search path {base}")
                return candidate
        if self._closed_world:
            # Issue #3395: the same refusal the bare `compile_source` gives, so
            # a caller that treats its sources as the whole world reads one
            # message whether or not it supplied other modules.
            raise _bare_use_refusal(importer_path, use.line)
        if not self._disk_relative_use:
            # Issue #3152: do not hand the caller the install tree either, and
            # keep the refusal independent of what sits beside the caller's key.
            hint = ("the gate resolves a `use` out of the sources supplied in "
                    "memory and the operator's installed search path only; it "
                    "does not read a file relative to a caller-named source "
                    "path. Supply the imported module in-memory, keyed by the "
                    "path the import names, or use the search-path spelling of "
                    "an installed module (`use \"stdlib/str.rvl\"`)")
        else:
            hint = "`use` resolves paths relative to the importing file"
            if self._search_path:
                searched = ", ".join(self._search_path)
                hint += (f", then a search path ({searched}) — `{use.path}` was "
                         "not found relative to the importer or anywhere on "
                         "that path")
        raise RevlError(importer_path, use.line,
                        f"cannot find imported module `{use.path}`", hint=hint)

    def _confine_use(self, importer_path: str, use: _ast.UseDecl,
                     primary: str) -> None:
        """Admission confinement of a `use` written by an untrusted author.

        The compile FOLLOWS a `use` path: `resolve_use` joins it to the
        importing directory and the loader parses whatever is there. For source
        whose author is untrusted that made every `use "<path>"` a probe of the
        admitting process's filesystem: the refusal that came back (a parse
        error at `<path>:1` naming the first token, or "cannot find imported
        module") disclosed whether the path exists and what it starts with. The
        MCP transport closed this at its dispatch layer (roadmap 425 F2) for
        source that arrived over the wire, but the library doors admit the same
        source without a transport — `Session.admit` (item 330, and the
        in-language `admit` crossing behind it), `Gate.propose` (item 334) — and
        each compiled with the profile and no jail. The door is the compile
        itself, so the confinement lives here, keyed on the ONE fact every door
        already states: `profile.untrusted`.

        Scope follows who wrote the importer. An in-memory importer under an
        untrusted profile is author-written: the admitted root, a `modules=`
        entry beside it, or a file under a `.revl/export/` directory, which
        the MCP door and the command line both load into memory and compile
        under the authoring profile (issues #2524, #2547). Any other `.rvl`
        read from disk is operator text, and its own `../lib/x.rvl` is the
        operator's composition layout, untouched. Two shapes escape and are
        refused: an absolute path, and a relative path that traverses upward
        out of the admitting directory. A relative path that stays inside
        resolves as before (the admitting directory is the operator's, the
        same sanction the transport gives its cwd), as does the search-path
        spelling of an installed module. A path the caller also supplies
        in-memory is exempt: it resolves out of the sources map and no
        filesystem is involved.

        Order is the point: this runs before `_exists`, so the refusal is
        byte-identical whether or not the named file exists. A confinement
        that leaked existence through its own message would be the defect it
        closes, in a smaller font (the 396 F4 no-oracle discipline)."""
        if not escaping_use_path(use.path) or self.has_source(primary):
            return
        raise RevlError(
            importer_path, use.line,
            f"admission confinement: `use \"{use.path}\"` in untrusted-authored "
            f"source may not name an absolute path or traverse upward out of "
            f"the admitting directory",
            hint="the compile follows a `use` path and reads the file it names, "
                 "so an unconfined one would report whether any path on the "
                 "machine exists and what its first token is. Supply the "
                 "imported module in-memory (`modules=`), keyed by the path the "
                 "import names; "
                 + ("write the import relative to the admitting directory; "
                    if self._disk_relative_use else "")
                 + "or, for an installed module, use its search-path "
                 "spelling (`use \"stdlib/str.rvl\"`). A trusted author's file "
                 "on disk resolves its own imports unchanged",
            # G8, as for an author-written `asset`: a compile-time file read
            # whose path the untrusted author chooses (issue #3498)
            code="G8", category="admission",
            plain=_plain("G8", "use", f'use "{use.path}"'),
        )

    def _note_resolved_use(self, importer: str, written: str, resolved: str,
                           origin: str) -> None:
        """Record a `use "stdlib/..."` that resolved somewhere OTHER than the
        stdlib this compiler ships (roadmap 422 F7).

        `use "stdlib/fs.rvl"` is not identity-pinned: relative-to-the-importer
        resolution is primary and wins outright (item 319), and `REVL_IMPORT_PATH`
        is searched before `stdlib_root().parent`, so a `stdlib/` directory beside
        the importing file, or one entry on an env var, supplies the module.
        Both are DELIBERATE (vendoring a stdlib copy is supported, and item 389
        stamps and drift-checks one), so neither is refused here. What was
        unsound was the silence: reading `use "stdlib/fs.rvl"` and concluding
        "confined witnessed fs" drew a security conclusion from a spelling, and
        nothing in the compile said the spelling had been satisfied elsewhere.

        Recording it makes the identity a MEASURED fact of the compile instead:
        it rides on the IR as `stdlib_shadow` and `revl` prints it beside the
        open-holes report. Present only when a shadow actually happened, so
        every non-shadowing composition's IR and audit stay byte-identical.

        Note what this does and does not claim. It says the `stdlib/` module
        that was compiled is not the one this compiler ships; it does NOT say
        the substitute is hostile, and a vendored copy is the common honest
        case. The drift check (item 389, `revl doctor`) is the other half and
        answers a different question: which VERSION, not which FILE."""
        if self.module_resolutions is not None:
            self.module_resolutions.append((importer, written, resolved,
                                            os.path.realpath(resolved), origin))
        if not written.startswith("stdlib/"):
            return
        real = os.path.realpath(resolved)
        if _contained(real, self.stdlib_real()):
            return
        entry = {"written": written, "resolved": real, "origin": origin}
        if entry not in self.stdlib_shadow:
            self.stdlib_shadow.append(entry)

    def _parse(self, text: str, abs_path: str) -> Program:
        """`parse_text`, through the compiled-unit cache when there is one
        (issue #3429)."""
        if self.unit_cache is None:
            return parse_text(text, abs_path)
        return self.unit_cache.parse(text, abs_path)

    def load(self, path: str) -> _LoadedModule:
        abs_path = os.path.abspath(path)
        if abs_path in self._stack:
            start = self._stack.index(abs_path)
            cycle = self._stack[start:] + [abs_path]
            rendered = " -> ".join(relpath_or_abs(p) for p in cycle)
            raise RevlError(
                abs_path,
                1,
                f"import cycle: {rendered}",
                hint="module imports form a compile-time DAG; component dependencies are the "
                     "runtime graph checked separately by G3",
            )
        if abs_path in self._cache:
            return self._cache[abs_path]

        self._stack.append(abs_path)
        try:
            virtual = self._sources.get(abs_path)
            if virtual is not None:
                # issue #2513: through the loader's parse seam, so an in-memory
                # module carries the same per-declaration provenance as a disk
                # read; without it every component fell back to `paths[0]`
                program = self._parse(virtual, abs_path)
            else:
                if self._closed_world:
                    raise RevlError(
                        abs_path, 1,
                        "this module is not among the in-memory sources, and "
                        "`closed_world` reads nothing from disk",
                        hint="supply it in `sources=` (or `modules=`), keyed by "
                             "the path it is named by")
                # issue #1779: read ONCE and parse that text, so the report
                # below is the text that was compiled rather than a later
                # re-read of a path that may have moved. The read goes through
                # the named `_read_module_text` seam so a confined compile can
                # still be proved to touch nothing on disk.
                if self.module_resolutions is not None:
                    read = _read_module_text(abs_path, raw_texts=self.module_raw_texts)
                    self.module_realpaths[abs_path] = os.path.realpath(abs_path)
                else:
                    read = _read_module_text(abs_path)
                program = self._parse(read, abs_path)
                self.disk_reads[abs_path] = read
                self._note_dependency(abs_path, read)
            self._check_generated(abs_path, virtual)
            # item 396: for a ROOT module under a no-extern profile, refuse
            # BEFORE any body file is resolved, read, or stat'd, so the refusal
            # is byte-identical whether or not the named file exists (no
            # existence oracle, re-review F4). Root-scoped: an imported module
            # is a pre-granted dependency and may declare externs. A root that
            # IMPORTS a pre-granted module's host extern and reaches it directly
            # is the separate import/reach bypass, refused by
            # `check_no_host_extern_reach` in compile_files (item 330).
            is_root = abs_path in self._root_paths
            root_profile = self._profile_for(abs_path)
            if (is_root and root_profile is not None
                    and root_profile.no_extern):
                authored = self.delta_for(abs_path, program)
                _check_no_extern([authored], root_profile)
                # item 459 F1: an `asset` is a compile-time FILE READ the
                # admitted source chooses the path of. Structural, before any
                # asset is resolved or stat'd, so an untrusted author cannot
                # use the refusal itself as a file-existence oracle.
                _check_no_asset([authored], root_profile)
            # item 396: resolve external host-body files under the jail,
            # replacing each HostBodyFile node with a spliced HostBody. A
            # virtual (in-memory) module resolves ONLY through the sources map
            # (no disk fallback, re-review F5).
            _resolve_body_files(program, os.path.dirname(abs_path),
                                self._sources, virtual is not None,
                                reads=self.host_file_reads)
            # item 396 option B: resolve external host-MODULE refs against the
            # ROOT-tree jail (a different root than A's per-module jail: B's file
            # must be reachable at deploy time through one import root). A ref
            # resolving outside every root tree is refused; an imported module
            # inside the tree resolves normally. The pinned rel-path + hash flow
            # through lower into the additive `refs` IR key.
            # item 410: origin decides the ref jail's root set. An install-origin
            # module (search-path-resolved, or contained in stdlib_root()) jails
            # its refs to ONE install entry and stamps `root_kind = "stdlib"`; a
            # user module jails to the composition's root trees, byte-identical
            # to 396(B). A user ref never resolves against the install root and
            # vice versa — the loader passes the single set the origin selects.
            # issue #2195: the origin (a realpath of `abs_path`, and of the
            # stdlib once per loader) matters only to a ref, an asset or an
            # `@py` body, so a module with none of them does not ask, and one
            # with any asks once: nothing below records a new origin.
            py_bodies = _py_host_bodies(program)
            install_root = (self._origin_install_root(abs_path)
                            if py_bodies or _program_has_ref(program)
                            or _program_has_asset(program) else None)
            _resolve_refs(program, os.path.dirname(abs_path),
                          self._root_dirs(), self._sources, virtual is not None,
                          install_root=install_root,
                          reads=self.host_file_reads)
            # item 459 F1: resolve every `asset "<path>"` under the SAME jail
            # the ref above resolves under (same roots, same origin rule, same
            # containment check). After this each asset node is a record
            # literal carrying the root-relative path and the sha256 of the
            # file's bytes; an asset that does not exist, is not a regular
            # file, or escapes the jail is a compile refusal here.
            _resolve_assets(program, os.path.dirname(abs_path),
                            self._root_dirs(), self._sources,
                            virtual is not None,
                            install_root=install_root,
                            reads=self.host_file_reads)
            if py_bodies:
                _check_user_py_body_imports(
                    program, install_root is not None
                    or _contained(abs_path, self.stdlib_real()))
            module = _LoadedModule(abs_path, os.path.dirname(abs_path), program)
            for fn in program.fn_decls:
                if fn.public:
                    module.public_fns[fn.name] = fn
            for type_decl in program.type_decls:
                if type_decl.public:
                    module.public_types[type_decl.name] = type_decl
            for extern in program.externs:
                if extern.public:
                    module.public_externs[extern.name] = extern
            for svc in program.services:
                module.services[svc.name] = svc

            self._cache[abs_path] = module
            for use in program.uses:
                dep_path = self.resolve_use(module.dir, abs_path, use,
                                            in_memory=virtual is not None)
                used = self.load(dep_path)
                if use.names is not None:
                    for name in use.names:
                        self._import_named(module, used, name, use.line,
                                           alias=use.aliases.get(name),
                                           use=use)
                    self._refuse_import_declared_locally(module, used, use)
                else:
                    if use.alias in module.aliases:
                        raise RevlError(abs_path, use.line,
                                        f"duplicate module alias `{use.alias}`")
                    module.aliases[use.alias] = used
                    module.pure_dependencies.add(id(used))
            self._stack.pop()
            return module
        except Exception:
            self._stack.pop()
            raise

    def _refuse_import_declared_locally(self, importer: _LoadedModule,
                                        used: _LoadedModule, use) -> None:
        """Issue #3364: a name in a `use` list that is a fn or extern of the
        used module may not also be declared by the importing module. Two
        declarations of one name in a file are a duplicate; an import and a
        declaration are the same collision, and the compiler used to pick the
        local one without a word, so every call in the module reached it and
        the imported one was unreachable. Refused at the local declaration, the
        way a duplicate is. `use ... as alias` lists no names and is not
        affected.

        Issue #3831: an ALIAS that names a type is refused the same way when
        the importing module declares a type of that name. The alias is that
        file's word for the import and no declaration is renamed to it, so
        the file's own type would stand in for the import without a word."""
        # issue #3455: an aliased import binds the ALIAS locally, so the local
        # declaration it collides with is the alias, not the imported name.
        values = {use.aliases.get(name, name) for name in use.names
                  if name in used.public_fns or name in used.public_externs}
        aliased_types = {use.aliases[name] for name in use.names
                         if name in use.aliases and name in used.public_types
                         and name not in used.public_fns}
        if not values and not aliased_types:
            return
        program = importer.program
        local = sorted(
            [(decl.line, decl.name)
             for decl in list(program.fn_decls) + list(program.externs)
             if decl.name in values]
            + [(decl.line, decl.name) for decl in program.type_decls
               if decl.name in aliased_types])
        if local:
            line, name = local[0]
            raise RevlError(
                importer.path, line,
                f"`{name}` is imported from {use.path} on line {use.line} and "
                f"declared on line {line}; rename one of them")

    def _bind_import(self, importer: _LoadedModule, used: _LoadedModule,
                     name: str, local: str, kind: str, line: int,
                     use) -> None:
        """Record that `importer` binds `local` to `used`'s `name`, refusing
        the one shape in which a file sees two declarations under one word:
        the same local name imported from two modules (issue #3831). Every
        other pair of same-named `pub` declarations is scoped to its importers
        by `_apply_module_privacy`. A fn and an extern share a namespace; a
        type has its own. Two byte-identical copies of one module are one
        module (roadmap 394), so importing a name from both is not a clash.
        One module's declaration imported twice under one word is not a clash
        either; two of its declarations under one word are."""
        for prior in importer.bindings:
            if prior.local != local or prior.kind != kind:
                continue
            if (prior.name == name
                    and _same_loaded_module_copy(self, prior.used, used)):
                continue
            other = _unbound_name(importer.program, local, kind)
            raise RevlError(
                importer.path, line,
                _two_imports_sentence(local, f"{prior.path} on line {prior.line}",
                                      f"{use.path} on line {line}", name, other),
                code="G1", category="binding",
                fix=_use_line_renaming(use, name, other),
                plain=_plain("G1", "two_imports", local))
        importer.bindings.append(
            _ImportBinding(local, name, used, kind, line, use.path))

    def _import_named(self, importer: _LoadedModule, used: _LoadedModule,
                      name: str, line: int, alias: str | None = None,
                      use=None) -> None:
        # issue #3455: `use "m.rvl" { Header as HttpHeader }` binds the imported
        # declaration under the ALIAS in the importing file, so that file's
        # scope tables record the alias. The declaration keeps its own name:
        # `_apply_module_privacy` rewrites the alias inside the importing file
        # to the spelling the declaration has in the merged program (#3831).
        local = alias if alias is not None else name
        if name in used.public_fns:
            self._bind_import(importer, used, name, local, "value", line, use)
            importer.named_fns.add(local)
            importer.pure_dependencies.add(id(used))
            return
        if name in used.public_types:
            self._bind_import(importer, used, name, local, "type", line, use)
            importer.named_types.add(local)
            importer.pure_dependencies.add(id(used))
            return
        if name in used.public_externs:
            self._bind_import(importer, used, name, local, "value", line, use)
            importer.named_externs.add(local)
            importer.pure_dependencies.add(id(used))
            return
        if name in used.services:
            if alias is not None:
                # a service is referred to by its interface name, not a
                # module-qualified one, so an alias has nothing to bind
                raise RevlError(importer.path, line,
                                f"a service import cannot be aliased: `{name}` "
                                f"is a service of `{relpath_or_abs(used.path)}`",
                                hint="import it by its interface name, without `as`")
            importer.named_services.add(name)
            return

        where = relpath_or_abs(used.path)
        if any(fn.name == name and not fn.public for fn in used.program.fn_decls):
            raise RevlError(importer.path, line,
                            f"`{name}` is module-private in `{where}` and cannot be imported (G1)",
                            hint=f"mark `fn {name}` as `pub fn {name}` in {where}")
        if any(td.name == name and not td.public for td in used.program.type_decls):
            raise RevlError(importer.path, line,
                            f"`{name}` is module-private in `{where}` and cannot be imported (G1)",
                            hint=f"mark `type {name}` as `pub type {name}` in {where}")
        if any(ext.name == name and not ext.public for ext in used.program.externs):
            raise RevlError(importer.path, line,
                            f"`{name}` is module-private in `{where}` and cannot be imported (G1)",
                            hint=f"mark `extern {name}` as `pub extern` in {where}")
        if name in _BUILTIN_TYPE_NAMES:
            # issue #3507: a builtin type (e.g. `Value`) is reserved, not a
            # declaration in the named module — say so and say to drop it from
            # the `use` list instead of "not a public declaration".
            raise RevlError(importer.path, line,
                            f"`{name}` is a builtin type: use it without importing it",
                            hint=f"remove `{name}` from this `use` list — builtin type "
                                 f"names are in scope everywhere")
        raise RevlError(importer.path, line,
                        f"`{name}` is not a public declaration in `{where}`")


def component_name_fold(name: str) -> str:
    """The key two component names, or two service names, must not share
    (issues #2224 and #2275): the name with letter case and underscores dropped.

    Two tiers reduce a component name before using it as an identifier. The
    rust emitter snake-cases it (`backends/rust/emit.py::_snake`: insert `_`,
    lowercase) for the `pub fn` plugin and the `plugin_by_name` / `_revl_load`
    key the placement spec names it by, so `KVStore` and `Kvstore` are both
    `kvstore`. The java tier keeps the spelling, but writes one class file per
    component, and a case-insensitive file system holds one of
    `Components$KVStorePlugin.class` and `Components$KvstorePlugin.class`.
    A service name goes through the same two reductions: the rust tier names
    its dispatch fn `_revl_dispatch_<snake>` and the java tier writes one
    `Components$<Name>.class` interface file per service.
    Both reductions only insert underscores or change case, so two names they
    merge always agree here, which `tests/test_component_key_collision_2224.py`
    pins against the rust emitter's own function. The key is deliberately
    coarser than either reduction: it also refuses pairs such as `A_B` and `AB`
    that no tier merges today, because names that close are a hazard for the
    next tier that derives a name from them.
    """
    return name.lower().replace("_", "")


_FOLD_HINTS = {
    "component": "several tiers derive file and symbol names from a component "
                 "name by changing its case or its underscores (the rust plugin "
                 "fn and plugin key, a java class file on a case-insensitive "
                 "file system), so names this close can land on one name. "
                 "Rename one of the two components.",
    "service": "several tiers derive file and symbol names from a service "
               "name by changing its case or its underscores (the rust "
               "dispatch fn, a java interface class file on a case-insensitive "
               "file system), so names this close can land on one name. "
               "Rename one of the two services.",
}


def _fold_collision_message(kind: str, name: str, other: str, where: str) -> str:
    return (f"{kind} `{name}` collides with {other} ({where}): the two names "
            f"differ only in letter case or underscores, and both reduce to "
            f"`{component_name_fold(name)}`")


def _reject_name_folds(decls: list, kind: str, filename: str,
                       source_of=None) -> None:
    """Refuse two declarations of one `kind` ("component" or "service") whose
    names agree under `component_name_fold`, naming both (issues #2224 and
    #2275). Without this the rust build fails on a doubly defined plugin fn or
    dispatch fn, or one component's plugin key shadows the other's, and the java
    run loads the wrong class on a case-insensitive file system.

    The refusal is the checker's, on every tier, because the program is not
    portable: it would run on python, typescript, go and wasm and break on rust
    and java. An exact repeat is left to `duplicate component` and `duplicate
    service`, which refuse it on their own. `source_of` gives the file a
    declaration came from, for a declaration that does not carry its own."""
    def source(decl) -> str:
        if source_of is not None:
            return source_of(decl) or filename
        return getattr(decl, "source", "") or filename

    first: dict[str, object] = {}
    for decl in decls:
        key = component_name_fold(decl.name)
        prior = first.get(key)
        if prior is None:
            first[key] = decl
            continue
        if prior.name == decl.name:
            continue
        prior_file = source(prior)
        where = (f"line {prior.line}" if prior_file == source(decl)
                 else f"declared in {prior_file}:{prior.line}")
        raise RevlError(
            source(decl), decl.line,
            _fold_collision_message(kind, decl.name, f"{kind} `{prior.name}`", where),
            hint=_FOLD_HINTS[kind],
        )


def _reject_component_name_folds(components: list, filename: str) -> None:
    _reject_name_folds(components, "component", filename)


def _reject_running_component_name_folds(components: list, retained: list,
                                         filename: str) -> None:
    """Refuse an incoming component whose name agrees under
    `component_name_fold` with a running component this admission keeps
    (issue #2276), naming both. Without this a hot-swap leaves the running
    composition holding the pair a single compile refuses. A running component
    the admission withdraws, through `replacing=` or by an incoming component of
    the same name, is not kept, so swapping `KVStore` for `Kvstore` with
    `replacing=("KVStore",)` is still admitted."""
    running: dict[str, str] = {}
    for entry in retained:
        name = entry.get("name")
        if isinstance(name, str):
            running.setdefault(component_name_fold(name), name)
    for comp in components:
        stays = running.get(component_name_fold(comp.name))
        if stays is None:
            continue
        raise RevlError(
            comp.source or filename, comp.line,
            _fold_collision_message("component", comp.name,
                                    f"running component `{stays}`",
                                    "in the manifest"),
            hint=f"the running composition keeps `{stays}`, and a composition "
                 f"holding two names this close breaks the tiers that derive "
                 f"file and symbol names from a component name (the rust "
                 f"plugin fn and plugin key, a java class file on a "
                 f"case-insensitive file system). To swap `{stays}` out for "
                 f"`{comp.name}`, pass `replacing=(\"{stays}\",)`; otherwise "
                 f"rename `{comp.name}`.",
        )


def _reject_running_service_name_folds(services: list, running: dict,
                                       filename: str, source_of=None) -> None:
    """Refuse an incoming service whose name agrees under `component_name_fold`
    with a running service under a different spelling (issue #2334), naming
    both. An admission never withdraws a running service: an incoming service
    of the SAME name redeclares it, gated by the replacement relation, and every
    other running service stays in the composition. So without this a hot-swap
    leaves the composition holding `KVStore` and `Kvstore`, the pair a single
    compile refuses. `source_of` gives the file a declaration came from."""
    held: dict[str, str] = {}
    for name in running:
        if isinstance(name, str):
            held.setdefault(component_name_fold(name), name)
    for svc in services:
        # an exact name is a redeclaration, even in a composition that already
        # holds a second spelling of it
        if svc.name in running:
            continue
        stays = held.get(component_name_fold(svc.name))
        if stays is None:
            continue
        where = (source_of(svc) if source_of is not None else None) or filename
        raise RevlError(
            where, svc.line,
            _fold_collision_message("service", svc.name,
                                    f"running service `{stays}`",
                                    "in the manifest"),
            hint=f"the running composition declares `{stays}`, and an admission "
                 f"does not withdraw a running service, so the composition "
                 f"would hold two names this close, which breaks the tiers that "
                 f"derive file and symbol names from a service name (the rust "
                 f"dispatch fn, a java interface class file on a "
                 f"case-insensitive file system). To change `{stays}`, "
                 f"redeclare it under that exact name; otherwise rename "
                 f"`{svc.name}`.",
        )


def _module_source_text(loader: _ModuleLoader,
                       module: _LoadedModule) -> str | None:
    path = os.path.abspath(module.path)
    if path in loader._sources:
        return loader._sources[path]
    return loader.disk_reads.get(path)


def _unbound_name(program: Program, local: str, kind: str) -> str:
    """A name to suggest in place of `local` that the file does not already
    bind: `OtherCtx` for a type, `other_ind` for a fn or an extern, numbered
    when a `use` list or a declaration of the file has that word."""
    bound = {use.aliases.get(name, name)
             for use in program.uses if use.names is not None
             for name in use.names}
    bound |= {decl.name
              for decl in (list(program.fn_decls) + list(program.externs)
                           + list(program.type_decls) + list(program.services))}
    base = f"Other{local}" if kind == "type" else f"other_{local}"
    candidate, number = base, 1
    while candidate in bound:
        number += 1
        candidate = f"{base}{number}"
    return candidate


def _two_imports_sentence(local: str, first: str, second: str, name: str,
                          other: str) -> str:
    """The refusal of one word that names two imported declarations, with the
    rewrite: `first` and `second` say where each import is written."""
    return (f"`{local}` is imported from {first} and from {second}; give one "
            f"of them another name in its `use` list: `{name} as {other}`")


def _use_line_renaming(use, name: str, other: str) -> str:
    """The `use` line as written, with `name` imported as `other` and every
    other name of the list kept."""
    names = [f"{item} as {other}" if item == name
             else f"{item} as {use.aliases[item]}" if item in use.aliases
             else item
             for item in use.names]
    return f'use "{use.path}" {{ {", ".join(names)} }}'


def _same_loaded_module_copy(loader: _ModuleLoader,
                             left: _LoadedModule,
                             right: _LoadedModule) -> bool:
    """Whether two paths contain byte-identical copies of the same module."""
    if id(left) == id(right):
        return True
    left_path = os.path.abspath(left.path)
    right_path = os.path.abspath(right.path)
    if (os.path.basename(left_path) != os.path.basename(right_path)
            or left_path == right_path):
        return False
    left_text = _module_source_text(loader, left)
    right_text = _module_source_text(loader, right)
    if left_text is None or left_text != right_text:
        return False
    if left_path in loader._sources or right_path in loader._sources:
        return True
    return _same_file_two_copies(left_path, right_path)


def _canonicalize_identical_module_copies(
        loader: _ModuleLoader, root_modules: list[_LoadedModule]) -> None:
    """Share byte-identical imported modules before declarations are merged.

    Roots remain distinct because each root owns composition-level declarations.
    Importers are rewired to the first loaded copy, so each public declaration
    is merged once regardless of which tree resolved its local `use` path.
    """
    modules: list[_LoadedModule] = []
    seen: set[int] = set()
    for module in loader._cache.values():
        if id(module) not in seen:
            modules.append(module)
            seen.add(id(module))

    root_ids = {id(module) for module in root_modules}
    candidates: list[_LoadedModule] = []
    duplicate_of: dict[int, _LoadedModule] = {}
    for module in modules:
        if id(module) in root_ids:
            continue
        match = next((candidate for candidate in candidates
                      if _same_loaded_module_copy(loader, module, candidate)),
                     None)
        if match is None:
            candidates.append(module)
        else:
            duplicate_of[id(module)] = match

    if not duplicate_of:
        return

    by_id = {id(module): module for module in modules}

    def canonical(module: _LoadedModule) -> _LoadedModule:
        return duplicate_of.get(id(module), module)

    for module in modules:
        module.aliases = {name: canonical(used)
                          for name, used in module.aliases.items()}
        for binding in module.bindings:
            binding.used = canonical(binding.used)
        module.pure_dependencies = {
            id(canonical(by_id[dependency]))
            for dependency in module.pure_dependencies
        }
    for path, module in tuple(loader._cache.items()):
        loader._cache[path] = canonical(module)


def _declared_remote_rows(programs) -> list[dict]:
    """The `remote` rows a set of programs declares, as a canonical IR member
    (issue #3352).

    The module compiler lowers services and components and has never carried
    the composition's remote rows, so the IR `revl attest` signs had no trace
    of a remote peer: two compositions differing only in a `remote` row's host
    (or its TLS pin, issue #3328) attested to one identical composition hash.
    Recorded here instead, ADDITIVE and only when a remote row exists, so a
    composition with no remote rows is byte-identical to before.
    """
    rows: list[dict] = []
    for program in programs:
        for decl in program.compositions:
            for remote in decl.remotes:
                row = {
                    "label": remote.label,
                    "key": remote.key,
                    "service": remote.service,
                    "peer": remote.host,
                }
                if remote.pin is not None:
                    row["pin"] = remote.pin
                rows.append(row)
    rows.sort(key=lambda r: (r["label"], r["key"], r["service"], r["peer"],
                             r.get("pin", "")))
    return rows


def _refuse_composition_document(program, filename: str) -> None:
    """Issue #3532: a composition document (a `composition`/`layer` declaration
    and no module declaration) is not a module. The module compiler admits no
    rows from it and used to answer OK with zero components, so the session
    verbs (revl_check, revl_load, ...) saw an empty document with no error and
    no warning. Refuse by name and point at the composition admission path.

    A file that declares a component beside its composition keeps the module
    path: its components are not empty, so it never reaches the zero-component
    answer this guards against. Any other module declaration (a type alias, a
    bare service, an extern) still compiles to zero components and is refused."""
    if program.components:
        return
    decl = None
    kind = ""
    if program.compositions:
        decl, kind = program.compositions[0], "composition"
    elif program.layers:
        decl, kind = program.layers[0], "layer"
    if decl is None:
        return
    raise RevlError(
        filename, getattr(decl, "line", 0) or 0,
        f"this is a {kind} document (`{kind} {getattr(decl, 'name', '')}`), not a "
        f"module — the module compiler admits no rows from it and would answer "
        f"OK with zero components",
        hint="admit it through the composition path (`revl audit` / `revl run` "
             "over the document, or `admit_composition` / `compile_composition`), "
             "where its rows, layers and row config are resolved")


def compile_source(source: str, filename: str = "<string>",
                   manifest: dict | None = None,
                   replacing: tuple[str, ...] = (),
                   modules: dict[str, str] | None = None,
                   profile: AdmissionProfile | None = None,
                   report: dict | None = None,
                   *, closed_world: bool = False) -> dict:
    """Compile source text. A bare call reads nothing from and writes
    nothing to the disk.

    With `manifest=` or `modules=` the disk is read when a `use` is not
    answered by the in-memory sources: the compile then resolves it the way
    `compile_files` does (beside the source's path, then the search path and
    the stdlib), and `report["disk_reads"]` lists what it read. `closed_world=True`
    makes the in-memory sources the whole world: a `use` they do not answer is
    refused with the message the bare call gives, and nothing is read from the
    disk, so `report["disk_reads"]` stays empty. The default False keeps the
    behaviour above. Nothing is ever written.

    `manifest` is the runtime-admission gate (see compile_files); `modules`
    supplies in-memory sources for `use` imports, keyed by the path the
    import names. Together they let a caller — an AI agent iterating on a
    candidate component, typically — check, admit and load code that has
    never existed as a file.

    `profile` (roadmap item 329) is the untrusted-author admission profile:
    when the AUTHOR of `source` is untrusted (the lighthouse code-mode
    direction), it forbids new `extern`/host-block declarations and bounds the
    services the turn may reach to an explicit granted set. A refusal is a
    compile error, not a runtime check. `None` = trusted author, unchanged.

    `report` (issue #1779) is a caller-supplied out-parameter: when given, the
    compile records what it READ there instead of in the returned document, so
    the IR bytes stay identical whether or not a caller asked. `report
    ["dependencies"]` maps each user-origin module the compile loaded from the
    disk to the exact text it compiled for it. `report["host_extern_sources"]`
    maps each compiled source path to the host-body extern names it declared.
    Extern names are unique after lowering, so each name has one declaration
    source in this map.
    """
    _note_declaring_files({})  # no table of an earlier compile (errors.py)
    if manifest is None and not modules:
        rule = _export_rule()
        if rule is not None and rule.applies(profile):
            # issue #2547: text read from a file under `.revl/export/`
            profile = rule.source_profile(filename, profile)
        program = Parser(source, filename).parse()
        _refuse_composition_document(program, filename)   # issue #3532
        if program.uses:
            raise _bare_use_refusal(filename, program.uses[0].line)
        # no-extern refusal first (structural, no IO), so an untrusted author's
        # refusal is unchanged and precedes any body-file concern (item 396).
        _enforce_source([program], profile)
        # issue #1728: the operator's realm bindings, after the profile's
        # structural checks (a placeholder is not a literal realm) and before
        # lowering (G2 and the manifest then read an ordinary realm).
        _bind_realm_placeholders(program, profile.bindings if profile else None)
        _check_user_py_body_imports(program, False)
        # item 396: a bare in-memory source has no module directory and no
        # sources map, so a body file cannot resolve without opening disk, which
        # the `compile_source` contract forbids. Refuse structurally (no IO),
        # mirroring the `use` refusal above (re-review F5).
        if _program_has_body_file(program):
            line = next(
                body.line for ext in program.externs for body in ext.bodies
                if isinstance(body, _ast.HostBodyFile))
            raise RevlError(
                filename, line,
                "an extern host-body file (`= @backend file \"path\"`) needs "
                "`modules=` (in-memory sources) or `compile_files` with a real "
                "source path",
                hint="a bare source string has no module directory from which to "
                     "resolve the file, and `compile_source` reads nothing from "
                     "disk (item 396)")
        # item 396 option B: a ref needs a root tree to jail against and a
        # module directory to resolve relative to; a bare source string has
        # neither. Refuse structurally (no IO), mirroring the body-file refusal.
        if _program_has_ref(program):
            line = next(
                body.line for ext in program.externs for body in ext.bodies
                if isinstance(body, _ast.HostRef))
            raise RevlError(
                filename, line,
                "an extern host-module ref (`= @backend ref sym from \"path\"`) "
                "needs `modules=` (in-memory sources) or `compile_files` with a "
                "real source path",
                hint="a bare source string has no root compile tree to jail the "
                     "ref against, and `compile_source` reads nothing from disk "
                     "(item 396 option B)")
        # issue #1896: a `revl gen-types` file is checked against its model
        # document, which a bare source string has no directory to find.
        if _gen_types.generated_header(source) is not None:
            raise RevlError(
                filename, 1,
                "a `revl gen-types` file needs `modules=` (in-memory sources, "
                "with its model document) or `compile_files` with a real source "
                "path, so its model digest can be checked",
                hint="a bare source string has no directory to find the model "
                     "document in, and `compile_source` reads nothing from disk "
                     "(issue #1896)")
        # item 459 F1: an `asset "..."` needs a root tree to jail against and a
        # module directory to resolve relative to; a bare source string has
        # neither. Refuse structurally (no IO), mirroring the ref refusal above.
        if _program_has_asset(program):
            node = program.assets[0]
            raise RevlError(
                filename, node.line,
                f"an external `asset {node.written!r}` needs `modules=` "
                f"(in-memory sources) or `compile_files` with a real source "
                f"path",
                hint="a bare source string has no root compile tree to jail the "
                     "asset against, and `compile_source` reads nothing from "
                     "disk (item 459)")
        _reject_name_folds(program.services, "service", filename)
        _reject_component_name_folds(program.components, filename)
        _check_declared_type_arity(program, filename)
        document = check_and_lower(
            program, taint_strict=bool(profile and profile.taint_strict),
            untrusted=bool(profile and profile.untrusted))
        _enforce_document(document, profile)
        # issue #3352: same remote-row member as the file path, so an
        # in-memory source attesting a composition hashes the same way.
        remote_rows = _declared_remote_rows([program])
        if remote_rows:
            document["remote_rows"] = remote_rows
        if report is not None:
            report["dependencies"] = {}
            host_externs = sorted(ext.name for ext in program.externs
                                 if ext.bodies)
            report["host_extern_sources"] = (
                {os.path.abspath(filename): host_externs}
                if host_externs else {})
        return document

    virtual = {os.path.abspath(filename): source}
    for path, text in (modules or {}).items():
        virtual[os.path.abspath(path)] = text
    return compile_files([filename], manifest=manifest, replacing=replacing,
                         sources=virtual, profile=profile, report=report,
                         closed_world=closed_world)


def _refuse_unknown_ir_fields(manifest: dict, filename: str) -> None:
    """Refuse a staged IR document that carries a top-level field this frontend
    does not know, naming the field (roadmap item 479).

    The IR boundary is where a previously compiled IR document re-enters the
    frontend as the runtime-admission gate's `manifest`. A field outside
    `IR_TOPLEVEL_FIELDS` is one no schema revision this frontend understands has
    ever emitted: silently ignoring it is exactly how a gate-crate/frontend skew
    (or a hand-forged document) slips an unaccounted-for member past the gate.
    Refuse by name instead — fail closed at the boundary. Unknown members are
    reported sorted so the diagnostic is deterministic across dict orderings.
    """
    unknown = sorted(set(manifest) - IR_TOPLEVEL_FIELDS)
    if not unknown:
        return
    named = ", ".join(f"`{field}`" for field in unknown)
    plural = "s" if len(unknown) > 1 else ""
    known = ", ".join(sorted(IR_TOPLEVEL_FIELDS))
    raise RevlError(
        filename, 0,
        f"staged IR carries unknown top-level field{plural} {named}; this "
        f"frontend refuses an IR document with a field it does not know rather "
        f"than ignoring it (known fields: {known})",
        hint=("a field outside the known IR surface means the document was "
              "produced by a different schema revision or a drifted gate — "
              "recompile it with this frontend, or upgrade the frontend"))


def _refuse_unknown_schema_revision(manifest: dict, filename: str) -> None:
    """Refuse a staged IR document stamped with a schema revision this frontend
    does not know, naming the offending revision (roadmap item 479).

    The companion of `_refuse_unknown_ir_fields`: that refuses an unknown field
    *name*, this refuses a known field (`ir_version`) carrying an unrecognized
    *revision*. A document at a revision outside `IR_SCHEMA_REVISIONS` was
    emitted by a newer/forked frontend or a drifted gate crate; best-effort
    decoding it under the wrong revision is exactly how a crate/frontend skew
    goes undetected. Fail closed at the boundary, naming the revision.

    A bare manifest may legitimately omit `ir_version` (an unversioned
    `manifest`+`services` handoff, or the `plan` reassembly whose revision is
    `None` when neither side carried one); those pass — only a *present*,
    unrecognized revision is refused.
    """
    if "ir_version" not in manifest:
        return
    revision = manifest["ir_version"]
    if revision is None or revision in IR_SCHEMA_REVISIONS:
        return
    known = ", ".join(str(rev) for rev in sorted(IR_SCHEMA_REVISIONS))
    raise RevlError(
        filename, 0,
        f"staged IR declares unknown schema revision `ir_version` {revision!r}; "
        f"this frontend refuses an IR document at a revision it does not know "
        f"rather than decoding it under the wrong one (known revisions: "
        f"{known})",
        hint=("a revision outside the known set means the document was emitted "
              "by a newer or forked frontend, or a drifted gate — recompile it "
              "with this frontend, or upgrade the frontend"))


def compile_files(paths: list[str], manifest: dict | None = None,
                  replacing: tuple[str, ...] = (),
                  sources: dict[str, str] | None = None,
                  profile: AdmissionProfile | None = None,
                  profiles: dict[str, AdmissionProfile | None] | None = None,
                  operator_sources: dict[str, str] | None = None,
                  report: dict | None = None,
                  *, disk_relative_use: bool = True,
                  closed_world: bool = False,
                  cache_dir: str | None = None) -> dict:
    """Compile a composition: all services and components across the files
    are checked and linked together (the composition manifest, DESIGN §4).

    `disk_relative_use` (issue #3152) says whether a `use` written in an
    in-memory (`sources=`) module may resolve relative to that module's own
    directory on disk. The default True is the historical behaviour: for the
    operator-facing doors the admitting directory is the operator's, so a
    relative import inside it is the operator's own layout. False is for a
    door whose source keys the CALLER wrote, such as the bridge gate
    (`gate_service.admit`): such a `use` resolves out of `sources` and the
    search path only, never from a file beside the caller-named key.

    `closed_world` (issue #3395) makes `sources` the whole world: every path in
    `paths` must be a key of `sources`, a `use` the sources do not answer is
    refused (with the message a bare `compile_source` gives for any `use`), and
    nothing is read from the disk, so `report["disk_reads"]` stays empty. It
    differs from `disk_relative_use=False`, which still reads the search path
    and the stdlib. The default False is the historical behaviour.

    `profiles` (roadmap item 426 S4, DESIGN §9.3 Part 2) makes the admission
    profile PER ROOT: a dict keyed by root path (any spelling in `paths`; both
    the given spelling and its abspath are accepted) mapping each root to the
    profile it compiles under. This is the confinement split — a stack layer is
    non-first-party and compiles under `untrusted_author`, while the base
    composition and the operator's site layer are first-party and compile under
    `None`, all in ONE `compile_files` call so the delta is admitted once (the
    pure-fold determinism decision 3 requires). The per-root STRUCTURAL checks
    (no-extern, host-extern reach, no-declassify, no-realm-placement) and the
    granted allowlist run against each root's own profile and NAME THE ROW they
    refuse; the two genuinely whole-compile analysis flags take the JOIN in the
    safe (over-refusing) direction. The `_link` phase itself runs ONCE and
    UNPROFILED over the merged program, exactly as before.

    `profile` (the single-profile form) is unchanged and is the DEFAULT for any
    root not named in `profiles`; passing neither, or only `profile`, is
    byte-identical to the pre-split compiler — every root shares the one profile.

    `operator_sources` (issue #1715) turns on the diff rule for `sources` that
    stand in for an operator's file: a dict keyed by abspath of the operator's
    own text of those files (typically the file on disk). With it, a module
    read from disk is the operator's and the profile checks nothing of it, and
    an in-memory module is checked only for the declarations that are not
    identical to the operator's text (`operator_text`). `None`, the default,
    keeps every in-memory module wholly the author's, byte-identical to before.

    `manifest` — the runtime-admission gate: pass a previously compiled IR
    document (or its `manifest` plus `services`) and the new files are
    linked *against the running composition*: ambient services are in scope
    without redeclaration, and G2/G3 span both. A compiled component whose
    name matches a running one implicitly replaces it (the hot-swap case);
    `replacing` names additional components being withdrawn in the same
    admission (renames).

    The returned document's `components` are only the newly compiled ones;
    its `manifest` describes the whole resulting composition.

    `report` (issue #1779) is the caller-supplied out-parameter described on
    `compile_source`: it carries `report["dependencies"]`, every user-origin
    module the loader read from the disk mapped to the text compiled for it,
    and `report["host_extern_sources"]`, the host-body extern names declared
    by each compiled source path. Extern names are unique after lowering, so a
    name has one declaration source. It also carries `report["disk_reads"]`
    (every module read, install-origin ones included) and, from issue #3198,
    `report["host_file_reads"]` (the NON-module files a `ref`, `asset` or
    `@backend file` body read from disk), so a caller that has to reproduce
    this compile elsewhere (the container-sandboxed runner's item-337
    recompile) can name its exact input set. It is never part of the returned
    document. With `report["record_module_inputs"] = True`, the report also
    records the unnormalized disk text, real paths and use resolutions in
    `report["module_inputs"]` for comparing two compiles.

    Under the export rule (`_export_rule`, issue #2547), on unless the MCP
    server turned it off, an operator compile that names or reaches a file
    under `.revl/export/` compiles that file as author-written, under the
    authoring profile.

    `cache_dir` (issue #3429) opts in to per-file compiled units kept in that
    directory between compiles (`revl.unit_cache`): a file whose unit is there
    under the same key is not parsed again. The document and every refusal are
    the ones a compile without it gives. `None`, the default, reads and writes
    nothing. With a `report`, `report["unit_cache"]` lists the files whose
    unit this compile rebuilt and reused.
    """
    if closed_world:
        held = {os.path.abspath(k) for k in (sources or {})}
        for path in paths:
            if os.path.abspath(path) not in held:
                raise RevlError(
                    path, 1,
                    "this root is not among the in-memory sources, and "
                    "`closed_world` reads nothing from disk",
                    hint="supply it in `sources=`, keyed by its path")
    rule = _export_rule()
    if rule is not None and rule.applies(profile):
        def once(**kwargs) -> dict:
            return _compile_files(paths, manifest, replacing,
                                  closed_world=closed_world,
                                  cache_dir=cache_dir, **kwargs)

        return rule.compile_files(once, paths, sources, profile, profiles,
                                  operator_sources, report,
                                  admitting=manifest is not None,
                                  disk_relative_use=disk_relative_use)
    return _compile_files(paths, manifest, replacing, sources, profile,
                          profiles, operator_sources, report,
                          disk_relative_use=disk_relative_use,
                          closed_world=closed_world, cache_dir=cache_dir)


def _compile_files(paths: list[str], manifest: dict | None = None,
                   replacing: tuple[str, ...] = (),
                   sources: dict[str, str] | None = None,
                   profile: AdmissionProfile | None = None,
                   profiles: dict[str, AdmissionProfile | None] | None = None,
                   operator_sources: dict[str, str] | None = None,
                   report: dict | None = None,
                   *, disk_relative_use: bool = True,
                   closed_world: bool = False,
                   cache_dir: str | None = None) -> dict:
    """One compile, exactly as the caller asked: `compile_files` above."""
    _note_declaring_files({})  # no table of an earlier compile (errors.py)
    # item 426 S4: resolve the per-root profile map keyed by abspath. Every root
    # in `paths` gets an entry: its own profile from `profiles` (looked up by the
    # given spelling or its abspath) or, failing that, the single `profile`
    # default. `profiles=None` leaves the map empty of overrides, so `_profile_for`
    # returns `profile` for every root — the pre-split single-profile behaviour.
    per_root_profiles: dict[str, AdmissionProfile | None] = {}
    for p in paths:
        ap = os.path.abspath(p)
        if profiles is not None and (p in profiles or ap in profiles):
            per_root_profiles[ap] = profiles.get(p, profiles.get(ap))
        else:
            per_root_profiles[ap] = profile
    # #640: hand the loader the FULL per-root map, INCLUDING explicit `None`
    # overrides. Filtering `None` out here dropped an explicit trusted-`None`
    # override back onto `_profile_for`'s fallback (the restrictive `profile`
    # default), so a trusted root's legitimate extern was refused at LOAD time,
    # before per-root enforcement could honour the override. An explicit `None`
    # must survive as a distinct (inert-profile) entry, not become an absent key.
    # Roots not named in `profiles` still resolve to `profile` via `_profile_for`
    # whether their entry is present (value == `profile`) or absent, so this is
    # byte-identical for the default and single-profile paths.
    loader = _ModuleLoader(sources, profile, profiles=per_root_profiles,
                           operator_sources=operator_sources,
                           disk_relative_use=disk_relative_use,
                           closed_world=closed_world,
                           record_module_inputs=bool(report is not None
                                                     and report.get("record_module_inputs")),
                           unit_cache=_unit_cache_for(cache_dir))
    # item 396: mark every root abspath before loading, so the root-scoped
    # no-extern check and body-file resolution skip apply even to a root that is
    # reached as another root's `use` dependency.
    loader.mark_roots(os.path.abspath(p) for p in paths)
    root_modules = [_load_root(loader, path) for path in paths]
    # issue #3532: a composition document handed to the module compiler must
    # be refused by name, never compiled to an empty document.
    for module in root_modules:
        _refuse_composition_document(module.program, module.path)
    _canonicalize_identical_module_copies(loader, root_modules)

    merged = Program(filename=paths[0] if paths else "<none>")
    seen_services: dict[str, str] = {}
    seen_components: dict[str, str] = {}
    # A loaded module can appear more than once in the root list (or be reached
    # both as a root and through an import), so declarations need deduplication.
    # Do not use id(decl) here: object addresses are recycled after collection and
    # can make an unrelated declaration disappear from the merged program.
    emitted_keys: set[tuple[str, str, int]] = set()

    def declaration_key(module: _LoadedModule, kind: str, index: int) -> tuple[str, str, int]:
        return (module.path, kind, index)

    # Components and services from the root modules are the composition.
    # Components are never imported; services are pub by default.
    for module in root_modules:
        for index, svc in enumerate(module.program.services):
            if svc.name in seen_services:
                raise RevlError(module.path, svc.line,
                                f"duplicate service `{svc.name}` (also declared in {seen_services[svc.name]})")
            seen_services[svc.name] = module.path
            merged.services.append(svc)
            emitted_keys.add(declaration_key(module, "service", index))
        for index, comp in enumerate(module.program.components):
            if comp.name in seen_components:
                raise RevlError(module.path, comp.line,
                                f"duplicate component `{comp.name}` (also declared in {seen_components[comp.name]})")
            seen_components[comp.name] = module.path
            merged.components.append(comp)
            emitted_keys.add(declaration_key(module, "component", index))
        # fault tests name a component, and components are never imported, so
        # they ride with the composition's own modules rather than with the
        # pure-declaration closure that carries plain `test` blocks
        for index, fault in enumerate(module.program.fault_tests):
            if declaration_key(module, "fault", index) not in emitted_keys:
                merged.fault_tests.append(fault)
                emitted_keys.add(declaration_key(module, "fault", index))
        # item 256: a bound secret is a composition-scoped declaration, like a
        # component (never imported: it binds against a capability the roots
        # serve). Carry it into the merged program so `_lower_secrets` cross-
        # indexes it against the merged externs on the multi-file / CLI path,
        # exactly as it already does on the single-source `compile_source` path.
        for index, sec in enumerate(getattr(module.program, "secrets", None) or []):
            if declaration_key(module, "secret", index) not in emitted_keys:
                merged.secrets.append(sec)
                emitted_keys.add(declaration_key(module, "secret", index))

    # Directly imported services enter the composition service table. Alias
    # imports do not: a service is referred to by its interface name, not a
    # module-qualified path.
    for module in root_modules:
        for use in module.program.uses:
            used = loader.load(loader.resolve_use(module.dir, module.path, use))
            if use.names is not None:
                for name in use.names:
                    svc = used.services.get(name)
                    if svc is None:
                        continue
                    service_index = used.program.services.index(svc)
                    key = declaration_key(used, "service", service_index)
                    if key not in emitted_keys:
                        if svc.name in seen_services:
                            raise RevlError(module.path, use.line,
                                            f"duplicate service `{svc.name}` (also declared in {seen_services[svc.name]})")
                        seen_services[svc.name] = used.path
                        merged.services.append(svc)
                        emitted_keys.add(key)

    # Pure declarations emitted into the IR: every root module plus the
    # transitive closure of modules whose pure declarations are imported.
    # Private helpers of an imported module are emitted too (its functions
    # may call them), but fn_scopes below keeps them module-private.
    by_id = {id(module): module for module in loader._cache.values()}
    included: list[_LoadedModule] = list(root_modules)
    included_ids: set[int] = {id(m) for m in root_modules}
    queue = list(root_modules)
    while queue:
        module = queue.pop(0)
        # Sets of module ids are useful for membership, but their iteration order
        # depends on allocation and changes across otherwise identical compiles.
        for dep_id in sorted(module.pure_dependencies,
                             key=lambda value: by_id[value].path):
            if dep_id not in included_ids:
                included.append(by_id[dep_id])
                included_ids.add(dep_id)
                queue.append(by_id[dep_id])

    # CAPSTONE SEAM 2 (roadmap 228): a `use`d module's PRIVATE (non-`pub`)
    # top-level declarations must not enter the merged namespace. Before the
    # decls of the included modules are flattened into one program (below),
    # give every private fn/type/extern whose bare name is NOT unique across
    # the included set a per-module-qualified internal name, rewriting the
    # references to it *inside its own module*. `pub` names keep their bare
    # spelling where the composition needs it — the module a name is `use`d
    # from, an `as` alias's whole interface, a root module's own declaration —
    # so two modules that each define a private `Ctx` (or `contains`) co-compile
    # and a `use {dedent}`-then-local-`rstrip` no longer collides, while a
    # genuine duplicate of a root `pub` name still refuses. A `pub`
    # name only `use`d modules declare is module-scoped too, exactly like a
    # private one, and `use "./a.rvl" { label }` resolves to a.rvl's `label`
    # (issue #1908), in the importing file and in no other (issue #3831).
    # See _apply_module_privacy.
    # Issue #1899: a service imported on its own brings the record and variant
    # types its operations name. Importing only `Store` does not make its
    # module a pure dependency, so before this none of that module's types
    # entered the merged table, and a structural literal passed to
    # `store.put(row: Item)` was checked against an `Item` the caller could
    # not resolve: "expects `Item`, got `{qty: Int, ref: Str}`" for equal
    # shapes, where the same literal passed to an imported `fn` unified
    # (docs/records.md section 3.1). Only the PUBLIC types the signatures
    # reach, transitively through their fields and cases, are carried, so a
    # consumer gains no other declaration of that module. They take part in
    # the privacy pass's type namespace, so a caller's own private type of the
    # same name is renamed apart exactly as it is against an imported `fn`'s
    # module.
    #
    # Issue #3831: the service's module is read as a file like any other. A
    # type its signatures name through that module's own `use` is the
    # declaration that `use` named: carried from its module when that module
    # is not merged, and otherwise a claim on the bare spelling (`claims`), so
    # a signature of the composition is spelled the same whatever else the
    # program imports. `lent` are the modules outside the merge that lend a
    # service or a type; the privacy pass binds their imports too.
    carried: list[tuple[_LoadedModule, int]] = []
    claims: dict[str, set[int]] = {}
    lent: list[_LoadedModule] = []
    # (service's module, service, root file that brought it, `use` path)
    composed: list[tuple[_LoadedModule, ServiceDecl, _LoadedModule, str]] = [
        (module, svc, module, "") for module in root_modules
        for svc in module.program.services]
    for module in root_modules:
        for use in module.program.uses:
            if use.names is None:
                continue
            used = loader.load(loader.resolve_use(module.dir, module.path, use))
            composed.extend((used, used.services[name], module, use.path)
                            for name in use.names if name in used.services)
    # which service brought each carried type, for the duplicate report
    carried_by: dict[tuple[int, int], tuple] = {}
    for used, svc, root, use_path in composed:
        for owner, index in _service_type_closure(used, svc):
            if id(owner) in included_ids:
                # merged with the rest of its module
                claims.setdefault(owner.program.type_decls[index].name,
                                  set()).add(id(owner))
            elif (owner, index) not in carried:
                carried.append((owner, index))
                carried_by[(id(owner), index)] = (svc.name, used, root, use_path)
        for owner in [used] + [owner for owner, _ in carried]:
            if id(owner) not in included_ids and owner not in lent:
                lent.append(owner)
    # Which modules are the composition's own (`root_modules`) and which are
    # merely reached through a `use`. The tests merge below needs the
    # distinction: a test that NAMES a component rides with the composition,
    # not with the declaration closure (issue #1904). The privacy pass needs it
    # too: a root module's own declaration is the composition's own name, not a
    # module's (issue #1908).
    root_ids = {id(module) for module in root_modules}
    # issue #3004: the bare spellings of every non-`pub` fn/extern a `use`d
    # module declares, recorded BEFORE the privacy pass renames a clashing one
    # apart, so a body that names one it cannot see is refused with the same
    # G1 module-private diagnostic a named import of it earns. A spelling some
    # included module declares `pub` is left out: that body is missing an
    # import, not reaching into another module's implementation.
    merged.module_private = _module_private_spellings(included, root_ids)
    merged.duplicate_advice = _apply_module_privacy(
        included, carried, root_ids, claims, lent, carried_by)

    for module in included:
        for index, decl in enumerate(module.program.type_decls):
            if declaration_key(module, "type", index) not in emitted_keys:
                merged.type_decls.append(decl)
                emitted_keys.add(declaration_key(module, "type", index))
        # item 130 Slice 5: an `event` declaration is carried by its OWN list
        # (its record half is a sibling `TypeDecl`, copied just above), so the
        # contract table `_lower_event_decls` builds is keyed off `event_decls`.
        # Without this the declaration is dropped by the merge and every
        # multi-file build — which is the CLI path (`__main__` compiles with
        # `compile_files`) — would report that an event `names no declared
        # event`, while the single-source path admits it. Same per-module
        # declaration-key discipline as the other lists, so a module that
        # imports another's event cannot emit it twice.
        for index, decl in enumerate(getattr(module.program, "event_decls", ())):
            if declaration_key(module, "event", index) not in emitted_keys:
                merged.event_decls.append(decl)
                emitted_keys.add(declaration_key(module, "event", index))
        for index, decl in enumerate(module.program.fn_decls):
            if declaration_key(module, "fn", index) not in emitted_keys:
                merged.fn_decls.append(decl)
                emitted_keys.add(declaration_key(module, "fn", index))
        for index, decl in enumerate(module.program.externs):
            if declaration_key(module, "extern", index) not in emitted_keys:
                merged.externs.append(decl)
                emitted_keys.add(declaration_key(module, "extern", index))
        # item 472: a `retention` policy rides with the DECLARATION CLOSURE
        # rather than with the composition's own modules, because the thing that
        # names it is a type qualifier (`Retained[T, <policy>]`) on an extern or
        # a service operation, and those are imported. Dropping it here is the
        # multi-file twin of the item-256 defect where `compile_files` lost
        # `program.secrets`: the single-source path admitted the program and the
        # CLI path refused it for naming a policy "this program does not
        # declare". Same per-module declaration-key discipline as every list
        # above, so an imported policy cannot be carried twice.
        for index, decl in enumerate(getattr(module.program, "retentions", ())):
            if declaration_key(module, "retention", index) not in emitted_keys:
                merged.retentions.append(decl)
                emitted_keys.add(declaration_key(module, "retention", index))
        # item 512: a `model role` rides with the DECLARATION CLOSURE for the
        # same reason a `retention` policy does - the thing that names it is a
        # `route model` arm inside a component, and components are imported.
        # Dropping it here would make the single-source path admit a program the
        # CLI path refuses for naming a role "this program does not declare".
        for index, decl in enumerate(getattr(module.program, "model_roles", ())):
            if declaration_key(module, "model_role", index) not in emitted_keys:
                merged.model_roles.append(decl)
                emitted_keys.add(declaration_key(module, "model_role", index))
        # item 516: a `model council` rides with the same closure, and for the
        # sharper version of the same reason - it NAMES model roles, so a
        # council carried without its roles, or roles carried without the
        # council that binds them, would make the single-source path and the
        # CLI path disagree about whether a member can be placed.
        for index, decl in enumerate(getattr(module.program, "model_councils", ())):
            if declaration_key(module, "model_council", index) not in emitted_keys:
                merged.model_councils.append(decl)
                emitted_keys.add(declaration_key(module, "model_council", index))
        # issue #1938: a `capability <token>(<name>: <kind>)` declaration rides
        # with the DECLARATION CLOSURE for exactly the reason a `retention`
        # policy does - the thing that names it is an `emission[...]` scope on
        # an extern or a service operation, and those are imported. Dropping it
        # here would make the single-source path admit a spelling the CLI path
        # refuses for naming a parameter "this composition does not declare".
        # Same per-module declaration-key discipline as every list above, so an
        # imported declaration cannot be carried twice.
        for index, decl in enumerate(getattr(module.program, "capability_decls", ())):
            if declaration_key(module, "capability", index) not in emitted_keys:
                merged.capability_decls.append(decl)
                emitted_keys.add(declaration_key(module, "capability", index))
        # issue #1904: a `lifecycle test` names the components it `load`s, and
        # components are never imported (`merged.components` above is built from
        # the root modules only). Collecting an imported module's lifecycle test
        # therefore put a `load` of a component this program does not declare
        # into the merged program, and the importer stopped compiling with
        # `unknown component`. A test that names a component rides with the
        # composition's own modules, exactly as a `fault test` does above; it
        # belongs to that module's own `revl test <module>` run, and
        # `revl test a.rvl b.rvl` still collects it, because then both files are
        # roots. A plain `test` (and a `prop test`) needs only pure
        # declarations, so it keeps riding this closure unchanged.
        for index, decl in enumerate(module.program.tests):
            if decl.lifecycle and id(module) not in root_ids:
                continue
            if declaration_key(module, "test", index) not in emitted_keys:
                merged.tests.append(decl)
                emitted_keys.add(declaration_key(module, "test", index))
        # prop tests are pure-declaration tests like plain `test` blocks: they
        # ride with the same closure (roadmap item 37)
        for index, decl in enumerate(module.program.prop_tests):
            if declaration_key(module, "prop_test", index) not in emitted_keys:
                merged.prop_tests.append(decl)
                emitted_keys.add(declaration_key(module, "prop_test", index))

    for used, index in carried:
        key = declaration_key(used, "type", index)
        if key not in emitted_keys:
            merged.type_decls.append(used.program.type_decls[index])
            emitted_keys.add(key)

    # Build checker scopes for every emitted function so a module-private
    # declaration from another module is not accidentally callable.
    for module in included:
        # issue #2195: a module with no `@py` body has nothing to check, so
        # its origin (a realpath per module) is not asked.
        if not _py_host_bodies(module.program):
            continue
        _check_user_py_body_imports(
            module.program,
            loader._origin_install_root(module.path) is not None
            or _contained(module.path, loader.stdlib_real()))
    # issue #3004: a non-`pub` fn or extern of a `use`d (non-root) module is
    # that module's implementation, reachable by bare name only from its own
    # bodies. Before, fn bodies resolved externs against EVERY extern of the
    # merged program, and `test` / `prop test` blocks and components against
    # every fn and extern of it, so another module's private extern (and, from a
    # test or component, its private fn) was callable by bare name although
    # importing it by name is refused. Each module's namespace is now the one it
    # had, less the OTHER used modules' private declarations; the scopes carry
    # the externs explicitly, so `_lower_fns` adds none of its own. The ROOT
    # modules' declarations stay shared: they are one composition (a row file
    # names the externs of the files its composition `use`s with no `use` of
    # its own). A `pub` name that was not imported still resolves, as before.
    hidden_of: dict[int, set[str]] = {}
    for module in included:
        if id(module) not in root_ids:
            hidden_of[id(module)] = (
                {fn.name for fn in module.program.fn_decls if not fn.public}
                | {ext.name for ext in module.program.externs if not ext.public})
    all_hidden: set[str] = set().union(*hidden_of.values())
    all_externs = {ext.name for ext in merged.externs}
    all_fns = {fn.name for fn in merged.fn_decls}
    for module in included:
        hidden = all_hidden - hidden_of.get(id(module), set())
        callables = ({fn.name for fn in module.program.fn_decls}
                     | set(module.named_fns)
                     | (all_externs - hidden))
        blocks_scope = (all_fns | all_externs) - hidden
        # issue #3831: the name written after the alias, to the spelling its
        # declaration has in the merged program
        alias_fns = {
            alias: {name: fn.name for name, fn in used.public_fns.items()}
            for alias, used in module.aliases.items()
        }
        for fn in module.program.fn_decls:
            merged.fn_scopes[id(fn)] = callables
            merged.fn_alias_scopes[id(fn)] = alias_fns
        for block in (list(module.program.tests)
                      + list(module.program.prop_tests)
                      + list(module.program.components)):
            merged.fn_scopes[id(block)] = blocks_scope

    # Declaration provenance for why-traces: every module the loader touched,
    # so a trace hop into an imported fn names the file it was declared in.
    for module in loader._cache.values():
        merged.decl_files.update(module.program.decl_files)

    ambient = None
    if manifest is not None:
        # item 479: refuse an unknown top-level field, then an unrecognized
        # schema revision, at the IR boundary BY NAME before reading any member,
        # rather than silently ignoring it or decoding under the wrong revision.
        _refuse_unknown_ir_fields(manifest, paths[0] if paths else "<manifest>")
        _refuse_unknown_schema_revision(
            manifest, paths[0] if paths else "<manifest>")
        running = manifest.get("manifest", manifest)
        dropped = set(replacing) | {comp.name for comp in merged.components}
        ambient = {
            "services": manifest.get("services") or {},
            "components": [
                entry for entry in (running.get("components") or [])
                if entry.get("name") not in dropped
            ],
            # key -> service, so the admission gate (§5) can tell which running
            # components consume/provide a redeclared service. The manifest's
            # `inject`/`provides` are bare key lists; the service each key
            # carries lives on the full IR document's `components`, whose
            # `provides` is a {key: service} map. When only a bare manifest was
            # supplied this stays empty and the gate stays conservative.
            "provision_services": _provision_services(manifest),
            # key -> {type, component}: the state hand-off each running provider
            # exports (roadmap item 53). Read off the full IR document's
            # `components` (whose `handoff` survives lowering), not the manifest
            # projection. A dropped provider's hand-off is exactly what a
            # replacement must accept, so dropped entries stay in — the gate
            # compares the replacement's *accepted* shape against them.
            "handoffs": _running_handoffs(manifest),
            # the declared-type table those hand-off spellings are written
            # against: a nominal name in `handoffs` means what the RUNNING
            # version declared it to be, which the replacement's own table
            # cannot say. Absent for a manifest that carries none.
            "handoff_types": manifest.get("types") or {},
            # item 186 / issue #86: what this admission WITHDRAWS from the
            # running composition — `replacing=` plus every running component
            # the candidate redeclares by name. `components` above is the
            # RETAINED half, and the difference is exactly what the gate needs
            # to tell a provision that moved provider (fine) from one that is
            # gone (a retained consumer is stranded, refused in `admission`).
            # Empty on a cold start and on a pure addition, so a compile that
            # withdraws nothing is byte-identical.
            "withdrawn": [
                entry for entry in (running.get("components") or [])
                if entry.get("name") in dropped
            ],
        }
    # roadmap item 329, item 426 S4: the untrusted-author profile, structural
    # (pre-lowering) half — refuse a new extern/host-block, a self-minted
    # declassifier, or a self-chosen realm in the admitted source BEFORE lowering
    # it. Scoped to the root modules (the source actually being admitted, not the
    # pre-granted imported closure) and, since S4, PER ROOT: each root is enforced
    # against its OWN profile, so a first-party root that legitimately declares an
    # extern admits while a non-first-party (stack-layer) root declaring one is
    # refused, both in this one call. The refusal names that root's file. Inert
    # for a root whose profile is None, so a trusted compile is byte-identical.
    #
    # items 330 + 329/transitive: the import/reach bypass of the no-extern check,
    # also per root. `compile_files` merges the whole transitive `included`
    # closure into one program, so an untrusted turn reaches host code through a
    # `pub fn` wrapper in a NON-root module too. Feed the reach sweep every
    # host-body extern in the merged closure (not just the root's imports) and let
    # it follow the transitive call graph across `merged.fn_decls`, starting from
    # THIS root's bodies; refused before lowering runs a body. The feeder is the
    # same merged-closure set for every root — only the starting root and its
    # profile (granted set) differ.
    included_host = _included_host_externs(included)
    for module in root_modules:
        root_profile = per_root_profiles.get(os.path.abspath(module.path), profile)
        # the author's delta is taken BEFORE the placeholders are bound: a
        # bound `?<name>` is the operator's value, not the author's text
        authored = loader.delta_for(os.path.abspath(module.path), module.program)
        _enforce_source([authored], root_profile)
        # issue #1728, as in `compile_source`: bound with THIS root's profile.
        _bind_realm_placeholders(module.program,
                                 root_profile.bindings if root_profile else None)
        if root_profile is not None and root_profile.no_extern:
            _check_no_host_extern_reach(
                [authored], merged.fn_decls, included_host, root_profile)
    if loader.diffs_operator_text:
        _enforce_authored_imports(loader, included, root_modules, merged,
                                  included_host, profile)
    # ...and an imported module's placeholders with the compile's own profile, so
    # no `?<name>` realm ever reaches lowering unbound.
    for module in included:
        if id(module) not in root_ids:
            _bind_realm_placeholders(module.program,
                                     profile.bindings if profile else None)
    # The two genuinely whole-compile analysis flags (DESIGN §9.3 Part 3) take the
    # JOIN across roots, in the safe (over-refusing) direction. `taint_strict`
    # only ADDS taint edges, so a composition containing any taint-strict root
    # compiles taint-strict throughout — the direction decision 3's soundness
    # relies on. `untrusted` is only a refusal-redaction trigger; the design wants
    # it keyed per refusal site by the row that raised the diagnostic, which is an
    # S5-panel/navigate concern not yet built, so it is joined here too. Joining
    # can only OVER-redact a first-party diagnostic (hide detail), never admit
    # anything, so it is safe as an interim. When every root shares one profile
    # (the single-profile default) the join is that profile's own value, so this
    # is byte-identical to the pre-split compiler.
    _root_profs = [p for p in per_root_profiles.values() if p is not None]
    _taint_strict = any(p.taint_strict for p in _root_profs)
    _untrusted = any(p.untrusted for p in _root_profs)
    _reject_name_folds(merged.services, "service", merged.filename,
                       source_of=lambda svc: seen_services.get(svc.name))
    _reject_component_name_folds(merged.components, merged.filename)
    if ambient is not None:
        _reject_running_service_name_folds(
            merged.services, ambient["services"], merged.filename,
            source_of=lambda svc: seen_services.get(svc.name))
        _reject_running_component_name_folds(
            merged.components, ambient["components"], merged.filename)
    _check_declared_type_arity(merged, merged.filename)
    document = check_and_lower(
        merged, ambient, taint_strict=_taint_strict, untrusted=_untrusted)
    # the allowlist half — refuse a reach outside the granted service set, on the
    # lowered document's resolved requires/provides. Since S4 this is per root:
    # each admitted component's reaches are bounded by the granted set of the
    # profile of the ROOT that declared it, and a cross-root reach is an outward
    # reach (fail closed). A single-profile compile takes the unchanged whole-doc
    # path so it stays byte-identical.
    if loader.diffs_operator_text:
        _owners = _authored_owners(
            loader, root_modules, seen_components, per_root_profiles, profile)
    elif profiles is None:
        _owners = None
    else:
        _owners = {name: (os.path.abspath(path),
                          per_root_profiles.get(os.path.abspath(path), profile))
                   for name, path in seen_components.items()}
    if ambient is not None and ambient["withdrawn"]:
        # the running owner of a provision is decided before the allowlist
        # reads the candidate's provision of that key as its own wiring
        # Per-root `profiles=` is the composition fold's delta: what it
        # withdraws is the composition document's own `replace`, already
        # decided there, and the same rows admit in the full compile.
        if _owners is None:
            _check_running_owner(
                document, ambient["withdrawn"], manifest,
                {comp.get("name"): profile
                 for comp in document.get("components") or []})
        elif loader.diffs_operator_text:
            _check_running_owner(
                document, ambient["withdrawn"], manifest,
                {name: owner[1] for name, owner in _owners.items()},
                {name: per_root_profiles.get(os.path.abspath(path), profile)
                 for name, path in seen_components.items()})
    if loader.diffs_operator_text:
        _enforce_document_per_root(document, _owners)
    elif profiles is None:
        _enforce_document(document, profile)
    else:
        # #643: carry each component's owning ROOT (its declaring root abspath),
        # not just that root's profile. Enforcement groups by ROOT so that two
        # DISTINCT roots sharing one `AdmissionProfile` object stay isolated —
        # one root's provision must not make another root's cross-root reach
        # count as internal ("own") wiring. `seen_components[name]` is the path
        # of the root module that declared the component (components are never
        # imported), so its abspath is the canonical source-root owner.
        _enforce_document_per_root(document, _owners)
    # roadmap 422 F7: which file each `use "stdlib/..."` actually got. ADDITIVE
    # and present only when one of them did not come from this compiler's own
    # stdlib, so a composition that imports the shipped modules carries no new
    # IR key and every existing audit is byte-identical.
    if loader.stdlib_shadow:
        document["stdlib_shadow"] = loader.stdlib_shadow
    # issue #3352: a `remote` row's peer address and TLS pin are admission facts
    # the module IR never carried, so they were outside the attested hash.
    # ADDITIVE and present only when a root document declares a remote row.
    remote_rows = _declared_remote_rows([m.program for m in root_modules])
    if remote_rows:
        document["remote_rows"] = remote_rows
    # issue #1896: the model digest of each generated types file, checked at
    # load. ADDITIVE and present only when one was loaded.
    if loader.generated_from:
        document["generated_from"] = sorted(
            loader.generated_from, key=lambda row: (row["file"], row["model"]))
    if manifest is not None:
        # The admission gate. Compiling a draft is fine — that is how an
        # agent gets a verdict on the parts it has written — but admitting
        # one into a running composition is not: a hole has a type and no
        # implementation (docs/holes.md).
        refuse_admission(document)
    if report is not None:
        # issue #1779: what the compile READ, reported OUTSIDE the document so
        # the IR bytes are identical whether or not a caller asked for it. Only
        # the loader knows which paths a `use` resolved to and what text it
        # compiled for each.
        report["dependencies"] = dict(loader.dependencies)
        report["disk_reads"] = dict(loader.disk_reads)
        if loader.module_resolutions is not None:
            report["module_inputs"] = {
                "resolutions": loader.module_resolutions,
                "realpaths": loader.module_realpaths,
                "raw_texts": loader.module_raw_texts,
                "stdlib": loader._stdlib_real_and_parent(),
            }
        # issue #3198: the non-module files the compile read (ref, asset, host
        # body), so a container-sandboxed recompile can be handed their mounts.
        report["host_file_reads"] = sorted(loader.host_file_reads)
        host_extern_sources: dict[str, list[str]] = {}
        for name, (_extern, path) in _included_host_externs(included).items():
            host_extern_sources.setdefault(os.path.abspath(path), []).append(name)
        report["host_extern_sources"] = {
            path: sorted(names) for path, names in host_extern_sources.items()
        }
        if loader.unit_cache is not None:
            report["unit_cache"] = loader.unit_cache.summary()
    return document


def _unit_cache_for(cache_dir: str | None):
    """The compiled-unit cache over `cache_dir` (issue #3429), or None when
    the caller did not opt in. Imported only on opt-in."""
    if cache_dir is None:
        return None
    from .unit_cache import UnitCache  # noqa: PLC0415 - lazy, no cycle
    return UnitCache(cache_dir)


def _extern_signature(ext) -> str:
    """A compact `(P, Q) -> R` rendering of an extern's signature, for the
    duplicate-extern collision message (roadmap 393)."""
    params = ", ".join(p.type or "?" for p in ext.params)
    return f"({params}) -> {ext.returns or '()'}"


def _reject_clashing_private_externs(included: list[_LoadedModule]) -> None:
    """Refuse two modules that each privately declare the same extern name with
    DIFFERENT signatures (roadmap 393, revl-harness F-H39.2).

    Unlike a private fn — which carries its own body and so may be renamed apart
    invisibly — an extern names a host requirement by its bare name. Two modules
    privately declaring `si_now_ms` with `() -> Str` and `() -> Int` is a real
    collision; the private-namespace rename would only hide it and let a caller
    of the bare name fall through to the misleading `is not a declared
    requirement of <Component>` G1 error. Report it here as what it is.

    Identical-signature private externs stay renamed-apart (harmless, and this
    keeps the pass a no-op for every composition that compiles today).
    """
    by_name: dict[str, list[tuple[_LoadedModule, object]]] = {}
    for module in included:
        for ext in module.program.externs:
            if not ext.public:
                by_name.setdefault(ext.name, []).append((module, ext))

    for name, decls in by_name.items():
        if len({id(m) for m, _ in decls}) < 2:
            continue  # a single module re-declaring is caught as `duplicate extern`
        # name the first pair whose signatures actually differ.
        for i in range(len(decls)):
            for j in range(i + 1, len(decls)):
                m_a, ext_a = decls[i]
                m_b, ext_b = decls[j]
                if id(m_a) == id(m_b):
                    continue
                sig_a = _extern_signature(ext_a)
                sig_b = _extern_signature(ext_b)
                if sig_a == sig_b:
                    continue
                path_a = os.path.abspath(m_a.path)
                path_b = os.path.abspath(m_b.path)
                raise RevlError(
                    path_a, ext_a.line,
                    f"duplicate extern `{name}` declared in {path_a} and "
                    f"{path_b} (signatures differ: `{sig_a}` vs `{sig_b}`)",
                    hint="an extern names a host requirement by its bare name, "
                         "so unlike a private `fn` it cannot be renamed apart "
                         "per module — give the two host functions distinct "
                         "names, or `pub` one and `use` it from the other module "
                         "so a single declaration is shared",
                )


def _reject_cross_module_case_collisions(included: list[_LoadedModule]) -> None:
    """Refuse an ADT CASE name that another module already spends on a top-level
    `type`, `fn` or `extern` (issue #1145).

    Item 228's private-namespace rule builds exactly two tables — fn/extern
    names and `type` DECLARATION names — and renames a private decl whose bare
    name is not unique across the merged set. A case name is in neither table,
    so the merge never sees it, and the merged program ends up with one name
    carrying two meanings:

        selfhost/types.rvl   type Field = { name: Str, ty: Str }   (a record)
        selfhost/parser.rvl  pub type Expr = … | Field(FieldN) | … (a case)

    Merged by a `use` edge the two compile with no diagnostic. Both are
    CONSTRUCTORS in the merged value namespace, so `Field(x)` has two readings;
    both are also emitted as one top-level symbol per tier (`class Field:` for
    the record and `class Field(Expr):` for the case land in the same module),
    so which one survives is decided by the order the merge happened to flatten
    the modules in. The measured consequence was 415 of 761 census programs
    faulting with `Field() takes no arguments` while every unit oracle — each of
    which compiles its file ALONE — stayed green.

    Why refuse rather than rename apart, which is what 228 does for a private
    fn or type: a case name cannot be renamed. It has no visibility of its own
    (it inherits its ADT's), so a case of a `pub` type is part of the module's
    interface — `use "./parser.rvl" { Expr }` imports the right to write
    `Field(n)` and to match on `Field`. The bare spelling is also the emitted
    representation: it is the IR's `"case": "Field"`, the pattern name in every
    `match`, and the per-tier constructor symbol. Renaming it apart is not
    invisible, so there is nothing to mangle and the only honest answer is the
    one 228 already gives when neither side can move (two `pub` names, or the
    private-extern case above): refuse by name, citing both declaration sites.

    Deliberately NOT refused here:

    * the same file declaring both. The merge seam is where the two spellings
      stop being visible to their author; inside one file the order is the
      author's, and a `type` written before the ADT whose case shares its name
      stays admitted (`examples/rejections/t18_type_alias_cycle.rvl` declares
      that shape and must keep refusing for its own reason). The single-file
      forms that do replace the constructor, a same-named `fn`, `extern` or
      `component`, or a `type` written after the ADT, are refused by
      `lower._refuse_case_name_collisions` (issue #3138).
    * two modules declaring the SAME case name on different ADTs. That one is
      already loud rather than silent: `lower.py::_case_table` drops an
      ambiguous case from the constructor table, so the use site refuses with
      "`Field` is not declared in this function" (G1) instead of building a
      wrong program.
    """
    cases: dict[str, list[tuple[_LoadedModule, TypeDecl, object]]] = {}
    others: dict[str, list[tuple[_LoadedModule, str, int]]] = {}
    for module in included:
        seen_cases: set[str] = set()
        for decl in module.program.type_decls:
            others.setdefault(decl.name, []).append((module, "type", decl.line))
            for case in decl.cases:
                # a case repeated inside one ADT is `duplicate case` in
                # lower.py; record the first so the citation is stable.
                if case.name in seen_cases:
                    continue
                seen_cases.add(case.name)
                cases.setdefault(case.name, []).append((module, decl, case))
        for fn in module.program.fn_decls:
            others.setdefault(fn.name, []).append((module, "fn", fn.line))
        for ext in module.program.externs:
            others.setdefault(ext.name, []).append((module, "extern", ext.line))

    # `included` is already deterministic (roots, then the closure walked in
    # path order), and both tables preserve it, so the pair reported for a
    # program with several collisions is stable across compiles.
    for module, decl, case in [entry for name in cases for entry in cases[name]]:
        for other, kind, line in others.get(case.name, ()):
            if id(other) == id(module):
                continue
            case_path = os.path.abspath(module.path)
            other_path = os.path.abspath(other.path)
            article = "an" if kind == "extern" else "a"
            raise RevlError(
                case_path, case.line,
                f"duplicate name `{case.name}` across a `use` edge: a case of "
                f"`{decl.name}` declared in {case_path}:{case.line} and "
                f"{article} {kind} `{case.name}` declared in "
                f"{other_path}:{line}",
                hint="the two merge into one program, where `"
                     f"{case.name}(…)` names both — a case constructor and "
                     f"{article} {kind} — and each tier emits them as one "
                     "symbol, so which one a call resolves to depends on the "
                     "order the modules were merged in. Unlike a private `fn` "
                     "or `type`, a case name cannot be renamed apart per "
                     "module: it is the module's interface (what `use` imports "
                     "and what a `match` arm spells) and the emitted "
                     "constructor. Rename one of the two declarations.",
            )


def _public_val_names(module: _LoadedModule) -> set[str]:
    """The bare value names the module exports (`pub fn` + `pub extern`)."""
    return set(module.public_fns) | set(module.public_externs)


def _public_type_names(module: _LoadedModule) -> set[str]:
    """The bare type names the module exports (`pub type`)."""
    return set(module.public_types)


def _imported_bare_names(included: list[_LoadedModule]) -> dict[str, set[int]]:
    """{bare name: {id(module) it was imported from}} for the names the included
    modules reach OUT of their own module — what `use "./m.rvl" { name }` names,
    and every public name of a module `use`d `as` an alias (`alias.fn(args)`
    lowers to a call of the module's `fn`, item 230, and its types are written
    bare)."""
    reaches: dict[str, set[int]] = {}
    for module in included:
        # by the name the used module declares: an alias is the importing
        # file's own word for it (issue #3831)
        for binding in module.bindings:
            reaches.setdefault(binding.name, set()).add(id(binding.used))
        for used in module.aliases.values():
            for name in _public_val_names(used) | _public_type_names(used):
                reaches.setdefault(name, set()).add(id(used))
    return reaches


def _two_copies_of_one_module(owner_ids: list[int], by_id: dict[int, _LoadedModule]) -> bool:
    """Whether two of these owners are the same file under two paths (roadmap
    394). Those are not two modules sharing a name but ONE module loaded twice,
    which the duplicate report already names — with both resolved absolute
    paths, and the copies called out."""
    paths = [by_id[i].path for i in owner_ids]
    return any(_same_file_two_copies(a, b)
               for index, a in enumerate(paths) for b in paths[index + 1:])


def _bare_views(included: list[_LoadedModule], root_ids: set[int], kind: str,
                carried: list | None = None) -> dict[int, dict[str, set[int]]]:
    """{id(file): {bare name: {id(module) whose declaration the name can mean
    there}}} for one namespace, `kind` "value" (fns and externs) or "type"
    (issue #3831). A file can write a name bare for its own declaration and for
    what a `use` list binds under that name. A type of a module used `as` an
    alias is written bare too (only its fns are qualified). The root files are
    one composition and count as one file: they share their declarations and
    their imports, and the types an imported service carries. A name with two
    ids in one file's view is a name that file sees twice."""
    def declared(module: _LoadedModule) -> list[str]:
        program = module.program
        if kind == "type":
            return [decl.name for decl in program.type_decls]
        return [decl.name for decl in list(program.fn_decls) + list(program.externs)]

    shared: dict[str, set[int]] = {}
    views: dict[int, dict[str, set[int]]] = {}
    for module in included:
        view: dict[str, set[int]] = shared if id(module) in root_ids else {}
        own = declared(module)
        for name in own:
            view.setdefault(name, set()).add(id(module))
        for binding in module.bindings:
            if binding.kind == kind:
                view.setdefault(binding.local, set()).add(id(binding.used))
        if kind == "type":
            for used in module.aliases.values():
                for name in used.public_types:
                    if name not in own:
                        view.setdefault(name, set()).add(id(used))
        views[id(module)] = view
    if kind == "type":
        for used, index in carried or ():
            shared.setdefault(used.program.type_decls[index].name,
                              set()).add(id(used))
    return views


def _refuse_alias_seen_twice(included: list[_LoadedModule],
                             root_ids: set[int]) -> None:
    """Refuse a file in which an import alias names a second declaration too
    (issue #3831). An alias `{ imported as local }` is the importing file's
    word and no declaration is renamed to it, so lowering's duplicate report
    never sees the clash. One file's two `use` lists and its own declarations
    are settled by the loader (`_bind_import`,
    `_refuse_import_declared_locally`). What is left is seen only across
    files: the root files are one composition and count as one file, and a
    type of a module used `as` an alias is written bare."""
    def where(file: _LoadedModule, line: int, importer: _LoadedModule) -> str:
        if file is importer:
            return f"line {line}"
        return f"line {line} of {relpath_or_abs(file.path)}"

    roots = [module for module in included if id(module) in root_ids]
    for kind in ("value", "type"):
        for module in included:
            files = roots if id(module) in root_ids else [module]
            for binding in module.bindings:
                if binding.kind != kind or binding.local == binding.name:
                    continue
                local = binding.local
                other = _unbound_name(module.program, local, kind)
                rename = f"`{binding.name} as {other}`"
                here = f"{binding.path} on line {binding.line}"
                for file in files:
                    for prior in file.bindings:
                        if (prior.kind != kind or prior.local != local
                                or (prior.used is binding.used
                                    and prior.name == binding.name)):
                            continue
                        raise RevlError(
                            module.path, binding.line,
                            _two_imports_sentence(
                                local,
                                f"{prior.path} on "
                                + where(file, prior.line, module),
                                here, binding.name, other),
                            code="G1", category="binding",
                            plain=_plain("G1", "two_imports", local))
                    program = file.program
                    declared = (program.type_decls if kind == "type" else
                                list(program.fn_decls) + list(program.externs))
                    for decl in declared:
                        if decl.name != local:
                            continue
                        raise RevlError(
                            module.path, binding.line,
                            f"`{local}` is imported from {here} and declared "
                            f"on {where(file, decl.line, module)}; give the "
                            f"import another name in its `use` list: {rename}",
                            code="G1", category="binding",
                            plain=_plain("G1", "import_and_own", local))
                    if kind != "type":
                        continue
                    for use in program.uses:
                        used = file.aliases.get(use.alias) if use.names is None else None
                        if (used is None or used is binding.used
                                or local not in used.public_types):
                            continue
                        raise RevlError(
                            module.path, binding.line,
                            _two_imports_sentence(
                                local,
                                f"{use.path} on "
                                + where(file, use.line, module),
                                here, binding.name, other),
                            code="G1", category="binding",
                            plain=_plain("G1", "two_imports", local))


def _duplicate_advice(name: str, kind: str, views: dict[int, dict[str, set[int]]],
                      included: list[_LoadedModule],
                      root_ids: set[int]) -> tuple[str, str] | None:
    """(hint, fix) for a duplicate of `name` that is left standing because one
    file sees two of its declarations, when a `use` list brought one of them
    there: that import can take another name (issue #3831). The root files
    count as one file, so each import is cited with the file it is written
    in. None when no import is involved: two declarations are then renamed
    where they are declared."""
    roots = [module for module in included if id(module) in root_ids]
    for module in included:
        if len(views.get(id(module), {}).get(name, ())) < 2:
            continue
        files = roots if id(module) in root_ids else [module]
        imports = [(file, binding) for file in files for binding in file.bindings
                   if binding.local == name and binding.kind == kind]
        if not imports:
            continue
        file, binding = imports[-1]
        use = next((use for use in file.program.uses
                    if use.names is not None and use.line == binding.line
                    and binding.name in use.names), None)
        if use is None:
            continue
        other = _unbound_name(file.program, name, kind)

        def cite(pair) -> str:
            cited, bound = pair
            return (f"{bound.path} on line {bound.line} of "
                    f"{relpath_or_abs(cited.path)}")

        first = next((pair for pair in imports
                      if pair[1].used is not binding.used), None)
        if first is not None:
            hint = _two_imports_sentence(name, cite(first), cite(imports[-1]),
                                         binding.name, other)
        else:
            hint = (f"`{name}` is imported from {cite(imports[-1])}; give the "
                    f"import another name in its `use` list: "
                    f"`{binding.name} as {other}`")
        return hint, _use_line_renaming(use, binding.name, other)
    return None


def _carried_duplicate_advice(name: str, carried: list,
                              carried_by: dict) -> tuple[str, str] | None:
    """(hint, fix) for a duplicate of the type `name` in which one side came
    with a service imported by name (issue #3831). The composition never
    wrote a `use` of that type, and the report names its declaring file, so
    the hint says which service brought it. A carried type keeps the name it
    is declared under; imported under an alias it is merged with its module
    and told apart from the other declaration."""
    for used, index in carried:
        brought = carried_by.get((id(used), index))
        if brought is None or used.program.type_decls[index].name != name:
            continue
        service, lender, root, use_path = brought
        where = relpath_or_abs(used.path)
        if used is lender and use_path:
            path = use_path
        else:
            path = os.path.relpath(used.path, root.dir).replace(os.sep, "/")
            if not path.startswith("."):
                path = "./" + path
        other = _unbound_name(root.program, name, "type")
        fix = f'use "{path}" {{ {name} as {other} }}'
        hint = (f"service `{service}` of {relpath_or_abs(lender.path)} names "
                f"the `{name}` of {where}, which comes with it; to keep "
                f"that `{name}` beside the other, import it under another "
                f"name in {relpath_or_abs(root.path)}: `{fix}`")
        return hint, fix
    return None


def _pub_names_to_scope(owners: dict[str, set[int]], by_id: dict[int, _LoadedModule],
                        reaches: dict[str, set[int]], root_ids: set[int],
                        publics,
                        views: dict[int, dict[str, set[int]]] | None = None,
                        claims: dict[str, set[int]] | None = None,
                        left: list[str] | None = None,
                        ) -> dict[str, set[int]]:
    """{name: {id(module) that keeps the bare spelling}} for every `pub` name
    this pass must give module scope to (issue #1908).

    `owners` maps a bare name to the ids of the modules declaring it, and
    `reaches` (`_imported_bare_names`) maps a name to the modules it was
    imported FROM. A name at most ONE included module declares `pub` needs
    nothing here: the private rule below already settles the rest. For a name
    two or more modules declare `pub`, the merged program can hold only as many
    bare spellings as it has claims on the bare name:

    * the module a name was imported FROM — `use "./a.rvl" { label }` means the
      importer's bare `label` IS `a.rvl`'s, so a.rvl's spelling must stand;
    * a ROOT module's own declaration is the composition's own name rather than
      a module's, so it stands too;
    * a module outside `included` (a carried service type, issue #1899) cannot
      be renamed by this pass, so its spelling stands.

    When exactly one claim stands — the ordinary "one module exports `label`,
    another module happens to use that name internally" — every other `pub`
    owner is renamed apart like a private one, and `use "./a.rvl" { label }`
    resolves to a.rvl's `label` (issue #1908).

    Issue #3831: when more than one stands, the name is scoped to the files
    that import it, as long as no single file sees two of the declarations
    (`views`, from `_bare_views`). A root's own declaration and a carried type
    cannot move, so at most one of those may exist; it keeps the bare spelling.
    Failing one, the declaration the root files write by that name keeps it
    when there is exactly one such, else the one the composition names
    (`claims`), so the composition's own names do not
    change when a module deeper in the program imports a same-named export of
    another module. Every other owner is renamed apart, and each importing file is
    rewritten to the spelling of the declaration it named
    (`_apply_module_privacy`). Where a file does see two (two roots, a root
    declaration beside an import of the name, a type of two modules used `as`
    aliases) no side is renamed and the duplicate report naming both files is
    the answer. One name bound by two `use` lists of a file never reaches this
    pass: the loader refuses it (`_bind_import`).

    `claims` maps a name to the modules whose declaration the composition
    itself names: what the root files import, under an alias too, and the
    types a service signature of the composition names. `left` collects the
    names left as duplicates."""
    views = views or {}
    scoped: dict[str, set[int]] = {}
    for name, owner_ids in owners.items():
        pub_ids = [i for i in owner_ids if i in by_id and name in publics(by_id[i])]
        carried_ids = {i for i in owner_ids if i not in by_id}
        if (len(pub_ids) + len(carried_ids) < 2
                or _two_copies_of_one_module(pub_ids, by_id)):
            continue
        fixed = {i for i in pub_ids if i in root_ids} | carried_ids
        bare = fixed | {i for i in pub_ids if i in reaches.get(name, ())}
        if len(bare) > 1 and (len(fixed) > 1
                              or any(len(view.get(name, ())) > 1
                                     for view in views.values())):
            if left is not None:
                left.append(name)
            continue
        if not fixed:
            # the one declaration the root files write by this name, else the
            # one the composition names at all, else the one that is imported
            written = {i for root in root_ids
                       for i in views.get(root, {}).get(name, ())}
            for holders in (written, (claims or {}).get(name, set()), bare):
                if len(holders & set(pub_ids)) == 1:
                    fixed = holders & set(pub_ids)
                    break
        scoped[name] = fixed
    return scoped


def _module_scopes_apart(decl, module: _LoadedModule, owners: dict[str, set[int]],
                         scoped: dict[str, set[int]]) -> bool:
    """Whether `decl`'s bare name must be renamed to a per-module spelling: a
    colliding PRIVATE name (roadmap 228), or a `pub` name `scoped` gave module
    scope to while leaving the bare spelling to another module (issue #1908)."""
    if not decl.public:
        return len(owners.get(decl.name, ())) > 1
    return decl.name in scoped and id(module) not in scoped[decl.name]


def _module_private_spellings(included: list[_LoadedModule],
                              root_ids: set[int]) -> dict[str, str]:
    """{bare name: declaring file} for every non-`pub` fn/extern of a `use`d
    (non-root) module of `included` that no included module declares `pub`
    (issue #3004). A root's declaration is the composition's own, never an
    import, so it is left to the ordinary undeclared-name refusal."""
    public: set[str] = set()
    private: dict[str, str] = {}
    for module in included:
        for decl in list(module.program.fn_decls) + list(module.program.externs):
            if decl.public:
                public.add(decl.name)
            elif id(module) not in root_ids:
                private.setdefault(decl.name, relpath_or_abs(module.path))
    return {name: where for name, where in private.items() if name not in public}


def _apply_module_privacy(included: list[_LoadedModule],
                          carried: list | None = None,
                          root_ids: set[int] | None = None,
                          claims: dict[str, set[int]] | None = None,
                          lent: list[_LoadedModule] | None = None,
                          carried_by: dict | None = None,
                          ) -> dict[tuple[str, str], tuple[str, str]]:
    """Namespace every module-private top-level declaration (roadmap 228).

    The merged program flattens the included modules into one flat table keyed
    by bare name (`_lower_fns`' duplicate check, `_lower_type_decls`,
    `_signature_table`). A private helper of module A therefore both false-
    collides with — and silently overwrites — a same-named private of module B.
    Public names are the module's *interface* and must stay bare (they are what
    `use { … }` imports and what backends emit by contract); private names are
    the module's *implementation* and are referenced only from within the same
    module, so they can be renamed with no visible effect.

    A private decl is renamed only when its bare name is NOT unique across the
    included set — the sole situation that produces a collision. This makes the
    pass a no-op for every composition that compiles today (they have no cross-
    module private-name clash, or they would already error), so it introduces
    no churn: it strictly *adds* the ability for clashing privates to coexist.

    Functions and externs share one signature table, so they share a namespace
    for this purpose; types are a separate namespace.

    Issue #1908: a `pub` name is module-scoped too. Two modules that each
    declare `pub fn label` used to keep one bare `label` between them, and
    lowering's name-keyed tables then checked one module's body against the
    other's types (`'Red' is not a case of 'Size'`), so a file importing neither
    could not be built at all. A `pub` name two included modules both declare is
    therefore renamed apart here as well. With one claim on the bare spelling
    (the module a name is `use`d FROM, a root module's own declaration, a
    spelling this pass cannot rewrite) that claim keeps it.

    Issue #3831: with more than one claim the name is scoped to the files that
    import it. Two modules that each imported a same-named export of a
    different module used to make the whole program a duplicate, though no
    file saw both. Now each declaration takes its own spelling and every
    importing file is rewritten to the spelling of the declaration its `use`
    named (`_bind_imports_to_spellings`), a name written after a module alias
    included (`fn_alias_scopes`). Nothing is renamed, and the duplicate report
    naming both files stays the answer, only where one file sees two of the
    declarations (`_pub_names_to_scope`).

    An import alias is rewritten the same way, in the file that writes it,
    and renames no declaration. `claims` are the types the composition's
    service signatures name (they keep the bare spelling where one module
    claims it), `lent` the modules outside `included` that lend a service or
    a carried type: their imports are bound to the merged spellings too.

    Returns {(namespace, name): (hint, fix)} for the duplicates left standing
    that an import alias would resolve, for the duplicate report to carry.
    """
    # roadmap 393 (revl-harness F-H39.2): a clashing private EXTERN is not a
    # genuinely-local helper the way a private fn is. A private fn has its own
    # body in each module, so renaming the two apart is invisible; an extern has
    # no body of its own — it names a HOST requirement by its bare name. Two
    # modules privately declaring the same extern name with DIFFERENT signatures
    # is therefore a real collision, and the rename below only papers over it:
    # it leaves any component/pure body that calls the bare `si_now_ms`
    # resolving to nothing, which surfaces downstream as the misleading
    # `si_now_ms is not a declared requirement of <Component>` (G1) error —
    # sending the author to add a `requires` clause for something that is not a
    # service. Catch the collision HERE, before the rename, and report it AS a
    # duplicate that names both declaring files and the signature mismatch.
    _reject_clashing_private_externs(included)
    # issue #1145: the third name kind the two tables below never see — an ADT
    # CASE. Checked BEFORE the rename, so both sites are cited by the spelling
    # the author wrote rather than by a `__m3` internal name.
    _reject_cross_module_case_collisions(included)

    val_owners: dict[str, set[int]] = {}   # fn/extern name -> {id(module)}
    type_owners: dict[str, set[int]] = {}   # type name      -> {id(module)}
    for module in included:
        for decl in list(module.program.fn_decls) + list(module.program.externs):
            val_owners.setdefault(decl.name, set()).add(id(module))
        for decl in module.program.type_decls:
            type_owners.setdefault(decl.name, set()).add(id(module))
    # issue #1899: the public types an imported service carries share the type
    # namespace, so a clashing private of an included module is renamed apart
    for used, index in carried or ():
        decl = used.program.type_decls[index]
        type_owners.setdefault(decl.name, set()).add(id(used))

    # issue #1908: which `pub` names this pass gives module scope to (see the
    # docstring). Computed from the pre-rename spellings, before any module is
    # rewritten below.
    by_id = {id(module): module for module in included}
    root_ids = root_ids or set()
    _refuse_alias_seen_twice(included, root_ids)
    reaches = _imported_bare_names(included)
    val_views = _bare_views(included, root_ids, "value")
    type_views = _bare_views(included, root_ids, "type", carried)
    left_vals: list[str] = []
    left_types: list[str] = []
    # what the composition itself names: the root files' imports, and the
    # types its service signatures name
    by_roots = _imported_bare_names(
        [module for module in included if id(module) in root_ids])
    type_claims = {name: set(ids) for name, ids in by_roots.items()}
    for name, ids in (claims or {}).items():
        type_claims.setdefault(name, set()).update(ids)
    scoped_vals = _pub_names_to_scope(
        val_owners, by_id, reaches, root_ids, _public_val_names,
        val_views, by_roots, left_vals)
    scoped_types = _pub_names_to_scope(
        type_owners, by_id, reaches, root_ids, _public_type_names,
        type_views, type_claims, left_types)
    advice: dict[tuple[str, str], tuple[str, str]] = {}
    for kind, names, views in (("value", left_vals, val_views),
                               ("type", left_types, type_views)):
        for name in names:
            found = _duplicate_advice(name, kind, views, included, root_ids)
            if found is None and kind == "type":
                found = _carried_duplicate_advice(name, carried or [],
                                                  carried_by or {})
            if found is not None:
                advice[(kind, name)] = found

    # The spelling every declaration takes in the merged program, worked out
    # for all modules before any is rewritten (issue #3831): an importing file
    # is rewritten to the spelling of the declaration it named, which may sit
    # in a module later in `included`. An alias `{ imported as local }` (issue
    # #3455) is the importing file's word, rewritten in that file like any
    # other import, and no declaration is renamed TO it.
    #
    # A declaration some file imports under an alias always takes the
    # per-module spelling, also when the composition names it. The alias is
    # rewritten to the declaration's spelling inside a file that may bind the
    # declared word itself (`use { ind as pad }` beside `let ind = ...`, a
    # parameter `ind`, the `result` an `ensures` clause binds), and a
    # spelling the author can write would be captured by that binding. The
    # shadow check of the rewrite reads the word the file wrote, so the word
    # it writes in its place must be one no source binding holds.
    aliased = {(id(binding.used), binding.kind == "type", binding.name)
               for module in included for binding in module.bindings
               if binding.local != binding.name}
    renames: list[tuple[dict[str, str], dict[str, str]]] = []
    for idx, module in enumerate(included):
        program = module.program
        val_renames: dict[str, str] = {}
        type_renames: dict[str, str] = {}
        for decl in list(program.fn_decls) + list(program.externs):
            if (_module_scopes_apart(decl, module, val_owners, scoped_vals)
                    or (id(module), False, decl.name) in aliased):
                val_renames[decl.name] = f"{decl.name}__m{idx}"
        for decl in program.type_decls:
            if (_module_scopes_apart(decl, module, type_owners, scoped_types)
                    or (id(module), True, decl.name) in aliased):
                type_renames[decl.name] = f"{decl.name}__m{idx}"
        renames.append((val_renames, type_renames))
    spelled = {id(module): renames[idx] for idx, module in enumerate(included)}
    # A name only one module declares is also written with no `use`, where
    # the program lets it resolve bare: a `pub` type anywhere, an extern, a fn
    # from a test or a component. When an alias moved that declaration off
    # its bare spelling, those files are rewritten to follow it.
    ambient: tuple[dict[str, str], dict[str, str]] = ({}, {})
    for idx, module in enumerate(included):
        for kind, owners in ((0, val_owners), (1, type_owners)):
            for name, spelling in renames[idx][kind].items():
                if ((id(module), bool(kind), name) in aliased
                        and len(owners.get(name, ())) == 1):
                    ambient[kind][name] = spelling
    # for a refusal that names two same-named declarations (errors.py)
    declared_in: dict[str, set[str]] = {}
    for kind, owners in ((0, val_owners), (1, type_owners)):
        for name, owner_ids in owners.items():
            if len(owner_ids) < 2:
                continue
            for idx, module in enumerate(included):
                if id(module) in owner_ids:
                    declared_in.setdefault(
                        renames[idx][kind].get(name, name),
                        set()).add(relpath_or_abs(module.path))
            for used, index in carried or ():
                if kind and used.program.type_decls[index].name == name:
                    declared_in.setdefault(name, set()).add(
                        relpath_or_abs(used.path))
    _note_declaring_files({spelling: next(iter(files))
                           for spelling, files in declared_in.items()
                           if len(files) == 1})

    for idx, module in enumerate(included):
        program = module.program
        val_renames, type_renames = (dict(table) for table in renames[idx])
        loose = _bind_imports_to_spellings(module, spelled, val_renames,
                                           type_renames, ambient)
        if val_renames or type_renames:
            _rewrite_module(program, val_renames, type_renames, loose)

    # A module outside the merge lends only its services and the types carried
    # with them, under the names it declares. What it imported is bound here.
    for module in lent or ():
        lent_renames: dict[str, str] = {}
        _bind_imports_to_spellings(module, spelled, {}, lent_renames, ambient)
        if not lent_renames:
            continue
        for svc in module.program.services:
            _rewrite_service(svc, lent_renames)
        for used, index in carried or ():
            if used is module:
                _rewrite_type_annotations(
                    module.program.type_decls[index], lent_renames)
    return advice


def _held_type_params(decl, renames: dict[str, str],
                      loose: set[str]) -> set[str]:
    """The words a fn's or an extern's own type parameters hold, read as the
    checker reads them (`collect_tparams`): its explicit `[T]` list, or with
    none, the single-uppercase names of its signature that are not declared
    types. Of the words being renamed, the ones this file declares or
    imports are declared types here; a `loose` one, which the file writes
    with no `use`, is not."""
    declared = set(renames) - loose
    return collect_tparams([p.type for p in decl.params] + [decl.returns],
                           declared, explicit=decl.type_params or ())


def _without_type_params(renames: dict[str, str], params) -> dict[str, str]:
    """`renames` less the words a declaration's own type parameters hold:
    inside `fn same[Ctx]` or `type Wrap[Ctx]` the word `Ctx` is the
    parameter, whatever type of that name the program declares."""
    if not params or not any(param in renames for param in params):
        return renames
    return {word: to for word, to in renames.items() if word not in params}


def _bind_imports_to_spellings(module: _LoadedModule, spelled: dict,
                               val_renames: dict[str, str],
                               type_renames: dict[str, str],
                               ambient: tuple[dict, dict] = ({}, {})
                               ) -> set[str]:
    """Add to a file's rename tables the names it imports whose declaration
    is spelled otherwise in the merged program (issue #3831): a `pub` name
    scoped to its importers, or one this file imported under an alias. A
    name the file declares itself keeps meaning its own declaration. The
    file's import tables then name the merged spellings, which is what the
    scope tables built from them are checked against.

    Returns the type words added for a name the file writes with no `use`
    (`ambient`). The file neither declares nor imports such a word, so where
    the checker reads a single-uppercase one as a type parameter, it is one
    (`_held_type_params`)."""
    program = module.program
    own_vals = {decl.name for decl in list(program.fn_decls) + list(program.externs)}
    own_types = {decl.name for decl in program.type_decls}
    for binding in module.bindings:
        # a module outside the merge keeps the spellings it declares
        tables = spelled.get(id(binding.used), ({}, {}))
        of_kind = 1 if binding.kind == "type" else 0
        target = tables[of_kind].get(binding.name, binding.name)
        own, table = ((own_types, type_renames) if of_kind
                      else (own_vals, val_renames))
        if target != binding.local and binding.local not in own:
            table.setdefault(binding.local, target)
    # a type of a module used `as` an alias is written bare
    for used in module.aliases.values():
        type_spellings = spelled.get(id(used), ({}, {}))[1]
        for name in used.public_types:
            target = type_spellings.get(name, name)
            if target != name and name not in own_types:
                type_renames.setdefault(name, target)
    # a name written with no `use` whose one declaration is spelled otherwise.
    # The file that imports that declaration under an alias reaches it only
    # through the alias: there the declared word stays unbound.
    aliased_here = {(binding.kind == "type", binding.name)
                    for binding in module.bindings
                    if binding.local != binding.name}
    loose: set[str] = set()
    for of_kind, own, table, names in (
            (False, own_vals, val_renames, ambient[0]),
            (True, own_types, type_renames, ambient[1])):
        for name, target in names.items():
            if (name in own or name in table
                    or (of_kind, name) in aliased_here):
                continue
            table[name] = target
            if of_kind:
                loose.add(name)
    module.named_fns = {val_renames.get(n, n) for n in module.named_fns}
    module.named_externs = {val_renames.get(n, n) for n in module.named_externs}
    module.named_types = {type_renames.get(n, n) for n in module.named_types}
    return loose


def _subst_type(t: str | None, renames: dict[str, str]) -> str | None:
    """Head-substitute a type annotation, recursing through generics and
    function types exactly as lower.py's alias expansion does (so a renamed
    private type is rewritten inside `List[Ctx]`, `Opt[Ctx]`, `(Ctx) -> T`)."""
    if not t or not renames:
        return t
    head, args = parse_type(t)
    if args:
        # the head of an applied generic is a declared type too (`Box[Int]`)
        return format_type(renames.get(head, head),
                           [_subst_type(a, renames) for a in args])
    return renames.get(head, head) if head is not None else head


def _rewrite_module(program: Program, val_renames: dict[str, str],
                    type_renames: dict[str, str],
                    loose: set[str] = frozenset()) -> None:
    """Rename the module's private decls and every reference to them that lives
    inside the module (its only referents — a private name never leaks)."""
    module_type_renames = type_renames

    # 1. declaration sites: rename the decl itself, then rewrite the type
    #    annotations it carries (a NON-renamed decl may still mention a renamed
    #    private type, so every decl's annotations are swept, not just renamed
    #    ones). A declaration's own type parameters are not type names, in
    #    its signature or in its body; they are read before any is rewritten.
    fn_renames = {
        id(fn): _without_type_params(
            module_type_renames,
            _held_type_params(fn, module_type_renames, loose))
        for fn in program.fn_decls}
    for fn in program.fn_decls:
        fn.name = val_renames.get(fn.name, fn.name)
        own = fn_renames[id(fn)]
        for p in fn.params:
            p.type = _subst_type(p.type, own)
        fn.returns = _subst_type(fn.returns, own)
    for ext in program.externs:
        ext.name = val_renames.get(ext.name, ext.name)
        own = _without_type_params(
            module_type_renames,
            _held_type_params(ext, module_type_renames, loose))
        for p in ext.params:
            p.type = _subst_type(p.type, own)
        ext.returns = _subst_type(ext.returns, own)
    for td in program.type_decls:
        td.name = type_renames.get(td.name, td.name)
        _rewrite_type_annotations(td, type_renames)
    # item 130 Slice 5: an event decl names its RECORD, so a renamed private
    # record must carry its contract along. Left behind, the event would keep a
    # bare name that now resolves to whichever same-named record survived the
    # merge — a contract (key, schema) read off the WRONG record, which is worse
    # than the name clash this pass exists to repair.
    for ev in getattr(program, "event_decls", ()):
        ev.name = type_renames.get(ev.name, ev.name)
    # issue #2451: a service operation's signature names the module's types
    # exactly as a fn signature does. Left bare, `service Other { fn get() ->
    # In }` resolved to whichever same-named `In` kept the bare spelling after
    # the merge (a carried or another module's type), silently.
    for svc in program.services:
        _rewrite_service(svc, type_renames)

    # 2. bodies: value references (shadow-aware) + body-level type annotations.
    for fn in program.fn_decls:
        # the fn's type parameters hold their words in its body too
        type_renames = fn_renames[id(fn)]
        # a parameter default is evaluated at the call site, outside the
        # callee's scope, so no parameter shadows a name in it
        for p in fn.params:
            if getattr(p, "default", None) is not None:
                _rewrite_expr(p.default, val_renames, type_renames, set())
        _rewrite_body(fn.body, val_renames, type_renames,
                      {p.name for p in fn.params})
        # issue #2705: a fn's `ensures` clause is lowered into a `prop test`
        # body that calls the fn, so its value and type references move with
        # the module exactly as the fn body's do. `result` is the generated
        # property's binding, never a module value to rename.
        if getattr(fn, "ensures", None) is not None:
            _rewrite_expr(fn.ensures.expr, val_renames, type_renames,
                          {"result"} | {p.name for p in fn.params})
    type_renames = module_type_renames
    for test in program.tests:
        _rewrite_body(test.body, val_renames, type_renames, set())
    for ptest in program.prop_tests:
        _rewrite_body(ptest.body, val_renames, type_renames,
                      {p.name for p in ptest.params})
    # an extern's undo/compensate expressions can call renamed helpers
    for ext in program.externs:
        for slot in (getattr(ext, "undo", None), getattr(ext, "compensate", None)):
            if slot is not None:
                _rewrite_expr(slot, val_renames, type_renames, set())
    # issue #2451: a component is the module's own code too. Its config fields,
    # a `Stream[T]` requirement, its provide methods' annotations and bodies,
    # and its activation statements name the module's types and helpers.
    for comp in program.components:
        _rewrite_component(comp, val_renames, type_renames)


def _subst_type_args(t: str | None, renames: dict[str, str]) -> str | None:
    """Substitute inside a type's arguments only, keeping its head. A
    component header names a SERVICE (`requires store: Store`) or a
    `Stream[T]`; a service name is not a type name, so only `T` can move."""
    if not t or not renames:
        return t
    head, args = parse_type(t)
    if not args:
        return t
    return format_type(head, [_subst_type(a, renames) for a in args])


def _rewrite_type_annotations(td, type_renames: dict[str, str]) -> None:
    """Rewrite the type annotations a type declaration carries. Its own
    type parameters keep their words."""
    type_renames = _without_type_params(type_renames, td.params)
    for fld in td.fields:
        fld.type = _subst_type(fld.type, type_renames)
    for case in td.cases:
        case.payload = _subst_type(case.payload, type_renames)


def _rewrite_service(svc, type_renames: dict[str, str]) -> None:
    """Rewrite the type annotations of a service's operation signatures."""
    if not type_renames:
        return
    for method in svc.methods.values():
        method.params = [(name, _subst_type(t, type_renames))
                         for name, t in method.params]
        method.returns = _subst_type(method.returns, type_renames)


def _rewrite_component(comp, val_renames: dict[str, str],
                       type_renames: dict[str, str]) -> None:
    """Rewrite a component's type annotations and value references. Its
    requirement locals are in scope for the whole body, so a body reference to
    one of them is a shadow and keeps its spelling."""
    for fld in comp.config:
        fld.type = _subst_type(fld.type, type_renames)
    comp.requires = [(local, _subst_type_args(svc, type_renames), line)
                     for local, svc, line in comp.requires]
    bound = {local for local, _, _ in comp.requires}
    for spec in (getattr(comp, "require_replay", None) or {}).values():
        _rewrite_expr(spec, val_renames, type_renames, bound)
    _rewrite_body(comp.body, val_renames, type_renames, bound)


def _rewrite_body(stmts: list, val_renames: dict[str, str],
                  type_renames: dict[str, str], bound: set[str]) -> None:
    """Rewrite a statement block in place. `bound` is the set of local names in
    scope; a bare reference that names a local is a shadow and is left alone.
    Bindings introduced by a statement are visible to the statements after it,
    so `bound` is threaded (and copied when a nested block opens its own scope).
    """
    bound = set(bound)
    for stmt in stmts:
        _rewrite_stmt(stmt, val_renames, type_renames, bound)


def _rewrite_stmt(stmt, val_renames, type_renames, bound: set[str]) -> None:
    def subst(t):
        return _subst_type(t, type_renames)

    if isinstance(stmt, _ast.LetStmt):
        stmt.type = subst(stmt.type)
        _rewrite_expr(stmt.value, val_renames, type_renames, bound)
        bound.add(stmt.name)
    elif isinstance(stmt, _ast.LetPatternStmt):
        _rewrite_expr(stmt.value, val_renames, type_renames, bound)
        pat = stmt.pattern
        if isinstance(pat, _ast.RecordPattern):
            bound.update(pat.fields)
        elif isinstance(pat, _ast.ListPattern):
            bound.update(pat.binds)
            if pat.rest:
                bound.add(pat.rest)
    elif isinstance(stmt, _ast.AssignStmt):
        _rewrite_expr(stmt.value, val_renames, type_renames, bound)
    elif isinstance(stmt, (_ast.ExprStmt, _ast.AssertStmt, _ast.FailStmt,
                           _ast.AwaitStmt)):
        _rewrite_expr(stmt.expr, val_renames, type_renames, bound)
    elif isinstance(stmt, _ast.ReturnStmt):
        if stmt.expr is not None:
            _rewrite_expr(stmt.expr, val_renames, type_renames, bound)
    elif isinstance(stmt, _ast.IfStmt):
        _rewrite_expr(stmt.cond, val_renames, type_renames, bound)
        _rewrite_body(stmt.then, val_renames, type_renames, bound)
        _rewrite_body(stmt.otherwise or [], val_renames, type_renames, bound)
    elif isinstance(stmt, _ast.WhileStmt):
        _rewrite_expr(stmt.cond, val_renames, type_renames, bound)
        _rewrite_body(stmt.body, val_renames, type_renames, bound)
    elif isinstance(stmt, _ast.ForStmt):
        _rewrite_expr(stmt.iterable, val_renames, type_renames, bound)
        inner = set(bound)
        inner.add(stmt.bind)
        _rewrite_body(stmt.body, val_renames, type_renames, inner)
    elif isinstance(stmt, _ast.StreamIterStmt):
        # item 130 Slice 4/5: the subject is a local (never renamed, so the walk
        # is only for a shadowing top-level name), the item binder is in scope
        # for the body, and `event` — the `on <Event> as …` half — names a
        # declaration that module privacy may have renamed out from under it.
        _rewrite_expr(stmt.subject, val_renames, type_renames, bound)
        if getattr(stmt, "event", None) is not None:
            stmt.event = type_renames.get(stmt.event, stmt.event)
        inner = set(bound)
        inner.add(stmt.bind)
        _rewrite_body(stmt.body, val_renames, type_renames, inner)
    else:
        _rewrite_component_stmt(stmt, val_renames, type_renames, bound)


def _rewrite_component_stmt(stmt, val_renames, type_renames,
                            bound: set[str]) -> None:
    """The statements only a component body holds (issue #2451): provide
    blocks, the state hand-off, effects, timers, emissions and approvals, and
    a lifecycle test's load and call statements (issues #2498/#2499)."""
    def subst(t):
        return _subst_type(t, type_renames)

    def walk(e, b=bound):
        if e is not None:
            _rewrite_expr(e, val_renames, type_renames, b)

    if isinstance(stmt, _ast.ProvideStmt):
        for method in stmt.methods:
            method.param_types = [subst(t) for t in method.param_types]
            method.returns = subst(method.returns)
            _rewrite_body(method.body, val_renames, type_renames,
                          bound | set(method.params))
    elif isinstance(stmt, _ast.HandoffStmt):
        stmt.state_type = subst(stmt.state_type)
    elif isinstance(stmt, (_ast.LetEffect, _ast.EffectStmt)):
        _rewrite_body(stmt.setup, val_renames, type_renames, bound)
        walk(stmt.acquire)
        if isinstance(stmt, _ast.LetEffect):
            bound.add(stmt.bind)
            stmt.declared_type = subst(stmt.declared_type)
        walk(stmt.undo)
        walk(getattr(stmt, "replay", None))
    elif isinstance(stmt, _ast.TimerStmt):
        _rewrite_body(stmt.body, val_renames, type_renames, bound)
    elif isinstance(stmt, _ast.EmitStmt):
        walk(stmt.expr)
        walk(stmt.compensate)
        walk(stmt.approval)
    elif isinstance(stmt, _ast.LetApprovalStmt):
        for _, value in stmt.request.fields or ():
            walk(value)
        bound.add(stmt.bind)
    # issues #2498/#2499: a lifecycle test's `load X with { f: <expr> }` and
    # `call key.op(<args>)` hold expressions that may call the module's own
    # renamed helper. Left bare, the call kept the pre-rename spelling.
    elif isinstance(stmt, _ast.LoadStmt):
        for _, value, _ in stmt.config:
            walk(value)
    elif isinstance(stmt, _ast.CallStmt):
        for arg in stmt.args:
            walk(arg)
        if stmt.bind:
            bound.add(stmt.bind)


def _rewrite_expr(expr, val_renames, type_renames, bound: set[str]) -> None:
    def recur(e, b=bound):
        _rewrite_expr(e, val_renames, type_renames, b)

    if isinstance(expr, _ast.ExprVar):
        if expr.name in val_renames and expr.name not in bound:
            expr.name = val_renames[expr.name]
    elif isinstance(expr, _ast.ExprBin):
        recur(expr.left)
        recur(expr.right)
    elif isinstance(expr, _ast.ExprUn):
        recur(expr.operand)
    elif isinstance(expr, _ast.ExprCall):
        recur(expr.callee)
        for arg in expr.args:
            recur(arg)
    elif isinstance(expr, (_ast.ExprField, _ast.ExprOptField)):
        recur(expr.target)
    elif isinstance(expr, _ast.ExprIndex):
        recur(expr.target)
        recur(expr.index)
    elif isinstance(expr, _ast.ExprOptCall):
        recur(expr.target)
        for arg in expr.args:
            recur(arg)
    elif isinstance(expr, _ast.ExprIf):
        recur(expr.cond)
        recur(expr.then)
        recur(expr.otherwise)
    elif isinstance(expr, _ast.ExprRecord):
        for _, value in expr.fields:
            recur(value)
    elif isinstance(expr, _ast.ExprRecordUpdate):
        recur(expr.base)
        for _, value in expr.updates:
            recur(value)
    elif isinstance(expr, _ast.ExprList):
        for item in expr.items:
            recur(item)
    elif isinstance(expr, _ast.ExprArrow):
        # the author's annotations; the module-merge rename runs before
        # checking, so the checker's resolved fields are still unset
        expr.written_param_types = [_subst_type(t, type_renames)
                                    for t in expr.written_param_types]
        expr.written_returns = _subst_type(expr.written_returns, type_renames)
        recur(expr.body, bound | set(expr.params))
    elif isinstance(expr, _ast.ExprMatch):
        recur(expr.scrutinee)
        for _, bind, body in expr.arms:
            arm = bound | ({bind} if bind is not None else set())
            recur(body, arm)
            if isinstance(body, _ast.ExprBlockArm):
                # issue #1913: a block arm accepts the same statement set a fn
                # body does (`let`, `var`, `while`, `if`, `for`, assignments,
                # ...), so walk it with the same statement walk and take the
                # binders it threads out of the tail. Reading `s.value`/`s.name`
                # assumed every statement was a `let`, so the first `ForStmt`,
                # `WhileStmt` or `IfStmt` in an arm raised `AttributeError`; a
                # statement the let-shaped walk happened to accept (an
                # assignment) was also only half-walked.
                inner = set(arm)
                for s in body.stmts:
                    _rewrite_stmt(s, val_renames, type_renames, inner)
                recur(body.tail, inner)
    elif isinstance(expr, _ast.ExprHole):
        expr.type = _subst_type(expr.type, type_renames)
    elif isinstance(expr, _ast.Interp):
        for kind, part in expr.parts:
            if kind == "expr":
                recur(part)
    # issues #2498/#2499: the component-only expression forms. Each holds
    # sub-expressions that may call the module's own renamed helper.
    elif isinstance(expr, (_ast.EmitExpr, _ast.ExprEndorse)):
        recur(expr.expr)
    elif isinstance(expr, _ast.ExprDecode):
        # issue #3611: the declared type is a type position
        expr.type = _subst_type(expr.type, type_renames)
        recur(expr.value)
    elif isinstance(expr, _ast.ExprEncode):
        recur(expr.value)
    elif isinstance(expr, _ast.SpawnExpr):
        for value in expr.config.values():
            recur(value)
    elif isinstance(expr, _ast.SubscribeExpr):
        recur(expr.stream)
        for stage in expr.stages:
            recur(stage.arg)
        recur(expr.replay)
    elif isinstance(expr, _ast.ReplaySpec):
        recur(expr.cursor)


def _enforce_authored_imports(loader: _ModuleLoader, included: list,
                              root_modules: list, merged, included_host: dict,
                              profile: AdmissionProfile | None) -> None:
    """Issue #1715: under the diff rule, an in-memory module that is not a root
    may stand in for an operator's imported file. The author's declarations in
    it get the no-extern check and the host-reach sweep a root gets. Without
    this, a root left as the operator's would call an imported function whose
    body the author rewrote to reach host code, and nothing would sweep it,
    because the root has nothing of the author's to start from."""
    if profile is None or not profile.no_extern:
        return
    roots = {os.path.abspath(m.path) for m in root_modules}
    for module in included:
        abs_path = os.path.abspath(module.path)
        if abs_path in roots or not loader.has_source(abs_path):
            continue
        authored = loader.delta_for(abs_path, module.program)
        _check_no_extern([authored], profile)
        _check_no_host_extern_reach([authored], merged.fn_decls, included_host,
                                    profile)


def _authored_owners(loader: _ModuleLoader, root_modules: list,
                     seen_components: dict, per_root_profiles: dict,
                     profile: AdmissionProfile | None) -> dict:
    """The granted-allowlist owners under the diff rule (issue #1715): a
    component that is the operator's keeps no profile, as at load; one the
    author wrote or changed is checked against its root's profile."""
    authored: set[str] = set()
    for module in root_modules:
        delta = loader.delta_for(os.path.abspath(module.path), module.program)
        authored.update(comp.name for comp in delta.components)
    return {name: (os.path.abspath(path),
                   per_root_profiles.get(os.path.abspath(path), profile)
                   if name in authored else None)
            for name, path in seen_components.items()}


def _included_host_externs(included: list[_LoadedModule]) -> dict:
    """items 330 + 329/transitive: map every host-body extern NAME declared in ANY
    included module to `(decl, module_path)`.

    The 330 feeder collected only the ROOT's directly-imported extern surface
    (`use "..." { sh }` on a root). But `compile_files` merges and lowers the whole
    transitive `included` closure into one program, so a host body declared in a
    NON-root module (reached through a `pub fn` wrapper that a root imports) is
    just as callable and just as lowered. `check_no_extern` is root-scoped, so a
    non-root module may freely DECLARE host-body externs; the reach sweep must
    therefore see EVERY host body in the merged closure, not just the root's imports.

    An extern with a non-empty `bodies` list is verbatim host code (item 24, the
    gate does not sandbox it); a bodyless extern is a deploy-wired host requirement,
    not smuggled host code, so it is not collected. The name is the merged-program
    key `_iter_var_refs` sees: `_apply_module_privacy` has already run, so a private
    extern carries its (possibly mangled) name and a `pub` extern its bare name,
    consistent with the reach sweep's references."""
    result: dict = {}
    for module in included:
        for ext in module.program.externs:
            if ext.bodies:
                result.setdefault(ext.name, (ext, module.path))
    return result


def file_not_found(path: str) -> RevlError:
    """The refusal for a root path that cannot be opened.

    One constructor, so every verb that resolves a path by name — `revl_check`
    and `revl_load` through `_load_root`, `revl_source` through
    `mcp.edit._files_source` — reports the SAME cause for the same path
    (issue #2031). A path error must never be reattributed as a content error,
    and a multi-file caller must be able to tell which path failed."""
    return RevlError(path, 1, f"file not found: {path}")


def _load_root(loader: _ModuleLoader, path: str) -> _LoadedModule:
    # a virtual source stands in for the file it names (in-memory compilation)
    if not loader.has_source(path) and not os.path.exists(path):
        raise file_not_found(path)
    return loader.load(path)


def _provision_services(manifest: dict) -> dict[str, str]:
    """Map every provision key in the running document to the service it
    carries, for the admission gate's consumer/provider-relative drift check.

    The full IR document's `components` carry `provides` as a {key: service}
    map (unlike the manifest projection, whose `provides` is a bare key list).
    A caller that supplied only the manifest projection has no such map, so the
    result is empty and the gate treats every key as unresolved."""
    mapping: dict[str, str] = {}
    for comp in manifest.get("components") or []:
        provides = comp.get("provides")
        if isinstance(provides, dict):
            for key, service in provides.items():
                mapping[key] = service
    return mapping


def _running_handoffs(manifest: dict) -> dict[str, dict]:
    """The state hand-off each running provider *exports*, keyed by the
    provided key it hangs off (roadmap item 53).

    Read off the full IR document's `components`, whose `handoff` field
    (`{"key", "type"}`) survives lowering — the manifest projection drops it.
    A provider being *replaced* by this admission still contributes: its
    exported shape is exactly what the replacement's `accept` must be
    compatible with, so nothing is filtered here. A bare-manifest caller (no
    full `components`) yields an empty map and the hand-off gate is a no-op."""
    handoffs: dict[str, dict] = {}
    for comp in manifest.get("components") or []:
        h = comp.get("handoff")
        if isinstance(h, dict) and h.get("key"):
            handoffs[h["key"]] = {"type": h.get("type"),
                                  "component": comp.get("name")}
    return handoffs
