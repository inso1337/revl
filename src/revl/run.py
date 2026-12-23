"""Boot a compiled composition on a Cordis runtime.

Run: ``revl run app.rvl`` loads the composition, streams the lifecycle/host
trace, holds it live with an interactive REPL over its provided services, and
on EOF/Ctrl-C tears down and reports no-residue. With stdin closed (``<
/dev/null``) the same command completes the round-trip non-interactively.
Flags: ``--watch`` recompiles on source change (a rejected or mis-hosted edit
never touches the running generation); ``--plan`` prints the load plan without
a runtime; ``--record`` powers the backwards-replay REPL commands
(docs/replay.md); ``--placement`` splits the composition across processes.

Admission is the host's job: ``--config FILE`` supplies the per-component
config each component declares, and a component admitted with a missing
*required* field (IR ``config`` with ``default: null``) refuses the run
*before* any runtime is loaded — with the diagnostic available even on an
interpreter that has no cordis at all.

The frontend stays pure: the backend emitter and the cordis-py runtime are
imported lazily, inside ``run_command``, so ``compile``/``audit``/``test``/
``fmt`` and ``run --plan`` all work with no runtime installed. ``py`` is the
runnable in-process tier; ``ts``, ``rust``, ``java``, ``wasm`` and ``go`` are
runnable too, each as a separate process over the bridge seam (see
:mod:`revl.run_ts`, :mod:`revl.run_rust`, :mod:`revl.run_java`,
:mod:`revl.run_wasm`, :mod:`revl.run_go` — --once boots and tears down a real
composition with a no-residue proof, behind a per-tier runtime-availability
gate).
"""

from __future__ import annotations

import asyncio
import builtins
import hmac
import itertools
import json
import os
import re
import signal
import sys
import time
import traceback
import types
from pathlib import Path
from typing import NamedTuple

from . import hostref as _hostref
from ._paths import backends_root, python_backend_emitter
from .compiler import compile_files
from .holes import refuse_admission
from .errors import RevlError
from .parser import CONFIG_SOURCE_CODE
from .parser import PROGRAM_HELP_WORDS
from .refusal import refusals
from . import lifecycle
from . import diagnostics
from . import taint
from . import why_runtime
from ._run_backends import KNOWN_BACKENDS, RUNNABLE_BACKENDS  # noqa: F401 - re-exported

# item 1046 (#1046): driver identity for the `sys.modules` key `_emit_module`
# registers each emitted generation under. `sys.modules` is process-global, so
# that key has to carry the identity of the driver that emitted the generation,
# not just that driver's own generation number. It used to be `revl_run_gen{N}` from `_Driver.generation`
# (per driver, from 0): two live compositions in one process — a `revl run`
# hosting a second driver, an MCP session alongside a test's own, two `Session`
# objects — both emit `revl_run_gen1`, the second overwrites the first's entry,
# and either driver's `_evict_dead_modules` then pops a key belonging to the
# other. The name was not the identity it was being used as.
#
# This counter hands each `_Driver` a distinct ordinal for the life of the
# process (see `_Driver._gen_prefix`), so `revl_run_gen_d{driver}_{generation}`
# is unique by construction. `next()` on an `itertools.count` is atomic, so
# drivers built concurrently still get distinct ordinals. `sys.modules` is
# per-process, so a process-local ordinal is exactly the identity the key needs
# — and it keeps the name deterministic and readable in a traceback. The
# `revl_run_gen` prefix is preserved: it is what a sweep over the generation
# namespace matches on.
_DRIVER_SEQ = itertools.count(1)


class _Generation(NamedTuple):
    """One emitted generation's `sys.modules` registration (items 541, 1046).

    `module` is the exact object the driver registered, kept so the eviction
    sweep reclaims the key only while it still holds that object. `components`
    is the set of component names the generation defined, which is what decides
    whether anything it defined is still live."""

    module: types.ModuleType
    components: frozenset


def _host_usage(raw) -> tuple:
    """Item 121: the HOST-REPORTED model/tokens/cost, best-effort read off a
    model completion's return value (§2.1, "whatever usage metadata the host
    ``make_call`` return carries back from the provider").

    Recognized ONLY when the return is a mapping carrying the conventional keys
    (top-level, or a nested ``usage`` object for the token counts); anything
    else honest-degrades to ``None`` for every field — the hop is still recorded
    (with `latency`/`attempts`, the revl-owned numbers), the host fields simply
    absent. These values are unverifiable (§4 attack 2); `revl_model_hop` tags
    them `host-reported`, so a passthrough here promotes nothing to ground
    truth. Returns ``(model, tokens_in, tokens_out, cost)``."""
    if not isinstance(raw, dict):
        return None, None, None, None
    usage = raw.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    tokens_in = raw.get("tokensIn", usage.get("tokensIn"))
    tokens_out = raw.get("tokensOut", usage.get("tokensOut"))
    cost = raw.get("cost")
    cost = cost if isinstance(cost, dict) else None
    return raw.get("model"), tokens_in, tokens_out, cost


class UnsettledWalError(RuntimeError):
    """`--require-settled-wal` was asked for and the WAL still holds crossings
    that were never settled (issue #2246). `run_command` maps it to the same
    one-line error and exit 1 as its own pre-check; a direct `_Driver` caller
    gets a named exception instead of a bare `RuntimeError`."""


class ActivationError(RuntimeError):
    """A component's activation did not complete — "loaded" would be a lie
    (roadmap item 372).

    `ctx.plugin()` defers the component apply to the event loop via a `_LazyTask`
    whose first statement is `await asyncio.sleep(0)`. On an offloaded/closing-
    loop path (item 115's synchronous-`@py`-body `http_post` pins the single
    loop, so dispatch is offloaded to a thread running `asyncio.run` with a
    main-side timeout) the per-turn loop can close underneath that deferred
    activation and SILENTLY cancel it — and because `str(CancelledError)` is the
    empty string there is no diagnostic. The plugin is then left listed as
    LOADED while `ROOT.get(key)` stays `None` forever.

    The driver refuses that: a key that did not finish activating is never
    counted loaded, and a cancelled/failed activation is surfaced LOUDLY through
    this typed error naming the component and the unresolved key(s) — never a
    silent empty string.
    """

    def __init__(self, component: str, keys, reason: str) -> None:
        self.component = component
        self.keys = list(keys)
        self.reason = reason
        keys_txt = ", ".join(self.keys) if self.keys else "(no provided keys)"
        super().__init__(
            f"activation of {component!r} did not complete "
            f"[{keys_txt}]: {reason}")

# fiber states that count as "settled" — a lifecycle transition has come to
# rest, so it is worth one causal-trace record. UNLOADING/LOADING are
# in-flight and never recorded on their own.
_SETTLED_DOWN = ("DISPOSED", "PENDING", "FAILED")


# --------------------------------------------------------------------------
# helpers that need no runtime
# --------------------------------------------------------------------------


def _load_config(path: str | None) -> dict:
    """component-name -> config dict, from a TOML or JSON file (optional)."""
    if not path:
        return {}
    source = Path(path)
    text = source.read_text(encoding="utf-8")
    if source.suffix == ".json":
        data = json.loads(text)
    else:
        import tomllib  # stdlib, py3.11+

        data = tomllib.loads(text)
    if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
        # `RevlError` is a diagnostic, not a bare message: its signature is
        # (filename, line, message) and it renders `<file>:<line>: <message>`.
        # Handing it a single string raises `TypeError` instead — and this
        # branch only runs once the config is ALREADY malformed, so the bug
        # surfaced as a traceback that the `except RevlError` in
        # `run_command` could never catch.
        raise RevlError(
            path, 0,
            "expected a table of `component-name = { ... }` entries",
        )
    return data


def renamed_code(code: types.CodeType, filename: str) -> types.CodeType:
    """`code` with `filename` as the file name of it and of every code object
    nested in its constants (each function, class body and comprehension it
    defines). Everything else, line numbers included, is unchanged."""
    consts = tuple(renamed_code(const, filename)
                   if isinstance(const, types.CodeType) else const
                   for const in code.co_consts)
    return code.replace(co_filename=filename, co_consts=consts)


def _components(ir: dict) -> list[dict]:
    return ir.get("components") or []


def component_config(ir: dict, config: dict, name: str) -> dict:
    """The config a component starts with: its composition row's `config`
    values (issue #3484), then the host-supplied table for `name` over them.

    A composition document's resolved rows reach the IR as `ir["rows"]`, each
    already checked against the component's declared config at admission
    (`composition._check_config`). The row is the composition's own statement
    of what the component runs with, so it seeds the table and the component's
    declared defaults fill only what neither the row nor the host names. A
    field the host supplies (`--config`, `Session.load`'s map) wins over the
    row's, field by field. An IR with no rows carries no row config, so a plain
    module compile starts exactly as before."""
    supplied = config.get(name) or {}
    rows = [row for row in (ir.get("rows") or {}).get("rows") or []
            if row.get("component") == name]
    if len(rows) > 1:
        # the runtime keys a component by name, so two rows placing one
        # component cannot each start with their own values; never blend them
        labels = ", ".join(f"`{row.get('qualified') or row.get('label')}`"
                           for row in rows)
        raise RevlError(
            "<composition>", 0,
            f"component `{name}` is placed by {len(rows)} rows ({labels}), so "
            "it has no one row config to start with",
            hint="place a component by one row; the runtime starts one "
                 "instance per component name")
    seeded = (rows[0].get("config") or {}) if rows else {}
    if not seeded:
        return supplied
    return {**seeded, **supplied}


def _decode_wire_config(config: dict, module) -> dict:
    """Issue #3595: a variant config value arrives from the host config in the
    wire form `{"$kind": "<case>"}` and is rebuilt into the emitted module's
    case instance here, at load, so `config.c == Green` compares like with
    like. A config with no wire tags is returned unchanged (byte-identical
    path); an unknown `$kind` refuses fail-closed (bridge.SeamTagError)."""
    if not any(isinstance(v, dict) and "$kind" in v for v in config.values()):
        return config
    import bridge  # noqa: PLC0415 — the backend dir is on sys.path at load
    return {key: bridge._decode_value(value, module)
            for key, value in config.items()}


# ── item 350: the environment contract (`boot component`) ───────────────────
#
# The host must know the port, the auth token, the data dir and the model
# provider BEFORE it can compile the composition, so those values are read
# outside revl by construction (docs/composition-bootstrap.md is the floor).
# What was missing was a place to WRITE THAT DOWN: the arrival point was an
# undeclared host-authored `--config` map that could rewrite any field of any
# component, and nothing in the source, the IR or the audit said which values
# were environment.
#
# A `boot component` is that place. Its `config {}` block is the ENVIRONMENT
# CONTRACT — the exhaustive, typed list of what the host must inject — and
# `revl run --env FILE` is its one door. Four rules make the contract closed
# rather than decorative, all enforced HERE, before any runtime is imported:
#
#   1. one door      — with a boot component declared, a `--config` table
#                      naming it is refused; its values arrive only via `--env`.
#   2. no silent     — an `--env` key the contract does not declare is refused,
#      arrival         not carried through and not dropped.
#   3. no missing    — a required (non-defaulted) contract field with no
#      value           injected value is refused (the existing config rule).
#   4. bounds        — a value outside a field's declared `under "<prefix>"` /
#                      `in [...]` bound is refused, naming the field and the
#                      bound, NEVER the value.
#
# Rule 4 is the authority close. An environment value is DATA, so it cannot add
# a capability — but where it lands in a resource-scoped position it is the
# thing that SPELLS the scope: a data dir becomes the fs path a component
# actually reaches, a provider identity becomes the network destination an
# emission actually posts to. Both widen the real reach while the declared
# `fs.*` / `net.*` capability set is unchanged, so nothing in the audit moves.
# A declared bound puts that widening back under admission.


def _boot_component(ir: dict) -> dict | None:
    """The composition's `boot` component, or None. At most one exists (the
    linker refuses a second), so the first match is the contract."""
    for comp in _components(ir):
        if comp.get("boot"):
            return comp
    return None


def _load_env(path: str | None) -> dict:
    """The environment values the host injects, from a TOML or JSON file
    (optional): a FLAT `name = value` map, not a table of component tables.

    Flat on purpose — the contract belongs to exactly one component, so a
    component key here would be a second, undeclared arrival point."""
    if not path:
        return {}
    source = Path(path)
    text = source.read_text(encoding="utf-8")
    if source.suffix == ".json":
        data = json.loads(text)
    else:
        import tomllib  # stdlib, py3.11+

        data = tomllib.loads(text)
    if not isinstance(data, dict) or any(isinstance(v, dict) for v in data.values()):
        raise RevlError(
            path, 0,
            "expected a flat table of `name = value` entries",
            hint="the environment contract belongs to the boot component, so "
                 "there is no component key here (item 350)",
        )
    return data


_ENV_TYPE_CHECKS = {
    "Str": (str,),
    "Int": (int,),
    "Float": (int, float),
    "Bool": (bool,),
}


def _bound_render(bound: dict) -> str:
    """A bound, as the author wrote it — for a diagnostic. Author-written source,
    never an injected value, so it is always safe to print."""
    neg = "not " if bound.get("negated") else ""
    if bound.get("kind") == "under":
        return f'{neg}under "{bound.get("prefix")}"'
    values = ", ".join(_bound_item_render(v) for v in bound.get("values") or [])
    return f"{neg}in [{values}]"


def _bound_item_render(item) -> str:
    """One `in [...]` item as written: a literal, or a `lo..hi` range (#3506)."""
    if isinstance(item, dict) and item.get("kind") == "range":
        return f"{item.get('lo')}..{item.get('hi')}"
    return json.dumps(item)


def _in_bound_admits(value, items) -> bool:
    """Whether `value` is one of an `in [...]` bound's items: equal to a literal,
    or an integer inside a closed `lo..hi` range (issue #3506)."""
    for item in items or []:
        if isinstance(item, dict) and item.get("kind") == "range":
            if (isinstance(value, int) and not isinstance(value, bool)
                    and item.get("lo") <= value <= item.get("hi")):
                return True
        elif value == item:
            return True
    return False


def _under_violation(value, prefix: str) -> str | None:
    """Why `value` escapes the `under "<prefix>"` confinement, or None.

    LEXICAL, deliberately: the preflight runs before any runtime and must not
    consult the filesystem (same reason the required-config check does not), so
    this normalizes the spelling rather than resolving it. A `..` segment is
    refused outright rather than normalized away, and an absolute value under a
    relative prefix (or the reverse) is unrelatable and refused. What this does
    NOT cover, stated: a SYMLINK inside the prefix still points wherever it
    points. Confining that needs an enforcer that holds the filesystem at run
    time (roadmap item 411's sandbox lane, whose container runtime is a trusted
    enforcer for exactly this reason), not a check in the frontend."""
    if not isinstance(value, str):
        return "the value is not a string, so it cannot be a path"
    parts = [p for p in value.replace("\\", "/").split("/") if p]
    if any(part == ".." for part in parts):
        return "the value walks up out of the prefix with `..`"
    v_abs = os.path.isabs(value)
    p_abs = os.path.isabs(prefix)
    if v_abs != p_abs:
        kind = "absolute" if v_abs else "relative"
        other = "relative" if v_abs else "absolute"
        return f"the value is {kind} and the prefix is {other}, so it cannot be inside it"
    norm_v = os.path.normpath(value)
    norm_p = os.path.normpath(prefix)
    if norm_v == norm_p or norm_v.startswith(norm_p.rstrip(os.sep) + os.sep):
        return None
    return "the value resolves outside the prefix"


def _env_contract_problem(ir: dict, env: dict, config: dict, environ=None,
                          program_args=None) -> str | None:
    """The environment-contract violations, as one diagnostic, or ``None``.

    Enforces rules 1, 2 and 4 above (rule 3 is the existing
    :func:`_required_config_problem`, which sees the merged config). Never
    echoes an injected value: a contract field may be a credential, and a
    diagnostic is the one place a preflight could leak one. Field names, types
    and author-written bounds are source, so they are named freely.

    With `environ` (issue #3506), the fields declared `from env`/`from arg` are
    read from it too: one door per field is checked first and raises, and the
    values read are held to the same type and bound rules."""
    boot = _boot_component(ir)
    if boot is None:
        if env:
            return (
                "invalid env:\n"
                "  - this composition declares no `boot` component, so it has no "
                "environment contract to inject into\n"
                "  declare one (`boot component <Name> { config { … } }`) or drop "
                "--env (item 350)."
            )
        return None
    name = boot["name"]
    problems: list[str] = []
    # rule 1 — one door.
    if config.get(name):
        problems.append(
            f"{name} is the boot component: its values arrive through --env, not --config"
        )
    if environ is not None:
        _one_door_per_field(boot, env)
    problems.extend(_contract_violations(boot, env))
    if environ is not None and not problems:
        problems.extend(_contract_violations(
            boot, _read_declared_sources(ir, environ, program_args)))
    if not problems:
        return None
    rendered = "\n".join(f"  - {entry}" for entry in problems)
    return (
        "invalid env:\n"
        f"{rendered}\n"
        f"  `boot component {name}` is this composition's environment contract — "
        "the exhaustive, typed list of what the host must inject (item 350)."
    )


def _contract_violations(boot: dict, env: dict) -> list[str]:
    """Rules 2 and 4 over one name->value map: an undeclared key, a value of the
    wrong declared type, and a value outside its declared bound.

    Split out from :func:`_env_contract_problem` because rule 1 (one door) is a
    CLI-shaped rule — it separates `--env` from `--config` — while these three
    are properties of the value itself and hold at every injection point. The
    MCP `revl_load` seam has a single config channel, so a boot component's entry
    there IS the environment injection and is checked with exactly these rules
    (`revl.mcp.session.Session._enforce_environment_contract`)."""
    fields = {f["name"]: f for f in (boot.get("config") or [])}
    problems: list[str] = []
    name = boot["name"]
    # rule 2 — no silent arrival.
    for key in sorted(env):
        if key not in fields:
            problems.append(
                f'the environment contract does not declare "{key}"'
                f" — {name} declares "
                + (", ".join(sorted(fields)) if fields else "no fields")
            )
    # rule 4 — declared bounds.
    for key in sorted(env):
        field = fields.get(key)
        if field is None:
            continue
        value = env[key]
        expected = _ENV_TYPE_CHECKS.get(field.get("type") or "")
        # `bool` is an `int` subclass in python; an Int field must not accept one
        if expected and (not isinstance(value, expected)
                         or (field.get("type") != "Bool" and isinstance(value, bool))):
            problems.append(
                f'"{key}" is declared {field.get("type")} and the injected value is not'
            )
            continue
        bound = field.get("bound")
        if not bound:
            continue
        if bound.get("negated"):
            # issue #3506: `not under` refuses a value that starts with the
            # prefix as text, or that sits inside it as a path; `not in`
            # refuses a value that is one of the items.
            if bound.get("kind") == "under":
                prefix = bound.get("prefix") or ""
                inside = (not isinstance(value, str) or value.startswith(prefix)
                          or _under_violation(value, prefix) is None)
                if inside:
                    problems.append(
                        f'"{key}" is declared `{_bound_render(bound)}` and the '
                        "injected value starts with that prefix")
            elif _in_bound_admits(value, bound.get("values")):
                problems.append(
                    f'"{key}" is declared `{_bound_render(bound)}` and the injected '
                    "value is one of them")
            continue
        if bound.get("kind") == "under":
            why = _under_violation(value, bound.get("prefix") or "")
            if why is not None:
                problems.append(
                    f'"{key}" is declared `{_bound_render(bound)}` and the injected '
                    f"value is outside it: {why}"
                )
        elif not _in_bound_admits(value, bound.get("values")):
            problems.append(
                f'"{key}" is declared `{_bound_render(bound)}` and the injected '
                "value is not one of them"
            )
    return problems


# ── issue #3506: declared sources (`from env "NAME"`, `from arg "--flag"`) ──

# The plain sentence of each declared-source refusal, keyed by (code, kind);
# `{name}` is the field, `{door}` the variable or flag it is declared from.
SOURCE_PLAIN = {
    CONFIG_SOURCE_CODE: {
        "two_doors": "`{name}` arrives both from `{door}` and from the "
                     "environment file; keep one.",
        "unreadable": "`{door}` does not hold a value of the type `{name}` "
                      "declares; set it to one.",
        "untyped": "`{name}` has a type that cannot be read from text; make it "
                   "Str, Int, Float or Bool, or give it through the "
                   "environment file.",
        "unset": "`{name}` has no default and `{door}` is not set; set it, or "
                 "give `{name}` a default.",
    },
}


def _source_plain(kind: str, name: str, door: str = "") -> str:
    return SOURCE_PLAIN[CONFIG_SOURCE_CODE][kind].format(name=name, door=door)


def _source_refusal(kind: str, field: str, door: str, message: str,
                    hint: str) -> RevlError:
    return RevlError("<env>", 0, message, hint, code=CONFIG_SOURCE_CODE,
                     category="environment",
                     plain=_source_plain(kind, field, door))


def _source_door(source: dict) -> str:
    """How a declared source is named in a diagnostic: the variable, or the flag."""
    return source.get("name") or ""


def _source_text(source: dict, environ, program_args) -> str | None:
    """The raw text a declared source holds, or None when it is unset."""
    if source.get("kind") == "env":
        return (environ or {}).get(source.get("name"))
    if source.get("kind") == "arg":
        return (program_args or {}).get(source.get("name"))
    return None


def _parse_source_text(text: str, type_name: str):
    """A source's text as the field's declared type, or raise ValueError.
    Never echoed by a caller: the text may be a credential."""
    if type_name == "Str":
        return text
    if type_name == "Int":
        if not re.fullmatch(r"[+-]?[0-9]+", text):
            raise ValueError("not an integer")
        return int(text)
    if type_name == "Float":
        if not re.fullmatch(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?",
                            text):
            raise ValueError("not a number")
        return float(text)
    if type_name == "Bool":
        if text in ("true", "false"):
            return text == "true"
        raise ValueError("not true or false")
    raise TypeError(type_name)


