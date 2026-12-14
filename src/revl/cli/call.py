"""`revl call FILES... key.method [ARG...]`: one operation, called once, with
its outcome as the exit status (issue #3438).

The composition boots through the same preflight as `revl run` (compile,
admission, policy, config and environment), the one call runs on the same
driver, and the composition is torn down before the result is printed. The
operation and its arguments are checked before anything boots:

* `key.method` must name an operation the IR serves at `key` (an unknown key or
  operation exits 2, listing what is there, code `UNKNOWN_OPERATION`);
* each argument is parsed against its declared parameter type and checked
  (`arg_check.parse_cli_args`, then `arg_check.args_error`; exit 2, code `T1`);
* a `Secret` parameter may not come from argv or `--arg` (exit 2, `G-SECRET`);
  `--args-json -` reads it from stdin instead;
* only the py tier carries the call today (exit 2, `TIER_REFUSED`).

There is no approval gate by default: like `revl run`, `revl call` is an
operator door and the operation's effects are kept. `--gate` boots under the
gate `revl act` uses, runs the call as one action, and at exit commits when
the result is an `Ok` (or a plain value) and aborts, undoing the witnessed
effects, when it is an `Err` or the call failed.

Exit status: 0 for a value or `Ok`; 1 for an `Err`, a raised call, a refused
admission, a failed boot or a residue at teardown; 2 for a refusal before boot.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import sys

from ..errors import RevlError

#: an operation the IR does not serve at the key, or a key it does not provide
UNKNOWN_OPERATION = "UNKNOWN_OPERATION"
#: an argument that is not its parameter's declared type
ARG_TYPE = "T1"
#: a secret parameter on the command line
ARG_SECRET = "G-SECRET"
#: a tier that does not carry the one-shot call yet
CALL_TIER = "TIER_REFUSED"

#: one sentence per refusal for the person at the command line
_PLAIN = {
    UNKNOWN_OPERATION: "`{name}` is not something this program offers: call "
                       "one of the operations the message lists.",
    ARG_TYPE: "The value given for `{name}` is not the kind it takes: pass "
              "one that is.",
    ARG_SECRET: "`{name}` is a secret, and a secret typed on the command line "
                "can be read by other programs: pass it on standard input.",
    CALL_TIER: "`{name}` cannot run a single call yet: leave out `--backend`.",
}

_TARGET = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*")


class CallRefused(RevlError):
    """A refusal before boot. Rendered as `error: <message>` and the code,
    exit 2."""

    def __init__(self, message: str, name: str, *, code: str) -> None:
        super().__init__("<revl call>", 0, message, code=code,
                         plain=_PLAIN[code].format(name=name))


def _refuse(error: CallRefused) -> int:
    print(f"error: {error.message}\n  code: {error.code} "
          f"(`revl explain {error.code}`)", file=sys.stderr)
    return 2


def split_target(words: list[str]):
    """`(files, key, method, args)` from the positional words: the files
    first, then the `key.method` word (the first one that is neither a `.rvl`
    name nor an existing file), then the arguments."""
    for index, word in enumerate(words):
        if word.endswith(".rvl") or os.path.isfile(word):
            continue
        if index == 0:
            break
        if not _TARGET.fullmatch(word):
            return None
        key, _, method = word.partition(".")
        return words[:index], key, method, words[index + 1:]
    return None


def _json_args(path: str):
    try:
        if path == "-":
            text = sys.stdin.read()
        else:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        return json.loads(text)
    except (OSError, ValueError) as error:
        raise ValueError(f"--args-json {path}: {error}") from None


def call_preflight(ir: dict, key: str, method: str, positional: list[str],
                   named: list[str], args_json) -> list:
    """The checked argument values for `key.method`, or `CallRefused`."""
    from ..mcp.arg_check import (  # noqa: PLC0415
        CliArgError, args_error, declared_params, parse_cli_args)
    from ..run import _key_to_service, host_realm, AMBIGUOUS_REALM  # noqa: PLC0415

    keys = _key_to_service(ir)
    where = f"{key}.{method}"
    if key not in keys:
        raise CallRefused(
            f"`{key}` is not a key this composition provides (it provides: "
            f"{', '.join(sorted(keys)) or 'nothing'})", where, code=UNKNOWN_OPERATION)
    methods = ((ir.get("services") or {}).get(keys[key]) or {}).get("methods") or {}
    if method not in methods:
        raise CallRefused(
            f"`{where}` is not an operation of `{key}` (it provides: "
            f"{', '.join(methods) or 'nothing'})", where, code=UNKNOWN_OPERATION)
    if host_realm(ir, key) is AMBIGUOUS_REALM:
        from ..run import unserved_key_reason  # noqa: PLC0415
        raise CallRefused(unserved_key_reason(ir, key) or
                          f"key {key!r} has no single provider",
                          where, code=UNKNOWN_OPERATION)
    params = declared_params(ir, key, method) or []
    if args_json is not None:
        if positional or named:
            raise CallRefused(f"{where}: --args-json gives every argument, so "
                              "it takes no others beside it", where, code=ARG_TYPE)
        if isinstance(args_json, dict):
            names = [p.get("name") if isinstance(p, dict) else p for p in params]
            extra = sorted(set(args_json) - set(names))
            if extra:
                # the given key is never printed, only the declared names
                raise CallRefused(f"{where}: no such parameter (parameters: "
                                  f"{', '.join(map(str, names)) or 'none'})",
                                  where, code=ARG_TYPE)
            # bound in declared order up to the first one not given; a gap is
            # then the missing argument `args_error` names
            values = []
            for name in names:
                if name not in args_json:
                    break
                values.append(args_json[name])
            if len(values) < len(args_json):
                raise CallRefused(f"{where}: argument {names[len(values)]} is "
                                  "missing", str(names[len(values)]),
                                  code=ARG_TYPE)
        elif isinstance(args_json, list):
            values = args_json
        else:
            raise CallRefused(f"{where}: --args-json takes one JSON array or "
                              "object", where, code=ARG_TYPE)
    else:
        try:
            values = parse_cli_args(params, positional, named,
                                    ir.get("types") or {})
        except CliArgError as error:
            if error.secret:
                raise CallRefused(f"{where}: {error}", error.param or where,
                                  code=ARG_SECRET) from None
            raise CallRefused(f"{where}: {error}", error.param or where,
                              code=ARG_TYPE) from None
    problem = args_error(ir, key, method, values)
    if problem is not None:
        raise CallRefused(problem, where, code=ARG_TYPE)
    return values


def _run_call(args) -> int:
    split = split_target(list(args.words))
    if split is None:
        print("error: revl call takes FILES... key.method [ARG...]: name the "
              "composition's .rvl files, then the operation as key.method",
              file=sys.stderr)
        return 2
    files, key, method, positional = split
    backend = getattr(args, "backend", "py")
    if backend != "py":
        return _refuse(CallRefused(
            f"revl call runs on the py tier only; --backend {backend} does not "
            "carry a single call yet", f"--backend {backend}", code=CALL_TIER))
    args_json = None
    if getattr(args, "args_json", None):
        try:
            args_json = _json_args(args.args_json)
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    args.files = files
    args.call_target = (key, method, positional, list(args.arg or []), args_json)
    if getattr(args, "gate", False):
        return _run_gated(args)
    from ..run import run_command  # noqa: PLC0415 - lazy: asyncio, ssl
    return run_command(args)


def _run_gated(args) -> int:
    """`--gate`: the call as one `revl act` action, committed on `Ok` and
    aborted (its witnessed effects undone) otherwise."""
    from .. import lifecycle  # noqa: PLC0415
    from .._paths import backends_root  # noqa: PLC0415
    from ..compiler import compile_files  # noqa: PLC0415
    from ..holes import refuse_admission  # noqa: PLC0415
    from ..run import _fail, render_call_result  # noqa: PLC0415

    for flag in ("config", "env", "policy", "trace", "record"):
        if getattr(args, flag, None):
            print(f"error: --gate boots the way `revl act` does, which takes no "
                  f"--{flag}; drop one of the two", file=sys.stderr)
            return 2
    try:
        ir = compile_files(args.files)
    except RevlError as exc:
        return _fail(str(exc), lifecycle.COMPILE)
    try:
        refuse_admission(ir)
    except RevlError as exc:
        return _fail(str(exc), lifecycle.ADMISSION)
    key, method, positional, named, args_json = args.call_target
    try:
        values = call_preflight(ir, key, method, positional, named, args_json)
    except CallRefused as error:
        return _refuse(error)

    backend = backends_root() / "python"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    from ..mcp import server  # noqa: PLC0415
    from ..mcp.approval import ApprovalRequired  # noqa: PLC0415
    from ..mcp.session import Session, SessionError  # noqa: PLC0415

    quiet = bool(getattr(args, "quiet", False))
    sink = open(os.devnull, "w", encoding="utf-8") if quiet else sys.stderr
    out = err = None
    try:
        with contextlib.redirect_stdout(sink):
            session = Session()
            session.approval_policy = "auto"
            if getattr(args, "wal", None):
                session._wal_path = args.wal
            try:
                session.load(ir, record=True)
            except ApprovalRequired as exc:
                print(f"error: the composition's activation reaches a crossing "
                      f"that needs approval (ticket {exc.ticket.get('hash')}), "
                      "and `revl call --gate` cannot approve one",
                      file=sys.stderr)
                return 1
            except SessionError as error:
                print(f"error: {error}", file=sys.stderr)
                return 1
            except Exception as exc:  # noqa: BLE001 - a failed boot is exit 1
                print(f"error: the composition did not boot: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                return 1
            server.SESSION = session
            ok = False
            interrupted = False
            # SIGINT stops the call where it is (a raised KeyboardInterrupt,
            # even in a body that blocks); the abort below then undoes the
            # witnessed effects. The handler in force is put back after.
            previous = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, signal.default_int_handler)
            try:
                acted = session.act(key, method, values, raw=True)
                out, err = render_call_result(acted["result"])
                ok = err is None
            except ApprovalRequired as exc:
                err = (f"error: {key}.{method} needs approval (ticket "
                       f"{exc.ticket.get('hash')}), and `revl call --gate` "
                       "cannot approve one")
            except SessionError as error:
                err = f"error: {error}"
            except Exception as exc:  # noqa: BLE001 - the call's outcome
                err = f"error: {key}.{method} raised {type(exc).__name__}: {exc}"
            except KeyboardInterrupt:
                # SIGINT during the call: abort, so the witnessed effects are
                # undone, print no result and exit 130
                interrupted = True
                out = None
                err = (f"error: interrupted; {key}.{method} was stopped and "
                       "its witnessed effects undone, no result")
            finally:
                signal.signal(signal.SIGINT, previous if previous is not None
                              else signal.default_int_handler)
            print(f"== call {key}.{method} done, "
                  f"{'committing' if ok else 'aborting'} ==")
            finish = _finish(server, ok)
            print(json.dumps(finish, default=str, sort_keys=True))
    finally:
        if quiet:
            sink.close()
    if not finish.get("ok", True) or finish.get("residue"):
        print(f"error: the {'commit' if ok else 'abort'} did not finish clean: "
              f"{json.dumps(finish, default=str, sort_keys=True)}",
              file=sys.stderr)
        if err is None:
            return 1
    if err is not None:
        print(err, file=sys.stderr, flush=True)
        return 130 if interrupted else 1
    if out is not None:
        print(out, flush=True)
    return 0


def _finish(server, commit: bool) -> dict:
    manifest = server._tool_commit({})
    if not manifest.get("ok"):
        return manifest
    if commit:
        return server._tool_commit_confirm({"hash": manifest["manifest"]["hash"]})
    return server._tool_abort({})