def _read_declared_sources(ir: dict, environ, program_args=None) -> dict:
    """The boot contract values read from each field's declared source, keyed
    by field name (issue #3506). Only the declared names are read.

    A set source is parsed as the field's type; a parse failure refuses naming
    the field and the source, never the text. An unset source leaves the field
    at its default; unset with no default refuses here, naming the source.
    Bounds are checked by :func:`_env_contract_problem` over the result."""
    boot = _boot_component(ir)
    if boot is None:
        return {}
    values: dict = {}
    for field in boot.get("config") or []:
        source = field.get("source")
        if not source:
            continue
        name, door = field["name"], _source_door(source)
        type_name = field.get("type") or ""
        if type_name not in _ENV_TYPE_CHECKS:
            raise _source_refusal(
                "untyped", name, door,
                f"`{name}` is declared `from {source.get('kind')} \"{door}\"`, "
                f"and its type {type_name or '?'} cannot be read from text",
                "a field read from a variable or a flag is Str, Int, Float or "
                "Bool; give a field of another type through --env FILE")
        text = _source_text(source, environ, program_args)
        if text is None:
            if field.get("default") is None:
                raise _source_refusal(
                    "unset", name, door,
                    f"`{name}` is declared `from {source.get('kind')} \"{door}\"`, "
                    f"has no default, and `{door}` is not set",
                    f"set `{door}`, or give `{name}` a default")
            continue
        try:
            values[name] = _parse_source_text(text, type_name)
        except ValueError:
            raise _source_refusal(
                "unreadable", name, door,
                f"`{name}` is declared {type_name} `from {source.get('kind')} "
                f"\"{door}\"`, and the value of `{door}` does not read as {type_name}",
                f"set `{door}` to a value of type {type_name}") from None
    return values


def _one_door_per_field(boot: dict, env: dict) -> None:
    """Rule 1 read per field (issue #3506): a field with a declared source may
    not also arrive through the `--env` file. `REVL_SECRET_<NAME>` is not a door
    here: it seats a `secret NAME for cap` binding, never a config field.
    Raises naming the doors, never a value."""
    for field in boot.get("config") or []:
        name = field["name"]
        source = field.get("source")
        if source and name in env:
            door = _source_door(source)
            raise _source_refusal(
                "two_doors", name, door,
                f"`{name}` is declared `from {source.get('kind')} \"{door}\"` "
                "and also arrives through --env FILE",
                f"drop `{name}` from the --env file, or drop its `from` clause")


def _merge_env(ir: dict, env: dict, config: dict, environ=None,
               program_args=None) -> dict:
    """The config map with the injected environment values seated in the boot
    component's table. Returns `config` unchanged when the composition declares
    no boot component, so a boot-free run is byte-identical.

    Called only AFTER :func:`_env_contract_problem` returned None, so every value
    here is declared, typed and within its bound. With `environ`, the values
    read from declared sources (issue #3506) are seated beside the file's; the
    one-door check means the two never name the same field."""
    boot = _boot_component(ir)
    if boot is None:
        return config
    sourced = (_read_declared_sources(ir, environ, program_args)
               if environ is not None else {})
    if not env and not sourced:
        return config
    merged = dict(config)
    merged[boot["name"]] = {**(merged.get(boot["name"]) or {}), **env, **sourced}
    return merged


# ── issue #3767: program flags, the words after `--` ──
#
# `revl run app.rvl -- --profile prod` hands `--profile prod` to the program.
# The words are matched against the boot component's `from arg "--flag"`
# fields only; the text read for each is then typed and bounded by the #3506
# preflight exactly as a variable's text is. A flag that is not given leaves
# its field at the default.

# The plain sentence of each program-flag refusal, keyed by (code, kind).
# `{flag}` is a declared or given flag name, never a value; `{declared}` names
# the declared flags; `{word}` is a position.
FLAG_PLAIN = {
    CONFIG_SOURCE_CODE: {
        "unknown": "The environment contract declares no `{flag}`; {declared}.",
        "no_value": "`{flag}` needs a value: write `{flag} <value>` or "
                    "`{flag}=<value>`.",
        "twice": "`{flag}` is given more than once; give it once.",
        "not_flag": "Word {word} after `--` is not a flag; a program takes "
                    "`--name value`, `--name=value`, or a bare `--name` for a "
                    "Bool.",
    },
}


def _flag_refusal(kind: str, message: str, hint: str, flag: str = "",
                  declared: str = "", word: int = 0) -> RevlError:
    plain = FLAG_PLAIN[CONFIG_SOURCE_CODE][kind].format(
        flag=flag, declared=declared, word=word)
    return RevlError("<argv>", 0, message, hint, code=CONFIG_SOURCE_CODE,
                     category="environment", plain=plain)


def _flag_fields(ir: dict) -> dict:
    """The boot contract fields read from a program flag, keyed by the flag.
    The frontend has already refused a flag name no command line can carry
    and one flag declared by two fields (`Parser._check_program_flags`)."""
    fields: dict = {}
    for field in (_boot_component(ir) or {}).get("config") or []:
        source = field.get("source") or {}
        if source.get("kind") == "arg":
            fields[source.get("name") or ""] = field
    return fields


def _takes_next_word(field: dict | None, has_value: str, words: list,
                     at: int) -> bool:
    """Whether a flag in flag position takes the next word as its value: a
    declared non-Bool flag with no `=value`, followed by a word that is not
    itself flag-shaped."""
    return (field is not None and not has_value
            and field.get("type") != "Bool"
            and at < len(words) and not words[at].startswith("--"))


def _declared_flags_sentence(fields: dict) -> str:
    if not fields:
        return "it declares no flags"
    names = [f"`{flag}`" for flag in fields]
    listed = names[0] if len(names) == 1 else (
        ", ".join(names[:-1]) + " and " + names[-1])
    return f"the declared flags are {listed}"


def _wants_program_help(ir: dict, argv) -> bool:
    """Whether the program's words ask for its flag listing: `--help` or `-h`
    in flag position, never as the value a preceding flag takes
    (`-- --note -h` gives `--note` the text `-h`)."""
    fields = _flag_fields(ir)
    words = list(argv or [])
    at = 0
    while at < len(words):
        word = words[at]
        at += 1
        if word in PROGRAM_HELP_WORDS:
            return True
        flag, has_value, _ = word.partition("=")
        if _takes_next_word(fields.get(flag), has_value, words, at):
            at += 1
    return False


def _read_program_flags(ir: dict, argv) -> dict:
    """The text each given program flag carries, keyed by the flag, read from
    the words after `--` (issue #3767). `--name value`, `--name=value` and a
    bare `--name` for a `Bool` field (meaning true) are accepted.

    An unknown flag, a flag given twice, a flag with no value or a word that is
    not a flag refuses here, before boot, naming flags and positions but never
    a value: a value may be a credential typed in the wrong place. Typing and
    bounds are the declared-source preflight's, over the dict returned."""
    fields = _flag_fields(ir)
    values: dict = {}
    words = list(argv or [])
    at = 0
    while at < len(words):
        word = words[at]
        at += 1
        if not word.startswith("--") or word == "--":
            raise _flag_refusal(
                "not_flag",
                f"word {at} after `--` is not a flag",
                "a program flag starts with `--`; give a Bool `false` as "
                "`--name=false`", word=at)
        flag, has_value, text = word.partition("=")
        field = fields.get(flag)
        if field is None:
            declared = _declared_flags_sentence(fields)
            raise _flag_refusal(
                "unknown",
                f"the environment contract declares no `{flag}`; {declared}",
                "a program flag is a boot component config field declared "
                "`from arg \"--flag\"`; `-- --help` lists them",
                flag=flag, declared=declared)
        if flag in values:
            raise _flag_refusal(
                "twice", f"`{flag}` is given more than once",
                f"give `{flag}` once", flag=flag)
        if not has_value:
            if field.get("type") == "Bool":
                text = "true"
            elif _takes_next_word(field, has_value, words, at):
                text = words[at]
                at += 1
            else:
                raise _flag_refusal(
                    "no_value", f"`{flag}` is given without a value",
                    f"write `{flag} <value>` or `{flag}=<value>`", flag=flag)
        values[flag] = text
    return values


def _program_flags_help(ir: dict) -> str:
    """The `-- --help` listing: each declared flag with its field's type,
    bound and default, all author-written source."""
    fields = _flag_fields(ir)
    boot = _boot_component(ir)
    if not fields:
        who = f"boot component {boot['name']}" if boot else "this program"
        return (f"{who} declares no program flags (a config field "
                "`from arg \"--flag\"` declares one)")
    rows = []
    for flag, field in fields.items():
        type_name = field.get("type") or "?"
        spelled = flag if type_name == "Bool" else f"{flag} <{type_name}>"
        marks = [type_name]
        if field.get("bound"):
            marks[0] += f" {_bound_render(field['bound'])}"
        default = field.get("default")
        marks.append("required" if default is None
                     else f"default {json.dumps(default)}")
        if type_name == "Bool":
            marks.append(f"a bare {flag} means true")
        rows.append((spelled, f"{', '.join(marks)}  (config.{field['name']})"))
    width = max(len(spelled) for spelled, _ in rows)
    lines = [f"program flags of boot component {boot['name']}, given after `--`:"]
    lines += [f"  {spelled.ljust(width)}  {text}" for spelled, text in rows]
    return "\n".join(lines)



def _required_config_problem(ir: dict, config: dict) -> str | None:
    """The mis-hosted required-config fields, as a diagnostic, or ``None``.

    A component's IR ``config`` list is the schema it runs against: a field
    with ``default: null`` is *required* (the same rule the runtime enforces
    in backends/python/runtime.py, :class:`ConfigSchema`). The CLI preflights
    that list before any runtime is imported, for two reasons:

    * a component admitted with a missing required field should fail the run
      *loudly and at admission*, not boot a fiber that silently settles onto
      ``FAILED`` while the rest of the composition waits on it, and
    * the diagnostic must work with no cordis installed at all — config is a
      host concern (DESIGN §2 non-goals), not a runtime one.

    The runtime stays the authority for everything else (type mismatches,
    mid-body failures); the preflight only mirrors the deterministic
    required-ness carried in the IR itself.
    """
    by_name = {c["name"]: c for c in _components(ir)}
    boot = _boot_component(ir)
    boot_name = boot["name"] if boot else None
    missing: list[str] = []
    for name in _load_order(ir):
        fields = (by_name.get(name) or {}).get("config") or []
        supplied = component_config(ir, config, name)
        for field in fields:
            if field.get("default") is None and field["name"] not in supplied:
                # item 350: a boot component's fields arrive through `--env`, the
                # environment contract's one door, so the diagnostic must not
                # send the host to `--config` — which rule 1 refuses for it.
                door = "--env" if name == boot_name else "config"
                missing.append(
                    f'{name} is missing required {door} "{field["name"]}"'
                    f" ({field.get('type') or '?'})"
                )
    # item 379 / option (b) of docs/design/378-sync-extern-service-reach.md: a
    # config extern is a document-global mechanism configured through the SAME
    # --config seam a component is, keyed by extern name. Preflight its required
    # fields (IR `config` with `default: null`) here, so a missing one fails
    # loudly at admission — never as a runtime KeyError inside the host body.
    for ext in _config_externs(ir):
        supplied = config.get(ext["name"]) or {}
        for field in ext.get("config") or []:
            if field.get("default") is None and field["name"] not in supplied:
                missing.append(
                    f'extern {ext["name"]} is missing required config "{field["name"]}"'
                    f" ({field.get('type') or '?'})"
                )
    if not missing:
        return None
    rendered = "\n".join(f"  - {entry}" for entry in missing)
    tail = (
        "  components are declarations — supply their config with --config <file>"
        + (f"; `boot component {boot_name}` is the environment contract, so its "
           "fields are injected with --env <file> (item 350)." if boot_name else ".")
    )
    return "invalid config:\n" + rendered + "\n" + tail


def _config_externs(ir: dict) -> list[dict]:
    """The document-global externs that declare a typed `config` schema
    (item 379). Absent/empty for every composition that uses none, so the
    driver's config path is byte-identical there."""
    return [e for e in (ir.get("externs") or []) if e.get("config")]


def _resolve_extern_config(ir: dict, config: dict) -> dict:
    """Resolve each config extern's schema once, from the composition config
    map (item 379), merging supplied values over the declared defaults. This is
    the plug-time seam: the value is fixed here, then installed into the emitted
    module's `_REVL_EXTERN_CONFIG` for the host body to read as `_revl_config`.

    Required-ness was already preflighted by :func:`_required_config_problem`;
    this only materializes the resolved dicts (defaults + supplied)."""
    resolved: dict[str, dict] = {}
    for ext in _config_externs(ir):
        supplied = config.get(ext["name"]) or {}
        merged = {
            field["name"]: field.get("default")
            for field in ext.get("config") or []
            if field.get("default") is not None
        }
        merged.update(supplied)
        resolved[ext["name"]] = merged
    return resolved


def _secret_rows(ir: dict) -> list[dict]:
    """The bound secrets a composition declares (item 256): name + capability
    rows, never a value (the value lives only in the driver's `_REVL_SECRETS` at
    run time). Empty for every composition that binds none, so the driver's
    secret path is byte-identical there."""
    return list(ir.get("secrets") or [])


def _resolve_secrets(ir: dict, source: dict | None = None, *,
                     allow_absent: bool = False) -> dict:
    """Resolve each bound secret's VALUE at plug (item 256, §3), keyed by the
    secret NAME. Sourced from `source` (a caller-supplied name->value store) or,
    by default, the environment variable `REVL_SECRET_<NAME>` (NAME upper-cased),
    so a secret store or a `--secret-file` seam can front it later without moving
    the injection point.

    Fail-loud, no defaults: a declared secret with no resolvable value RAISES here
    at plug, naming the secret but NEVER its value - there is no silent fallback
    for a provider key (unlike config's defaults path). The resolved value is
    installed into the emitted module's `_REVL_SECRETS` and never logged, never
    echoed by `--plan`, and never serialized into any trace.

    `allow_absent` is the caller's EXPLICIT opt-in to the other half of §3
    (issue #1936, part 2): a declared secret that resolves to nothing is left
    UNSET rather than raising, so a composition whose operator configures or
    rotates the key after start can boot. It changes only WHEN the miss is
    reported, never whether it is: the emitted body's own `_revl_secret` is still
    fail-loud at the call, naming the secret and never a value, and there is still
    no default. The name is not optional and not a pattern - `allow_absent` is a
    single flag for the whole document, so a name this composition does not
    declare cannot be excused by it, and a typo in the environment variable still
    surfaces (as a call-time refusal naming the declared secret). The caller then
    installs the value through `_Driver.set_secret`, which is the same
    name-keyed, value-free audit surface as plug-time resolution."""
    rows = _secret_rows(ir)
    if not rows:
        return {}
    resolved: dict[str, str] = {}
    for row in rows:
        name = row["name"]
        if source is not None and name in source:
            resolved[name] = source[name]
            continue
        env_key = "REVL_SECRET_" + name.upper()
        if env_key in os.environ:
            resolved[name] = os.environ[env_key]
            continue
        if allow_absent:
            # the caller opted this document into post-plug resolution: leave the
            # name unset instead of refusing the plug. The body's `_revl_secret`
            # is the fail-loud gate, and it names the secret, never a value.
            continue
        # never name the value or a guessed default - a bound key has none.
        raise RuntimeError(
            f"capability-bound secret `{name}` has no value at plug: set the "
            f"environment variable `{env_key}` (or supply it through the driver's "
            f"secret source). There is no default for a secret (item 256).")
    return resolved


def _load_order(ir: dict) -> list[str]:
    manifest = ir.get("manifest") or {}
    return manifest.get("loadOrder") or [c["name"] for c in _components(ir)]


def _key_to_service(ir: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for comp in _components(ir):
        for key, service in (comp.get("provides") or {}).items():
            out[key] = service
    return out


# ── issue #1513: resolving a provided key from outside every realm ─────────
#
# One implementation, shared by `_Driver` (Session.call, MCP revl_call, the
# REPL), the mock-world lifecycle runner (`revl.mocks`) and the placement
# process runner (`revl._process_runner`), so no host-side caller keeps a
# second, shared-realm-only lookup of its own.


class _AmbiguousRealm:
    """The `host_realm` answer for a key isolated into two or more realms."""

    def __repr__(self) -> str:
        return "AMBIGUOUS_REALM"


AMBIGUOUS_REALM = _AmbiguousRealm()


def provision_placements(ir: dict, key: str) -> list[tuple[str, str | None]]:
    """Every `(component, realm)` that provides `key` in `ir`, in declaration
    order. `realm` is the component's `isolate` placement for `key`, or `None`
    for the shared root realm."""
    return [(comp["name"], (comp.get("isolate") or {}).get(key))
            for comp in _components(ir)
            if key in (comp.get("provides") or {})]


def host_realm(ir: dict, key: str):
    """The realm a caller outside every realm reaches `key` in: `None` for the
    shared realm, a realm label, or `AMBIGUOUS_REALM`.

    The shared realm answers first, as Def. 28's default resolution does: a
    shared-realm provider (a router included) is what `key` names. A key
    provided ONLY in isolated realms is reached in its placement realm when
    that realm is unique; G2 is per-(key, realm), so one realm means one
    provider. A key isolated into two or more realms has no single answer.
    This is the choice `ClassMap._provider_of` makes when it classifies a
    call, so a call and its approval decision always name the same provider."""
    realms = {realm for _name, realm in provision_placements(ir, key)}
    if not realms or None in realms:
        return None
    if len(realms) == 1:
        return next(iter(realms))
    return AMBIGUOUS_REALM


def resolve_provision(root, runtime, key: str, realm):
    """Resolve `key` in `realm` (`None` = the shared root realm): an isolated
    key lives in its placement realm, so it is read through
    `root.isolate(key, realm(w)).reflect.get(key)`, exactly how `_Router` and
    the emitted routed-require resolve it. Returns `None` when no live
    provider has published it there."""
    if realm is None:
        return root.get(key)
    return root.isolate(key, runtime.realm_label(realm, key)).reflect.get(key)


def resolve_key(root, runtime, ir: dict, key: str):
    """The live value a caller outside every realm reaches for `key` (issue
    #1513), or `None` when there is no single live provider. See
    :func:`host_realm` for which realm that is."""
    realm = host_realm(ir, key)
    if realm is AMBIGUOUS_REALM:
        return None
    return resolve_provision(root, runtime, key, realm)


def unserved_key_reason(ir: dict, key: str) -> str | None:
    """Why `resolve_key` found nothing, when the reason is a realm: a key
    isolated in two or more realms (every provider may be live, but a caller
    names a key, not a realm), or a single provider isolated in a named realm
    that is inactive. `None` when the key's provider is in the shared realm,
    so the caller keeps its own wording for that case."""
    placements = provision_placements(ir, key)
    if host_realm(ir, key) is AMBIGUOUS_REALM:
        realms = {realm for _name, realm in placements}
        where = ", ".join(f"`{name}` in realm `{realm}`"
                          for name, realm in placements)
        return (f"key {key!r} is provided in {len(realms)} realms ({where}); "
                "a call names a key, not a realm, so it has no single provider "
                "to reach")
    if len(placements) == 1 and placements[0][1] is not None:
        name, realm = placements[0]
        return (f"key {key!r} is declared but not currently provided: its "
                f"provider `{name}`, isolated in realm `{realm}`, is inactive")
    return None


def _plan_sources(comp: dict) -> str:
    """Where each boot contract field is read from (issue #3506): `env:<NAME>`,
    `arg:<--flag>` or `file` (the --env file). Empty unless a field declares a
    source, so every other plan is unchanged."""
    fields = comp.get("config") or []
    if not comp.get("boot") or not any(f.get("source") for f in fields):
        return ""
    return ", ".join(
        f"{f['name']} <- " + (f"{f['source']['kind']}:{f['source']['name']}"
                              if f.get("source") else "file")
        for f in fields)


def _plan_safe_config(declared: list, cfg: dict) -> dict:
    """`--plan` never prints a Secret config value (issue #3872).

    The plan is meant to be shared in a review or pasted into a ticket, so a
    field the declaration marks `secret` (a `Secret[T]` config field, whatever
    its source: `--env` file, `from env`, a composition row, the host table)
    renders as `<secret>`. Bound secrets (`secret NAME for cap`) were already
    never echoed; this extends the same treatment to the config seam. A schema
    with no secret field returns the table unchanged, so every other plan line
    is byte-identical."""
    if not cfg:
        return cfg
    secret_fields = {f.get("name") for f in declared or [] if f.get("secret")}
    if not secret_fields:
        return cfg
    return {k: ("<secret>" if k in secret_fields else v) for k, v in cfg.items()}


def _print_plan(ir: dict, config: dict, backend: str) -> None:
    order = _load_order(ir)
    by_name = {c["name"]: c for c in _components(ir)}
    print(f"backend: {backend}")
    print(f"load order (providers first): {' -> '.join(order) or '(none)'}")
    for name in order:
        comp = by_name[name]
        requires = ", ".join(comp.get("requires") or {}) or "-"
        provides = ", ".join(comp.get("provides") or {}) or "-"
        cfg = _plan_safe_config(comp.get("config"), component_config(ir, config, name))
        print(f"\ncomponent {name}")
        print(f"  requires: {requires}")
        print(f"  provides: {provides}")
        print(f"  config:   {cfg if cfg else '(none)'}")
        sources = _plan_sources(comp)
        if sources:
            print(f"  sources:  {sources}")
    # item 379: document-global config externs are configured at the same seam,
    # so list them alongside components when a composition declares any.
    for ext in _config_externs(ir):
        cfg = _plan_safe_config(ext.get("config"), config.get(ext["name"]))
        fields = ", ".join(f["name"] for f in ext.get("config") or [])
        print(f"\nextern {ext['name']} (config: {fields})")
        print(f"  config:   {cfg if cfg else '(none)'}")
    keys = _key_to_service(ir)
    services = ir.get("services") or {}
    print("\ncallable in the REPL:")
    if not keys:
        print("  (this composition provides no services)")
    for key in sorted(keys):
        methods = list(((services.get(keys[key]) or {}).get("methods") or {}).keys())
        print(f"  {key}: {keys[key]}  ->  {', '.join(methods) or '(no methods)'}")


_REPLAY_COMMANDS = (":timeline", ":inspect", ":back", ":forward", ":bisect")


def _replay_command(line: str):
    """Parse a REPL replay command (docs/replay.md §6).

    Returns ``(op, at, force, component)`` or ``None`` when the line is not a
    replay command. Kept free of any runtime so it can be tested on its own.

        :timeline [component]
        :inspect <k> [component]
        :back <k> [!] [component]      -- `!` forces across uncompensated emissions
        :forward <k> [component]
        :bisect [@component] <predicate expression>

    For ``:bisect`` the ``at`` slot carries the predicate string (a free-form
    expression, not a step index), the component comes from an optional leading
    ``@name`` token, and ``force`` is unused.
    """
    parts = line.split()
    if not parts or parts[0] not in _REPLAY_COMMANDS:
        return None
    if parts[0] == ":bisect":
        rest = line[len(":bisect"):].strip()
        component = None
        if rest.startswith("@"):
            head, _, rest = rest.partition(" ")
            component = head[1:] or None
            rest = rest.strip()
        if not rest:
            raise ValueError(":bisect needs a predicate expression "
                             "(e.g. `:bisect emissionsSoFar`)")
        return "bisect", rest, False, component
    op, rest = parts[0][1:], parts[1:]
    force = "!" in rest
    rest = [part for part in rest if part != "!"]
    at = None
    if op != "timeline":
        if not rest:
            raise ValueError(f":{op} needs a step index (-1 means "
                             f"'before every step')")
        try:
            at = int(rest[0])
        except ValueError:
            raise ValueError(f":{op} needs an integer step index, "
                             f"got {rest[0]!r}") from None
        rest = rest[1:]
    return op, at, force, (rest[0] if rest else None)


# --------------------------------------------------------------------------
# runtime routing — the load-balancer pattern (docs/distribution-model.md)
# --------------------------------------------------------------------------


class NoLiveWorker(RuntimeError):
    """Every realm a router fans out to has withdrawn — the route has no live
    leg left to serve. A *runtime* exhaustion of a pool that verified cleanly
    (G2 held at link time; the workers have since all gone down), not a
    compile-time diagnostic — hence a plain ``RuntimeError``, surfaced through
    the REPL's error channel like any other live-call failure."""


class _Router:
    """The runtime realization of a multi-realm bind (item 162's ``routes`` IR)
    for one routed key — the ``Router`` component of docs/distribution-model.md,
    py-tier reference.

    A component that ``requires <key> in realms("w1"…"wN") strategy(...)`` and
    ``provides <key>`` fans one required key out across N worker realms while
    still presenting **one** provider downstream (G2 holds: consumers resolve
    exactly this proxy). The proxy holds no worker handle of its own — it
    **re-resolves the live per-realm handle on every call** off the same
    committed-view lookup a normal ``requires`` uses
    (``ctx.isolate(key, realm(w)).reflect.get(key)``), which returns ``None`` for
    any realm whose provider is not ACTIVE. So a withdrawn worker (peer-death →
    provider-withdrawal → the R2/R3 reactive coeffect the runtime already runs)
    simply drops out of the live set and its calls go to the survivors — reactive
    failover with no extra machinery, exactly the resolution model in
    docs/distribution-model.md §3. A replacement that re-provides the key in that
    realm re-enters the rotation on its next turn, for free.

    Strategies (a closed set, ``lower.KNOWN_STRATEGIES``):

    * ``round_robin`` (the default when ``strategy`` is omitted) — rotate across
      the realms in declaration order, skipping any that are not currently live;
    * ``least_loaded`` — route to the live realm this proxy has served the fewest
      calls (a local served-count proxy for load; a real load signal off a worker
      coeffect is a follow-up — see the docs note).

    The proxy is duck-typed against the routed service: ``proxy.get(k)`` picks a
    worker and forwards ``get(k)`` to it. ``__getattr__`` refuses ``_``-prefixed
    names so cordis's traceable probe (``__cordis_tracker__``) sees no tracker and
    passes the proxy through unwrapped."""

    def __init__(self, root, runtime_mod, key, realms, strategy, log=None):
        self._root = root
        self._runtime = runtime_mod
        self._key = key
        self._realms = list(realms)
        self._strategy = strategy or "round_robin"
        self._cursor = 0
        self._served = {realm: 0 for realm in self._realms}
        self._log = log

    def _handle(self, realm):
        """The live provider handle for ``key`` in ``realm``, or ``None`` when
        that realm has no ACTIVE provider (cordis's strict ``reflect.get``)."""
        scoped = self._root.isolate(self._key,
                                    self._runtime.realm_label(realm, self._key))
        return scoped.reflect.get(self._key)

    def _live(self):
        """(realm, handle) for every realm with a live provider, declaration
        order preserved."""
        out = []
        for realm in self._realms:
            handle = self._handle(realm)
            if handle is not None:
                out.append((realm, handle))
        return out

    def _select(self):
        live = self._live()
        if not live:
            raise NoLiveWorker(
                f"router for `{self._key}` has no live worker: all "
                f"{len(self._realms)} realm(s) "
                f"({', '.join(self._realms)}) have withdrawn")
        if self._strategy == "least_loaded":
            realm, handle = min(live, key=lambda rh: self._served[rh[0]])
        else:  # round_robin — next live realm in declaration order
            n = len(self._realms)
            realm = handle = None
            for offset in range(n):
                cand = self._realms[(self._cursor + offset) % n]
                match = next((rh for rh in live if rh[0] == cand), None)
                if match is not None:
                    self._cursor = (self._cursor + offset + 1) % n
                    realm, handle = match
                    break
        self._served[realm] += 1
        return realm, handle

    def __getattr__(self, method):
        # `_`-prefixed lookups (notably cordis's `__cordis_tracker__` probe) are
        # never routed service ops — refuse them so the proxy is passed through
        # raw rather than wrapped as a traceable service.
        if method.startswith("_"):
            raise AttributeError(method)

        def call(*args):
            realm, handle = self._select()
            if self._log is not None:
                self._log(realm, method)
            return getattr(handle, method)(*args)

        return call


# --------------------------------------------------------------------------
# the production silence observer (item 477 follow-up 1, issue #622)
# --------------------------------------------------------------------------
#
# #477 landed the DECLARED ceiling, the `LIVENESS_EXPIRED` vocabulary and the
# runtime PRODUCER (`_Driver._perform_liveness_expiry`) — but drove the producer
# with a silence duration a test supplied, explicitly deferring DETECTION. This
# is that deferred slice: an OWNED observer that measures the silence itself and
# invokes the producer under the declared ceiling with no test in the loop.
#
# The honest scope, stated up front rather than promised as a universal
# watchdog: the observer bounds ACTIVATION silence — a provider stuck
# mid-activation (acquiring a host resource, crossing an emission) that never
# reaches ACTIVE. Once a provider settles ACTIVE it has answered and the
# activation ceiling is spent; steady-state per-call silence would need a
# per-call progress signal the runtime does not yet emit and is deliberately
# NOT claimed here. And two shapes are REFUSED outright rather than watched with
# a clock that would lie about them (`_liveness_observability`).


def _hangable_crossing_kinds(body) -> set[str]:
    """The KINDS of hangable crossing an activation body reaches: ``"host"`` (an
    `emit`, or an `effect`/`let-effect` acquiring a host resource) and/or
    ``"req"`` (an `effect`/`let-effect` crossing into a required service).

    Mirrors the walk `lower._activation_can_hang` uses for the admission G-rule
    — `provide` method bodies are PRUNED (they run per call, not at the
    activation transition) — but keeps the two kinds apart, because the observer
    treats them differently: a HOST hang is observable as silence against the
    wall clock; a REQ hang is a wait on a peer provider and is refused (below).
    """
    kinds: set[str] = set()
    if isinstance(body, dict):
        step = body.get("step")
        if step == "provide":
            return kinds  # pruned: per-call, not the activation transition
        if step == "emit":
            kinds.add("host")
        elif step in ("effect", "let-effect"):
            acquire = body.get("acquire") or {}
            if acquire.get("kind") == "host":
                kinds.add("host")
            elif acquire.get("kind") == "call":
                receiver = (acquire.get("target") or {}).get("kind")
                kinds.add("req" if receiver == "req" else "host")
        for value in body.values():
            kinds |= _hangable_crossing_kinds(value)
    elif isinstance(body, list):
        for item in body:
            kinds |= _hangable_crossing_kinds(item)
    return kinds


def _liveness_observability(comp: dict) -> tuple[str, str]:
    """Classify whether the production observer can honestly measure a declared
    ceiling for `comp`. Returns ``(status, reason)`` where status is one of:

      * ``"observable"`` — the activation can hang ONLY on host boundaries
        (`emit`/`effect host`), whose silence the local wall clock measures.
        The observer enrolls it.
      * ``"shared-clock"`` — the component carries a multi-realm `routes` bind
        (item 162): its liveness is spread across realm handles this process
        does not drive, so a LOCAL clock would fabricate silence for a provider
        another realm is keeping alive. REFUSED, reported, never watched.
      * ``"blocking"`` — the activation can hang on a cross into a REQUIRED
        service (a `req` receiver). A hang there is a wait on a peer provider,
        not this provider's own silence; expiring the caller would misattribute
        a hang that belongs to the callee (and the peer, if itself watched, is
        the one that expires). REFUSED rather than charged to the wrong owner.

    A component with no hangable crossing never reaches here — the admission
    G-rule already refused a ceiling on it. The refusals are the "define or
    refuse unsupported blocking/shared-clock cases" half of issue #622: the
    observer says what it cannot watch instead of promising a watchdog it does
    not have."""
    if comp.get("routes"):
        return ("shared-clock",
                "declares a multi-realm `routes` bind (item 162); its liveness "
                "spans realms this process does not drive, so a local clock "
                "cannot honestly measure its silence")
    kinds = _hangable_crossing_kinds(comp.get("body") or [])
    if "req" in kinds:
        return ("blocking",
                "its activation can hang on a cross into a required service; a "
                "hang there is a wait on a peer provider, not this provider's "
                "own silence, so charging the expiry here would misattribute it")
    if "host" in kinds:
        return ("observable", "activation hangs only on host boundaries")
    # defensive: a ceiling with no detectable hangable crossing (the G-rule
    # should have refused it) — treat as unobservable rather than guess.
    return ("blocking",
            "no host-boundary crossing found to measure silence against")


class _LivenessMonitor:
    """The OWNED production silence observer for one live generation (#622).

    It watches every component that declared a liveness ceiling AND that
    `_liveness_observability` classifies ``observable``; the refused
    (``shared-clock`` / ``blocking``) components are recorded in
    :attr:`refused` and never polled. For each enrolled component it holds the
    monotonic reading of the last SIGN OF LIFE (its most recent fiber
    transition); a component whose activation makes no move for longer than its
    ceiling is stuck, and the monitor invokes the producer
    (`_Driver._perform_liveness_expiry`) with a silence IT computed — no test in
    the loop.

    The clock is injectable (`clock`, seconds) so the whole detection is
    deterministic under test: advance the fake clock, call :meth:`poll`, and the
    monitor derives ``silent_ms`` itself. In production a background task
    (:meth:`start`) polls on the reactive loop at `interval`; :meth:`stop`
    cancels and AWAITS that task, so a cancelled or unloaded generation leaves no
    independent watcher behind (a bare `asyncio` task on the same loop, never an
    OS timer or a thread).
    """

    #: A move to one of these states ENDS the watch: ACTIVE (the provider
    #: answered — the activation ceiling is spent), or DISPOSED/FAILED (it went
    #: down some other way — not an expiry to fabricate). A move to PENDING is
    #: NOT terminal — it is a waypoint through activation, so it resets the
    #: silence clock like any other sign of life rather than ending the watch.
    _DROP = ("ACTIVE", "DISPOSED", "FAILED")

    def __init__(self, driver, *, clock=time.monotonic, interval: float = 0.25):
        self._driver = driver
        self._clock = clock
        self._interval = interval
        self._by_name = {c["name"]: c for c in _components(driver.ir or {})}
        self._ceilings: dict[str, int] = {}     # enrolled component -> ceiling ms
        self._progress: dict[str, float] = {}    # enrolled -> last sign of life (s)
        self._firing: set[str] = set()           # expiry in flight (no re-entry)
        self.refused: list[dict] = []             # honestly-unwatchable, with reason
        self._task = None
        self._enroll()

    # -- enrolment ---------------------------------------------------------

    def _enroll(self) -> None:
        """Enrol every declared-ceiling provider the composition can be watched
        for, from the IR — NOT from the live fibers, because the observer is
        armed BEFORE `_load` drives activation, so it can time a provider that
        never reaches ACTIVE. The silence clock starts now (load start)."""
        now = self._clock()
        for comp in _components(self._driver.ir or {}):
            ceiling = comp.get("liveness_ceiling_ms")
            if ceiling is None:
                continue  # no ceiling: not a liveness-managed provider
            name = comp["name"]
            status, reason = _liveness_observability(comp)
            if status != "observable":
                self.refused.append({"component": name, "ceilingMs": ceiling,
                                     "status": status, "reason": reason})
                continue
            self._ceilings[name] = ceiling
            self._progress[name] = now

    @property
    def watching(self) -> set[str]:
        """The components the observer is actively timing for silence."""
        return set(self._ceilings)

    def _state(self, fiber) -> str:
        try:
            return self._driver.FiberState(fiber.state).name
        except Exception:  # noqa: BLE001 — a fake/absent fiber reads as unknown
            return "?"

    def _requirements_met(self, name: str) -> bool:
        """Whether `name`'s own required injections are all resolved. A provider
        still waiting on a peer is NOT silent on its own account — its silence is
        the peer's, and expiring it would misattribute a hang that belongs
        upstream. So a ceiling-bearing provider is expired only once its own
        requirements are met (issue #622 — do not expire an unrelated owner)."""
        requires = set((self._by_name.get(name) or {}).get("requires") or {})
        if not requires:
            return True
        try:
            resolved = self._driver.resolved_keys()
        except Exception:  # noqa: BLE001 — no runtime view: fail safe, don't expire
            return False
        return requires <= set(resolved)

    # -- progress signal ---------------------------------------------------

    def note_transition(self, name: str, new_state: str) -> None:
        """A sign of life: `name`'s fiber transitioned. A move to ACTIVE means it
        answered, and to DISPOSED/FAILED that it went away — both END the watch.
        Any other move (a PENDING waypoint) is progress that resets its silence
        clock. Called from `_Driver._on_fiber` for every transition."""
        if name not in self._ceilings:
            return
        if new_state in self._DROP:
            self._ceilings.pop(name, None)
            self._progress.pop(name, None)
            return
        self._progress[name] = self._clock()

    # -- detection ---------------------------------------------------------

    async def poll(self) -> list[str]:
        """Expire every enrolled component silent past its ceiling. Returns the
        components expired on this pass. The producer is consulted with a
        ``silent_ms`` the monitor computed from its own clock; the producer's own
        defensive gate (`why_runtime.liveness_expired`) is the final word, so a
        clock skew that under-shoots the ceiling still fabricates nothing."""
        now = self._clock()
        expired: list[str] = []
        for name, ceiling in list(self._ceilings.items()):
            if name in self._firing:
                continue
            fiber = self._driver.fibers.get(name)
            if fiber is None:
                # NOT YET PLUGGED: `_load` drives activation sequentially, so a
                # provider late in the load order has no fiber until every
                # earlier provider has activated. It has not begun activating,
                # so it has no silence of its OWN — a slow EARLIER activation
                # must never charge (and then permanently drop) it. Rebase its
                # silence clock to now so timing starts when it is actually
                # plugged, and leave it enrolled to time its own activation.
                self._progress[name] = now
                continue
            started = self._progress.get(name)
            if started is None:
                continue
            silent_ms = int((now - started) * 1000)
            if not why_runtime.liveness_expired(ceiling, silent_ms):
                continue
            if self._state(fiber) in ("DISPOSED", "FAILED"):
                # it already went down by another path — not our expiry to make.
                self._ceilings.pop(name, None)
                self._progress.pop(name, None)
                continue
            if not self._requirements_met(name):
                # waiting on a peer provider, not its own silence — leave it
                # enrolled (its deps may yet resolve) but never charge it here.
                continue
            self._firing.add(name)
            try:
                report = await self._driver._perform_liveness_expiry(name, silent_ms)
            finally:
                self._firing.discard(name)
            self._ceilings.pop(name, None)
            self._progress.pop(name, None)
            if report is not None:
                expired.append(name)
        return expired

    # -- background task lifecycle ----------------------------------------

    def start(self) -> None:
        """Arm the background poller on the running loop. A no-op when nothing is
        enrolled (a generation with no observable ceiling starts NO task, so an
        ordinary run is byte-identical), and idempotent."""
        if self._task is not None or not self._ceilings:
            return
        self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        try:
            while self._ceilings:
                await asyncio.sleep(self._interval)
                await self.poll()
        except asyncio.CancelledError:  # stop() cancelled us — settle quietly
            raise

    async def stop(self) -> None:
        """Cancel and AWAIT the background task so no independent watcher is left
        behind (issue #622 acceptance). Idempotent; safe with no task armed."""
        task, self._task = self._task, None
        self._ceilings.clear()
        self._progress.clear()
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    def summary(self) -> dict:
        """What the observer covers, for the operator log at load."""
        return {"watching": sorted(self._ceilings),
                "refused": list(self.refused)}


# --------------------------------------------------------------------------
# the runtime driver (py tier)
# --------------------------------------------------------------------------

# The most turns `_Driver._flush` gives the loop to settle what a step started.
_FLUSH_TURNS = 20

# How far ahead of the loop's clock a timer still keeps `_flush` turning, in
# seconds: about what twenty idle turns took on an idle machine, so a timer
# that the twenty turns let fire there is still waited for (issue #3379).
# Under load the twenty turns took longer and let later timers fire too.
_FLUSH_TIMER_HORIZON = 0.002

# The loop attribute that counts the executor jobs it has in flight.
_IN_FLIGHT = "_revl_executor_in_flight"


def _signal_handlers() -> dict[int, object] | None:
    """The process signal handlers as they are right now (issue #3445).

    None off the main thread, where no handler can be installed or restored.
    """
    try:
        return {sig: signal.getsignal(sig) for sig in signal.valid_signals()}
    except ValueError:  # not the main thread
        return None


def _track_executor_work(loop) -> None:
    """Count the jobs `loop` hands to an executor until each one is done
    (issue #3379), so `_flush` keeps turning while a thread is still working
    for the loop. `asyncio.to_thread` and `loop.run_in_executor` both submit
    through `loop.run_in_executor`, which this wraps on the loop itself.
    Idempotent. A loop that does not take the wrapper is left as it is, and
    `_loop_has_runnable` then reads it as always runnable."""
    if getattr(loop, _IN_FLIGHT, None) is not None:
        return
    submit = loop.run_in_executor

    def run_in_executor(executor, func, *args):
        future = submit(executor, func, *args)
        setattr(loop, _IN_FLIGHT, getattr(loop, _IN_FLIGHT) + 1)
        future.add_done_callback(
            lambda _: setattr(loop, _IN_FLIGHT, getattr(loop, _IN_FLIGHT) - 1))
        return future

    try:
        loop.run_in_executor = run_in_executor
        setattr(loop, _IN_FLIGHT, 0)
    except (AttributeError, TypeError):
        pass


def _loop_has_runnable(loop) -> bool:
    """True while one more turn of `loop` may still move work a step started
    (issue #3379): a callback is ready to run, a job the loop handed to an
    executor is not done, or a timer is due within `_FLUSH_TIMER_HORIZON`.

    Reads the asyncio base loop's own ready queue and timer heap, and the
    executor count `_track_executor_work` keeps. A loop that exposes none of
    them is read as always runnable, so `_flush` keeps its full bound there."""
    ready = getattr(loop, "_ready", None)
    scheduled = getattr(loop, "_scheduled", None)
    in_flight = getattr(loop, _IN_FLIGHT, None)
    if ready is None or scheduled is None or in_flight is None:
        return True
    if ready or in_flight > 0:
        return True
    if not scheduled:
        return False
    horizon = loop.time() + _FLUSH_TIMER_HORIZON
    if scheduled[0].when() > horizon:      # a heap: the earliest timer is first
        return False
    return any(not timer.cancelled() and timer.when() <= horizon
               for timer in scheduled)


def _failure_cause(err) -> str:
    """One line naming a FAILED settle's cause (issue #3473): the exception
    type and message for a host body that raised, the refusal text itself
    for a :class:`RevlError` (its ``str`` already carries the location and
    hint, so the type name would only repeat it). ``None`` means the fiber
    carries no error object at all — said plainly, never fabricated."""
    if err is None:
        return "no cause recorded"
    if isinstance(err, RevlError):
        return str(err) or type(err).__name__
    text = str(err)
    name = type(err).__name__
    return f"{name}: {text}" if text else name


class _Driver:
    """Boots and holds one composition on a cordis.Context, with a compact
    trace, an interactive REPL, and a no-residue teardown. Modeled on
    demo/live.py, generalized off the IR manifest."""

    def __init__(self, ir, config, emit, runtime_mod, Context, FiberState,
                 record: bool = False, trace_path: str | None = None,
                 withdraw: str | None = None, wal_path: str | None = None,
                 require_settled_wal: bool = False,
                 allow_unsynced_wal: bool = False,
                 root_dirs: list | None = None, secrets: dict | None = None,
                 secrets_may_be_absent: bool = False,
                 estop_latch: str | None = None, ambient: dict | None = None,
                 ambient_check=None, run_header: dict | None = None,
                 receipts: dict | None = None):
        self.ir = ir
        self.config = config
        # item 256 Slice 1: an optional caller-supplied secret store (name ->
        # value), consulted before the environment at plug. `None` means "source
        # every bound secret from the environment" (`REVL_SECRET_<NAME>`). Never
        # logged, never echoed by `--plan`.
        self.secrets = secrets
        # issue #1936, part 2: the explicit opt-in to §3's other half. When set, a
        # declared secret with no value at plug is left unset instead of refusing
        # the boot, and `set_secret` is how the host installs it afterwards - the
        # operator who configures a mailbox after start, or rotates a password.
        # Default False, so an existing caller's plug is byte-identically strict.
        self.secrets_may_be_absent = bool(secrets_may_be_absent)
        # the emitted module whose `_REVL_SECRETS` `set_secret` writes after plug,
        # and the name-only record of what was installed when. A value is never
        # recorded (§5a: a name may appear in an audit surface, a value never).
        self._secret_module: types.ModuleType | None = None
        self.secret_events: list[dict] = []
        self.emit = emit
        # item 396 option B: the composition's root compile directories, the
        # import roots a `= @py ref` file must be reachable through at deploy.
        # `_emit_module` APPENDS them to sys.path (never prepends) and hash-checks
        # each ref, only when the IR carries refs — a ref-free run never touches
        # sys.path (byte-identical driver behaviour).
        self.root_dirs = list(root_dirs or [])
        self.runtime = runtime_mod
        self.FiberState = FiberState
        self.root = Context()
        # A host may provide a deliberately ambient capability before any revl
        # component is loaded.  `revl dev` uses this for the WebUI coeffect: it
        # is still a normal Cordis provision, owned and withdrawn by this driver,
        # rather than an untracked global bridge.
        self._ambient_services = dict(ambient or {})
        self._ambient_disposers = []
        # issue #1569: `ambient_check(ir)` returns why the ambient provisions,
        # kept across a `--watch` reload, cannot serve an edited composition,
        # or None. A reload it refuses leaves the running generation untouched.
        self._ambient_check = ambient_check
        self.fibers: dict[str, object] = {}
        # item 628: an optional per-attempt settlement ledger. When a caller
        # (the Session's awaitable teardown) sets this to a list before driving
        # `_dispose_all`, the disposal records each ORIGINAL provision/disposer's
        # outcome (owned / attempted / returned / failed / absent) into it, so the
        # settlement names the exact resources still owned rather than inferring
        # ownership from the post-disposal `fibers`/structural counters. None (the
        # default) records nothing, so every non-teardown caller is byte-identical.
        self._settlement_ledger: list | None = None
        # item 628 (residual): ORIGINAL fibers whose disposer FAILED (or was
        # cancelled) in a retained teardown attempt. `_dispose_all` pops a fiber
        # from `fibers` BEFORE awaiting its `dispose`, so a raise leaves the
        # failed original object outside `fibers` — inventoried by the ledger but
        # otherwise lost. Retain it here so an explicit host-driven re-arm
        # (`Session.rearm_teardown` + a fresh `aclose`) re-attempts the SAME
        # original disposer rather than reading the resource as `absent` from a
        # fresh `fibers` scan and releasing ownership on an unresolved resource.
        # Empty for every clean composition; a non-teardown caller never touches
        # it (the pop-before-await path only records into a ledger that a
        # teardown attempt installs).
        self._retained_disposers: dict[str, object] = {}
        # runtime routing (docs/distribution-model.md): a component carrying the
        # `routes` IR (item 162's multi-realm bind) is realized here, not as a
        # plugged fiber — the driver resolves its N per-realm handles and
        # installs a `_Router` provision. Its provide-effect disposers are kept
        # per component so teardown withdraws them at the component's own LIFO
        # position (keeping the no-residue proof intact).
        self.routers: dict[tuple, _Router] = {}
        self._route_disposers: dict[str, list] = {}
        self.generation = 0
        # item 541 (#541): every `_emit_module` registers a generation module
        # entry in `sys.modules` (the emitted record dataclasses need it at
        # class-creation time). Nothing ever removed it, so a long-lived
        # session — swap/reload, or a run of admit+abort/commit turns — pinned
        # one whole emitted module (source, code objects, class dicts) per
        # generation for the life of the PROCESS (201 modules / tens of MB after
        # 200 admits). This maps each live generation's module name to the
        # module object and the set of component names it defined, so a
        # generation whose components are all disposed can have its
        # `sys.modules` entry reclaimed — and reclaimed only if the entry is
        # still the very object this driver put there (#1046).
        self._gen_modules: dict[str, _Generation] = {}
        self.emitted: tuple = ("", "")  # (filename, source) of the last emit
        self.emitted_code: types.CodeType | None = None  # and its code object
        # crash-recovery WAL (roadmap item 47): --wal implies recording, since
        # the accumulator it persists is what recording captures.
        self.wal_path = wal_path
        self.require_settled_wal = bool(require_settled_wal)
        self.allow_unsynced_wal = bool(allow_unsynced_wal)
        if self.require_settled_wal and wal_path and os.path.exists(wal_path):
            from .wal import read_wal, unresolved_crossings
            unresolved = unresolved_crossings(read_wal(wal_path)["records"])
            if unresolved:
                raise UnsettledWalError(
                    "WAL contains unresolved crossings: " + json.dumps(unresolved)
                )
        self.recorder = self._make_recorder() if (record or wal_path) else None
        # issue #2757: signed action receipts. The recorder observes every record
        # the WAL makes durable, so a receipt can only describe a crossing the
        # log also holds. Engaged BEFORE the WAL is opened (`open_wal`), so the
        # log's header, which names the bundle digest, is observed too.
        self._receipts = receipts
        self._receipt_recorder = None
        self.receipts_error: str | None = None
        if receipts is not None and self.recorder is not None and wal_path:
            from .action_receipt_writer import ReceiptRecorder  # noqa: PLC0415
            self._receipt_recorder = ReceiptRecorder(
                worker=receipts["worker"], task=receipts["session"])
            self.recorder.engage_receipts(self._receipt_recorder.observe)

        # -- causal trace (docs/why-runtime.md) ----------------------------
        # `trace_path`/`withdraw` turn on the causal-trace recorder: every
        # settled lifecycle transition is written with the cause chain behind
        # it, so `revl why <c> --trace run.jsonl` can explain the run post
        # hoc, and the withdrawal oracle can diff prediction vs actuality.
        self.trace_path = trace_path
        self.withdraw = withdraw
        self.tracing = trace_path is not None or withdraw is not None
        # issue #2730 slice 1: the attested-run header (composition hash, key id,
        # ruleset digest), recorded on the FIRST trace event only. Empty for a
        # run with no attestation, so no event carries the key at all.
        self._run_header = dict(run_header or {})
        self._events: list[dict] = []
        self._seq = 0
        # while non-None, `_on_fiber` records the transitions it observes into
        # this list (name, from_state, to_state), in the order they settle
        self._observing: dict | None = None
        self._settled: list[tuple] = []

        # item 477 follow-up 1 (#622): the OWNED production silence observer for
        # the live generation. Created and armed at the end of `_load`, stopped
        # (task cancelled and awaited) by `_dispose_all`, so it never outlives
        # the generation it watches. `None` until a generation is loaded, and it
        # arms NO background task for a composition with no observable ceiling,
        # so an ordinary run is byte-identical.
        self._monitor: _LivenessMonitor | None = None

        # item 443: arm the operator E-Stop latch this run watches, so
        # `revl estop --latch FILE` from another terminal halts it immediately —
        # no unwind, an honest in-flight inventory instead
        # (docs/design/443-estop.md). Unarmed by default, and a run with no
        # latch never stats anything, so nothing changes for an existing run.
        self.runtime.arm_estop_latch(estop_latch)

        self.runtime.set_trace(self._on_host)
        self.root.on("internal/status", self._on_fiber)
        self._baseline_hooks = self._hooks()
        self._baseline_disposables = self.root.fiber._disposables.length
        # issue #3445: a host body of an extern can replace a process signal
        # handler with `signal.signal` — process-wide state that outlives the
        # component's `undo`. Snapshot the handlers at boot so teardown can
        # both report a leftover and restore the previous handler.
        self._snapshot_signals()
        self._signals_snapshotted_in_loop = False
        # item 515 S2: an ambient model host is a consumer of the provisions of
        # the managed roles it routes to. It is opened BEFORE it is provided,
        # so the member is loaded on the scheduled device before any component
        # can call it, and a refused load refuses the boot with nothing
        # provided. It is closed in `_dispose_all`, after the withdrawal below.
        # Hosts that route to no managed role load nothing and add no check.
        self._model_hosts = {key: service for key, service
                             in self._ambient_services.items()
                             if hasattr(service, "_revl_open")}
        if self._model_hosts:
            from .providers import has_provisions, open_hosts  # noqa: PLC0415
            if has_provisions(self._model_hosts):
                open_hosts(self._model_hosts)
            else:
                self._model_hosts = {}
        for key, service in self._ambient_services.items():
            # `Reflect.provide` returns the effect, whose invocation returns the
            # disposer.  Drive that first synchronous leg now so requirements
            # see the host provision before the first component loads.
            self._ambient_disposers.append(self.root.reflect.provide(key, service))
        self._compensation_residue: list[dict] = []
        # issue #3436: component fibers that settled FAILED during this run
        # (at boot or at teardown), in transition order, so the run's exit
        # code can say the composition failed and name them.
        self._failed_fibers: list[str] = []

    # -- backwards replay (docs/replay.md) ---------------------------------

    def _make_recorder(self):
        from .mcp.session import replay_module  # noqa: PLC0415 — lazy, no cordis

        return replay_module().Recorder(self.ir)

    def _export_receipts(self, *, failed: bool) -> None:
        """Sign the run's receipts and write the chain (issue #2757).

        The verdict is the log's own when it records one (`commit-approved` or
        an `aborted` marker). Otherwise it is `aborted` when the run died, when
        teardown failed or when it left residue, and `committed` only when the
        run ended in a teardown that completed with none of those and no abort
        recorded. A log that records BOTH markers is refused by the recorder.
        A refusal (a gap in the chain, an unreadable key) is held in
        `receipts_error` for `run_command` to turn into a non-zero exit, never
        swallowed: a run that asked for receipts and cannot give a complete
        chain has not delivered what it was asked for.

        The chain is written to a temporary file and moved into place, so a
        reader never sees a half-written chain."""
        recorder = self._receipt_recorder
        if recorder is None or self.receipts_error is not None:
            return
        verdict = recorder.session_verdict() or ("aborted" if failed else "committed")
        out = self._receipts["out"]
        temporary = out + ".partial"
        try:
            chain = recorder.export(self._receipts["key"],
                                    session=self._receipts["session"],
                                    session_verdict=verdict)
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(chain, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(temporary, out)
        except (RevlError, ValueError, OSError) as error:
            self.receipts_error = str(error)
            self._log("receipts", "NOT written", self.receipts_error)
            try:
                os.unlink(temporary)
            except OSError:
                pass
            return
        self._log("receipts", "written",
                  f"{chain['count']} receipt(s), {verdict} -> {out}")
        if recorder.unsettled:
            self._log("receipts", "unsettled",
                      f"{recorder.unsettled} deferred emission(s) never "
                      "settled: no receipt, they did not cross or no record "
                      "says they did")

    def _commit_wal(self) -> None:
        """Activation finished cleanly — stamp the WAL's `activation-complete`
        marker (its presence is what a restart reads as roll-forward)."""
        if self.recorder is not None and self.wal_path is not None:
            self.recorder.commit_wal([c["name"] for c in _components(self.ir)])
            self._log("wal", "activation-complete",
                      f"{self.wal_path} — recoverable (docs/crash-recovery.md)")

    # -- trace -------------------------------------------------------------

    def _log(self, channel: str, subject: str, detail: str = "") -> None:
        print(f"  {channel:<7}| {subject:<18}| {detail}".rstrip(), flush=True)

    def _on_host(self, event: str) -> None:
        head, _, rest = event.partition(" ")
        self._log("host", head, rest)

    def _log_failure(self, name: str, err) -> None:
        """Issue #3473: the moment a fiber settles FAILED, its cause goes to
        stderr on one line naming the component - the exception type and
        message for a host body that raised, the refusal text and code for a
        RevlError (a failed requirement). The full traceback is printed behind
        the causal-trace flag (`--trace`/`--withdraw`) only. `_error` is
        cordis's own attribute; a FAILED settle that carries none says so
        rather than inventing a cause."""
        if err is None:
            detail = "FAILED with no error recorded on the fiber"
        elif isinstance(err, RevlError):
            code = diagnostics.classify(err).get("code")
            detail = f"FAILED: {err.message}"
            if code:
                detail = f"{detail} ({code})"
        else:
            detail = f"FAILED: {type(err).__name__}: {err}"
        print(f"  cause  | {name:<18}| {detail}".rstrip(), file=sys.stderr,
              flush=True)
        if self.tracing and err is not None and not isinstance(err, RevlError):
            tb = "".join(traceback.format_exception(
                type(err), err, err.__traceback__)).rstrip()
            for line in tb.splitlines():
                print(f"         | {'':<18}| {line}", file=sys.stderr, flush=True)

    def _on_fiber(self, _this, fiber, old) -> None:
        new = self.FiberState(fiber.state).name
        self._log("fiber", fiber.name, f"{self.FiberState(old).name} -> {new}")
        # issue #3436: remember every FAILED settle so the run's exit code can
        # fail the composition, not only the log line.
        if new == "FAILED" and fiber.name not in self._failed_fibers:
            self._failed_fibers.append(fiber.name)
        if new == "FAILED":
            # issue #3473: a FAILED settle prints its cause on stderr, so a
            # red run names why (a host body's exception, a failed
            # requirement's refusal) instead of forcing a bisect. The full
            # traceback rides the causal trace behind --trace.
            err = getattr(fiber, "_error", None)
            print(f"error: component `{fiber.name}` FAILED: {_failure_cause(err)}",
                  file=sys.stderr, flush=True)
            if self.tracing:
                record = self._stamp_header(why_runtime.make_event(
                    self._seq, self.generation, "fiber-failed", fiber.name,
                    f"{self.FiberState(old).name} -> FAILED",
                    why_runtime.cause_trigger(_failure_cause(err)),
                    ts=time.monotonic()))
                if err is not None:
                    record["traceback"] = "".join(traceback.format_exception(err))
                self._events.append(record)
                self._seq += 1
        if new == "FAILED":
            self._log_failure(fiber.name, getattr(fiber, "_error", None))
        # observation window (open during a `--withdraw`): capture each fiber
        # the moment it comes to rest in a down state. `from` is the fiber's
        # state at the START of the window, so a UNLOADING waypoint collapses
        # into the single ACTIVE -> DISPOSED/PENDING move the trace records.
        if self._observing is not None and new in _SETTLED_DOWN:
            frm = self._observing.get(fiber.name, self.FiberState(old).name)
            # capture the fiber's error only for a FAILED settle — it is what
            # the failure-code classification (v2) reads. `_error` is cordis's
            # own attribute (fiber.py); a non-FAILED settle carries none.
            err = getattr(fiber, "_error", None) if new == "FAILED" else None
            self._settled.append((fiber.name, frm, new, err))
        # feed the production silence observer (#622): a transition is a sign of
        # life (or the answer/teardown that ends the watch). Kept AFTER the
        # observation-window capture above so it never perturbs the withdrawal
        # oracle's view.
        if self._monitor is not None:
            self._monitor.note_transition(fiber.name, new)

    # -- causal trace ------------------------------------------------------

    def _stamp_header(self, record: dict) -> dict:
        """Issue #2730 slice 1: the attested-run header rides the FIRST recorded
        event only, so a reader finds it once and a later event cannot claim a
        different admission. No header configured -> the record is unchanged
        (no key), which is the unattested run."""
        if self._seq == 0 and getattr(self, "_run_header", None):
            record["run"] = dict(self._run_header)
        return record

    def _record(self, event: str, component: str, transition: str,
                cause: dict) -> None:
        # ts (v2): a monotonic reading, meaningful for durations within the run.
        self._events.append(self._stamp_header(why_runtime.make_event(
            self._seq, self.generation, event, component, transition, cause,
            ts=time.monotonic())))
        self._seq += 1

    def _record_residue(self, checks: list[str]) -> None:
        """Issue #2730 slice 2: teardown ended with something not undone. One
        event per teardown, naming the failed residue checks (never their
        detail text, which can render store contents)."""
        self._events.append(self._stamp_header(why_runtime.make_residue_event(
            self._seq, self.generation, checks,
            why_runtime.cause_trigger("teardown left residue"),
            ts=time.monotonic())))
        self._seq += 1

    def _record_emit(self, component: str, capability: str, key: str,
                     cause: dict, *, llm: dict | None = None,
                     activation_id: str | None = None) -> None:
        """Record one ``emit`` event (v2): an emission crossed an irreversible
        boundary at runtime (the ``emissionsCrossed`` site in a step-back).

        `llm`/`activation_id` (item 121, both additive and omit-by-default) are
        supplied ONLY for a model-completion crossing, from
        :meth:`_model_crossing_payload`. A non-model crossing passes neither, so
        its record is byte-identical to a pre-121 v2 emit — the same additive
        discipline `make_emit_event` already documents."""
        self._events.append(self._stamp_header(why_runtime.make_emit_event(
            self._seq, self.generation, component, capability, key, cause,
            ts=time.monotonic(), llm=llm, activation_id=activation_id)))
        self._seq += 1

    def _model_crossing_payload(self, *, args=None, arg_origins=None,
                                taint_engaged: bool = False,
                                verified_by=None, crossing=None,
                                contract=None) -> dict | None:
        """Item 121: assemble the `llm` payload for a model-completion crossing,
        or ``None`` when this crossing is not one.

        The completion fires at exactly one runtime seam — ``validate_retry``
        (`backends/python/runtime.py`) — which stashes an observation
        ``(latencySeconds, attempts, attemptCeiling, rawReturn)`` BOUND TO THE
        CROSSING it was measured at. This reads (and consumes) the entry for
        ``crossing`` — ``(component, stepIndex)``, the identity of the
        ``emissionsCrossed`` entry being recorded — via
        ``revl_take_model_call()``: an observation bound to THIS crossing IS the
        model-hop discriminator, so a NON-model crossing gets ``None`` and its
        record stays byte-identical.

        Item 242: the key is what makes that discriminator correct. Before it,
        the seam wrote one fiber-wide register and this consumed it for whichever
        crossing it was asked about first — and the walk that asks
        (``replay.Timeline.step_back``) reports crossings NEWEST FIRST, so a run
        that crossed a model completion and then a filesystem write attributed
        the model, token, cost and latency numbers to the write. (It could not
        forge a `produced` edge — the back-patch requires the target to carry an
        `llm` payload, so a misplaced payload degrades to no edge — but the hop
        itself named the wrong crossing.) Omitting ``crossing`` keeps the
        pre-242 unkeyed take, for a caller that holds no crossing identity.

        From the observation this threads the revl-OWNED numbers (the latency
        bracket, the attempt count against the item-257 static ``N + 1`` ceiling)
        straight through; the HOST-reported model/tokens/cost are a best-effort
        passthrough off the return (:func:`_host_usage`). The salted, suppressible
        `promptDigest` is computed over the crossing's revl-typed `args`, never
        the host string. Digest and host usage both honest-degrade to absent; the
        assembly and every provenance tag live in `revl_model_hop`.

        `producedSeq` is deliberately NOT set here. The hop names the DOWNSTREAM
        emission it produced, and that emission has not been recorded yet at this
        point — its trace seq does not exist. The edge is back-patched by
        :meth:`_link_produced` once the emission it names crosses (item 121
        Slice 2); a hop nothing derives from keeps the field absent.

        `contract` (issue #2694) carries the crossing's `schemaDigest`,
        `grammarDigest` and `residence`, resolved from the driver's IR by
        :meth:`_crossing_contract`. It is a plain dict because a crossing may
        have any subset of them: an unvalidated crossing has no schema or
        grammar, and a crossing with no declared `model.<role>` token has no
        residence. An absent key stays absent in the payload, never empty."""
        take = getattr(self.runtime, "revl_take_model_call", None)
        if take is None:
            obs = None
        else:
            obs = take() if crossing is None else take(crossing)
        if obs is None:
            return None
        latency, attempts, ceiling, raw = obs
        model, tokens_in, tokens_out, cost = _host_usage(raw)
        digest = None
        if args is not None:
            digest = self.runtime.revl_prompt_digest(
                args, arg_origins, taint_engaged)
        contract = contract or {}
        return self.runtime.revl_model_hop(
            model=model, tokens_in=tokens_in, tokens_out=tokens_out, cost=cost,
            latency_seconds=latency, attempts=attempts, attempt_ceiling=ceiling,
            verified_by=verified_by or [], prompt_digest=digest,
            schema_digest=contract.get("schemaDigest"),
            grammar_digest=contract.get("grammarDigest"),
            residence=contract.get("residence"))

    def _crossing_contract(self, component: str, service: str | None,
                           method: str | None) -> dict:
        """Issue #2694: the contract and placement facts the compiled IR
        already carries for one crossing.

        Returns a dict holding any of ``schemaDigest``, ``grammarDigest`` and
        ``residence``; every one is a function of the IR, never of the host
        return, which is why the record tags all three `revl-controlled`.

        * A service crossing is ``ir.services[service].methods[method]``; a
          direct host-extern crossing (no receiver, so ``service`` is None) is
          the ``ir.externs`` entry named ``method``.
        * `schemaDigest` is :func:`decode_grammar.schema_digest` over the
          operation's ``response_schema``. Item 257 binds the schema into the
          IR; the digest is derived from that value, not from a second
          derivation of the surface type.
        * `grammarDigest` is the ``digest`` item 513 pinned beside the grammar
          text, copied verbatim.
        * `residence` is read off the ``manifest.model_reach`` row whose
          ``crossing`` (a `model.<role>` capability token) names the role this
          operation's ``capabilities`` carry, for the component recording the
          crossing. No role, no row, or no manifest leaves it absent.

        Anything unreadable (no IR, an unknown operation, an older document
        without one of the keys) yields no field rather than a guess, so a
        reader can tell "not recorded" from "recorded as empty"."""
        ir = getattr(self, "ir", None)
        if not isinstance(ir, dict):
            return {}
        spec = None
        if service:
            methods = (ir.get("services") or {}).get(service)
            spec = (methods or {}).get("methods", {}).get(method)
        else:
            spec = next((entry for entry in ir.get("externs") or []
                         if entry.get("name") == method), None)
        if not isinstance(spec, dict):
            return {}
        contract: dict = {}
        schema = spec.get("response_schema")
        if isinstance(schema, dict):
            from .decode_grammar import schema_digest  # noqa: PLC0415
            contract["schemaDigest"] = schema_digest(schema)
        grammar = spec.get("response_grammar")
        if isinstance(grammar, dict) and grammar.get("digest"):
            contract["grammarDigest"] = grammar["digest"]
        residence = self._crossing_residence(ir, component, spec)
        if residence is not None:
            contract["residence"] = residence
        return contract

    @staticmethod
    def _crossing_residence(ir: dict, component: str,
                            spec: dict) -> str | None:
        """The declared residence of the model role this operation names, or
        None when it names none (issue #2694).

        A crossing placed on a role carries a ``model.<role>`` capability
        token; `_check_model_attenuation` records that placement as a
        ``manifest.model_reach`` row for the component, with the role's
        declared residence on it. The token is the join key: an operation with
        no ``model.`` token, or a component with no matching row, has no
        declared placement to report."""
        capabilities = spec.get("capabilities") or []
        rows = (ir.get("manifest") or {}).get("model_reach") or []
        for capability in capabilities:
            if not isinstance(capability, str) \
                    or not capability.startswith("model."):
                continue
            role = capability.split(".", 1)[1]
            matching = [row for row in rows
                        if row.get("component") == component
                        and row.get("role") == role
                        and isinstance(row.get("residence"), str)]
            # a crossing row names the token exactly; prefer it over a
            # component-level attenuation row for the same role
            exact = [row for row in matching
                     if row.get("crossing") == capability]
            chosen = (exact or matching)
            if chosen:
                return chosen[-1]["residence"]
        return None

    @staticmethod
    def _link_produced(crossing: dict, hop_event: dict | None,
                       activation_id: str | None) -> bool:
        """Back-patch one `produced` edge (item 121 Slice 2): the model hop at
        `hop_event` produced the emission recorded as `crossing`.

        The recorder stamped the crossing's step with `producedBy` — the STEP
        INDEX of the validated completion whose binding the emitter proved this
        crossing's arguments read (`replay.Timeline.record_emission`). The driver
        owns the other half of the bridge: it maps step index -> trace seq as it
        records the crossings, so the hop can be named by the seq the reader and
        the OTel exporter both key on (`otel.py`'s `model-produced` SpanLink).

        The edge is drawn ONLY when the completion resolves to a hop recorded in
        THIS activation: `hop_event` is None whenever the `producedBy` names a
        step outside the activation being recorded, and the activation ids must
        match. Anything else OMITS the edge rather than guessing it (§4 attack
        3). Returns whether an edge was drawn."""
        if hop_event is None or hop_event.get("activationId") != activation_id:
            return False
        llm = hop_event.get("llm")
        if not isinstance(llm, dict):
            return False
        llm.setdefault("producedSeq", []).append(crossing["seq"])
        return True

    def _crossing_taint(self, component) -> tuple:
        """Item 444: the compile-side taint facts a crossing in `component`
        hands to the item-121 digest gate — ``(arg_origins, taint_engaged)``.

        This IS the compile-to-runtime taint-origin channel. The checker's
        per-crossing origins (`comp["taint"]["reaches"]`, item 249/256) and the
        composition's `Secret[T]` / bound-secret declarations both already ride
        the IR document this driver holds, so :class:`taint.OriginIndex` reads
        them back with no new IR key and no golden churn; see its docstring for
        why the `taint_engaged` certificate is whole-program rather than
        per-crossing.

        FAIL-CLOSED on every path this does not prove: no IR, an IR shape the
        index cannot read, or any declared confidentiality surface all yield
        ``(None, False)``, which `revl_prompt_digest` suppresses. The index is
        rebuilt whenever `self.ir` is replaced (a `--watch` generation), keyed
        on the document's identity."""
        ir = getattr(self, "ir", None)
        cached = getattr(self, "_origin_index", None)
        if cached is None or cached[0] is not ir:
            cached = (ir, taint.OriginIndex(ir))
            self._origin_index = cached
        index = cached[1]
        return index.origins_for(component), index.engaged

    @staticmethod
    def _failure_code(err) -> str | None:
        """The diagnostic code for a FAILED settle's error, or ``None`` when it
        carries no classifiable :class:`RevlError` (a bare crash) — in which
        case the code is *omitted*, never fabricated, and the consumer buckets
        the failure as unclassified. Uses ``diagnostics.classify`` read-only."""
        if not isinstance(err, RevlError):
            return None
        return diagnostics.classify(err).get("code")

    @classmethod
    def _withdraw_cause(cls, name: str, component: str, to: str, err,
                        cascade_causes: dict, root_cause: dict | None = None) -> dict:
        """The cause a settled withdrawal carries (v2-aware, pure).

        The withdrawn `component` roots at the operator `trigger` by default;
        every dependent keeps its `provider-withdrawn` edge (read from the static
        prediction, so the oracle can never disagree with it). When the settle
        is into ``FAILED`` and its error classifies, the diagnostic `code` is
        attached to that cause *without changing its kind* — the causal edge is
        unchanged, the code is extra detail on how it went down. A FAILED with
        no classifiable error omits `code` (never fabricated).

        `root_cause` (item 477) overrides the ROOT the target itself carries —
        a `cause_liveness_expired` for a silence-driven expiry — so a hung
        provider's withdrawal roots at the expiry, not at the operator trigger.
        The dependents' edges are untouched: they cascade through the ordinary
        `provider-withdrawn` edge whatever unseated their provider."""
        code = cls._failure_code(err) if to == "FAILED" else None
        if name == component:
            if root_cause is not None:
                return root_cause
            return why_runtime.cause_trigger(
                f"withdrawn by operator (revl run --withdraw {component})",
                code=code)
        base = cascade_causes.get(name)
        if base is not None:
            cause = dict(base)  # keep the provider-withdrawn edge intact
            if code is not None:
                cause["code"] = code
            return cause
        return why_runtime.cause_provider_withdrawn(component, "?", code=code)

    def _hooks(self) -> dict:
        return {name: len(cbs) for name, cbs in self.root.events._hooks.items() if cbs}

    async def _flush(self) -> None:
        """Let the work the last step started settle: up to `_FLUSH_TURNS`
        turns of the loop, as many as a fiber's activation or disposal chain
        takes to quiesce (each hop is an `ensure_future`, one turn).

        Issue #3379: the turns stop as soon as nothing is left that one more
        turn could move, so a call that started nothing pays one turn, not
        twenty. The loop keeps turning, up to the same bound, while a callback
        is ready (a task with a step to take), a job it handed to an executor
        (`asyncio.to_thread`) is in flight, or a timer is due within
        `_FLUSH_TIMER_HORIZON`.

        Three kinds of work the twenty turns caught only when it happened to
        arrive in time are no longer waited for once nothing else is pending:
        I/O that completes then; a timer due later than the horizon (on a
        loaded machine the twenty turns took long enough to let some fire);
        and work a thread hands back without `loop.run_in_executor`
        (`executor.submit` with `asyncio.wrap_future`, `call_soon_threadsafe`
        or `run_coroutine_threadsafe` from a plain thread, or a
        `run_in_executor` bound before `_track_executor_work` wrapped it).
        Nothing this flush settles hands work back those ways today: the one
        thread hand-back in src, the process runner's control reader, runs on
        that runner's own loop, which does not use this flush."""
        loop = asyncio.get_running_loop()
        _track_executor_work(loop)
        for _ in range(_FLUSH_TURNS):
            await asyncio.sleep(0)
            if not _loop_has_runnable(loop):
                return

    # -- emit + load -------------------------------------------------------

    @property
    def _gen_prefix(self) -> str:
        """This driver's own slice of the process-global generation namespace
        (#1046), allocated on first use and stable for the driver's life.

        Every module name the driver registers is `{_gen_prefix}{generation}`.
        No other driver ever mints a name with this prefix, so one driver's
        entries cannot overwrite another's and its eviction sweep cannot reach
        another's — which is the whole property `revl_run_gen{N}` lacked.

        Allocated here rather than in `__init__` so it holds for EVERY `_Driver`
        object, including the `__new__`-built partial drivers the unit tests use
        to exercise `_emit_module` without a runtime. A driver that never emits
        never takes an ordinal. The `revl_run_gen` prefix is preserved: it is
        what a sweep over the generation namespace matches on."""
        prefix = self.__dict__.get("_gen_prefix_value")
        if prefix is None:
            prefix = f"revl_run_gen_d{next(_DRIVER_SEQ)}_"
            self.__dict__["_gen_prefix_value"] = prefix
        return prefix

    def _evict_dead_modules(self) -> None:
        """Reclaim `sys.modules` entries for emitted generations whose
        components are all gone (item 541 / #541).

        A generation's module is registered in `sys.modules` only so
        `dataclasses` can resolve an emitted record type's fields at
        class-creation time (see `_emit_module`). Once every component that
        module defined has been disposed — no live fiber, no router provision —
        nothing that outlives the generation reads the entry, yet leaving it in
        place keeps the entire emitted module reachable for the process
        lifetime. Sweeping here bounds `sys.modules` growth: a superseded
        generation (a swap/reload predecessor, or an admitted turn dropped on
        abort/commit) is freed the moment its successor is emitted or its
        composition is torn down.

        This is a pure memory reclaim and cannot change behaviour: the emitted
        classes and their instances bound their references at exec time and
        never re-resolve through `sys.modules`, and each generation's module is
        self-contained (one never imports another), so evicting one leaves
        every other live generation intact."""
        live = set(self.fibers) | set(self._route_disposers)
        for name, gen in list(self._gen_modules.items()):
            if gen.components & live:
                continue
            del self._gen_modules[name]
            # #1046: pop the key only while it still holds THIS driver's own
            # module object. `_gen_prefix` already makes the name unmistakably
            # this driver's, so in a well-behaved process the check always
            # holds — but object identity, not the name, is the property the
            # sweep depends on, and checking it here is what makes the sweep
            # unable to reclaim something it does not own no matter what else
            # in the process writes to `sys.modules`.
            if sys.modules.get(name) is gen.module:
                del sys.modules[name]

    def _emit_module(self, ir: dict, source: str | None = None,
                     code: types.CodeType | None = None) -> types.ModuleType:
        # `code`, when given, is `source` already compiled for an earlier
        # generation (issue #3383: a session swapping back onto a document it
        # has run). It is renamed to THIS generation's file name before it
        # runs, so a traceback and the replay recorder quote `<revl-run genN>`
        # with the new N, and it is executed into a fresh module like any
        # other. Only the code object is reused, never a module or namespace.
        # `source` is the emitter's output for `ir` when the caller has already
        # rendered it. A session swap renders the successor BEFORE it tears the
        # running generation down, so an emitter refusal leaves that generation
        # untouched (issue #1446), and hands the same text in here rather than
        # emitting twice. Everything below still runs at the generation boundary.
        #
        # item 541: a generation supersedes the ones already disposed (a
        # swap/reload runs `_dispose_all` before re-emitting; an aborted/
        # committed turn disposed its fibers). Reclaim their modules now, before
        # the successor claims its own `sys.modules` slot, so the table does not
        # grow one dead entry per generation.
        self._evict_dead_modules()
        self.generation += 1
        # item 416d: reset the per-run trace state at the ONE place a generation
        # begins. `revl_reset_run_trace_state`'s contract has always read
        # "called at run start"; until now only tests called it, so the item-121
        # digest nonce and the fiber-local model-hop registers survived for the
        # process lifetime. Under `--watch` that is a real leak across
        # generations: a completion observed in gen N and never consumed by a
        # crossing is still stashed when gen N+1 boots, and the first emit
        # crossing of the NEW program consumes it and is recorded as a model
        # hop it never made. Resetting per generation also gives each generation
        # its own digest salt, so two runs of two different programs cannot be
        # correlated by digest equality. Guarded: a custom runtime module need
        # not carry the seam.
        reset = getattr(self.runtime, "revl_reset_run_trace_state", None)
        if reset is not None:
            reset()
        if source is None:
            source = self.emit.emit(ir)
        module = types.ModuleType(f"{self._gen_prefix}{self.generation}")
        filename = f"<revl-run gen{self.generation}>"
        # kept so a replay recorder can quote the emitted line a step came
        # from — exec'd modules are invisible to linecache
        self.emitted = (filename, source)
        # item 396 option B: at plug of a ref-carrying IR, prepare the host-import
        # boundary BEFORE the module executes any extern — append the import
        # root(s) to sys.path (append-only, so a project file cannot shadow a
        # trusted runtime module), hash-check each ref's file against the IR pin
        # (refuse a swap/shadow), and evict stale sys.modules entries so a replug
        # runs the NEW code. No-op (and no sys.path touch) when the IR has no ref.
        _hostref.plug_refs(ir, self.root_dirs)
        # register before exec: emitted record types are @dataclass, and
        # dataclasses resolves fields via sys.modules[cls.__module__]
        sys.modules[module.__name__] = module
        # item 541: track the module against the components it defines, so
        # `_evict_dead_modules` can drop its `sys.modules` entry once they are
        # all disposed.
        self._gen_modules[module.__name__] = _Generation(
            module, frozenset(c["name"] for c in _components(ir)))
        if code is None:
            code = compile(source, filename, "exec")
        else:
            code = renamed_code(code, filename)
        # the code object this generation runs, so a session can keep it for
        # a later swap onto the same document (issue #3383)
        self.emitted_code = code
        exec(code, module.__dict__)
        # item 379 / option (b) of docs/design/378-sync-extern-service-reach.md:
        # install the resolved config for each document-global config extern into
        # the module's `_REVL_EXTERN_CONFIG` map, so a host body reads typed
        # `_revl_config` at the sanctioned plug seam — resolved ONCE here, not per
        # call. A composition with no config extern leaves the map (which the
        # emitter only defines when one exists) untouched.
        extern_config = _resolve_extern_config(ir, self.config)
        if extern_config and hasattr(module, "_REVL_EXTERN_CONFIG"):
            module._REVL_EXTERN_CONFIG.update(extern_config)
        # item 256 Slice 1: resolve each bound secret's value at plug and install
        # it into the module's `_REVL_SECRETS` map, so a bound extern body reads
        # the key as its first local at the sanctioned seam - installed here,
        # never logged. The map is what the emitted body reads on EVERY call, so
        # a value replaced later (see `set_secret`) is the value the next call
        # sees. A composition with no bound secret leaves the map (which the
        # emitter only defines when one exists) untouched. Sourced from
        # `self.secrets` (the caller-supplied store) or the environment;
        # fail-loud when a declared secret has no value, unless the caller opted
        # into `secrets_may_be_absent` (issue #1936, part 2), in which case the
        # miss is reported by the body's own `_revl_secret` at the call instead.
        secrets = _resolve_secrets(
            ir, getattr(self, "secrets", None),
            allow_absent=getattr(self, "secrets_may_be_absent", False))
        if secrets and hasattr(module, "_REVL_SECRETS"):
            module._REVL_SECRETS.update(secrets)
        # remember the live module so `set_secret` can reach its map after plug.
        self._secret_module = (
            module if hasattr(module, "_REVL_SECRETS") else None)
        if self.recorder is not None:
            # between emit and plugin: recording replaces each component's
            # `apply`, and the fiber's context chain is fixed at plugin time
            self.recorder.register_source(filename, source)
            self.recorder.activation_origin()
            self.recorder.timelines.clear()
            self.recorder.instrument(module, ir)
            if self.wal_path is not None:
                # open the WAL before activation, so each effect is written
                # ahead of it mattering (docs/crash-recovery.md)
                self.recorder.open_wal(self.wal_path, self.generation,
                                       allow_unsynced=self.allow_unsynced_wal)
        return module

    def set_secret(self, name: str, value: str) -> dict:
        """Install, or ROTATE, one bound secret's value on the LIVE composition
        (issue #1936, part 2). Returns the name-only record that was appended to
        `self.secret_events`.

        The emitted body reads the key from the module's `_REVL_SECRETS` map as
        its first local on EVERY call, so a value installed here is the value the
        next call sees - that is what makes rotation work without a re-plug. The
        plug-time install in `_emit_module` is the same map written earlier; this
        is the sanctioned seam for writing it later, which a composition can only
        reach when it opted into `secrets_may_be_absent` (its plug then succeeds
        with the name unset) or when it is rotating an already-installed key.

        Strict on the NAME, never on the value: a name the running composition
        does not declare is REFUSED, so this seam cannot introduce a binding that
        no `secret ... for ...` declared and no audit surface names, and a typo
        cannot become a silently-installed key. The value must be a non-empty
        string and is never echoed - not in the refusal, not in the record, not
        anywhere (item 256, §5a: an audit surface may name a secret, never its
        value)."""
        declared = {row["name"]: row.get("capability")
                    for row in _secret_rows(getattr(self, "ir", None) or {})}
        if name not in declared:
            known = ", ".join(sorted(declared)) or "none"
            raise ValueError(
                f"`{name}` is not a bound secret of the running composition, so "
                f"it has no binding to install a value into (declared: {known}). "
                f"A value is installed only through a `secret NAME for CAP` "
                f"binding (item 256).")
        if not isinstance(value, str) or not value:
            raise ValueError(
                f"capability-bound secret `{name}` needs a non-empty string "
                f"value; nothing was installed. A secret has no default, and the "
                f"value is never echoed here (item 256).")
        if self.secrets is None:
            self.secrets = {}
        module = getattr(self, "_secret_module", None)
        live = getattr(module, "_REVL_SECRETS", None) if module is not None else None
        # "rotate" means a value was already in force for this name - either one
        # this seam installed earlier, or one the plug resolved (which the module
        # map holds but the caller-supplied store need not).
        rotating = bool(live is not None and name in live) or name in self.secrets
        self.secrets[name] = value
        if live is not None:
            live[name] = value
        record = {
            "name": name,
            "capability": declared[name],
            "action": "rotate" if rotating else "install",
            "generation": getattr(self, "generation", 0),
        }
        events = getattr(self, "secret_events", None)
        if events is None:
            events = self.secret_events = []
        events.append(record)
        return record

    async def _load(self, ir: dict, module: types.ModuleType) -> None:
        # issue #3379: count the loop's executor jobs from the first load, so
        # `_flush` sees a thread job started by an activation
        _track_executor_work(asyncio.get_running_loop())
        # issue #3445: re-take the signal-handler baseline inside the loop,
        # before any host body can run, so handlers the runtime's own
        # scaffolding installs there (asyncio.run's SIGINT) are baseline, not
        # residue. Once per driver: a reload must not fold the previous
        # generation's leftover into the baseline.
        if not self._signals_snapshotted_in_loop:
            self._snapshot_signals()
            self._signals_snapshotted_in_loop = True
        by_name = {c["name"]: c for c in _components(ir)}
        load_causes = why_runtime.load_causes(ir) if self.tracing else {}
        # Ambient host provisions are installed above (in `__init__`); their
        # effects join the root fiber's unload snapshot through the normal
        # disposal registration, so no per-load driving is needed here.
        # arm the production silence observer BEFORE driving activation (#622),
        # so its background poll can interleave with each `_drive_activation`
        # await and time a provider that never reaches ACTIVE.
        self._arm_liveness_monitor()
        for name in _load_order(ir):
            comp = by_name[name]
            requires = ", ".join(comp.get("requires") or {}) or "-"
            provides = ", ".join(comp.get("provides") or {}) or "-"
            self._log("load", name, f"requires {requires} · provides {provides}")
            if comp.get("routes"):
                # a router (item 162 multi-realm bind) is realized by the driver,
                # not plugged as a fiber: its routed require has no single-realm
                # provider (the workers live in the named realms), so an emitted
                # body would sit PENDING forever. Install the `_Router` provision
                # instead — it provides the key downstream (G2) and fans calls out
                # across the worker realms (docs/distribution-model.md).
                self._install_router(name, comp)
                if self.tracing:
                    self._record(why_runtime.LOAD, name, "PENDING -> ACTIVE",
                                 load_causes.get(name, why_runtime.cause_boot()))
                await self._flush()
                continue
            # realm-aware plug: apply each `isolate <key> in realm(...)` placement
            # before ctx.plugin (runtime.plug), so a worker's provision lands in
            # its named realm — the routes above resolve against exactly those
            # realms. For a component with no placements this is byte-identical to
            # a bare ctx.plugin.
            fiber = self.runtime.plug(
                self.root, getattr(module, name),
                _decode_wire_config(component_config(ir, self.config, name),
                                    module))
            self.fibers[name] = fiber
            await self._flush()
            # roadmap item 372: DRIVE the deferred activation to completion and
            # refuse to count the key loaded unless its provision actually
            # landed — "loaded means loaded". Loud on cancel/failure.
            await self._drive_activation(name, comp, fiber, requires)
            if self.tracing:
                # a component comes up because its providers were already up
                # (load order is providers-first); a component with no
                # resolved injection roots at boot. The cause is read from the
                # linked provider graph, the transition from what actually
                # happened to the fiber.
                self._record(why_runtime.LOAD, name,
                             f"PENDING -> {self.FiberState(fiber.state).name}",
                             load_causes.get(name, why_runtime.cause_boot()))
        await self._flush()
        # item 439 slice T0 (issue #118): a synthesized remote provider's
        # crossing that faulted under `on_failure(withdraw)` raised a
        # `TransportFault`, which unwound the calling fiber into FAILED but did
        # NOT withdraw the provision. Map it now — withdraw the provider named
        # by the fault's row, so its consumers deactivate reactively (R2/R3),
        # exactly as peer death does (docs/design/439-a2a-task-lifecycle.md
        # decision 4). Additive and fail-safe: it acts ONLY on a fault carrying
        # the `_revl_transport_fault` marker and only when the named provider is
        # live, so a run with no such fault is byte-identical.
        await self._withdraw_transport_faulted()

    def _arm_liveness_monitor(self) -> None:
        """Create and start the production silence observer for the generation
        being loaded (#622). Enrolled from the IR (before activation), so a
        provider that never reaches ACTIVE can be timed; a provider that answers
        within its ceiling drops out on its ACTIVE transition. Only a component
        with an OBSERVABLE declared ceiling arms a background poll, so a run with
        no such ceiling is byte-identical (no task, no new output)."""
        self._monitor = _LivenessMonitor(self)
        watched = sorted(self._monitor.watching)
        for row in self._monitor.refused:
            self._log("liveness", row["component"],
                      f"ceiling {row['ceilingMs']}ms NOT watched "
                      f"({row['status']}): {row['reason']}")
        if watched:
            self._log("liveness", "observer",
                      f"watching activation silence for {', '.join(watched)} "
                      f"under their declared ceilings")
        self._monitor.start()

    async def _drive_activation(self, name: str, comp: dict, fiber,
                                requires: str) -> None:
        """Drive one component's deferred activation to completion, LOUDLY
        (roadmap item 372).

        `ctx.plugin()` schedules the apply on the event loop as a `_LazyTask`;
        the fiber can report ACTIVE while its `provide` has not yet run, and a
        closing/offloaded loop can cancel the deferred activation with an empty-
        string `CancelledError` and no diagnostic. This:

        1. drives the `_LazyTask`/activation body to settlement (pumps the
           fiber's `inertia`, then the loop, until the provisions resolve);
        2. converts a cancelled activation — whose bare `CancelledError` renders
           as the empty string — into a typed, named :class:`ActivationError`;
        3. enforces the FIBERS/ROOT invariant: an ACTIVE fiber whose provision
           never landed in ROOT is the false-loaded contradiction, refused here.

        A component whose requirements are genuinely unmet stays PENDING — it
        provides nothing and is reported, not counted loaded, and never raised.
        A mid-body FAILED activation is likewise honest and observable (its keys
        are simply absent from `resolved_keys()`); only the ACTIVE-but-unpublished
        contradiction and a cancellation are raised.
        """
        provided = list((comp.get("provides") or {}).keys())
        try:
            await self._settle(fiber, comp, provided)
        except asyncio.CancelledError as exc:
            # the offloaded/closing loop cancelled the deferred activation.
            # `str(CancelledError)` is empty — name it instead of losing it.
            raise ActivationError(
                name, provided,
                "the event loop closed or the activation was cancelled before "
                "it completed") from exc
        if fiber.state == self.FiberState.PENDING:
            # legitimately not up yet: its injected requirement has no provider.
            # It publishes nothing, so there is no false-loaded key to guard.
            self._log("note", name, f"PENDING — unmet requirement ({requires})")
            return
        # A FAILED activation is an honest, observable loaded-state: its `provide`
        # never ran, so its keys are simply absent from `resolved_keys()` — the
        # fiber is reported FAILED, not as a provider of a key ROOT lacks. That is
        # NOT the false-loaded bug and must not abort the load (the replay
        # mid-body-failure contract). The contradiction item 372 forbids is a
        # fiber that reports ACTIVE while its provision never landed:
        if fiber.state == self.FiberState.ACTIVE:
            isolate = comp.get("isolate") or {}
            missing = [key for key in provided
                       if self._resolve_provision(key, isolate.get(key)) is None]
            if missing:
                raise ActivationError(
                    name, missing,
                    "the fiber is ACTIVE but its provision(s) never landed in "
                    f"ROOT — 'loaded' would be a lie for {', '.join(missing)}")

    async def _settle(self, fiber, comp: dict, provided: list) -> None:
        """Drive a fiber's deferred activation to a settled state.

        Mirrors cordis's own `fiber.await_()` — pump the fiber's `inertia` (its
        `_LazyTask` reload) to `None` — but WITHOUT re-raising the fiber's own
        `_error`: a mid-body activation failure lands the fiber FAILED, an
        honest observable state the replay recorder and `revl run` both surface,
        not a reason to abort the load. A provision published by a *synchronous*
        body is in ROOT once the reload settles; an *asynchronous* body
        publishes from a detached effect task, so pump a bounded number of loop
        turns until the keys resolve. The bound is a safety net, not a timeout —
        a well-behaved body resolves in the first turn (zero for a sync body),
        and one that never resolves falls through to the loud FIBERS/ROOT
        consistency check in the caller. A `CancelledError` (the loop closing
        underneath the deferred task) propagates to be named there."""
        while getattr(fiber, "inertia", None) is not None:
            await fiber.inertia
        if not provided:
            return
        isolate = comp.get("isolate") or {}
        for _ in range(1000):
            if all(self._resolve_provision(key, isolate.get(key)) is not None
                   for key in provided):
                return
            await asyncio.sleep(0)

    def _resolve_provision(self, key: str, realm):
        """Resolve one provided key in `realm` (see :func:`resolve_provision`)."""
        return resolve_provision(self.root, self.runtime, key, realm)

    def provision_placements(self, key: str) -> list[tuple[str, str | None]]:
        """Every `(component, realm)` providing `key` in the live composition
        (see :func:`provision_placements`)."""
        return provision_placements(self.ir or {}, key)

    def resolve_key(self, key: str):
        """The live value a caller outside every realm reaches for `key`
        (see :func:`resolve_key`)."""
        return resolve_key(self.root, self.runtime, self.ir or {}, key)

    def resolved_keys(self) -> set:
        """The keys this composition actually provides — those with a live
        provider (roadmap item 372), resolved in each provider's placement realm.

        The FIBERS/ROOT consistency surface: a key appears here IFF it actually
        resolves to a live provider (in root, or in the realm a worker was
        isolated into), so a fiber that reports ACTIVE — or was left so by a
        cancelled deferred activation — while its provision never landed can
        never be reported as providing that key. `state()`'s `providedKeys`
        derives from this, so "listed loaded but ROOT is None" is unreachable
        through the report."""
        resolved: set = set()
        for comp in _components(self.ir or {}):
            isolate = comp.get("isolate") or {}
            for key in (comp.get("provides") or {}):
                if key in resolved:
                    continue
                if self._resolve_provision(key, isolate.get(key)) is not None:
                    resolved.add(key)
        return resolved

    def _install_router(self, name: str, comp: dict) -> None:
        """Realize a router component's ``routes`` IR: for each routed key, build
        a :class:`_Router` over its worker realms and provide it in the router's
        realm. The provision is a real cordis effect (its disposer withdraws the
        key on teardown), so the router keeps the no-residue guarantee — and,
        being the sole provider of the key in the parent realm, keeps G2."""
        disposers = self._route_disposers.setdefault(name, [])
        for key, route in (comp.get("routes") or {}).items():
            realms = route["realms"]
            strategy = route.get("strategy")

            def _leg(realm, method, _key=key):
                self._log("route", _key, f"-> realm({realm}).{method}")

            router = _Router(self.root, self.runtime, key, realms, strategy,
                             log=_leg)
            self.routers[(name, key)] = router
            # provide the routing proxy under `key` in the router's realm; a
            # consumer requiring `key` resolves exactly this one provider (G2).
            disposer = self.root.reflect.provide(key, router)
            disposers.append(disposer)
            self._log("route", name,
                      f"provides {key} — routing across realms("
                      f"{', '.join(realms)}) strategy({strategy or 'round_robin'})")

    async def _withdraw_ambient(self) -> None:
        """Withdraw the ambient host provisions, then release the model
        provisions behind them.

        They are withdrawn only after every component has released the
        service, preserving the same consumers-before-providers teardown
        discipline as revl-owned provisions.  A `FiberEffect` joins an
        in-flight or completed cleanup, so both paths stay no-ops when
        nothing is outstanding.
        """
        for dispose in reversed(self._ambient_disposers):
            async def _settle(effect=dispose):
                joined = effect._join() if hasattr(effect, "_join") else effect()
                if hasattr(joined, "__await__") or asyncio.iscoroutine(joined):
                    await joined
            try:
                await _settle()
            except BaseException as exc:
                self._log("swap", "ambient", f"withdraw failed: {exc}")
        self._ambient_disposers.clear()
        # item 515 S2: with every consumer component gone and the hosts
        # withdrawn, release the model provisions. The last release of a
        # role unloads its member; `_teardown` then proves it is gone.
        # (`getattr`: a test may build a driver without `__init__`)
        if getattr(self, "_model_hosts", None):
            from .providers import close_hosts  # noqa: PLC0415 - lazy
            for failure in close_hosts(self._model_hosts):
                self._log("swap", "model", f"release failed: {failure}")

    async def _dispose_all(self, ir: dict, keep_ambient: bool = False) -> None:
        # stop the production silence observer FIRST (#622): a generation being
        # torn down or swapped must leave no independent watcher behind, and the
        # observer must not race the disposals below with an expiry of its own.
        if self._monitor is not None:
            monitor, self._monitor = self._monitor, None
            await monitor.stop()
        order = list(reversed(_load_order(ir)))  # consumers before providers
        # item 628: pre-seed the settlement ledger (if a teardown armed one) with
        # every original component as `owned` (enumerated, not yet reached), so a
        # disposal that raises part-way leaves the failed AND the unattempted
        # resources named — `fibers` alone loses the failed one (popped below
        # before its `dispose` is awaited).
        ledger = self._settlement_ledger
        rec_by_name: dict = {}
        if ledger is not None:
            seen = {r["component"] for r in ledger}
            for name in order:
                if name not in seen:
                    ledger.append({"component": name, "kind": "component",
                                   "outcome": "owned"})
            rec_by_name = {r["component"]: r for r in ledger}
        try:
            for name in order:
                rec = rec_by_name.get(name)
                disposers = self._route_disposers.pop(name, None)
                if disposers is not None:
                    # a router: withdraw its routing provision(s) at its own LIFO
                    # position (after the consumers above it, before the workers
                    # below) — the no-residue proof needs the provide-effect gone.
                    if rec is not None:
                        rec["kind"] = "router"
                        rec["outcome"] = "attempted"
                    self._log("swap", name, "withdraw route provisions (LIFO)")
                    for disposer in reversed(disposers):
                        result = disposer()
                        if hasattr(result, "__await__") or asyncio.iscoroutine(result):
                            await result
                    self.routers = {k: v for k, v in self.routers.items()
                                    if k[0] != name}
                    if rec is not None:
                        rec["outcome"] = "returned"
                    await self._flush()
                    continue
                fiber = self.fibers.pop(name, None)
                reattempt = False
                if fiber is None:
                    # item 628 (residual): a prior retained attempt may hold this
                    # original object because its disposer FAILED (it was popped from
                    # `fibers` before the raise). An explicit re-arm re-attempts the
                    # SAME original disposer — take it back here so the resource is
                    # re-targeted, not read as `absent` from a fresh `fibers` scan.
                    fiber = self._retained_disposers.pop(name, None)
                    reattempt = fiber is not None
                if fiber is None:
                    # never live (or already disposed): nothing owned here.
                    if rec is not None:
                        # item 628 (residual): a carried-forward owed resource whose
                        # original object cannot be re-driven stays OWED — release is
                        # never inferred from a resource's absence in `fibers`.
                        prior = rec.get("priorOutcome")
                        rec["outcome"] = (prior
                                          if prior in ("owned", "attempted", "failed")
                                          else "absent")
                    continue
                if rec is not None:
                    rec["outcome"] = "attempted"
                    if reattempt:
                        rec["reattempt"] = True
                self._log("swap", name, "dispose -> inverses replay (LIFO)")
                frame = self.runtime._frame_for_ctx(getattr(fiber, "ctx", None))
                try:
                    await fiber.dispose()
                except BaseException as exc:  # noqa: BLE001 — recorded, then re-raised
                    # the ORIGINAL disposer raised: name it in the ledger as failed
                    # (the fiber was popped above, so it is no longer in `fibers`; the
                    # ledger is the authoritative inventory) and re-raise so the
                    # aggregate attempt fails exactly as before this slice.
                    if rec is not None:
                        rec["outcome"] = "failed"
                        rec["error"] = f"{type(exc).__name__}: {exc}"
                    # item 628 (residual): retain the ORIGINAL object so it is not
                    # lost to the pop above. An explicit re-arm re-attempts THIS same
                    # disposer (see the `_retained_disposers` fall-back on lookup);
                    # ownership stays inspectable and is never inferred released from
                    # the resource's absence in `fibers`.
                    self._retained_disposers[name] = fiber
                    raise
                if rec is not None:
                    rec["outcome"] = "returned"
                if frame is not None:
                    self._compensation_residue.extend(
                        getattr(frame, "compensation_residue", ())
                    )
                await self._flush()
        finally:
            # Ambient host provisions are owned by the driver too.  Settled in a
            # `finally` so the withdrawal, the residue proof below and the
            # dead-module reclaim all still run when a revl-owned component
            # teardown raises: the driver's ambient guarantee is not conditional
            # on every component releasing cleanly.  The original exception is
            # untouched and propagates once this block is done.
            #
            # A `--watch` reload keeps them (issue #1569): they belong to the
            # run, not to one generation, and nothing re-provides them for the
            # next one.
            if not keep_ambient:
                await self._withdraw_ambient()
            await self._flush()
            # item 541: components just disposed here may have been the last live
            # users of one or more generation modules (a swap/reload predecessor, a
            # committed/aborted turn, or the whole composition at teardown) — reclaim
            # their `sys.modules` entries now.
            self._evict_dead_modules()

    # -- withdrawal + the prediction-vs-actuality oracle -------------------

    async def _perform_withdrawal(self, component: str) -> dict | None:
        """Withdraw one live component and record the causal cascade the
        runtime *actually* produces, then run the oracle against the static
        prediction. Returns the oracle report (or ``None`` on a bad name)."""
        fiber = self.fibers.get(component)
        if fiber is None:
            self._log("error", "withdraw",
                      f"no live component named {component!r} "
                      f"(have: {', '.join(sorted(self.fibers)) or 'none'})")
            return None

        self._log("withdraw", component, "operator withdraws — observe the cascade")
        # observation window: snapshot every fiber's pre-state, then dispose
        # the target and let the reactive graph settle. What comes down, and
        # in what order, is the runtime's answer — not the prediction's.
        self._observing = {n: self.FiberState(f.state).name
                           for n, f in self.fibers.items()}
        self._settled = []
        cascade_causes = why_runtime.withdrawal_causes(self.ir, component)
        await fiber.dispose()
        await self._flush()
        self._observing = None

        for name, frm, to, err in self._settled:
            cause = self._withdraw_cause(name, component, to, err, cascade_causes)
            self._record(why_runtime.WITHDRAW, name, f"{frm} -> {to}", cause)

        report = why_runtime.oracle(self.ir, component, why_runtime.Trace(self._events))
        return report

    def _liveness_ceiling(self, component: str) -> int | None:
        """The declared liveness ceiling (ms) for `component`, or ``None`` when
        it declared none — read from the additive IR key the item-477
        declared-ceiling slice lowers (`liveness_ceiling_ms`)."""
        for comp in _components(self.ir or {}):
            if comp.get("name") == component:
                return comp.get("liveness_ceiling_ms")
        return None

    async def _perform_liveness_expiry(self, component: str,
                                       silent_ms: int) -> dict | None:
        """Withdraw a hung provider whose declared liveness ceiling has been
        breached, recording the cascade with a LIVENESS_EXPIRED ROOT — the
        runtime complement of the item-438 static dead-state finding (item 477).

        This is the QUIET case, distinct from the fault path: nothing raised, no
        diagnostic `code`, the provider simply went silent. The declared ceiling
        is read from the IR; the gate `why_runtime.liveness_expired` decides
        whether `silent_ms` actually breaks it, so a partial world (no ceiling
        declared, a silence still inside the ceiling) fabricates NO expiry and
        this is a no-op. When it does fire, the target roots at
        `cause_liveness_expired` and its dependents cascade through the ordinary
        `provider-withdrawn` edge, exactly as under any other withdrawal of their
        provider. Returns the oracle report, or ``None`` on a bad name or a
        non-expiry."""
        fiber = self.fibers.get(component)
        if fiber is None:
            self._log("error", "liveness",
                      f"no live component named {component!r} "
                      f"(have: {', '.join(sorted(self.fibers)) or 'none'})")
            return None

        ceiling = self._liveness_ceiling(component)
        if not why_runtime.liveness_expired(ceiling, silent_ms):
            # defensive: no declared ceiling, or the silence is still within it —
            # never fabricate an expiry for a provider that may yet answer.
            self._log("liveness", component,
                      f"silent {silent_ms}ms — within the "
                      f"{'undeclared' if ceiling is None else str(ceiling) + 'ms'} "
                      f"ceiling; not expired")
            return None

        self._log("liveness", component,
                  f"silent {silent_ms}ms past its {ceiling}ms ceiling — "
                  f"withdraw the hung provider, observe the cascade")
        root_cause = why_runtime.cause_liveness_expired(ceiling_ms=ceiling,
                                                        silent_ms=silent_ms)
        self._observing = {n: self.FiberState(f.state).name
                           for n, f in self.fibers.items()}
        self._settled = []
        cascade_causes = why_runtime.withdrawal_causes(self.ir, component)
        await fiber.dispose()
        await self._flush()
        self._observing = None

        for name, frm, to, err in self._settled:
            cause = self._withdraw_cause(name, component, to, err,
                                         cascade_causes, root_cause=root_cause)
            self._record(why_runtime.WITHDRAW, name, f"{frm} -> {to}", cause)

        return why_runtime.oracle(self.ir, component, why_runtime.Trace(self._events))

    @staticmethod
    def _transport_fault(err) -> tuple[str, str] | None:
        """`(row, crossing)` for a transport fault (item 439 T0), or ``None``.

        Recognised by the duck-typed ``_revl_transport_fault`` marker — never by
        class identity — so the inline class an emitted `@py` remote body raises
        (which cannot import the runtime's :class:`TransportFault`) and the
        runtime's own class are both accepted. A redirect refusal is NOT one (it
        carries no marker) and never withdraws."""
        if err is None or not getattr(err, "_revl_transport_fault", False):
            return None
        return (getattr(err, "_revl_row", "") or "",
                getattr(err, "_revl_crossing", "") or "")

    async def _withdraw_transport_faulted(self) -> None:
        """Item 439 slice T0 (issue #118): map each synthesized remote
        provider's transport fault to provider withdrawal.

        A crossing that faulted under `on_failure(withdraw)` unwound its calling
        fiber into FAILED with a `TransportFault` error; the fault names the row
        it was declared on, which maps to the synthesized provider component
        `Remote<Pascal(row)>Provider`. Withdraw that provider (rooted at
        :func:`why_runtime.cause_transport_fault`) so its OTHER consumers
        deactivate reactively (R2/R3) and the composition settles to no residue,
        exactly as peer death does. Fail-safe: acts only on a marker-bearing
        fault whose named provider is a live component, and each provider is
        withdrawn at most once."""
        from .synthesize import _pascal  # noqa: PLC0415 — lazy; frontend stays pure
        seen: set[str] = set()
        pending: list[tuple[str, str, str]] = []
        for _name, fiber in list(self.fibers.items()):
            if self.FiberState(fiber.state).name != "FAILED":
                continue
            info = self._transport_fault(getattr(fiber, "_error", None))
            if info is None:
                continue
            row, crossing = info
            if not row:
                continue
            provider = f"Remote{_pascal(row)}Provider"
            if provider in seen:
                continue
            target = self.fibers.get(provider)
            if target is None or self.FiberState(target.state).name != "ACTIVE":
                continue
            seen.add(provider)
            pending.append((provider, row, crossing))
        for provider, row, crossing in pending:
            await self._perform_transport_fault_withdrawal(provider, row, crossing)

    async def _perform_transport_fault_withdrawal(self, provider: str, row: str,
                                                  crossing: str) -> None:
        """Withdraw one synthesized remote provider whose crossing faulted,
        recording the cascade with a TRANSPORT_FAULT root (item 439 T0). The
        structural twin of :meth:`_perform_liveness_expiry` — a
        withdrawal-with-cause whose root is distinct in kind from a fault, an
        operator trigger, or a silence expiry — so every trace consumer can tell
        a peer that FAULTED apart from one that went silent or was withdrawn by
        hand."""
        fiber = self.fibers.get(provider)
        if fiber is None or self.FiberState(fiber.state).name != "ACTIVE":
            return
        self._log("withdraw", provider,
                  f"transport fault on row @{row} crossing `{crossing}` — "
                  f"withdraw the provider, observe the cascade")
        root_cause = why_runtime.cause_transport_fault(row, crossing)
        self._observing = {n: self.FiberState(f.state).name
                           for n, f in self.fibers.items()}
        self._settled = []
        cascade_causes = why_runtime.withdrawal_causes(self.ir, provider)
        await fiber.dispose()
        await self._flush()
        self._observing = None
        for name, frm, to, err in self._settled:
            cause = self._withdraw_cause(name, provider, to, err,
                                         cascade_causes, root_cause=root_cause)
            self._record(why_runtime.WITHDRAW, name, f"{frm} -> {to}", cause)

    def reconcile_liveness_from_world(self, *, latch_path: str | None = None,
                                      trace_path: str | None = None) -> dict:
        """Rebuild the expected liveness of this composition's declared-ceiling
        providers from THIS driver's durable world (its WAL, plus an optional
        E-Stop latch and durable trace) — the item 477 follow-up 2 restart
        slice (#624). Reads the world and returns a conservative verdict; it
        withdraws nothing and re-adopts nothing (see :mod:`revl.reconcile`)."""
        from . import reconcile  # noqa: PLC0415 — lazy; keeps the frontend pure
        return reconcile.reconcile_liveness_from_world(
            self.ir, wal_path=self.wal_path, latch_path=latch_path,
            trace_path=trace_path)

    # -- REPL --------------------------------------------------------------

    def _namespace(self) -> dict:
        return {key: self.resolve_key(key) for key in _key_to_service(self.ir)}

    def _print_keys(self) -> None:
        keys = _key_to_service(self.ir)
        services = self.ir.get("services") or {}
        if not keys:
            print("  (this composition provides no services — nothing to call)")
            return
        for key in sorted(keys):
            methods = list(((services.get(keys[key]) or {}).get("methods") or {}).keys())
            print(f"  {key}: {keys[key]}  ->  {', '.join(methods) or '(no methods)'}")

    async def _eval(self, line: str) -> None:
        # tag whatever this line accumulates with the line itself, so
        # `:forward` can re-run it (docs/replay.md §4.4)
        if self.recorder is not None:
            self.recorder.set_origin({"phase": "repl", "line": line})
        try:
            result = eval(line, {"__builtins__": builtins}, self._namespace())  # noqa: S307
            if hasattr(result, "__await__"):
                result = await result
            await self._flush()
            if result is not None:
                self._log("call", "=>", repr(result))
        except Exception as exc:  # noqa: BLE001 — a REPL reports, never crashes
            self._log("error", type(exc).__name__, str(exc))
        finally:
            if self.recorder is not None:
                self.recorder.activation_origin()

    # -- replay REPL commands ----------------------------------------------

    async def _replay(self, op: str, at, force: bool, component) -> None:
        """Run one `:timeline` / `:inspect` / `:back` / `:forward` command."""
        if self.recorder is None:
            self._log("error", "replay",
                      "not recording — restart with `revl run ... --record` "
                      "(recording is installed before activation, so it cannot "
                      "be turned on now)")
            return
        from .mcp.session import replay_module  # noqa: PLC0415 — lazy, no cordis

        replay = replay_module()
        try:
            if op == "timeline":
                for name, timeline in self.recorder.timelines.items():
                    if component and name != component:
                        continue
                    self._log("replay", name,
                              f"{len(timeline.steps)} recorded step(s)")
                    for step in timeline.steps:
                        mark = "x" if step.undone else (
                            "!" if step.kind == replay.KIND_EMISSION else " ")
                        self._log("step", f"{step.index:>3} {mark} {step.kind}",
                                  f"{step.label}   {step.source or ''}".rstrip())
                self._log("note", "guarantee", replay.GUARANTEE)
                return
            timeline = self.recorder.timeline(component)
            if op == "bisect":
                report = timeline.bisect(at)  # `at` carries the predicate here
                if not report.get("flipped"):
                    self._log("bisect", "no flip", report["reason"])
                    self._log("note", "guarantee", report["guarantee"])
                    return
                rec = report["record"]
                self._log("bisect", "found",
                          f"step {report['found']}  {rec['label']} "
                          f"({report['reduction']})")
                self._log("bisect", "whoRan", rec["whoRan"])
                self._log("bisect", "touched", repr(rec["touched"]) or "-")
                self._log("bisect", "realm", rec["realm"])
                verified = report["verified"]
                self._log("bisect", "effects",
                          f"{verified['status'].upper()} — "
                          f"{verified['verifiedOnPath']}/{verified['effectsOnPath']} "
                          "on the path verified")
                self._log("note", "guarantee", report["guarantee"])
                return
            if op == "inspect":
                view = timeline.inspect(at)
                self._log("replay", "at", f"{view['at']} {view['atLabel']}")
                self._log("replay", "provisions", ", ".join(view["activeProvisions"]) or "-")
                for step in view["accumulated"]:
                    self._log("acc", f"{step['index']:>3} {step['kind']}", step["label"])
                return
            if op == "back":
                report = await timeline.step_back(at, force=force)
                for step in report["inversesRan"] + report["compensationsRan"]:
                    self._log("undo", step["kind"], step["label"])
                # item 121 Slice 2: the driver's half of the value-flow bridge.
                # `Step.index` is the identity the runtime token holds, so map
                # step index -> the emit event recorded for it, and resolve every
                # `producedBy` against that map AFTER the walk — crossings are
                # reported newest-first, so the hop a crossing names may not be
                # recorded yet when the crossing is.
                by_step: dict[int, dict] = {}
                pending: list[tuple[dict, int]] = []
                activation_id = (f"{timeline.component}#g{self.generation}"
                                 f"#a{getattr(timeline, 'activation', 0)}")
                for step in report["emissionsCrossed"]:
                    self._log("CROSSED", step["kind"], f"{step['label']} — irreversible")
                    # v2 emit event: one per crossing. The emission is scoped to
                    # a capability (the target service) and labelled `key.method`.
                    detail = step.get("detail") or {}
                    # item 121: if this crossing is a model completion, the
                    # `validate_retry` seam stashed an observation BOUND TO IT
                    # (keyed on the identity `record_emission` published, item
                    # 242); thread its `llm` payload + `activationId` onto the
                    # record. This walk is NEWEST FIRST, so the key is what keeps
                    # a completion's numbers off a later non-model crossing. A
                    # crossing that carried no completion yields None here, so
                    # its record stays byte-identical to a pre-121 v2 emit.
                    # Item 444: the digest
                    # gate reads the compile-side taint facts off the IR
                    # (`_crossing_taint`) instead of being hard-wired shut — a
                    # certified-clean composition now emits the digest, and every
                    # unproven path still fails closed (§4, the fail-closed
                    # default): the hop is recorded either way, only the digest
                    # is suppressed.
                    arg_origins, taint_engaged = self._crossing_taint(
                        timeline.component)
                    # issue #2694: the contract the completion was held to
                    # (schema digest, grammar digest, declared residence) is
                    # read off the compiled IR for THIS crossing, so the trace
                    # records which output contract the answer was validated
                    # against rather than only that it validated.
                    contract = self._crossing_contract(
                        timeline.component, detail.get("service"),
                        detail.get("method"))
                    llm = self._model_crossing_payload(
                        args=detail.get("args"),
                        arg_origins=arg_origins,
                        taint_engaged=taint_engaged,
                        crossing=(timeline.component, step.get("index")),
                        contract=contract)
                    self._record_emit(
                        timeline.component,
                        detail.get("service") or "",
                        step.get("label") or "",
                        why_runtime.cause_trigger(
                            f"crossed by step-back to {at} "
                            f"(an emission has no inverse)"),
                        llm=llm,
                        activation_id=(activation_id if llm is not None
                                       else None))
                    recorded = self._events[-1]
                    if isinstance(step.get("index"), int):
                        by_step[step["index"]] = recorded
                    if isinstance(detail.get("producedBy"), int):
                        pending.append((recorded, detail["producedBy"]))
                for crossing, produced_by in pending:
                    self._link_produced(crossing, by_step.get(produced_by),
                                        activation_id)
                for hop in by_step.values():
                    edges = (hop.get("llm") or {}).get("producedSeq")
                    if edges:
                        edges.sort()
                for step in report["failed"]:
                    self._log("FAIL", step["label"], step["error"] or "")
                await self._flush()
                self._log("note", "guarantee", report["guarantee"])
                return
            plan = timeline.forward_plan(at)
            for blocked in plan["notReplayable"]:
                self._log("skip", blocked["label"], blocked["reason"])
            for item in plan["replay"]:
                if item["kind"] == "repl":
                    self._log("redo", "repl", item["line"])
                    await self._eval(item["line"])
                else:
                    line = (f"{item['key']}.{item['method']}"
                            f"({', '.join(repr(a) for a in item['args'])})")
                    self._log("redo", "call", line)
                    await self._eval(line)
        except replay.ReplayError as exc:
            self._log("refused", type(exc).__name__, str(exc))

    def _run_exit_code(self) -> int:
        """Issue #3436: a run whose composition has a component that ended
        FAILED (at boot or at teardown) or an inverse that failed to replay is
        not a success -- the caller reads the exit code as exactly that, so
        return nonzero and name what failed on stderr (the `cause` line above
        already carries the error itself)."""
        if not self._failed_fibers and not self._compensation_residue:
            return 0
        problems = []
        if self._failed_fibers:
            problems.append("component(s) FAILED: " + ", ".join(self._failed_fibers))
        if self._compensation_residue:
            names = sorted({r.get("component") for r in self._compensation_residue
                            if isinstance(r, dict) and r.get("component")})
            where = f" on {', '.join(names)}" if names else ""
            problems.append(
                f"{len(self._compensation_residue)} inverse(s) failed to replay{where}")
        print("error: " + "; ".join(problems), file=sys.stderr, flush=True)
        return 1

    async def hold_repl(self, once: bool = False) -> int:
        module = self._emit_module(self.ir)
        print("== load composition ==")
        await self._load(self.ir, module)
        self._commit_wal()
        if once:
            print("\n== once — boot complete, tearing down ==")
            await self._teardown()
            return self._run_exit_code()
        print("\n== live — call provided services (`:keys` to list, `:q` or Ctrl-D to quit) ==")
        if self.recorder is not None:
            print("   recording — `:timeline`, `:inspect k`, `:back k [!]`, "
                  "`:forward k`, `:bisect <expr>` (see docs/replay.md)")
        self._print_keys()
        loop = asyncio.get_running_loop()
        # issue #3440: while the composition is held live, drive the timer
        # clock from the wall so `every` timers fire at run time. The pump is
        # a task on this loop, so a firing runs here exactly as a test-driven
        # `advance` does; tests keep the virtual clock because nothing starts
        # this task but a live `revl run`.
        pump_stop = asyncio.Event()
        pump = asyncio.ensure_future(self.runtime.pump_clock_from_wall(pump_stop))
        try:
            while True:
                try:
                    line = (await loop.run_in_executor(None, input, "revl> ")).strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if not line:
                    continue
                if line in (":q", ":quit", ":exit"):
                    break
                if line in (":keys", ":help"):
                    self._print_keys()
                    continue
                try:
                    command = _replay_command(line)
                except ValueError as exc:
                    self._log("error", "usage", str(exc))
                    continue
                if command is not None:
                    await self._replay(*command)
                    continue
                await self._eval(line)
        finally:
            pump_stop.set()
            pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass
            await self._teardown()
        return self._run_exit_code()

    # -- one-shot withdrawal (records the causal trace + runs the oracle) --

    async def withdraw_once(self) -> int:
        """Load, withdraw the named component while recording the causal
        cascade, run the oracle, tear down. A conformance defect is reported
        loudly but does not fail the run — the withdrawal itself succeeded;
        the oracle's verdict is the product (docs/why-runtime.md)."""
        module = self._emit_module(self.ir)
        print("== load composition ==")
        await self._load(self.ir, module)
        print(f"\n== withdraw {self.withdraw} — record the causal cascade ==")
        report = await self._perform_withdrawal(self.withdraw)
        if report is not None:
            print("\n" + why_runtime.render_oracle(report))
        await self._teardown()
        return self._run_exit_code()

    # -- watch -------------------------------------------------------------

    async def watch(self, files: list[str]) -> int:
        module = self._emit_module(self.ir)
        print("== load composition ==")
        await self._load(self.ir, module)
        paths = [Path(f).resolve() for f in files]
        print(f"\n== watching {', '.join(p.name for p in paths)} — edit a source; Ctrl-C to quit ==")
        seen = {p: p.stat().st_mtime_ns for p in paths if p.exists()}
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        try:
            loop.add_signal_handler(signal.SIGINT, stop.set)
            # issue #3445: the handler the runtime installs for itself is part
            # of the baseline, so the teardown residue check catches only a
            # handler a host body left behind, not this one
            if self._baseline_signals is not None:
                self._baseline_signals[signal.SIGINT] = signal.getsignal(signal.SIGINT)
        except (NotImplementedError, RuntimeError):  # pragma: no cover — non-unix
            pass
        # issue #3440: the watched composition is held live, so the timer
        # clock is driven from the wall for the whole watch (same pump as
        # `hold_repl`; stopped before teardown so no firing outlives it)
        pump_stop = asyncio.Event()
        pump = asyncio.ensure_future(self.runtime.pump_clock_from_wall(pump_stop))
        try:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), 0.35)
                    break
                except asyncio.TimeoutError:
                    pass
                current = {p: p.stat().st_mtime_ns for p in paths if p.exists()}
                if any(current.get(p) != seen.get(p) for p in paths):
                    seen = current
                    await self._reload(files)
        finally:
            pump_stop.set()
            pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass
            await self._teardown()
        return self._run_exit_code()

    async def _reload(self, files: list[str]) -> None:
        print("\n== change detected — recompile ==")
        try:
            ir = compile_files(files)
            refuse_admission(ir)  # a hole may not reach a live generation
            problem = _required_config_problem(ir, self.config)
            if problem is not None:
                # a new/changed requirement the host's config cannot meet is
                # an edit the running composition refuses, not a boot failure.
                # (filename, line, message) — a one-argument `RevlError` is a
                # `TypeError` the `except RevlError` below would not catch,
                # which would kill the watch loop on a bad edit instead of
                # rejecting it.
                raise RevlError(files[0] if files else "<composition>", 0,
                                problem)
            # issue #1569: the ambient provisions are kept across the reload,
            # so an edit they can no longer serve is refused here, before the
            # running generation is touched
            check = getattr(self, "_ambient_check", None)
            problem = check(ir) if check is not None else None
            if problem is not None:
                raise RevlError(files[0] if files else "<composition>", 0,
                                problem)
        except RevlError as exc:
            for i, text in enumerate(str(exc).splitlines()):
                self._log("reject", "REJECTED" if i == 0 else "", text)
            self._log("note", "", "running composition untouched — a bad edit cannot deploy (that is the point)")
            return
        # tear down the old generation first; the ambient provisions are the
        # run's, not the generation's, so they stay provided (issue #1569)
        await self._dispose_all(self.ir, keep_ambient=True)
        self.ir = ir
        await self._load(ir, self._emit_module(ir))

    # -- teardown + residue report -----------------------------------------

    def _snapshot_signals(self) -> None:
        """(Re)capture the process signal handler baseline (issue #3445).

        Called at boot and again at the first load, inside the loop and
        before any host body runs, so a handler the runtime's own
        scaffolding installs there (asyncio.run's SIGINT handler, the watch
        loop's) is part of the baseline — only a host body's leftover counts
        as residue at teardown.
        """
        self._baseline_signals = _signal_handlers()

    def _restore_signal_handlers(self) -> dict[int, object]:
        """Restore the process signal handlers a host body replaced (#3445).

        Returns the signals whose handler differed from the boot baseline,
        mapped to the baseline handler each was restored to, so the residue
        proof can name them. Handlers the runtime itself installed after the
        boot snapshot (watch mode's SIGINT) are folded into the baseline where
        they are installed, so only a component's leftover is caught here.
        """
        baseline = self._baseline_signals
        if baseline is None:  # not the main thread: nothing to restore
            return {}
        changed: dict[int, object] = {}
        for sig, handler in baseline.items():
            try:
                if signal.getsignal(sig) == handler:
                    continue
                signal.signal(sig, handler)
            except (ValueError, OSError, RuntimeError):
                # off the main thread, or a signal the platform refuses to
                # set: the leftover cannot be undone here, so it is reported
                # without a restore
                changed[sig] = handler
                continue
            changed[sig] = handler
        return changed

    async def _teardown(self) -> None:
        print("\n== teardown — unload everything, then prove no residue ==")
        # A revl-owned component whose own disposer raises must not cost the
        # operator the residue proof: the checks below are a statement about the
        # composition, so they run whether or not the unload completed, and the
        # original fault is re-raised afterwards so the failed teardown is still
        # reported as a failure.
        failure: BaseException | None = None
        # issue #2757: teardown also runs when the run itself died (an error out
        # of load or eval reaches `finally`), and that is not an orderly end, so
        # a receipt chain must not call the session committed.
        in_flight = sys.exc_info()[0] is not None
        try:
            await self._dispose_all(self.ir)
        except BaseException as exc:  # noqa: BLE001 (reported below, then re-raised)
            failure = exc
        # issue #3445: restore the process signal handlers a host body of an
        # extern replaced, so the runtime's own exit semantics survive the
        # composition. A leftover is still reported as residue below, naming
        # the signal; the restore makes the process genuinely clean, not just
        # the report.
        changed_signals = self._restore_signal_handlers()
        checks = [
            ("registry", self.root.registry.size == 0,
             f"registry.size={self.root.registry.size}"),
            ("provisions", self.root.reflect.store == {},
             f"reflect.store={self.root.reflect.store}"),
            ("effects", self.root.fiber._disposables.length == self._baseline_disposables,
             f"disposables={self.root.fiber._disposables.length} (baseline {self._baseline_disposables})"),
            ("listeners", self._hooks() == self._baseline_hooks,
             "event hooks back to baseline"),
            ("signals", not changed_signals,
             "; ".join(f"{signal.Signals(sig).name} handler left installed, "
                       f"restored to its boot handler"
                       for sig in sorted(changed_signals))
             or "process signal handlers back to baseline"),
            ("inverse residue", not self._compensation_residue,
             f"{len(self._compensation_residue)} inverse failure(s) recorded"),
        ]
        # issue #3511: a child process group `stdlib/shell.rvl`'s table had to
        # kill at its close (the leader still running, or reaped with members
        # of its group alive) is residue. The close already killed it; this
        # names it. Absent when no command ran, so the checks are unchanged.
        from .stdlib_hosts import take_child_residue  # noqa: PLC0415
        children = take_child_residue()
        if children:
            checks.append(("children", False, "; ".join(line for _, line in children)))
        if getattr(self, "_model_hosts", None):
            # item 515 S2: every loaded model member unloaded once, and the
            # server no longer reports it loaded
            from .providers import (provision_residue,  # noqa: PLC0415
                                    provision_summaries)
            for line in provision_summaries(self._model_hosts):
                self._log("model", "provision", line)
            residue = provision_residue(self._model_hosts)
            checks.append((
                "models", not residue,
                "; ".join(f"`{role}`: {', '.join(problems)}"
                          for role, problems in sorted(residue.items()))
                or "every loaded member unloaded, none reported loaded"))
        for name, ok, detail in checks:
            self._log("ok" if ok else "FAIL", name, detail)
        left = [name for name, ok, _ in checks if not ok]
        if left:
            self._record_residue(left)
        print("  no residue — the composition left nothing behind"
              if all(ok for _, ok, _ in checks)
              else "  RESIDUE LEFT — see FAILs above")
        if failure is not None:
            self._export_receipts(failed=True)
            raise failure
        self.runtime.set_trace(None)
        if self.trace_path is not None:
            why_runtime.write_trace(self._events, self.trace_path)
            self._log("trace", "written",
                      f"{len(self._events)} causal event(s) -> {self.trace_path}")
        # close the run's WAL LAST, stamping `run-complete` (issue #536). The log
        # was held open for the whole run so steady-state crossings landed in it;
        # teardown is the orderly end, so its marker says "not a `kill -9`" and a
        # recover of this file reads CLEAN rather than flagging the program's own
        # steady-state work as orphaned residue.
        if self.recorder is not None and self.wal_path is not None:
            self.recorder.close_wal(clean=True)
            self._export_receipts(failed=in_flight or bool(left))


# --------------------------------------------------------------------------
# entry point (called from __main__.py)
# --------------------------------------------------------------------------


def _fail(exc_text: str, stage: str, code: int = 1) -> int:
    """Print a `revl run` failure naming the lifecycle stage it hit (item 461),
    then return the exit code. The diagnostic is printed unchanged first — a
    `RevlError` keeps its `file.rvl:line` on the first line — and the stage is
    appended underneath so the source location and the failing stage are both
    on the record."""
    print(f"error: {lifecycle.render(exc_text, stage)}", file=sys.stderr)
    return code


def _load_run_policy(path: str):
    """The boundary policy a `revl run --policy` names, loaded once for every
    tier. A file that does not load is a configuration failure, so the run
    refuses rather than booting with the policy silently absent."""
    from .policy import load_policy  # noqa: PLC0415 - lazy
    return load_policy(path)


def _policy_refusal(policy, ir: dict) -> str | None:
    """The `revl audit --policy` decision for `revl run --policy` (issue
    #3185), or None when the composition is within the policy.

    The same two calls the audit gate makes, over the same audit graph: every
    rule kind `policy.evaluate` applies (deny, allow-list, pair, evidence) plus
    `approval_admission`. Before this the run read the policy on the wasm tier
    only, and there through the allow-list alone, so a composition the audit
    refused booted and ran its host bodies on py, rust, ts, java and go. No
    `--mcp-scope` and no evidence inputs exist on `run`; both default empty, as
    they do for an audit run without those flags."""
    from .audit_diff import audit_report  # noqa: PLC0415 - lazy
    from .policy import (approval_admission, evaluate,  # noqa: PLC0415 - lazy
                         render_report)
    violations = evaluate(policy, audit_report(ir)) \
        + approval_admission(policy, ir)
    return render_report(policy, violations) if violations else None


def _policy_check(policy):
    """The reload check for `--policy` under `--watch`: an edit that the policy
    refuses is rejected like any other bad edit, so the running generation is
    never replaced by one the boot would have refused."""
    if policy is None:
        return None
    return lambda ir: _policy_refusal(policy, ir)


def _both_checks(first, second):
    """Compose two reload checks; the first problem found wins."""
    if first is None or second is None:
        return first or second
    return lambda ir: first(ir) or second(ir)


def _model_host_check(args, model_hosts):
    """The reload check for `--providers` model hosts (issue #1569), or None
    when the run binds none."""
    if not model_hosts:
        return None
    from .providers import rebind_problem  # noqa: PLC0415 - lazy

    def check(ir):
        return rebind_problem(ir, args.files, args.providers, model_hosts)
    return check


def _is_model_refusal(exc: BaseException) -> bool:
    from . import model_placement  # noqa: PLC0415 - lazy
    from .providers import ProviderError, ProvisionRefused  # noqa: PLC0415
    return isinstance(exc, (model_placement.ModelPlacementRefused,
                            ProvisionRefused, ProviderError))


#: The tiers whose SINGLE-PROCESS `revl run` path reads the E-Stop latch at
#: its crossing seams (issue #3200). This is narrower than
#: `revl.estop.TIERS_WITH_ESTOP`, which names the tiers whose PLACEMENT runners
#: honour the latch: the go and java single-process runs do not forward
#: `--estop-latch` to their runner yet, and ts and wasm have no seam at all.
#: rust forwards it in the runner spec (issue #3220).
SINGLE_PROCESS_ESTOP_TIERS = frozenset({"py", "rust"})


def _estop_seam_problem(backend: str, flag_latch: str | None) -> str | None:
    """Why a single-process run on `backend` must refuse an armed E-Stop, or
    None when there is no latch or the tier honours it (issue #3200).

    A latch counts as armed when it is named by `--estop-latch` or by the
    ambient `REVL_ESTOP_LATCH`, whether or not a halt is already written to it:
    the run is asking to be haltable, and a tier with no seam cannot be."""
    from .estop import LATCH_ENV  # noqa: PLC0415 - lazy
    if backend in SINGLE_PROCESS_ESTOP_TIERS:
        return None
    if flag_latch:
        return (f"--estop-latch needs a tier whose runtime checks the latch at "
                f"its crossing seams; --backend {backend} has no E-Stop seam "
                f"on a single-process run to honour it (py has; --placement "
                f"halts the other tiers through the conductor)")
    ambient = os.environ.get(LATCH_ENV)
    if ambient:
        return (f"{LATCH_ENV} names an E-Stop latch ({ambient}), but "
                f"--backend {backend} has no E-Stop seam on a single-process "
                f"run to honour it; unset it or run on a tier that checks the "
                f"latch")
    return None


def _load_run_attestation(path, ir: dict) -> dict:
    """Issue #2730 slice 1: the trace header an `--attestation` file stands for.

    The document must be an admitted item-127 attestation, and its
    `composition_hash` must be the canonical hash of the IR about to boot: an
    attestation for a DIFFERENT composition would make the trace claim an
    admission that never covered this run, so it is refused before anything
    loads. The check is a consistency check, not proof — the signature is not
    verified here because a run holds no attestation key. A consumer that wants
    proof runs `revl attest --verify`.

    The header is built by :func:`revl.why_runtime.run_header`, which omits a
    value the document does not carry (an older attestation with no checker
    identity records no ruleset digest rather than a placeholder)."""
    from . import attest as _attest  # noqa: PLC0415 - lazy

    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RevlError(str(path), 0, f"cannot read the attestation: {exc}")
    if not isinstance(document, dict):
        raise RevlError(str(path), 0,
                        "the attestation is not a JSON object")
    if document.get("kind") != _attest.ATTEST_KIND:
        raise RevlError(
            str(path), 0,
            f"not a revl attestation: kind is {document.get('kind')!r}, "
            f"expected {_attest.ATTEST_KIND!r}")
    if document.get("verdict") != _attest.VERDICT_ADMITTED:
        raise RevlError(
            str(path), 0,
            f"the attestation is not an admission: verdict is "
            f"{document.get('verdict')!r}")
    bound = document.get("composition_hash")
    computed = _attest.canonical_hash(ir)
    if not isinstance(bound, str) or not hmac.compare_digest(bound, computed):
        raise RevlError(
            str(path), 0,
            "the attestation is for a different composition: it binds "
            f"{str(bound)[:12]}..., and this run's IR hashes to "
            f"{computed[:12]}... . An attestation is evidence about the "
            "artifact it ran over, so it cannot label another one.")
    checker = document.get("checker")
    checker = checker if isinstance(checker, dict) else {}
    return why_runtime.run_header(composition_hash=computed,
                                  attestation_key_id=document.get("key_id"),
                                  ruleset_digest=checker.get("ruleset"))


def run_command(args, hold_once: bool = False) -> int:
    if getattr(args, "allow_unsynced_wal", False):
        if (not getattr(args, "wal", None) or getattr(args, "placement", None)
                or getattr(args, "backend", "py") != "py"):
            print("error: --allow-unsynced-wal requires --wal and the single-process Python backend",
                  file=sys.stderr)
            return 2
        print("warning: --allow-unsynced-wal disables the WAL fsync guarantee",
              file=sys.stderr)
    receipts = None
    if getattr(args, "receipts_out", None):
        # issue #2757: the receipts are derived from the write-ahead log, so a
        # run with no log has nothing to derive them from. Refuse the pair
        # rather than accept a flag that would silently sign nothing, and
        # resolve the key BEFORE anything boots: a run that cannot sign its
        # receipts should not run first and fail after.
        if (not getattr(args, "wal", None) or getattr(args, "placement", None)
                or getattr(args, "backend", "py") != "py"):
            print("error: --receipts-out requires --wal and the single-process "
                  "Python backend", file=sys.stderr)
            return 2
        if not getattr(args, "receipts_worker", None):
            print("error: --receipts-out requires --receipts-worker: the log "
                  "holds no identity to attribute the actions to",
                  file=sys.stderr)
            return 2
        from . import action_receipt  # noqa: PLC0415
        try:
            receipt_keys = action_receipt.resolve_keys(
                [args.receipts_key] if getattr(args, "receipts_key", None) else [])
        except RevlError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        if len(receipt_keys) != 1:
            print("error: --receipts-out signs with exactly one key",
                  file=sys.stderr)
            return 2
        # a chain already at this path is not this run's. Removed now, so a
        # boot that fails before teardown cannot leave a stale chain that still
        # verifies sitting where this run's was promised.
        if os.path.isfile(args.receipts_out):
            try:
                os.unlink(args.receipts_out)
            except OSError as error:
                print(f"error: cannot replace {args.receipts_out}: {error}",
                      file=sys.stderr)
                return 2
        receipts = {
            "out": args.receipts_out, "key": receipt_keys[0],
            "worker": args.receipts_worker,
            "session": (getattr(args, "receipts_session", None)
                        or os.path.splitext(os.path.basename(args.wal))[0]
                        or "session"),
        }
    if getattr(args, "require_settled_wal", False):
        from .wal import read_wal, unresolved_crossings, WALIntegrityError
        wal_path = getattr(args, "wal", None)
        if not wal_path or getattr(args, "placement", None) or getattr(args, "backend", "py") != "py":
            print("error: --require-settled-wal requires --wal and the single-process Python backend",
                  file=sys.stderr)
            return 2
        try:
            pending = unresolved_crossings(read_wal(wal_path)["records"]) if os.path.exists(wal_path) else []
        except (OSError, WALIntegrityError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        if pending:
            print("error: WAL contains unresolved crossings: " + json.dumps(pending),
                  file=sys.stderr)
            return 1
    if getattr(args, "placement", None):
        # issue #2730 slice 1: an attested-run header belongs to ONE causal
        # trace, and a placement run has no single trace to carry it. Refuse
        # the pair rather than accept a flag that would silently record
        # nothing.
        if getattr(args, "attestation", None):
            print("error: --attestation records the admitted composition on the "
                  "py tier's causal trace, and a --placement run has no single "
                  "trace to carry that header; drop one of the two or run "
                  "without --placement", file=sys.stderr)
            return 2
        # `--placement` splits the composition across processes, each with its
        # own tier; a top-level `--backend` would name one tier for the whole
        # composition, which the placement contradicts. Refuse loudly instead
        # of silently ignoring `--backend` (item 363).
        if getattr(args, "backend", "py") != "py":
            print("error: --backend and --placement are mutually exclusive — a "
                  "placement assigns a tier per component (or per process), so "
                  "there is no single --backend for the whole composition; drop "
                  "--backend, or run without --placement", file=sys.stderr)
            return 2
        if getattr(args, "policy", None):
            # issue #3185: the policy binds the composition, whatever process
            # each component lands in; refuse before any process starts.
            try:
                placed_ir = compile_files(args.files)
            except RevlError as exc:
                return _fail(str(exc), lifecycle.COMPILE)
            try:
                refusal = _policy_refusal(_load_run_policy(args.policy),
                                          placed_ir)
            except (RevlError, OSError) as exc:
                return _fail(f"cannot apply policy: {exc}", lifecycle.CONFIG)
            if refusal is not None:
                return _fail(refusal, lifecycle.ADMISSION)
        from .placement import run_placement  # noqa: PLC0415 — lazy: no cordis needed to orchestrate
        # item 443: `--estop-latch` means the same thing for a placement as for
        # a single process — an operator in another terminal halts it — but the
        # conductor has to carry the halt across the process boundary, since
        # only the py tier honors the latch at its own seams.
        return run_placement(args.files, args.placement,
                             once=getattr(args, "once", False),
                             estop_latch=getattr(args, "estop_latch", None),
                             wal=getattr(args, "wal", None),
                             providers=getattr(args, "providers", None))

    backend = getattr(args, "backend", "py")
    if backend not in KNOWN_BACKENDS:
        print(f"error: unknown backend {backend!r} (known: {', '.join(KNOWN_BACKENDS)})",
              file=sys.stderr)
        return 2

    try:
        ir = compile_files(args.files)
    except RevlError as exc:
        return _fail(str(exc), lifecycle.COMPILE)
    try:
        # booting is admission: a draft with open obligations may not become a
        # running composition, however it was compiled (docs/holes.md)
        refuse_admission(ir)
    except RevlError as exc:
        return _fail(str(exc), lifecycle.ADMISSION)
    # issue #3767: the program's own flags, the words after `--`. `-- --help`
    # lists the declared flags and boots nothing; an unknown or malformed flag
    # refuses here, before anything is loaded.
    try:
        program_words = getattr(args, "program_args", None) or []
        if _wants_program_help(ir, program_words):
            print(_program_flags_help(ir))
            return 0
        program_args = _read_program_flags(ir, program_words)
    except RevlError as exc:
        return _fail(str(exc), lifecycle.CONFIG)
    # issue #3185: `--policy` is the `revl audit --policy` gate, applied to
    # every tier before anything is imported or booted. A violation refuses
    # the run with the audit's own report.
    run_policy = None
    if getattr(args, "policy", None):
        try:
            run_policy = _load_run_policy(args.policy)
        except (RevlError, OSError) as exc:
            return _fail(f"cannot load policy: {exc}", lifecycle.CONFIG)
        try:
            refusal = _policy_refusal(run_policy, ir)
        except RevlError as exc:
            return _fail(f"cannot apply policy: {exc}", lifecycle.CONFIG)
        if refusal is not None:
            return _fail(refusal, lifecycle.ADMISSION)
    # issue #2730 slice 1: an attestation supplied for the record must bind THIS
    # composition, checked before a runtime is imported or anything loads. The
    # header it yields is written on the trace's first event and every OTel
    # span; a run without one records no header at all.
    run_header = None
    attestation_path = getattr(args, "attestation", None)
    if attestation_path:
        if backend != "py":
            return _fail(
                f"--attestation records the trace header on the py tier only; "
                f"--backend {backend} has no causal trace to carry it",
                lifecycle.CONFIG)
        try:
            run_header = _load_run_attestation(attestation_path, ir)
        except RevlError as exc:
            return _fail(str(exc), lifecycle.ADMISSION)
        if not (getattr(args, "trace", None) or getattr(args, "withdraw", None)):
            print("note: --attestation writes the run header only to a causal "
                  "trace; add --trace FILE to record it", file=sys.stderr)
    # issue #3200: a single-process run on a tier whose runtime does not read
    # the latch at its crossing seams would boot and run every crossing with an
    # E-Stop armed, so an operator halt would silently do nothing. Refuse the
    # boot instead, for the flag and for the ambient latch alike.
    problem = _estop_seam_problem(backend, getattr(args, "estop_latch", None))
    if problem is not None:
        return _fail(problem, lifecycle.CONFIG)
    try:
        config = _load_config(getattr(args, "config", None))
        env = _load_env(getattr(args, "env", None))
    except RevlError as exc:
        return _fail(str(exc), lifecycle.CONFIG)
    except OSError as exc:
        return _fail(f"cannot read config: {exc}", lifecycle.CONFIG)

    # item 350: the environment contract is checked BEFORE the plan is printed
    # and before a runtime is imported — an undeclared key, a missing required
    # field, or a value outside its declared bound refuses the boot here, with
    # the diagnostic available on an interpreter that has no cordis at all (the
    # same reason the required-config preflight lives here).
    try:
        problem = _env_contract_problem(ir, env, config, environ=os.environ,
                                        program_args=program_args)
    except RevlError as exc:
        return _fail(str(exc), lifecycle.CONFIG)
    if problem is not None:
        return _fail(problem, lifecycle.CONFIG)
    # issue #3596: the host `--config` table is checked and folded the way a
    # Session load does it (`configure_rows_from_host`): a row's table is typed
    # and recorded in the rows IR, and a table for a component no row places
    # is typed too, so a wrong type or an undeclared field refuses the boot
    # here. Required fields stay with `_required_config_problem` below, which
    # also knows the boot component's `--env` door.
    from .composition import configure_rows_from_host  # noqa: PLC0415
    try:
        ir = configure_rows_from_host(ir, config, "<--config>",
                                      required=False)
    except RevlError as exc:
        return _fail(str(exc), lifecycle.CONFIG)
    config = _merge_env(ir, env, config, environ=os.environ,
                        program_args=program_args)

    # issue #1461: `--providers FILE` binds the composition's model crossings to
    # runtime adapters. Checked here, before the plan and before any runtime is
    # imported, so a configuration the program's placement forbids refuses the
    # boot with the diagnostic available on an interpreter with no cordis. The
    # import is lazy: a run without the flag never loads the package.
    model_hosts = None
    if getattr(args, "providers", None):
        if backend != "py":
            return _fail(f"--providers binds model hosts on the py tier only; "
                         f"--backend {backend} has no model host seam",
                         lifecycle.CONFIG)
        from . import providers as _providers  # noqa: PLC0415 - lazy
        try:
            model_hosts = _providers.bind_for_run(ir, args.files,
                                                  args.providers)
        except (_providers.ProviderConfigError, _providers.PlacementRefused,
                _providers.ProviderError, RevlError) as exc:
            return _fail(str(exc), lifecycle.CONFIG)
        except OSError as exc:
            return _fail(f"cannot read provider configuration: {exc}",
                         lifecycle.CONFIG)

    if getattr(args, "plan", False):
        _print_plan(ir, config, backend)
        if model_hosts is not None:
            from .providers import describe_hosts  # noqa: PLC0415 - lazy
            print("model hosts:")
            for line in describe_hosts(model_hosts) or ["  (none)"]:
                print(line)
        return 0

    if not _components(ir):
        print("nothing to run: no components in the composition", file=sys.stderr)
        return 0

    problem = _required_config_problem(ir, config)
    if problem is not None:
        return _fail(problem, lifecycle.CONFIG)

    if backend in ("rust", "java", "ts", "wasm", "go"):
        # each non-py tier boots as a separate process over the bridge seam, not
        # in-process — the same driver contract, a different address space (and a
        # different runtime): cordis-rs, cordis4j on a JVM, cordis v4 on node,
        # cordis-wasm on wasmtime, or stc-go (docs/interop-bridge.md,
        # docs/swap.md). --once is wired on all five, each behind its own
        # runtime-availability gate.
        once = bool(getattr(args, "once", False))
        interactive = sys.stdin.isatty()
        if backend == "rust":
            from .run_rust import run_rust  # noqa: PLC0415 — lazy: no cargo needed to compile/plan
            from .estop import latch_path  # noqa: PLC0415 - lazy
            return run_rust(ir, config, args.files, once=once, interactive=interactive,
                            estop_latch=latch_path(getattr(args, "estop_latch", None)))
        if backend == "java":
            from .run_java import run_java  # noqa: PLC0415 — lazy: no JDK needed to compile/plan
            return run_java(ir, config, args.files, once=once, interactive=interactive)
        if backend == "ts":
            from .run_ts import run_ts  # noqa: PLC0415 — lazy: no node needed to compile/plan
            return run_ts(ir, config, args.files, once=once, interactive=interactive)
        if backend == "go":
            from .run_go import run_go  # noqa: PLC0415 — lazy: no go toolchain needed to compile/plan
            return run_go(ir, config, args.files, once=once, interactive=interactive)
        # item 289: with a boundary policy in force, the wasm tier ALSO
        # enforces the least-authority chain over the emitted import section
        # (host imports subset-of declared caps subset-of policy-allowed) before
        # booting, on top of the every-tier gate above (issue #3185).
        from .run_wasm import run_wasm  # noqa: PLC0415 — lazy: no wasmtime needed to compile/plan
        return run_wasm(ir, config, args.files, once=once,
                        interactive=interactive, policy=run_policy)

    backend_dir = backends_root() / "python"
    try:
        emit = python_backend_emitter()
        import runtime as runtime_mod  # noqa: PLC0415
        from cordis import Context  # noqa: PLC0415
        from cordis.fiber import FiberState  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        # The fix the setup script installs is the `revl` console script on
        # PATH (issue #336). The `.venv/bin/python -P -m revl run …` spelling
        # is only kept as a fallback because some agents always run a venv's
        # interpreter by its absolute path; it stays a fallback rather than
        # the headline because `-m` has the CWD-shadowing window issue #317
        # closed by `drop_cwd_entry` but not removed (the `-P` closes the
        # rest), and `revl` (a console script) is window-free by design. The
        # next two lines point at both.
        return _fail(
            f"the cordis-py runtime is not installed ({exc.name!r} missing).\n"
            f"       set it up:  sh {backend_dir / 'setup.sh'}\n"
            f"       then either:\n"
            f"         revl run ...                                       # the documented happy path\n"
            f"         .venv/bin/python -P -m revl run ...                # absolute-interpreter fallback (the `-P` closes the CWD-shadowing window)",
            lifecycle.BOOT, code=3)
    except Exception as exc:  # noqa: BLE001 - an installed runtime that fails on import
        # Present but broken is a different failure from absent: the package
        # is found, and importing it raises. The pinned cordis-py fork does
        # this when its optional `watchdog` extra is missing (`cordis.hmr`
        # subclasses a name that is None). Say what raised, and point at the
        # setup script, which installs the runtime with what it imports.
        return _fail(
            f"the cordis-py runtime is installed but does not import: "
            f"{type(exc).__name__}: {exc}\n"
            f"       reinstall it with its dependencies:  sh {backend_dir / 'setup.sh'}",
            lifecycle.BOOT, code=3)
    # Trusted stdlib support modules (`revl_net` and the other py support
    # modules) are imported HERE, while the backend loader path still exists:
    # their `@py` bodies execute at call time, after the path is removed below,
    # and the body's `import` then resolves from sys.modules
    # (src/revl/stdlib_hosts.py).
    from .stdlib_hosts import preload_stdlib_host_modules  # noqa: PLC0415
    preload_stdlib_host_modules()
    # The backend directory is a trusted loader path, not an import capability
    # for generated user bodies. Keep the already-loaded runtime modules alive,
    # but remove the ambient path before any generated module is executed.
    sys.path.remove(str(backend_dir))

    withdraw = getattr(args, "withdraw", None)
    # item 396 option B: the import roots a `@py ref` file resolves through are
    # the root compile files' own directories (the deploy contract's "import
    # root is the root compile file's directory"). The driver appends them only
    # when the IR carries refs.
    root_dirs = [os.path.dirname(os.path.abspath(f)) for f in args.files]
    ambient = getattr(args, "ambient", None)
    if model_hosts:
        # the model hosts are ambient provisions: provided before any component
        # loads and withdrawn by the driver at teardown, like `revl dev`'s host
        ambient = {**(ambient or {}), **model_hosts}
        # issue #1462: the runtime's grammar registry and claim seam are what
        # structured output attaches a `validated` crossing's grammar through
        for host in model_hosts.values():
            host._revl_attach_runtime(runtime_mod)
    try:
        driver = _Driver(ir, config, emit, runtime_mod, Context, FiberState,
                         record=bool(getattr(args, "record", False)),
                         trace_path=getattr(args, "trace", None),
                         withdraw=withdraw,
                         wal_path=getattr(args, "wal", None),
                         require_settled_wal=bool(getattr(args, "require_settled_wal", False)),
                         allow_unsynced_wal=bool(getattr(args, "allow_unsynced_wal", False)),
                         estop_latch=getattr(args, "estop_latch", None),
                         root_dirs=root_dirs,
                         ambient=ambient,
                         ambient_check=_both_checks(
                             _model_host_check(args, model_hosts),
                             _policy_check(run_policy)),
                         run_header=run_header,
                         receipts=receipts)
    except UnsettledWalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # item 515 S2: a model provision that cannot load its member where the
        # schedule placed it refuses the boot, named, before anything loads
        if model_hosts and _is_model_refusal(exc):
            return _fail(str(exc), lifecycle.BOOT)
        raise
    try:
        if withdraw is not None:
            return asyncio.run(driver.withdraw_once())
        if getattr(args, "watch", False):
            return asyncio.run(driver.watch(args.files))
        # #3435: the command line's `--once` reaches the py path like every
        # other tier, so a script or a supervisor whose stdin stays open does
        # not wait on the prompt. `revl dev` still passes `hold_once` itself.
        return asyncio.run(driver.hold_repl(
            once=hold_once or bool(getattr(args, "once", False))))
    except refusals(emit) as exc:
        # issue #1393: an emit-time refusal is an ANSWER, not a crash. The py
        # emitter refuses a document it cannot lower rather than silently
        # dropping part of it (items 257/513 and the tier refusals of #1381 and
        # #1384), and without this the author read that named refusal as a raw
        # traceback -- the one shape `revl.diagnostics` exists to avoid, since
        # reacting to it means parsing prose. Rendered as every other `revl run`
        # failure is: `_fail` keeps the diagnostic's own first line byte
        # identical and appends the stage. Emitting the generation IS booting it,
        # so the stage is `boot`, the same one activation names.
        #
        # `refusals(emit)` is this emitter module's own `EmitError` and nothing
        # wider, on purpose. An internal failure in the emitter must stay loud: a
        # broader `except` here would turn a real crash into a tidy sentence,
        # which is a worse defect than the one this closes (issue #1406).
        return _fail(str(exc), lifecycle.BOOT)
    except ActivationError as exc:
        # item 372: a component's deferred activation did not complete — report
        # it loudly and named, rather than dropping into a REPL over a
        # composition whose "loaded" would be a lie. item 461: activation is the
        # boot stage, so the failure names it.
        return _fail(str(exc), lifecycle.BOOT)
    except KeyboardInterrupt:  # pragma: no cover — signal handler covers unix
        return 130
    finally:
        # issue #3380: the trace is context-local. The driver installed its
        # `_on_host` on this thread when it was built, and the `set_trace(None)`
        # of its teardown ran inside `asyncio.run`'s task, which this thread
        # does not see; clear this thread's own.
        runtime_mod.set_trace(None)
