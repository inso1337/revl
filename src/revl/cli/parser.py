"""Argument-parser assembly for the revl CLI (roadmap item 111).

`build_parser()` is the verbatim subcommand tree that `main()` dispatches
over; kept apart so `__main__` reads as parser-assembly + dispatch."""

from __future__ import annotations

import argparse

from .._run_backends import KNOWN_BACKENDS, RUNNABLE_BACKENDS
from .._update_consents import UPDATE_OPERATOR_CONSENTS
from ..tiers import tier_metavar, tier_type

# The backends `revl bundle` can emit (the emitter package names under
# backends/). Kept as a literal here so parser assembly stays import-light —
# it mirrors `revl.bundle.DEFAULT_BACKENDS`, which is the authority.
BUNDLE_BACKENDS = ("python", "typescript", "rust", "java", "go", "wasm")

# The replay modes `revl replay --mode` accepts (item 250, Slice 3b). A literal
# here so parser assembly stays import-light; it mirrors
# `revl.replay_modes.MODES`, which is the authority.
REPLAY_MODES = ("exact", "tool-only", "model-substitute", "counterfactual")


class _StoreOnce(argparse.Action):
    """A single-value flag that refuses to be given twice.

    A plain `store` flag keeps the last value, so a host-side wrapper that pins
    a rule and a later argument list that repeats the flag would let the later,
    weaker value win without a word. A rule flag that is repeated is a usage
    error naming the flag instead of a silent override."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(
                self, f"{option_string or self.option_strings[0]} was given "
                      f"more than once; give it exactly once")
        setattr(namespace, self.dest, values)


def _attempt_limit(text: str) -> int:
    """A positive attempt budget for `--attempt-limit` (issue #2690). Zero or
    a negative value would only ever report `attemptsRemaining: 0`, so it is
    refused as the usage error it is rather than read as a budget."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected a whole number of attempts, got {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(
            "the attempt limit must be at least 1 (omit the flag for no limit)")
    return value


def _token_budget(text: str) -> int:
    """A positive token ceiling for `revl context --budget`."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected a whole number of tokens, got {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(
            "the budget must be at least 1 (omit the flag for no budget)")
    return value


def _add_exposure_arguments(sub) -> None:
    """The listener options every revl HTTP server shares (issue #1463,
    `revl.mcp.http_guard`): TLS, and the Host and Origin allowlists."""
    sub.add_argument("--tls-cert", default=None, metavar="PEM",
                     help="serve HTTPS with this certificate chain (with "
                          "--tls-key). Required to listen on any address "
                          "other than loopback")
    sub.add_argument("--tls-key", default=None, metavar="PEM",
                     help="the private key for --tls-cert")
    sub.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                     help="a Host header value to answer besides the bind "
                          "address (repeatable); a request naming any other "
                          "host is refused, which is what stops DNS rebinding")
    sub.add_argument("--allow-origin", action="append", default=[],
                     metavar="ORIGIN",
                     help="a browser origin that may call this server, exactly "
                          "(repeatable). A request with any other Origin header "
                          "is refused; one with no Origin is not a browser page")


def _add_profile_settle_argument(sub) -> None:
    sub.add_argument("--profile-settle-ms", type=int, default=1000, metavar="MS",
                     help="adopt an edited --operator-profile only once it reads "
                          "identical twice this far apart (default: 1000). "
                          "Requests are refused while it settles, except "
                          "revl_estop. 0 removes the protection against "
                          "adopting a half-written file")


def _add_mcp_http_arguments(sub) -> None:
    """`--http HOST:PORT` and its identity options for `revl mcp serve` and
    `revl mcp proxy` (docs/mcp-http-transport.md)."""
    sub.add_argument("--http", default=None, metavar="HOST:PORT",
                     help="serve MCP 2026-07-28 Streamable HTTP at "
                          "http(s)://HOST:PORT/mcp instead of stdio. Needs "
                          "--operator-profile: every request is bound to one of "
                          "its operators")
    sub.add_argument("--auth", default="bearer", choices=("bearer", "mtls"),
                     help="how an HTTP caller proves which operator it is: a "
                          "bearer secret whose SHA-256 is the operator's `key "
                          "sha256:` line (default), or a client certificate "
                          "whose commonName is the operator token (needs "
                          "--tls-client-ca)")
    sub.add_argument("--tls-client-ca", default=None, metavar="PEM",
                     help="require a client certificate signed by this CA "
                          "(mutual TLS, --auth mtls)")
    _add_exposure_arguments(sub)


def _add_update_feed_arguments(sub) -> None:
    """The release-feed options shared by `revl update check|fetch`."""
    sub.add_argument("--repo", default=None, metavar="OWNER/NAME",
                     help="the GitHub release feed (default $REVL_UPDATE_REPO or "
                          "inso1337/revl)")
    sub.add_argument("--project", default=None, metavar="NAME",
                     help="the project name the release manifest must declare "
                          "(default: the feed repository name)")
    sub.add_argument("--channel", default=None,
                     choices=("stable", "prerelease"),
                     help="release channel (default $REVL_UPDATE_CHANNEL or "
                          "stable)")
    sub.add_argument("--token-env", default=None, metavar="VAR",
                     help="the environment variable holding a GitHub token for "
                          "a private feed (default REVL_UPDATE_TOKEN)")
    sub.add_argument("--api-base", default=None, metavar="URL",
                     help="GitHub REST base, for a mirror (default "
                          "$REVL_UPDATE_API_BASE or https://api.github.com)")
    sub.add_argument("--manifest", default=None, metavar="PATH_OR_URL",
                     help="read the release manifest from this file or URL "
                          "instead of resolving the feed; the same validation "
                          "runs")
    sub.add_argument("--trust-unsigned", action="store_true",
                     help="accept a manifest fetched over the network that "
                          "carries no signature at all; a manifest that does "
                          "carry one is still verified")
    sub.add_argument("--home", default=None, metavar="DIR",
                     help="update home (default $REVL_UPDATE_HOME or "
                          "~/.revl/updates)")
    sub.add_argument("--timeout", type=float, default=20.0, metavar="SECONDS",
                     help="network timeout (default 20)")


def _add_serve_operator_arguments(serve) -> None:
    """`revl serve --http`'s approval policy and its operator listener (issue
    #1553, design 569 C2). The app face keeps its own exposure options; the
    operator listener has its own, and never an `--allow-origin`."""
    serve.add_argument("--approval-policy", default=None, metavar="MODE",
                       choices=("auto",),
                       help="--http: load the auto-approve policy (item 246) on "
                            "the served session, so a class-(c) crossing an app "
                            "request reaches is held with a ticket instead of "
                            "firing. The app caller gets `pending_approval` and "
                            "the ticket id; an operator answers it on "
                            "--operator-listen. Omit for no policy")
    serve.add_argument("--refuse-ungated-emissions", action="store_true",
                       help="--http: while no approval policy is loaded, refuse "
                            "by name (403 `ungated_emission`) an app request that "
                            "reaches a class-(c) crossing, instead of letting it "
                            "fire unapproved. Opt-in; with --approval-policy the "
                            "policy holds such a crossing instead")
    serve.add_argument("--insecure-dev-auth", action="store_true",
                       help="--http: allow the any-token auth stub "
                            "(REVL_AUTH_INSECURE_DEV_STUB) on a loopback bind. "
                            "Local development only; with the stub set and "
                            "without this flag, the server refuses to start")
    serve.add_argument("--health-path", default=None, metavar="PATH",
                       help="--http: answer GET/HEAD PATH with 200 {\"ok\": true, "
                            "\"live\": true} before the one-at-a-time dispatch "
                            "lock and without the session, so a health check "
                            "never waits behind a slow request. Liveness only: "
                            "it shows the process is up, not that the session "
                            "can serve. Still 200 after an E-Stop, with "
                            "\"halted\": true")
    serve.add_argument("--operator-listen", default=None, metavar="HOST:PORT",
                       help="--http: also serve operators, on a second address, "
                            "over the MCP HTTP transport at /mcp against the same "
                            "session (E-Stop, and approve or revoke the tickets "
                            "the face hands out). Needs --operator-profile; never "
                            "the app face's port, never a browser origin")
    serve.add_argument("--operator-profile", default=None, metavar="PROFILE",
                       help="the operator profile every request on "
                            "--operator-listen authenticates against and is "
                            "gated by (item 55); re-read when it changes")
    serve.add_argument("--operator-auth", default="bearer",
                       choices=("bearer", "mtls"),
                       help="how an operator proves who it is on "
                            "--operator-listen: a bearer secret whose SHA-256 is "
                            "its `key sha256:` line (default), or a client "
                            "certificate whose commonName is its token (needs "
                            "--operator-tls-client-ca)")
    serve.add_argument("--operator-tls-cert", default=None, metavar="PEM",
                       help="serve the operator listener over HTTPS with this "
                            "certificate chain (with --operator-tls-key). "
                            "Required off loopback")
    serve.add_argument("--operator-tls-key", default=None, metavar="PEM",
                       help="the private key for --operator-tls-cert")
    serve.add_argument("--operator-tls-client-ca", default=None, metavar="PEM",
                       help="require an operator client certificate signed by "
                            "this CA (mutual TLS, --operator-auth mtls)")
    serve.add_argument("--operator-allow-host", action="append", default=[],
                       metavar="NAME",
                       help="a Host header value the operator listener answers "
                            "besides its bind address (repeatable)")
    _add_profile_settle_argument(serve)


#: The flag that is accepted only in its full spelling (issue #2547).
TRUST_EXPORTED = "--trust-exported"


class _Parser(argparse.ArgumentParser):
    """The `revl` parser. Abbreviated options work as argparse gives them,
    except `--trust-exported`, which turns a safety rule off for one command
    and so is matched only when spelled in full: `--trust-e` names no option.
    Every subcommand parser is one of these (`add_subparsers` makes its
    parsers of the parent's class)."""

    def _get_option_tuples(self, option_string):
        return [found for found in super()._get_option_tuples(option_string)
                if TRUST_EXPORTED not in found[0].option_strings]

    def error(self, message):
        # issue #3505: `revl check` is the first verb an author tries for
        # "parse and admit, run nothing" (the MCP verb is `revl_check`), and
        # argparse's invalid-choice refusal listed every verb with no pointer
        # to the forms that DO check a file.
        if message.startswith("argument command: invalid choice: 'check'"):
            message += ("\nto check a file without running anything: "
                        "`revl compile file.rvl` for a composition, or "
                        "`revl test file.rvl --list` for a file with `test` "
                        "blocks (a parse error is reported with file and line, "
                        "the collected test names are listed, and nothing executes)")
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    """Assemble the full `revl` subcommand parser."""
    parser = _Parser(prog="revl")
    sub = parser.add_subparsers(dest="command", required=True)

    cmd = sub.add_parser("compile", help="compile .rvl files to a backend IR document")
    cmd.add_argument("files", nargs="+")
    cmd.add_argument("-o", "--output", default=None, help="output path (default: stdout)")
    cmd.add_argument("--json-diagnostics", action="store_true",
                     help="on rejection, print a structured diagnostic (code, guarantee, "
                          "expected/actual, hint) instead of the human rendering")
    cmd.add_argument("--taint-strict", action="store_true",
                     help="derive taint sinks and sources with no annotation (item 249, "
                          "Slice D): a shell/exec/terminal-scoped crossing refuses "
                          "untrusted input, and a web/net/fs/model/input emission mints "
                          "its origin. Additive — a program that already passes without "
                          "it is unaffected")
    cmd.add_argument("--bind-realm", action="append", default=[],
                     metavar="NAME=REALM",
                     help="bind the realm placeholder `realm(?NAME)` to REALM "
                          "(repeatable, issue #1728). An unbound placeholder is "
                          "refused by name; G2 is checked after binding")

    # item 439: a COMPOSITION document argument is RESOLVED rather than
    # compiled as a module, so the written IR document holds the rows and the
    # providers a `remote` row synthesizes. Row provenance is recorded
    # against the same project root `revl composition` uses.
    cmd.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document argument: the project root "
             "row provenance and origins are recorded against "
             "(default: the working directory). Ignored for module "
             "arguments")

    exp = sub.add_parser("explain", help="what a diagnostic code means and how to fix it")
    exp.add_argument("code", help="a diagnostic code, e.g. G4 (case-insensitive)")
    exp.add_argument("--json", action="store_true", help="machine-readable output")

    ctx = sub.add_parser(
        "context",
        help="the service declarations a component may call and must provide, "
             "with no bodies (docs/context.md)")
    ctx.add_argument("files", nargs="+", help="the .rvl files of the composition")
    ctx.add_argument("--component", default=None,
                     help="ground this component (default: every declared service)")
    ctx.add_argument("--budget", type=_token_budget, default=None, metavar="TOKENS",
                     help="shrink the pack to fit: docs off, then collapse, "
                          "from the last service backwards")
    ctx.add_argument("--json", action="store_true", help="machine-readable output")

    split_cmd = sub.add_parser(
        "split",
        help="report a module split (issue #3899): given the program's files, "
             "the file to split and a set of declarations, print the closure "
             "that must move together, the `use` imports the new module "
             "takes, and any name the move would collide with in the merged "
             "program. Read-only: nothing is written")
    split_cmd.add_argument("files", nargs="+",
                           help="the whole program's .rvl files (the merged "
                                "namespace collisions are read against)")
    split_cmd.add_argument("--from", dest="from_file", required=True,
                           metavar="FILE",
                           help="the file to split; must be one of FILES")
    split_cmd.add_argument("--decls", action="append", required=True,
                           metavar="A,B,C",
                           help="comma-separated declaration names to move; "
                                "repeatable")
    split_cmd.add_argument("--json", action="store_true",
                           help="machine-readable report")

    grammar = sub.add_parser(
        "grammar",
        help="the revl surface syntax, small enough to keep in a prompt")
    grammar.add_argument(
        "--prompt", action="store_true",
        help="print the dense, complete, prompt-pinnable grammar (roadmap item "
             "346; also shipped as docs/syntax-2.0.prompt.txt) instead of the "
             "short human-readable summary")
    grammar.add_argument(
        "--format", choices=("lark", "gbnf", "ebnf"), default=None,
        help="print the grammar of revl source DERIVED FROM THE PARSER in a "
             "format grammar-constrained decoders read: `lark` (llguidance), "
             "`gbnf` (llama.cpp server, XGrammar) or `ebnf` (issue #1661)")
    grammar.add_argument(
        "--category", default="program",
        choices=("program", "component-body", "statements", "expression", "type"),
        help="with --format: scope the grammar to one syntactic category, so a "
             "hole-filling decoder is constrained to that slice (default: program)")
    grammar.add_argument(
        "--notes", action="store_true",
        help="list where the derived grammar is looser than the parser")
    grammar.add_argument(
        "--write", action="store_true",
        help="regenerate the committed grammar/revl.{lark,gbnf,ebnf} (source checkout)")
    grammar.add_argument(
        "--check", action="store_true",
        help="exit 1 if grammar/ differs from a fresh derivation (the drift gate)")
    grammar.add_argument(
        "--tool", metavar="SERVICE.OPERATION", default=None,
        help="emit the tool contract of one service operation (issue #2704): "
             "the JSON Schema of its arguments, the GBNF grammar rendered from "
             "that schema, and the digests. Needs the sources declaring the "
             "service")
    grammar.add_argument(
        "sources", nargs="*",
        help="with --tool: the .rvl sources declaring the service")

    # issue #1701: the minimal correct idiom for one construct
    idiom = sub.add_parser(
        "idiom", help="print the minimal admitted example of one construct "
                      "(a provide method, an effect, a spawn, ...) and the rules "
                      "that make it correct; with no name, list them")
    idiom.add_argument("name", nargs="?", help="the idiom name, e.g. emission-method")
    idiom.add_argument("--json", action="store_true", help="machine-readable output")

    # item 296: propose a safe adapter between a consumer's required service and
    # a candidate's provided service (proposed, not silent).
    adapt = sub.add_parser(
        "adapt",
        help="propose a safe contract adapter between a required and a "
             "provided service (item 296)")
    adapt.add_argument("need", help=".rvl file declaring the required service")
    adapt.add_argument("candidate",
                       help=".rvl file declaring the candidate's provided service")
    adapt.add_argument("--need-service", default=None,
                       help="name the required service (default: the sole one)")
    adapt.add_argument("--candidate-service", default=None,
                       help="name the candidate service (default: the sole one)")
    adapt.add_argument("--adapt", default=None, metavar="JSON_FILE",
                       help="opt-in map `D` (defaults, drops, merges, pairings)")
    adapt.add_argument("--emit", action="store_true",
                       help="also render the synthesized adapter .rvl source "
                            "(the artifact to commit)")
    adapt.add_argument("--name", default="Adapter",
                       help="component name for --emit (default: Adapter)")
    adapt.add_argument("--provide-key", default=None,
                       help="provided key for --emit (default: the need "
                            "service name, lowercased)")
    adapt.add_argument("--require-key", default="backing",
                       help="alias the candidate is required under for --emit "
                            "(default: backing)")

    doctor = sub.add_parser(
        "doctor",
        help="diagnose each backend tier, runtime and dependency (OK/WARN/"
             "MISSING + version), then smoke-test every available tier")
    doctor.add_argument("--json", action="store_true",
                        help="machine-readable report (for an agent)")
    doctor.add_argument("--no-smoke", action="store_true",
                        help="skip the per-tier compile+boot smoke test (report only)")
    doctor.add_argument("--smoke-timeout", type=int, default=None, metavar="SECONDS",
                        help="per-tier smoke-test timeout (default: 90)")

    scaffold = sub.add_parser(
        "scaffold",
        help="generate a typed, holed composition skeleton from a spec (docs/scaffold.md)")
    scaffold.add_argument("--service", required=True, metavar="NAME",
                          help="the service the component provides")
    scaffold.add_argument("--provides", default=None, metavar="KEY",
                          help="the provision key (default: the service, lowercased)")
    scaffold.add_argument("--component", default=None, metavar="NAME",
                          help="the component name (default: <Service>Provider)")
    scaffold.add_argument("--requires", action="append", default=[], metavar="KEY[:Service]",
                          help="an injected dependency; repeatable. A bare KEY defaults "
                               "its service to KEY capitalized")
    scaffold.add_argument("--capabilities", action="append", default=[], metavar="CAP",
                          help="a boundary the component may emit through; repeatable. Only a "
                               "capability whose boundary is injected (--requires) becomes an "
                               "emission bound — an un-injected one stays a hole, never a "
                               "silently widened permission")
    scaffold.add_argument("--method", action="append", default=[], metavar="'name(p: T) -> R'",
                          help="a pure service method; repeatable")
    scaffold.add_argument("--emits", action="append", default=[], metavar="'name(p: T) -> R'",
                          help="an emission service method, bound to the wired capabilities; "
                               "repeatable")
    scaffold.add_argument("--config", action="append", default=[], metavar="name:Type",
                          help="a component config field; repeatable")
    scaffold.add_argument("--resource", default=None, metavar="Type",
                          help="the type of the effect-acquired resource "
                               "(default: <Service>Resource); a type "
                               "application like 'Map[Str, Str]' names a host "
                               "family whose Unit-returning operations a Unit "
                               "method's fill spec lists")
    scaffold.add_argument("--no-effect", action="store_true",
                          help="omit the acquire/undo effect block")
    scaffold.add_argument("-o", "--out", default=None, metavar="PATH",
                          help="write the .rvl skeleton here (default: stdout)")
    scaffold.add_argument("--json", action="store_true",
                          help="print the skeleton, its obligations, and each hole's fill spec "
                               "as one JSON document")

    # item 426 S1: the row table of a declared composition.
    composition = sub.add_parser(
        "composition",
        help="resolve a composition document's ROW TABLE (labels, claims, "
             "config), header-only")
    composition.add_argument("file", help="the .rvl document declaring the composition")
    composition.add_argument(
        "--json", action="store_true",
        help="print the row table as JSON instead of the ROWS/WIRING panels")
    composition.add_argument(
        "--admit", action="store_true",
        help="also COMPILE the rows the table names and print the resulting "
             "load order (resolution alone lowers no component body). "
             "INCREMENTAL by default (item 426 S3): a composition with layers "
             "compiles its base once, then admits only the changed and "
             "withdrawn rows into that running manifest")
    composition.add_argument(
        "--full", action="store_true",
        help="with --admit, force WHOLE-COMPOSITION admission — every row is "
             "compiled, never just the layer delta (item 426 S3, §5.1). The "
             "verdict is identical to the incremental default; this is the "
             "escape hatch for a cross-row rule a per-row admission cannot honour")
    composition.add_argument(
        "--root", default=None, metavar="DIR",
        help="the project root row provenance and origins are recorded "
             "against (default: the working directory)")
    composition.add_argument(
        "--panel", action="store_true",
        help="item 426 S5 (§8): print the AUTHORITY PANEL comparing the base "
             "composition to the folded candidate — the TRUST BASIS line, the "
             "re-keyed crossing tokens with `config:` value digests, the "
             "fail-closed headline, and the always-printed BLIND SPOTS block. "
             "The panel is the approval surface for applying layers")
    composition.add_argument(
        "--trust-host-code", action="store_true", dest="trust_host_code",
        help="item 426 §8.8: admit every non-first-party (stack-layer) row as "
             "reviewed first-party code, lifting the untrusted-author profile. "
             "This changes the panel's SHAPE (TRUST BASIS becomes CLAIMED) and "
             "forfeits the word `clean` — the panel cannot say what a trusted "
             "host body does")
    composition.add_argument(
        "--set", action="append", default=[], metavar="@ROW.FIELD=VALUE",
        dest="overrides",
        help="item 426 S2, the INVOCATION OVERLAY (the last level): override "
             "one config value of one row. Values only, never structure — it "
             "cannot add, remove or replace a row — and the value is typed "
             "against the component's declared `config` exactly like every "
             "other one (repeatable)")

    # item 426 S2: layers and the fold.
    layer = sub.add_parser(
        "layer",
        help="composition LAYERS (docs/composition-layers.md): fold a "
             "composition's declared stack and site layers into its row table, "
             "header-only")
    layer_sub = layer.add_subparsers(dest="layer_command", required=True)
    layer_check = layer_sub.add_parser(
        "check",
        help="resolve every row id and render the folded table with each row's "
             "layer provenance, without lowering any component body")
    layer_check.add_argument(
        "file", help="the .rvl document declaring the base composition")
    layer_check.add_argument(
        "--json", action="store_true",
        help="the folded row table as JSON, provenance included")
    layer_check.add_argument(
        "--root", default=None, metavar="DIR",
        help="the project root provenance and origins are recorded against")
    layer_check.add_argument(
        "--set", action="append", default=[], metavar="@ROW.FIELD=VALUE",
        dest="overrides", help="the invocation overlay (see `revl composition`)")

    audit = sub.add_parser("audit", help="composition manifest + G8 boundary surface")
    audit.add_argument("files", nargs="+")
    audit.add_argument("--json", action="store_true", help="machine-readable output")
    audit.add_argument(
        "--wal", metavar="FILE", default=None,
        help="include observed budget records from FILE in a plain --json audit "
             "(not with --policy or --diff)")
    audit.add_argument("--json-diagnostics", action="store_true",
                       help="on rejection, print a structured diagnostic (code, guarantee, "
                            "expected/actual, hint) instead of the human rendering")
    audit.add_argument(
        "--spec-results", metavar="FILE", default=None,
        help="list each function's `ensures` spec with its last recorded "
             "result, read from a `revl test --report json` file")
    # item 439: a COMPOSITION document argument is resolved rather than
    # compiled as a module, so its rows — and the providers a `remote` row
    # synthesizes — are on the surface. Row provenance is recorded against the
    # same project root `revl composition` uses.
    audit.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document argument: the project root row "
             "provenance and origins are recorded against (default: the "
             "working directory). Ignored for module arguments")
    audit.add_argument(
        "--diff", metavar="PREV.json", default=None,
        help="authority-drift gate: re-audit the files and FAIL (nonzero) if "
             "the new generation ADDS boundary crossings not in PREV.json")
    audit.add_argument(
        "--accept", action="append", default=[], metavar="CROSSING",
        help="acknowledge one added crossing so it no longer fails --diff "
             "(the token printed after `+`; repeatable)")
    audit.add_argument(
        "--accept-all", action="store_true",
        help="acknowledge every added crossing under --diff")
    audit.add_argument(
        "--policy", metavar="POLICY", default=None,
        help="boundary-policy gate (item 33): evaluate a policy file over the "
             "audit graph and REFUSE admission (nonzero) if any component "
             "reaches a capability it may not (allow/deny per component or "
             "realm, `tenants never reach each other`, the mcp/agent sandbox)")
    audit.add_argument(
        "--mcp-scope", action="append", default=[], metavar="COMPONENT",
        help="treat COMPONENT as MCP/agent-admitted so the policy's `mcp` "
             "sandbox allow-list applies to it (repeatable); `*` = every "
             "component")
    audit.add_argument(
        "--placement", metavar="PLACEMENT", default=None,
        help="a TOML/JSON placement map: also print the item-411 sandbox "
             "envelope per sandboxed process: the fs/net grant, the effective "
             "reach of each seam-served key, and the externs the [sandbox.needs] "
             "table vouches (claimed, unverified); and each model role's "
             "binding per host with the model bindings digest (item 515). "
             "Human output only.")
    audit.add_argument(
        "--deploy-map", metavar="MAP", default=None, dest="deploy_map",
        help="a deploy map (an item-56 placement map with per-process "
             "`[deploy]` tables): print one typed participant class per "
             "process (prepare-reversible, deferred-irreversible, "
             "recoverable-forward, compensable, irreversible, "
             "irreversible-needs-approval) derived from the declarations of "
             "the components that process holds, and REFUSE (nonzero) a plan "
             "that orders an irreversible-needs-approval participant before a "
             "participant that can still fail (issue #2725). Not with "
             "`--policy` or `--diff`.")
    # item 309: the replay-class view over the recovery surface.
    audit.add_argument(
        "--recovery", action="store_true", default=None,
        help="also print the item-309 recovery view: every inverse, deferred "
             "emission, and compensation with its replay class (free / fenced / "
             "human-finish) and idempotency register. Human output only.")
    # item 290: the confidence/evidence admission inputs, so the `--policy` gate
    # can see a component's item-293 evidence bundle. Absent unless the policy
    # carries evidence rules; a policy with none is byte-identical.
    audit.add_argument(
        "--evidence", metavar="DIR", default=None,
        help="a component entry directory holding an `evidence/` bundle (item "
             "293) for the single audited composition, so a `requires evidence` "
             "rule can threshold its recorded facts (item 290)")
    audit.add_argument(
        "--key", metavar="PATH", default=None,
        help="an attestation verification key, so `attestation valid` clauses "
             "verify against the rebuilt IR (item 290; keyless `valid` fails "
             "closed)")
    audit.add_argument(
        "--trusted-publisher", action="append", default=[], metavar="ID",
        dest="trusted_publisher",
        help="a publisher id in the operator trust set, for `publisher trusted` "
             "clauses (repeatable; item 290)")

    # item 441 / issue #120, S2: `revl goal audit` — the blind-spot report. A
    # pure function of a compiled IR (no session, no policy, no runtime): the
    # class-(c) capabilities the run reaches that the termination contract's own
    # cone does not observe (docs/design/458-termination-language-surface.md §7,
    # 441-goal-contracts.md §5.2).
    goal_cmd = sub.add_parser(
        "goal", help="termination-contract tools (item 441)")
    goal_sub = goal_cmd.add_subparsers(dest="goal_command", required=True)
    goal_audit = goal_sub.add_parser(
        "audit",
        help="the blind-spot report: the class-(c) capabilities this run "
             "reaches that no criterion in its contract observes")
    goal_audit.add_argument("files", nargs="+")
    goal_audit.add_argument("--json", action="store_true",
                            help="machine-readable output")

    # item 290: `revl policy evaluate` — the dry-run explain verb. Runs the SAME
    # `policy.evaluate` (one comparison site) and reports, per component, which
    # rules select it and which clauses pass/fail with the recorded fact vs the
    # threshold; never admits, refuses, or mutates.
    policy_cmd = sub.add_parser(
        "policy", help="boundary/evidence policy tools (item 33/290)")
    policy_sub = policy_cmd.add_subparsers(dest="policy_command", required=True)
    pol_eval = policy_sub.add_parser(
        "evaluate",
        help="dry-run: report per rule which clauses pass/fail and why "
             "(fact vs threshold), for a policy over a composition (item 290)")
    pol_eval.add_argument("policy_file", metavar="POLICY",
                          help="the boundary policy file (DSL or JSON)")
    pol_eval.add_argument("files", nargs="*", metavar="PROGRAM.rvl",
                          help="the composition source(s) to evaluate the "
                               "policy against")
    pol_eval.add_argument("--json", action="store_true",
                          help="machine-readable per-clause verdicts")
    # item 439 slice G8e: a COMPOSITION document argument is RESOLVED, not
    # compiled as a module, so the dry run reads the same audit graph `revl
    # audit --policy` gates over. Row provenance is recorded against the same
    # project root `revl composition` uses.
    pol_eval.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document argument: the project root row "
             "provenance and origins are recorded against (default: the "
             "working directory). Ignored for module arguments")
    pol_eval.add_argument("--component", metavar="NAME", default=None,
                          help="narrow the report to one component")
    pol_eval.add_argument("--evidence", metavar="DIR", default=None,
                          help="a component entry directory holding an "
                               "`evidence/` bundle for a bare-source component "
                               "(item 293)")
    pol_eval.add_argument("--registry", metavar="DIR", default=None,
                          help="evaluate a published registry entry instead of "
                               "a bare source (with --candidate)")
    pol_eval.add_argument("--candidate", metavar="NAME", default=None,
                          help="the registry entry name to evaluate")
    pol_eval.add_argument("--trusted-publisher", action="append", default=[],
                          metavar="ID", dest="trusted_publisher",
                          help="a publisher id in the operator trust set "
                               "(repeatable)")
    pol_eval.add_argument("--key", metavar="PATH", default=None,
                          help="an attestation verification key")
    pol_eval.add_argument("--mcp-scope", action="append", default=[],
                          metavar="COMPONENT",
                          help="treat COMPONENT as MCP/agent-admitted; `*` = "
                               "every component")
    pol_eval.add_argument("--recompute", action="store_true",
                          help="run the operator's OWN local producers (fault "
                               "sweep, inverse round-trip, cold gauntlet) "
                               "against the component in hand and grade THAT "
                               "dossier instead of the published bundle; each "
                               "facet is marked `recomputed` vs `published` "
                               "(item 290 §4)")

    # item 468 / issue #820: `revl simulate policy-diff OLD NEW --history WAL`
    # — the bounded preview a policy change over recorded history opens. It
    # reads the action set out of a WAL (the crossings the run declared through
    # `scope.caps`), decides each one through the two legs the capability
    # verdict reads, and prints the newly allowed and newly denied sets with a
    # blast radius bounded by the recorded action set itself. The legs it cannot
    # read decide by facts a WAL does not carry, so a pair whose surface moves
    # on one of them is undecided with the leg named, and no writer records the
    # declared scope at all, which makes the action set of a recorder-written
    # WAL empty and those records withheld rather than clean; a history it could
    # not read whole (a torn tail, or a recording that never committed) is
    # withheld the same way. It never admits,
    # refuses or mutates, and it is not `revl audit --diff` (that gate compares
    # two audit graphs for authority drift, with no policy on the path).
    simulate_cmd = sub.add_parser(
        "simulate",
        help="preview a policy change, or re-run a component change, over "
             "recorded history (item 468, issue #2713)")
    simulate_sub = simulate_cmd.add_subparsers(dest="simulate_command",
                                               required=True)
    sim_policy = simulate_sub.add_parser(
        "policy-diff",
        help="diff two boundary policies over the actions one recorded WAL "
             "carries: the newly allowed and newly denied action sets plus a "
             "blast radius bounded by that action set, with a pair whose leg "
             "surface moves reported undecided and a record no writer scoped "
             "withheld (as is a history read only in part)")
    sim_policy.add_argument(
        "old", metavar="OLD",
        help="the earlier boundary policy (DSL or JSON)")
    sim_policy.add_argument(
        "new", metavar="NEW",
        help="the later boundary policy, in the same accepted forms as OLD")
    sim_policy.add_argument(
        "--history", metavar="RUN.wal", required=True,
        help="the recorded history to diff the policies over (a WAL)")
    sim_policy.add_argument(
        "--composition", action="append", default=[], metavar="PROGRAM.rvl",
        help="the composition the run was compiled from (repeatable). Supplying "
             "it resolves the realms a realm-scoped rule decides by; without it "
             "every action such a rule selects is reported undecided")
    sim_policy.add_argument("--json", action="store_true",
                            help="machine-readable diff an agent can consume")
    sim_policy.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document passed to `--composition`: the "
             "project root row provenance and origins are recorded against "
             "(default: the working directory). Ignored for module arguments")

    # issue #2713: `revl simulate swap OLD NEW --history RUN.wal` re-runs the
    # recorded call outcomes of ONE component against a changed version. The
    # preflight runs nothing and names every missing fact (a history that is
    # not whole, a crossing whose outcome was never journalled, an absent
    # `determinism` record, a recorded method whose arguments are not on the
    # record, a component outside the pure subset); only a replayable history
    # is executed, offline, and the first returned value that moved is named
    # and stops the run. Every bound is a fact in the report rather than a
    # caveat, and the command dispatches no host call and mutates nothing.
    sim_swap = simulate_sub.add_parser(
        "swap",
        help="re-run the recorded outcomes of one component against a changed "
             "version: the preflight names every missing fact and runs nothing, "
             "then a pure component's recorded calls are re-executed offline "
             "and the first returned value that moved is named")
    sim_swap.add_argument(
        "old", metavar="OLD",
        help="the component version that produced the recording (a .rvl source)")
    sim_swap.add_argument(
        "new", metavar="NEW",
        help="the changed component version to re-run (same accepted form)")
    sim_swap.add_argument(
        "--history", metavar="RUN.wal", required=True,
        help="the recorded history to re-run (a WAL)")
    sim_swap.add_argument(
        "--component", default=None, metavar="NAME",
        help="the component to swap when OLD or NEW declares more than one "
             "(default: the only component either declares)")
    sim_swap.add_argument("--json", action="store_true",
                         help="machine-readable swap report an agent can consume")

    diff_cmd = sub.add_parser(
        "diff",
        help="semantic composition diff: the IR-level structural delta between "
             "two compositions (components added/removed/changed, emissions "
             "gained/lost, provide/require edges added/broken) — the PR-review "
             "tool for agent-generated compositions (docs/revl-diff.md)")
    diff_cmd.add_argument(
        "before", metavar="BEFORE",
        help="the earlier composition: a compiled IR/interchange JSON document "
             "(`revl compile -o` or `revl audit --json`) or a `.rvl` source")
    diff_cmd.add_argument(
        "after", metavar="AFTER",
        help="the later composition (same accepted forms as BEFORE)")
    diff_cmd.add_argument("--json", action="store_true",
                          help="machine-readable delta an agent can consume")

    # `revl changelog --from OLD --to NEW` (item 261) - the release note is
    # computed, not written. Its own two-input loader (like `diff`), so it is
    # routed before the shared single-source compile step.
    changelog_cmd = sub.add_parser(
        "changelog",
        help="derive a release note from the structural delta between two "
             "compositions: authority widenings and the item-64 semver bump "
             "lead, every line traces to a differ fact (item 261)")
    changelog_cmd.add_argument(
        "--from", dest="from_", metavar="OLD", required=True,
        help="the earlier composition: a compiled IR/interchange JSON document "
             "(`revl compile -o` or `revl audit --json`) or a `.rvl` source")
    changelog_cmd.add_argument(
        "--to", dest="to", metavar="NEW", required=True,
        help="the later composition (same accepted forms as --from)")
    changelog_cmd.add_argument(
        "--format", dest="format", choices=("markdown", "json", "plain"),
        default="markdown",
        help="the output form: `markdown` (the stable release-note skeleton, "
             "default), `json` (the structured document a registry or bot "
             "consumes), or `plain` (the skeleton with no Markdown markup)")
    changelog_cmd.add_argument("--json", action="store_true",
                               help="alias for `--format json`; the structured "
                                    "changelog document a registry or bot can "
                                    "consume")
    changelog_cmd.add_argument(
        "--no-semver", action="store_true",
        help="skip the interface-diff semver headline (structural + authority "
             "changelog only); implied when an input lacks the interface table")
    changelog_cmd.add_argument(
        "--current-version", metavar="X.Y.Z", default=None,
        help="the earlier composition's declared version; when given, the "
             "computed next version is printed in the headline")
    changelog_cmd.add_argument(
        "--title", metavar="TEXT", default=None,
        help="an opaque header line for the Markdown note (e.g. a version and "
             "date); never enters a derived line")

    # `revl update check|fetch|status` (docs/updates.md): the language-side
    # half of the update mechanism. It reads the release feed, verifies the
    # artifact against the manifest and stages it; applying a staged release to
    # a running composition is the operator MCP verb `revl_update_apply`.
    update = sub.add_parser(
        "update",
        help="check a GitHub release feed for a newer revl, verify the release "
             "and stage it (docs/updates.md); applying it to a running "
             "composition is the operator MCP surface")
    update_sub = update.add_subparsers(dest="update_command", required=True)
    update_check = update_sub.add_parser(
        "check",
        help="compare the running toolchain with the newest release on the "
             "channel; exit 10 when an update is available")
    _add_update_feed_arguments(update_check)
    update_check.add_argument("--json", action="store_true",
                              help="machine-readable report")
    update_fetch = update_sub.add_parser(
        "fetch",
        help="download, verify (sha256) and stage the newest release under the "
             "update home; nothing is compiled or executed")
    _add_update_feed_arguments(update_fetch)
    update_fetch.add_argument("--json", action="store_true",
                              help="machine-readable report")
    update_status = update_sub.add_parser(
        "status",
        help="what is running, what is staged, and what the update journal "
             "recorded")
    update_status.add_argument("--home", default=None, metavar="DIR",
                               help="update home (default $REVL_UPDATE_HOME or "
                                    "~/.revl/updates)")
    update_status.add_argument("--json", action="store_true",
                               help="machine-readable report")

    version_cmd = sub.add_parser(
        "version",
        help="derive the required semver bump from the interface diff against "
             "a previous composition (docs/derived-versioning.md)")
    version_cmd.add_argument("files", nargs="+")
    version_cmd.add_argument(
        "--against", metavar="PREV.json", default=None,
        help="a previous compiled composition document to diff against; the "
             "bump is a measurement of the change (produce one with `revl "
             "compile <sources> -o prev.json` or `--emit-manifest`)")
    version_cmd.add_argument(
        "--current-version", metavar="X.Y.Z", default=None,
        help="the previous composition's declared version; when given, the "
             "computed next version is printed too")
    version_cmd.add_argument("--json-diagnostics", action="store_true",
                             help="on rejection, print a structured diagnostic (code, "
                                  "guarantee, expected/actual, hint) instead of the "
                                  "human rendering")
    version_cmd.add_argument(
        "--emit-manifest", action="store_true",
        help="print the compiled composition document (the diff input a later "
             "`--against` reads) and exit, instead of deriving a bump")
    version_cmd.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document argument: the project root "
             "row provenance and origins are recorded against "
             "(default: the working directory). Ignored for module "
             "arguments")
    version_cmd.add_argument("--json", action="store_true",
                             help="machine-readable derivation")

    # issue #2685, first slice: plan one component version change against its
    # real consumers. Read-only: it composes the diff, version and
    # compatibility facts and changes nothing.
    migrate_cmd = sub.add_parser(
        "migrate",
        help="plan one component version change against its real consumers: "
             "which can move now, which need an adapter or a state hand-off, "
             "what authority widens, and whether the old version is removable "
             "(read-only; docs/commands-reference.md)")
    migrate_cmd.add_argument(
        "old", metavar="OLD",
        help="the old version of the component: a compiled composition "
             "document (`revl compile -o`) or a `.rvl` source")
    migrate_cmd.add_argument(
        "new", metavar="NEW",
        help="the new version of the component (same accepted forms as OLD)")
    migrate_cmd.add_argument(
        "--against", metavar="COMPOSITION", required=True,
        help="the compiled composition whose real consumers decide whether a "
             "migration is safe (`revl compile <sources> -o comp.json`); it "
             "must carry each consumer's required service, not just key lists, "
             "and must still run the old version")
    migrate_cmd.add_argument(
        "--policy", metavar="POLICY_FILE", default=None,
        help="a boundary policy file (docs/boundary-policy.md): evaluated over "
             "the composition as it would stand after the migration; a "
             "violation the migration introduces refuses it, an approval-"
             "required capability it reaches needs approval")
    migrate_cmd.add_argument(
        "--json", action="store_true",
        help="machine-readable plan an agent or a CI gate can consume")

    contract = sub.add_parser(
        "contract",
        help="federated contracts between sovereign compositions: export a "
             "consumer surface, or check a provider against a pinned one "
             "(docs/federation.md)")
    contract_sub = contract.add_subparsers(dest="contract_command", required=True)
    contract_export = contract_sub.add_parser(
        "export",
        help="project composition A's compiled IR into its consumer surface — "
             "the pinnable contract of everything A requires from a provider")
    contract_export.add_argument("files", nargs="+")
    contract_export.add_argument(
        "--consumer", metavar="LABEL", default=None,
        help="a name for the consumer, echoed into the artifact and its "
             "verdicts (defaults to none)")
    contract_check = contract_sub.add_parser(
        "check",
        help="does a provider's current manifest still satisfy a consumer's "
             "pinned surface? FAILs (nonzero) on a §5 drift that breaks it")
    contract_check.add_argument(
        "--consumer", metavar="A-pinned.json", required=True,
        help="the consumer surface a provider must satisfy (produce it with "
             "`revl contract export <A-sources>`)")
    contract_check.add_argument(
        "--provider", metavar="B", required=True, nargs="+",
        help="the provider's current composition: its .rvl sources (compiled "
             "here), or a single compiled manifest .json (`revl compile -o` / "
             "`revl version --emit-manifest`)")
    contract_check.add_argument("--json", action="store_true",
                                help="machine-readable verdict")

    erase = sub.add_parser(
        "erase-report",
        help="right-to-erasure evidence for one realm: in-process state gone "
             "(no-residue proof), boundary crossings compensated-vs-bare, and "
             "other realms provably untouched (docs/erase-report.md)")
    erase.add_argument("files", nargs="+")
    erase.add_argument("--realm", required=True, metavar="R",
                       help="the realm to report erasure evidence for")
    erase.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document argument: the project root "
             "row provenance and origins are recorded against "
             "(default: the working directory). Ignored for module "
             "arguments")
    erase.add_argument("--json", action="store_true",
                       help="machine-readable, versioned report document")
    erase.add_argument("--json-diagnostics", action="store_true",
                       help="on rejection, print a structured diagnostic (code, "
                            "guarantee, expected/actual, hint) instead of the "
                            "human rendering")
    erase.add_argument("--no-residue-proof", action="store_true",
                       help="skip the runtime teardown proof (static sections "
                            "only; use where the cordis runtime is unavailable)")
    erase.add_argument("--receipt-key", default=None, metavar="PATH",
                       dest="receipt_key",
                       help="sign a portable erasure receipt over this report "
                            "and embed it under `receipt` (roadmap item 472). "
                            "Falls back to REVL_ERASURE_KEY_FILE (a path) or "
                            "REVL_ERASURE_KEY (the secret); never hardcoded "
                            "(docs/design/472-retention-erasure-receipts.md)")
    erase.add_argument("--receipt-signer", default=None, metavar="NAME",
                       dest="receipt_signer",
                       help="the identity to record as the receipt's issuer, "
                            "so a verifier can tell who requested the erasure")

    # item 472: the erasure REQUEST, under a declared `retention` policy, and
    # the check on a receipt somebody presents. Separate from `erase-report`
    # because it is a different protocol over a different scope (a policy's
    # replicas and derivatives, not a realm's boundary crossings) and because
    # it must work on a composition the checker REFUSES: past a policy's
    # deadline, `G-RETAIN` is exactly why the erasure is being requested.
    retention_cmd = sub.add_parser(
        "retention-receipt",
        help="issue a signed erasure receipt under a declared `retention` "
             "policy, naming each in-scope replica and derivative, or "
             "--verify one somebody presents (roadmap item 472)")
    retention_cmd.add_argument(
        "files", nargs="*",
        help="the sources declaring the `retention` policy (parsed, not "
             "compiled: past its deadline the composition no longer admits, "
             "which is when the erasure request is made)")
    retention_cmd.add_argument(
        "--policy", default=None, metavar="NAME",
        help="the `retention <NAME> { ... }` the request is made under")
    retention_cmd.add_argument(
        "--requester", default=None, metavar="WHO",
        help="who is requesting the deletion; must be one of the policy's own "
             "`deleters` or the request is refused rather than signed")
    retention_cmd.add_argument(
        "--replica", action="append", default=[], metavar="TOKEN[@RESIDENCE]",
        help="one copy of the retained data the system knows about; repeatable")
    retention_cmd.add_argument(
        "--derivative", action="append", default=[],
        metavar="NAME=CLASS[@RESIDENCE]",
        help="one value made from the retained data (summary, index, "
             "embedding, backup, export, cache); repeatable. A class the "
             "policy does not cover is reported `not-covered` and explicitly "
             "not claimed erased")
    retention_cmd.add_argument(
        "--inventory", default=None, metavar="PATH",
        help='an operator enumeration as JSON: {"replicas": [...], '
             '"derivatives": [...]}, for the rows a command line cannot carry')
    retention_cmd.add_argument(
        "--receipt-key", default=None, metavar="PATH", dest="receipt_key",
        help="the signing key file. Falls back to REVL_ERASURE_KEY_FILE (a "
             "path) or REVL_ERASURE_KEY (the secret); never hardcoded, so a "
             "receipt is never signed with a secret the tree assumed")
    retention_cmd.add_argument(
        "--signer", default=None, metavar="NAME",
        help="the identity recorded INSIDE the signed body as the issuer")
    retention_cmd.add_argument(
        "--issued-at", default=None, metavar="INSTANT", dest="issued_at",
        help="the RFC-3339 instant to stamp the receipt with, so an issue is "
             "reproducible; defaults to now")
    retention_cmd.add_argument(
        "--verify", default=None, metavar="PATH",
        help="check a receipt somebody presented instead of issuing one. Fail "
             "closed: a receipt this process cannot check is REFUSED (exit 1), "
             "never reported valid")
    retention_cmd.add_argument("--json", action="store_true",
                               help="machine-readable receipt or verdict")

    # issue #2757: signed, chained receipts for consequential actions. Two
    # verbs that point in opposite directions: export signs a session's
    # actions, verify checks a chain somebody presents. Routed before the
    # shared compile step because both read a JSON document, not `.rvl`.
    receipts_cmd = sub.add_parser(
        "receipts",
        help="export a session's consequential actions as a signed receipt "
             "chain, or verify one somebody presents (issue #2757)")
    receipts_sub = receipts_cmd.add_subparsers(
        dest="receipts_command", metavar="{export,verify}")
    receipts_export = receipts_sub.add_parser(
        "export", help="sign a receipt per action and chain them")
    receipts_source = receipts_export.add_mutually_exclusive_group(required=True)
    receipts_source.add_argument(
        "--actions", default=None, metavar="FILE",
        help='a JSON document of actions: a bare list or {"actions": [...], '
             '"session_verdict": "committed"|"aborted"}')
    receipts_source.add_argument(
        "--wal", default=None, metavar="FILE",
        help="derive the actions from a write-ahead log (`revl run --wal`): "
             "every emission crossing, every settled deferred emission and "
             "every approval spend, in the order the log recorded them. "
             "Needs --worker")
    receipts_export.add_argument(
        "--worker", default=None, metavar="NAME",
        help="with --wal: the identity the receipts attribute the actions to "
             "(the log holds none)")
    receipts_export.add_argument(
        "--task", default=None, metavar="NAME",
        help="with --wal: the task the actions belong to (default: the "
             "session name)")
    receipts_export.add_argument(
        "--policy-digest", default=None, metavar="HEX", dest="policy_digest",
        help="with --wal: the 64-hex digest of the policy in force, bound as "
             "given; omitted means the run had none")
    receipts_export.add_argument(
        "--session", required=True, metavar="NAME",
        help="the session the chain belongs to (one session per chain)")
    receipts_export.add_argument(
        "--session-verdict", default=None, metavar="VERDICT",
        # mirrors action_receipt.SESSION_VERDICTS; kept a literal so parser
        # assembly stays import-light
        choices=("committed", "aborted"),
        help="the session's verdict, bound into every receipt. With --actions "
             "the default is committed; with --wal it is read from the log "
             "(`commit-approved` or an `aborted` marker) and a log that says "
             "neither is refused until this is given")
    receipts_export.add_argument(
        "--key", action="append", default=[], metavar="PATH",
        help="the signing key file. Falls back to REVL_RECEIPT_KEY_FILE (a "
             "path) or REVL_RECEIPT_KEY (the secret); never hardcoded")
    receipts_export.add_argument(
        "--salt", default=None, metavar="HEX",
        help="the 64-hex commitment salt; random when omitted")
    receipts_export.add_argument(
        "--out", default=None, metavar="FILE",
        help="write the chain here instead of stdout")
    receipts_verify = receipts_sub.add_parser(
        "verify", help="check a receipt chain, fail closed")
    receipts_verify.add_argument("file", metavar="CHAIN",
                                 help="the chain document to check")
    receipts_verify.add_argument(
        "--key", action="append", default=[], metavar="PATH",
        help="a verification key; repeat to check a chain that spans a key "
             "rotation. Falls back to REVL_RECEIPT_KEY_FILE / REVL_RECEIPT_KEY")
    receipts_verify.add_argument("--json", action="store_true",
                                 help="machine-readable verdict")

    plan_cmd = sub.add_parser(
        "plan", help="dry run for admission: the delta a swap would produce, without applying it")
    plan_cmd.add_argument("files", nargs="+")
    plan_cmd.add_argument("--manifest", default=None,
                          help="compiled IR document of the RUNNING composition "
                               "(as written by `revl compile -o`); omit for a cold start")
    plan_cmd.add_argument("--replacing", action="append", default=[], metavar="NAME",
                          help="a running component withdrawn in this admission "
                               "(renames); repeatable")
    plan_cmd.add_argument("-o", "--output", default=None, metavar="change.plan",
                          help="serialize an EXECUTABLE plan artifact to this path "
                               "(basis for drift, ordered ops, resulting IR) — "
                               "apply it with `revl apply` (docs/apply.md)")
    plan_cmd.add_argument("--json", action="store_true", help="machine-readable output")

    apply_cmd = sub.add_parser(
        "apply", help="execute a `revl plan -o` artifact against a live composition: "
                      "drift-refuse, verify each step, roll back on failure (docs/apply.md)")
    apply_cmd.add_argument("plan", metavar="change.plan",
                           help="a plan artifact written by `revl plan -o`")
    apply_cmd.add_argument("--against", default=None, metavar="RUNNING.json",
                           help="boot this composition as the live pre-state instead "
                                "of the plan's own — drift is refused if it differs "
                                "from the plan's basis")
    apply_cmd.add_argument("--json", action="store_true", help="machine-readable output")

    undo_cmd = sub.add_parser(
        "undo", help="operator undo: replay a generation history and return to an "
                     "earlier generation THROUGH THE GATE (docs/generation-history.md)")
    undo_cmd.add_argument("history", metavar="history.json",
                          help="a revl.generation-history document (the session's "
                               "history export): the retained generation snapshots")
    undo_cmd.add_argument("--to", type=int, default=None, metavar="GEN",
                          help="a recorded generation number to return to; omit to "
                               "undo to the immediately previous generation (N−1)")
    undo_cmd.add_argument("--json", action="store_true", help="machine-readable output")

    canary_cmd = sub.add_parser(
        "canary",
        help="progressive delivery for one slice: run a candidate on a "
             "designated realm, compare recorded worlds (replay), prove the "
             "revert clean — the other tenants untouched (docs/verified-canary.md)")
    canary_cmd.add_argument("files", nargs="+",
                            help="the running (baseline) composition's .rvl files")
    canary_cmd.add_argument("--candidate", action="append", required=True, metavar="FILE",
                            help="the successor generation of the slice's provider; "
                                 "repeatable")
    canary_cmd.add_argument("--slice", required=True, metavar="REALM",
                            help="the designated slice — a named realm (a tenant, "
                                 "a sandbox)")
    canary_cmd.add_argument("--provider", default=None, metavar="COMPONENT",
                            help="the slice's provider to canary (only needed when "
                                 "the realm serves several)")
    canary_cmd.add_argument("--promote-to", default=None, metavar="BACKEND",
                            help="report a promote (= swap the remainder) admission "
                                 "verdict for this tier")
    canary_cmd.add_argument("--json", action="store_true",
                            help="machine-readable, versioned report document")
    canary_cmd.add_argument("--no-residue-proof", action="store_true",
                            help="skip the runtime teardown proof (static survivors "
                                 "proof only; use where cordis is unavailable)")

    promote_cmd = sub.add_parser(
        "promote",
        help="decide a promotion from RECORDED evidence: read a declared plan "
             "and a recorded shadow window, run the composition -> schedule -> "
             "gate walk over them, print the verdict (issue #1192, "
             "docs/design/558-shadow-scheduling.md). Decides; does not land")
    promote_cmd.add_argument("files", nargs="+",
                             help="the running (incumbent) composition's .rvl "
                                  "files; the window's worlds are derived from "
                                  "these and the candidate generation")
    promote_cmd.add_argument("--candidate", action="append", required=True,
                             metavar="FILE",
                             help="the successor generation of the slice's "
                                  "provider; repeatable")
    promote_cmd.add_argument("--plan", required=True, metavar="PLAN.json",
                             help="the declared plan document (revl.shadow-plan): "
                                  "the roles, the authority diff, the layer "
                                  "classes and the stated threshold the "
                                  "promotion is judged against")
    promote_cmd.add_argument("--window", required=True, metavar="WINDOW.json",
                             help="the recorded shadow window document "
                                  "(revl.shadow-window): the schedule, the "
                                  "accumulated crossings and both sides' sealed "
                                  "model-decision records")
    promote_cmd.add_argument("--evidence-key", default=None, metavar="PATH",
                             help="the model-decision evidence key, for checking "
                                  "the window's seals. Omit to run without one: "
                                  "an unverifiable record is REFUSED, never "
                                  "admitted unchecked")
    promote_cmd.add_argument("--json", action="store_true",
                             help="machine-readable, versioned verdict document")


    query = sub.add_parser(
        "query", help="ask the composition a question (docs/queries.md)")
    query_sub = query.add_subparsers(dest="query_command", required=True)
    for name, metavar, helptext in (
        ("emits-to", "TARGET",
         "who emits to a service key, `key.method`, service or extern?"),
        ("withdraw", "COMPONENT",
         "what breaks if this component is withdrawn (the reactive cascade)?"),
        ("depends-on", "TARGET", "who depends on a provision key or service?"),
        ("reaches", "COMPONENT",
         "the transitive boundary surface of one component"),
        ("drift", "SERVICE",
         "which providers and call sites a service interface change implicates"),
    ):
        sub_cmd = query_sub.add_parser(name, help=helptext)
        sub_cmd.add_argument("target", metavar=metavar)
        sub_cmd.add_argument("files", nargs="+")
        sub_cmd.add_argument("--json", action="store_true",
                             help="machine-readable output")
        sub_cmd.add_argument("--json-diagnostics", action="store_true",
                             help="on rejection, print a structured diagnostic (code, "
                                  "guarantee, expected/actual, hint) instead of the "
                                  "human rendering")
        sub_cmd.add_argument(
            "--root", default=None, metavar="DIR",
            help="with a COMPOSITION document argument: the project root "
                 "row provenance and origins are recorded against "
                 "(default: the working directory). Ignored for module "
                 "arguments")
        if name == "drift":
            sub_cmd.add_argument("--gains", action="append", default=[],
                                 metavar="METHOD",
                                 help="a method the service would gain (repeatable)")
            sub_cmd.add_argument("--loses", action="append", default=[],
                                 metavar="METHOD",
                                 help="a method the service would lose (repeatable)")

    # historical mode (docs/queries.md §9): the same envelope, over a RECORDED
    # run instead of a static IR. These read files, not source, so they sit
    # outside the compile-from-source loop above. (Live mode is session-bound —
    # it has no one-shot CLI entry; use the MCP `revl_live_query` tool.)
    between = query_sub.add_parser(
        "emitted-between",
        help="which emissions crossed between steps X and Y (a recorded replay "
             "timeline JSON)?")
    between.add_argument("--timeline", required=True, metavar="FILE",
                         help="a replay recording JSON (a `revl_timeline` dump)")
    between.add_argument("--from", dest="frm", type=int, required=True,
                         metavar="X", help="first step index (inclusive)")
    between.add_argument("--to", type=int, required=True, metavar="Y",
                         help="last step index (inclusive)")
    between.add_argument("--component", default=None,
                         help="restrict to one component; omit for all")
    between.add_argument("--json", action="store_true",
                         help="machine-readable output")

    touched = query_sub.add_parser(
        "touched",
        help="everything a component touched during its life (item-27 lifecycle "
             "trace + optional replay recording)")
    touched.add_argument("component", metavar="COMPONENT")
    touched.add_argument("--trace", default=None, metavar="FILE",
                         help="an item-27 lifecycle JSONL (`revl run --trace`) "
                              "for the load/withdraw span")
    touched.add_argument("--timeline", default=None, metavar="FILE",
                         help="a replay recording JSON for the effects/emissions")
    touched.add_argument("--json", action="store_true",
                         help="machine-readable output")

    fmt = sub.add_parser("fmt", help="canonically format .rvl sources (IR-equivalence gated)")
    fmt.add_argument(
        "--migrate",
        action="store_true",
        help="rewrite 1.x `$` interpolation to backtick templates instead of formatting",
    )
    fmt.add_argument(
        "--check",
        action="store_true",
        help="do not write; exit nonzero if any file is not already canonical",
    )
    fmt.add_argument("files", nargs="+")
    fmt.add_argument(
        "-o",
        "--output",
        default=None,
        help="write the result to this path instead of in place (single input)",
    )

    quarantine = sub.add_parser(
        "quarantine",
        help="prove an untrusted Str-surface candidate in the wasm sandbox "
             "(item 45): grade it with the gauntlet, then run its lifecycle + "
             "fault battery as a standard component under wasmtime — where an "
             "escape is a trap, not an incident")
    quarantine.add_argument("files", nargs="+")
    quarantine.add_argument("--json", action="store_true",
                            help="machine-readable report")
    quarantine.add_argument(
        "--service", default=None, metavar="NAME",
        help="WIT interface name to group the candidate's Str-surface functions "
             "under (default: the sole declared service, else `Candidate`)")
    quarantine.add_argument(
        "--policy", default=None, metavar="POLICY",
        help="a boundary policy (item 33): with `quarantine required`, the "
             "admission decision reports whether the candidate is admissible")
    quarantine.add_argument(
        "--require-runtime", action="store_true",
        help="fail (exit 3) instead of exiting 0 when wasm-tools/wasmtime are "
             "absent, so the substrate battery could not actually run")

    # `revl analyze` — Petri-net reachability liveness (roadmap item 438,
    # docs/analyze-liveness.md). Report-only: derives a net from the composition
    # IR (provisions as places, activations as transitions) and searches for a
    # reachable dead state, naming the stranded activation. Own additive block.
    analyze = sub.add_parser(
        "analyze",
        help="liveness: derive a Petri net from the composition and report any "
             "reachable deadlock (report-only; docs/analyze-liveness.md)")
    analyze.add_argument(
        "files", nargs="*",
        help="composition source(s) to compile and analyze")
    analyze.add_argument(
        "--ir", metavar="DOC.json", default=None,
        help="analyze a precompiled composition IR document instead of "
             "compiling sources (the analyzed unit is the IR, item 426)")
    analyze.add_argument("--json", action="store_true",
                         help="machine-readable output")
    analyze.add_argument(
        "--max-states", type=int, default=20000, metavar="N",
        help="bounded-BFS state cap: a search that hits it reports "
             "INCONCLUSIVE, never a false 'no deadlock' (item 418)")
    analyze.add_argument(
        "--max-tokens", type=int, default=64, metavar="N",
        help="per-place token cap; exceeding it flags possible unboundedness")

    test = sub.add_parser("test", help="compile and run `test` blocks")
    test.add_argument("files", nargs="+")
    test.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document argument: the project root "
             "row provenance and origins are recorded against "
             "(default: the working directory). Ignored for module "
             "arguments")
    # selection and reporting (issue #843): `--list` answers "which tests does
    # this compilation collect" (the half of the liveness question that had no
    # answer at all) and `--filter` gives a targeted inner loop without
    # compiling a reduced file set, which is not viable in a composition whose
    # components do not stand alone. Both are selection only: no guarantee is
    # weakened and a command line without them is unchanged.
    test.add_argument(
        "--list", action="store_true", dest="list_tests",
        help="print every collected test name and execute nothing; a query, so "
             "the mode flags (--sweep / --mock-requires / --schedule-*) do not "
             "apply to it. Combined with --filter, list only the selection "
             "(issue #843)")
    test.add_argument(
        "--filter", metavar="PATTERN", default=None,
        help="run only the collected test units whose name contains PATTERN "
             "(a plain substring, not a regex); a PATTERN that selects nothing "
             "exits 2 with a message, never a silent green; a tier the "
             "selection leaves with no unit it runs (prop test / fault test "
             "are py-tier-only) reports a skip with the reason, never a pass "
             "(issue #843)")
    test.add_argument("--backend", default="py",
                      type=tier_type(None, extra=("all",)),
                      metavar=tier_metavar(None, ("all",)),
                      help="tier to run the `test` blocks on (default: py); "
                           "`all` runs every tier whose toolchain is present")
    test.add_argument("--sweep", action="store_true",
                      help="fault sweep: inject failure at every step of every "
                           "component and check L-Raise / no-residue / LIFO / "
                           "siblings at each (py tier). With `--backend all`, "
                           "sweep every runtime whose toolchain is present and "
                           "assert they agree — residue-free on every tier "
                           "(docs/fault-tests.md §10)")
    test.add_argument("--mock-requires", action="store_true",
                      help="run every `lifecycle test` in mock world: each unmet "
                           "`requires` is filled by an auto-generated mock provider "
                           "(item-37-typed, seeded; emissions recorded-not-crossed), "
                           "so a consumer boots with zero real providers "
                           "(py tier; docs/auto-mocks.md)")
    test.add_argument("--schedule-seed", type=int, default=None, metavar="SEED",
                      help="schedule testing: replay one seeded interleaving of "
                           "the composition's concurrent lifecycle steps and "
                           "check residue / deadlock / stable-final-state / "
                           "teardown / use-after-withdrawal — reproducible from "
                           "the seed (py tier; docs/design/295-schedule-testing.md)")
    test.add_argument("--schedule-seeds", type=int, default=None, metavar="N",
                      help="schedule testing: sample N seeded interleavings "
                           "(a random walk over the schedule space) plus the "
                           "canonical sequential baseline, and report any "
                           "interleaving that violates a property (py tier; "
                           "docs/design/295-schedule-testing.md)")
    test.add_argument("--fault-profile", type=int, default=None, metavar="SEED",
                      dest="fault_profile",
                      help="fault profile: inject a seeded list of fault events "
                           "drawn from the sweep points, judge each like the "
                           "sweep, and print the seed, every injected fault and "
                           "the unclassified count; the same seed injects the "
                           "same sequence (py tier; docs/fault-tests.md, issue "
                           "#2728)")
    test.add_argument("--fault-profile-events", type=int, default=None,
                      metavar="N", dest="fault_profile_events",
                      help="with --fault-profile: how many fault events to draw "
                           "(default 8; a composition with fewer sweep points "
                           "gets all of them)")
    test.add_argument("-v", "--verbose", action="store_true",
                      help="print one PASS/FAIL line per test with its duration "
                           "(the py tier already prints one line per test; -v "
                           "adds the per-test timing)")
    test.add_argument("--json-diagnostics", action="store_true",
                      help="on rejection, print a structured diagnostic (code, guarantee, "
                           "expected/actual, hint) instead of the human rendering")
    test.add_argument("--report", choices=("json", "tap"), default=None,
                      help="machine-readable per-test report (name/status/"
                           "duration) on the py tier, instead of the human "
                           "summary")

    mcp = sub.add_parser("mcp", help="MCP bridge: serve the compiler, or project services <-> tools")
    mcp_sub = mcp.add_subparsers(dest="mcp_command", required=True)
    mcp_serve = mcp_sub.add_parser("serve", help="run the compiler as an MCP server (stdio)")
    mcp_serve.add_argument("--files", nargs="*", default=None,
                           help="optional default composition for tools called without one")
    # composition persistence (docs/persistence.md): boot the live session
    # from a snapshot so an evolved composition survives a restart. The
    # snapshot is re-admitted through the gate, never trusted blindly.
    mcp_serve.add_argument("--restore", default=None, metavar="SNAPSHOT.json",
                           help="re-admit a revl_snapshot document into the session "
                                "before serving (self-evolution across a restart)")
    # operator capabilities (docs/operator-capabilities.md, item 55): scope the
    # session's management verbs to one operator's grants. Opt-in — omit for
    # today's ungated behaviour.
    mcp_serve.add_argument("--operator-profile", default=None, metavar="PROFILE",
                           help="bound the management verbs this session may call "
                                "(swap/unload/restore/undo/edit/load/snapshot) to "
                                "an operator's declared grants (item 55); a DSL or "
                                "JSON file. Omit for ungated (root over transport)")
    mcp_serve.add_argument("--operator", default=None, metavar="TOKEN",
                           help="which operator in the profile this session runs "
                                "as (its session token); optional when the profile "
                                "declares exactly one operator")
    # boundary policy (item 33) for the served session: bounds the agent
    # sandbox and, with `leases enforced`, promotes the item-61 component-lease
    # advisory to an admission refusal. Opt-in — omit for advisory-only leases.
    mcp_serve.add_argument("--policy", default=None, metavar="POLICY",
                           help="a boundary-policy file (item 33) bound to this "
                                "session: its `mcp` sandbox bounds admitted agent "
                                "code, and `leases enforced` refuses a swap that "
                                "would replace a component another operator leases "
                                "(item 61). Omit for advisory-only leases")
    # auto-approve policy (item 246): the second orthogonal gate. `auto` proceeds
    # silently on class (a) (witnessed-revertible), enumerates class (b) (deferred)
    # at commit, and prompts per call on class (c) (an irreversible emission with
    # no checked inverse). Issue #1706: `auto` is the DEFAULT, and the identity
    # that raised a ticket cannot approve it. `advisory` is the pre-#1706 `auto`
    # (the raiser may approve), and `off` the pre-#1706 default: no policy, so a
    # class-(c) crossing fires unprompted.
    mcp_serve.add_argument("--approval-policy", default=None, metavar="MODE",
                           choices=("auto", "advisory", "off"),
                           help="the effect-class approval gate (item 246). `auto` "
                                "(the default): class (a) witnessed crossings with "
                                "an inverse proceed, class (b) deferred emissions "
                                "wait for commit, class (c) emissions return a "
                                "ticket and fire nothing, and the identity that "
                                "raised a ticket cannot approve it (issue #1706). "
                                "`advisory`: the same gate, but the raiser may "
                                "approve its own ticket (what `auto` meant before "
                                "issue #1706). `off`: no gate, so a class-(c) "
                                "crossing fires unprompted (the default before "
                                "issue #1706)")
    # roadmap 425 F3 / 427 F5: whether an approved crossing's CALLER-SUPPLIED
    # resource value (`host=`, `path=`, `table=`) is written into the durable
    # cross-session approval WAL. Defaults to `withheld` — an operator who never
    # reads this flag does not silently persist somebody else's values in
    # plaintext; `bound` opts into recording them, which is what lets the
    # distiller fold a series of approvals into a rule that NAMES the target
    # (item 251's N1). The ticket discloses that a target is caller-supplied
    # under both, so the operator's yes is informed either way.
    mcp_serve.add_argument("--approval-record-values", default="withheld",
                           choices=("bound", "withheld"),
                           help="whether an approved class-(c) crossing's "
                                "caller-supplied resource value is recorded in "
                                "the durable approval log. `withheld` (default) "
                                "records it as UNRECORDED, keeping caller values "
                                "out of the cross-session WAL; the cost is that "
                                "such approvals no longer fold into a distilled "
                                "rule. `bound` records it verbatim so a rule can "
                                "name the target (item 251 N1). An author-written "
                                "literal target is recorded under both")
    # authoring trust: whether the AGENT driving this server may author host
    # code, and what filesystem it may name. Defaults CLOSED — an inline `@py`
    # body sent to revl_load/check/swap used to compile and RUN as host Python
    # with no operator in the loop (docs/mcp-bridge.md, items 329/334).
    mcp_serve.add_argument("--author-trust", default="untrusted",
                           choices=("untrusted", "trusted"),
                           help="how much to trust the agent on the other end as "
                                "an AUTHOR. `untrusted` (default) compiles its "
                                "source under the item-329 untrusted-author "
                                "profile: it may compose granted services but may "
                                "neither declare nor reach an `extern`/host block. "
                                "`trusted` lets it author host code, and stamps "
                                "every class-(c) ticket with the unreviewed host "
                                "bodies a yes would also run")
    mcp_serve.add_argument("--attempt-limit", type=_attempt_limit, default=None,
                           metavar="N",
                           help="the attempt budget for the check/admit loop "
                                "(issue #2690): a refusal from revl_check or "
                                "revl_admit carries `attempt` and, when this "
                                "is set, `attemptsRemaining`. Omit for no "
                                "limit, in which case no `attemptsRemaining` "
                                "is reported. Advisory only: the budget never "
                                "changes admission")
    mcp_serve.add_argument("--provider", action="append", default=[],
                           metavar="MODULE.rvl",
                           help="an OPERATOR-sanctioned host-code module the "
                                "untrusted agent may compose the services of "
                                "(repeatable). The granted-providers map item "
                                "334's `Gate.propose` uses: the operator writes "
                                "the host body, the agent wires it")
    mcp_serve.add_argument("--grant", action="append", default=[],
                           metavar="SERVICE",
                           help="a service name an admitted turn may reach "
                                "(repeatable). Naming any turns on the item-329 "
                                "reach allowlist; omit them all and reach is not "
                                "bounded by this flag")
    mcp_serve.add_argument("--bind-realm", action="append", default=[],
                           metavar="NAME=REALM",
                           help="bind the realm placeholder `realm(?NAME)` to "
                                "REALM for every source this server admits "
                                "(repeatable, issue #1728). An untrusted agent may "
                                "not name a realm (G9); it may write a placeholder, "
                                "and only this operator flag says which realm it "
                                "is. An unbound placeholder is refused by name")
    mcp_serve.add_argument("--root", action="append", default=[], metavar="DIR",
                           help="a directory the agent's path arguments (`files`, "
                                "`candidateFiles`, `baselineFiles`, `traceFile`, "
                                "`registry`) may name (repeatable). Defaults to "
                                "the directory the server was started in; anything "
                                "outside is refused before it is read")
    mcp_serve.add_argument("--print-config", action="store_true",
                           help="print the MCP client config block (an absolute "
                                "interpreter that can import revl and cordis, and "
                                "the module invocation) and exit without serving "
                                "(issue #2281)")
    # the operator update surface (docs/updates.md): off unless enabled here.
    # The flags are the grant: a caller over the transport cannot point the
    # session at another repository, token or staging directory.
    mcp_serve.add_argument("--update", action="store_true",
                           help="enable the operator update surface: "
                                "revl_update_check/apply/status/rollback may "
                                "read the configured release feed and apply a "
                                "verified release to the running composition")
    mcp_serve.add_argument("--update-repo", default="inso1337/revl",
                           metavar="OWNER/NAME",
                           help="the release feed repository (default "
                                "inso1337/revl)")
    mcp_serve.add_argument("--update-project", default=None, metavar="NAME",
                           help="the project name the release manifest must "
                                "declare (default: the feed repository name)")
    mcp_serve.add_argument("--update-channel", default="stable",
                           choices=("stable", "prerelease"),
                           help="release channel (default stable)")
    mcp_serve.add_argument("--update-token-env", default="REVL_UPDATE_TOKEN",
                           metavar="VAR",
                           help="the environment variable holding a GitHub token "
                                "for a private feed (default "
                                "REVL_UPDATE_TOKEN)")
    mcp_serve.add_argument("--update-home", default=None, metavar="DIR",
                           help="update home for staged releases and the "
                                "journal (default $REVL_UPDATE_HOME or "
                                "~/.revl/updates)")
    mcp_serve.add_argument("--update-api-base", default=None, metavar="URL",
                           help="GitHub REST base for a mirror (default "
                                "$REVL_UPDATE_API_BASE or "
                                "https://api.github.com)")
    mcp_serve.add_argument("--update-trust-tags", action="store_true",
                           help="accept a release with no manifest (tag "
                                "fallback) as applicable; such a release has no "
                                "declared sha256 and is never applied "
                                "automatically")
    mcp_serve.add_argument("--update-trust-unsigned", action="store_true",
                           help="accept a networked release manifest that "
                                "carries no signature at all (UPDATE_UNSIGNED "
                                "otherwise); a manifest that does carry a "
                                "signature is still verified, and the accepted "
                                "manifest is as authentic as the channel that "
                                "served it")
    mcp_serve.add_argument("--update-allow-consent", action="append", default=[],
                           choices=UPDATE_OPERATOR_CONSENTS, metavar="NAME",
                           help="honour this consent flag from "
                                "revl_update_apply, repeated for each: "
                                + ", ".join(UPDATE_OPERATOR_CONSENTS) +
                                ". Without a grant the caller passing the flag "
                                "is refused (UPDATE_CONSENT_NOT_GRANTED); "
                                "force needs none")
    mcp_serve.add_argument("--update-replacing", action="append", default=[],
                           metavar="COMPONENT",
                           help="a provider the release takes over, repeated "
                                "for each (the same `replacing` a provider "
                                "swap needs; omit for a whole-composition "
                                "release)")
    mcp_serve.add_argument("--all-tools", action="store_true",
                           help="advertise every verb in tools/list, not only the "
                                "core tier plus revl_verbs (also: "
                                "REVL_MCP_ALL_TOOLS=1). Every verb is reachable "
                                "without it: revl_verbs takes name and args and "
                                "calls that verb")
    _add_mcp_http_arguments(mcp_serve)
    _add_profile_settle_argument(mcp_serve)
    # issue #2990: the server's own attestation. Opt-in: no key, no record, and
    # the historical trust-by-address mode is unchanged for a client with no pin.
    mcp_serve.add_argument("--attestation-key", default=None, metavar="PATH",
                           help="sign this server's identity and tool manifest "
                                "with the private key in PATH (a revl peer "
                                "identity file), so a client that pinned the "
                                "public half can verify who answered and which "
                                "tool list it serves")
    mcp_serve.add_argument("--attestation-server-id",
                           default="revl-mcp-serve", metavar="ID",
                           help="the server id the attestation names (default: "
                                "revl-mcp-serve)")
    mcp_serve.add_argument("--attestation-ttl", type=float, default=3600.0,
                           metavar="SECONDS",
                           help="how long one attestation is valid (default: "
                                "3600); an expired record is refused")
    mcp_serve.add_argument("--attestation-pin-out", default=None, metavar="PATH",
                           help="write the public pin for this server's current "
                                "tool manifest to PATH, for `revl mcp proxy "
                                "--attestation-pin`")
    mcp_schema = mcp_sub.add_parser("schema",
                                    help="project provided services to MCP tool definitions")
    mcp_schema.add_argument("files", nargs="+")
    mcp_schema.add_argument("--composition", default="revl", help="tool-name prefix")
    mcp_import = mcp_sub.add_parser("import",
                                    help="turn an MCP tools/list manifest into revl source")
    mcp_import.add_argument("manifest", help="JSON file: a tools/list result (or {\"tools\": [...]})")
    mcp_import.add_argument("--service", default="Imported", help="generated service name")
    mcp_import.add_argument("--key", default="imported", help="provision key")
    mcp_import.add_argument("--backend", default="ts",
                            type=tier_type(("ts", "py")),
                            metavar=tier_metavar(("ts", "py")),
                            help="host block backend for the generated externs")
    mcp_import.add_argument("--undo", action="append", default=[],
                            metavar="TOOL=INVERSE[:result]",
                            help="declare INVERSE as the tool that reverts TOOL, "
                                 "making TOOL `witnessed` (repeatable). INVERSE "
                                 "receives TOOL's arguments, or with `:result` its "
                                 "structuredContent. Your assertion, not the server's")
    mcp_import.add_argument("-o", "--output", default=None, help="output path (default: stdout)")
    # `revl mcp proxy` (issue #1463, docs/mcp-proxy.md): gate an existing MCP
    # server with the surface `revl mcp import` derives, no .rvl written.
    mcp_proxy = mcp_sub.add_parser(
        "proxy", help="gate an existing MCP server: classify its tools as `revl mcp "
                      "import` does and enforce approval, WAL and undo at call time")
    mcp_proxy.add_argument("upstream", nargs=argparse.REMAINDER,
                           metavar="-- COMMAND [ARG ...]",
                           help="the upstream MCP server to spawn, spoken to over "
                                "its stdio")
    mcp_proxy.add_argument("--undo", action="append", default=[],
                           metavar="TOOL=INVERSE[:result]",
                           help="declare INVERSE as the upstream tool that reverts "
                                "TOOL (repeatable): TOOL becomes `witnessed`, runs "
                                "without a prompt, and is reverted on abort. INVERSE "
                                "receives TOOL's arguments, or with `:result` its "
                                "structuredContent")
    mcp_proxy.add_argument("--trust-read-only-hints", action="store_true",
                           help="admit a tool whose uncontradicted `readOnlyHint: "
                                "true` revl cannot check, without a prompt. By "
                                "default the proxy does not trust an unchecked "
                                "claim and gates the tool like any emission")
    mcp_proxy.add_argument("--upstream-timeout", type=float, default=120.0,
                           metavar="SECONDS",
                           help="how long to wait for one upstream answer "
                                "(default: 120)")
    mcp_proxy.add_argument("--attestation-pin", default=None, metavar="PATH",
                           help="pin the upstream's identity and tool manifest "
                                "to these signed digests (issue #2990): the "
                                "proxy refuses an upstream whose attestation "
                                "does not verify under the pinned key, and a "
                                "tool that changed after the pin, by name. "
                                "Without a pin the upstream is trusted by "
                                "address, as before")
    mcp_proxy.add_argument("--wal", default=None, metavar="PATH",
                           help="the session write-ahead log (default: the "
                                "per-user state directory)")
    mcp_proxy.add_argument("--operator-profile", default=None, metavar="PROFILE",
                           help="an operator profile (item 55); grant `approve` "
                                "only to the human, or the agent can answer its "
                                "own tickets")
    mcp_proxy.add_argument("--operator", default=None, metavar="TOKEN",
                           help="which operator in the profile this session runs as")
    mcp_proxy.add_argument("--policy", default=None, metavar="POLICY",
                           help="a boundary-policy file (item 33) bound to the session")
    mcp_proxy.add_argument("--approval-record-values", default="withheld",
                           choices=("bound", "withheld"),
                           help="whether an approved crossing's caller-supplied "
                                "resource value is written to the durable approval "
                                "log (default: withheld)")
    _add_mcp_http_arguments(mcp_proxy)
    _add_profile_settle_argument(mcp_proxy)

    gen = sub.add_parser(
        "gen-types",
        help="turn a typed model document into revl types and a service "
             "signature, with its digest in the header (docs/gen-types.md)")
    gen.add_argument("model", help="the model document (.json, `revl_model: 1`)")
    gen.add_argument("-o", "--output", default=None,
                     help="output path (default: stdout). The header names the "
                          "model relative to this file's directory")
    gen.add_argument("--json-diagnostics", action="store_true",
                     help="on rejection, print a structured diagnostic instead "
                          "of the human rendering")

    docs = sub.add_parser(
        "docs",
        help="write and check the behavior comment block derived from the IR "
             "above each component (issue #2856)")
    docs_sub = docs.add_subparsers(dest="docs_command", required=True)
    docs_gen = docs_sub.add_parser(
        "gen",
        help="write or refresh the behavior block above every component in FILES")
    docs_gen.add_argument("files", nargs="+", metavar="FILE",
                          help="the composition's .rvl sources, as `revl compile` "
                               "takes them; blocks are written back to the roots "
                               "that declare components")
    docs_check = docs_sub.add_parser(
        "check",
        help="refuse a behavior block whose digest no longer matches the IR")
    docs_check.add_argument("files", nargs="+", metavar="FILE",
                            help="the composition's .rvl sources, as `revl compile` "
                                 "takes them")

    imp = sub.add_parser("import",
                         help="import an external interface definition as revl source")
    imp_sub = imp.add_subparsers(dest="import_command", required=True)
    imp_wit = imp_sub.add_parser(
        "wit", help="turn a WIT world/interface into revl source (docs/import-wit.md)")
    imp_wit.add_argument("file", help="a .wit file")
    imp_wit.add_argument("--backend", default="wasm",
                         type=tier_type(("wasm", "ts", "py", "rust")),
                         metavar=tier_metavar(("wasm", "ts", "py", "rust")),
                         help="host block backend for the generated extern stubs "
                              "(default: wasm)")
    imp_wit.add_argument(
        "--pure", action="append", default=[], metavar="NAME",
        help="assert that `<interface>.<func>` (or `<func>`) is reversible, so it "
             "is emitted as a plain `fn` instead of `emission`. WIT makes no such "
             "claim; this is your assertion and it is recorded in the output. "
             "Repeatable")
    imp_wit.add_argument("-o", "--output", default=None,
                         help="output path (default: stdout)")
    imp_wit.add_argument("--json-diagnostics", action="store_true",
                         help="on rejection, print a structured diagnostic instead "
                              "of the human rendering")

    imp_api = imp_sub.add_parser(
        "openapi",
        help="turn an OpenAPI 3.x document into revl source (docs/import-openapi.md)")
    imp_api.add_argument("file", help="a .json (or .yaml, if PyYAML is importable) OpenAPI 3.x document")
    imp_api.add_argument("--backend", default="ts",
                     type=tier_type(("ts", "py", "rust")),
                     metavar=tier_metavar(("ts", "py", "rust")),
                         help="host block backend for the generated extern stubs "
                              "(default: ts)")
    imp_api.add_argument("--service", default=None,
                         help="generated service name (default: from `info.title`)")
    imp_api.add_argument(
        "--pure", action="append", default=[], metavar="OP",
        help="assert that an operation whose verb HTTP does not call safe (a "
             "`POST /search`, say) changes nothing, so it is emitted as a plain "
             "`fn` instead of `emission`. Name it by generated name, "
             "`operationId`, or \"POST /search\". Repeatable")
    imp_api.add_argument(
        "--emission", action="append", default=[], metavar="OP",
        help="assert that a safe-by-spec operation (a `GET` that writes) is "
             "irreversible after all, overriding the verb. Named the same way. "
             "Repeatable")
    imp_api.add_argument(
        "--compensate", action="append", default=[], metavar="OP",
        help="item 254: promote a write to a COMPENSATE-grade network effect — "
             "attach a best-effort, audit-surface reversal to its emission. The "
             "verb picks the route: `PUT` restores the GET preimage, `DELETE` "
             "recreates from it, `POST` deletes what it created. Hard error on "
             "`PATCH`. Pair with `--preimage`/`--undo`/`--undo-key`. Repeatable")
    imp_api.add_argument(
        "--preimage", action="append", default=[], metavar="OP=GETOP",
        help="item 254: name the safe `GET` operation a compensate-grade `PUT` or "
             "`DELETE` reads its preimage from. Repeatable")
    imp_api.add_argument(
        "--undo", action="append", default=[], metavar="OP=UNDOOP",
        help="item 254: name the operation the reversal issues — the `PUT` that "
             "writes the preimage back (the default for a `PUT`), the create a "
             "`DELETE` recreates through, or the delete that removes what a "
             "`POST` created. Repeatable")
    imp_api.add_argument(
        "--undo-key", action="append", default=[], metavar="OP=FIELD",
        dest="undo_key",
        help="item 254: for a compensate-grade `POST`, the REQUIRED response "
             "field naming the resource it created, which the reversal delete is "
             "addressed by. Without it the compensation is unkeyed and refused. "
             "Repeatable")
    imp_api.add_argument(
        "--if-match", action="append", default=[], metavar="OP", dest="if_match",
        help="item 254: assert a compensate-grade endpoint exposes a version/ETag "
             "token, so the reversal issues under `If-Match` (`If-None-Match: *` "
             "for a recreate) and fails loudly on a racing writer (else it is "
             "best-effort-may-clobber). Repeatable")
    imp_api.add_argument(
        "--require-if-match", action="store_true", dest="require_if_match",
        help="item 254: refuse a compensate-grade promotion on any endpoint that "
             "claims no version/ETag token, instead of emitting a "
             "best-effort-may-clobber reversal for it")
    imp_api.add_argument("-o", "--output", default=None,
                         help="output path (default: stdout)")
    imp_api.add_argument("--json-diagnostics", action="store_true",
                         help="on rejection, print a structured diagnostic instead "
                              "of the human rendering")

    # `revl import cordis` — a Cordis (TS) plugin's inject/provide surface
    # (docs/import-cordis.md). Own additive block; shared file with a sibling.
    imp_cordis = imp_sub.add_parser(
        "cordis",
        help="turn a Cordis (TS) plugin into revl source (docs/import-cordis.md)")
    imp_cordis.add_argument("file", help="a Cordis plugin .ts (or .js) file")
    imp_cordis.add_argument("--backend", default="ts",
                        type=tier_type(("ts", "py", "rust")),
                        metavar=tier_metavar(("ts", "py", "rust")),
                            help="host block backend for the generated extern stubs "
                                 "(default: ts)")
    imp_cordis.add_argument("--service", default=None,
                            help="generated service name (default: from the "
                                 "provided service key)")
    imp_cordis.add_argument(
        "--pure", action="append", default=[], metavar="OP",
        help="assert that a method changes nothing, so it is emitted as a plain "
             "`fn` instead of `emission`. Untyped TS makes no such claim; this is "
             "your assertion and it is recorded in the output. Name it "
             "`<Service>.<method>` or `<method>`. Repeatable")
    imp_cordis.add_argument(
        "--mark-unrecovered", action="store_true",
        help="instead of refusing an operation whose signature cannot be "
             "recovered, emit a loud `// UNRECOVERED` marker in its place so a "
             "partial surface still compiles (nothing is ever guessed)")
    imp_cordis.add_argument("-o", "--output", default=None,
                            help="output path (default: stdout)")
    imp_cordis.add_argument("--json-diagnostics", action="store_true",
                            help="on rejection, print a structured diagnostic "
                                 "instead of the human rendering")

    # `revl import a2a` — an A2A 1.0.0 Agent Card's skill surface
    # (docs/import-a2a.md, roadmap item 439 slice 1). Own additive block.
    imp_a2a = imp_sub.add_parser(
        "a2a",
        help="turn an A2A 1.0.0 Agent Card into revl source (docs/import-a2a.md)")
    imp_a2a.add_argument("file", help="an A2A 1.0.0 Agent Card (.json)")
    imp_a2a.add_argument("--backend", default="ts",
                         type=tier_type(("ts", "py")),
                         metavar=tier_metavar(("ts", "py")),
                         help="host block backend for the generated externs "
                              "(default: ts)")
    imp_a2a.add_argument("--service", default=None,
                         help="generated service name (default: from the card's "
                              "`name`)")
    imp_a2a.add_argument(
        "--allow-plaintext", action="store_true", dest="allow_plaintext",
        help="import a card whose `url` is plaintext `http` (a loopback "
             "development agent, say). Refused without this, because an A2A "
             "peer sits outside the composition's trust boundary and everything "
             "crossing to it is authority leaving the process. The generated "
             "header records that the flag was used")
    imp_a2a.add_argument(
        "--follow-redirects", action="store_true", dest="follow_redirects",
        help="let the generated crossing follow a SAME-ORIGIN 307 or 308 "
             "redirect. Off by default, because the endpoint is part of what "
             "the file declares and what the composition admits: a redirect to "
             "another host makes the derived `net.<host>` reach bound stop "
             "describing where the crossing can reach, and a 301/302/303 "
             "re-issues the POST as a GET with the body dropped. Those stay "
             "refused even with this flag; only the two method-preserving codes "
             "on the declared origin are followed")
    imp_a2a.add_argument(
        "--long-running", action="store_true", dest="long_running",
        help="project the four-op A2A Task lifecycle "
             "(`<skill>_start`/`_poll`/`_reply`/`_cancel`) instead of one "
             "terminal crossing per skill (item 439 T1). A card that declares "
             "`capabilities.streaming` triggers this on `--backend py` "
             "automatically; the flag forces it for a skill the composing "
             "engineer knows is long-running. `py`-only: a Task crossing "
             "suspends, and the ts async recolour is a later slice")
    imp_a2a.add_argument("-o", "--output", default=None,
                         help="output path (default: stdout)")
    imp_a2a.add_argument("--json-diagnostics", action="store_true",
                         help="on rejection, print a structured diagnostic "
                              "instead of the human rendering")

    # `revl export wit` — the reverse of `revl import wit` (docs/wit-bridge.md).
    # Additive: its own `export` group, mirroring the `import` family's shape.
    exp_cmd = sub.add_parser(
        "export",
        help="export a revl service/composition as an external interface "
             "definition (the reverse of `revl import`)")
    exp_sub = exp_cmd.add_subparsers(dest="export_command", required=True)
    exp_wit = exp_sub.add_parser(
        "wit",
        help="generate the standard WIT interface for a revl service or "
             "composition (docs/wit-bridge.md)")
    exp_wit.add_argument("files", nargs="+", help=".rvl source files")
    exp_group = exp_wit.add_mutually_exclusive_group(required=True)
    exp_group.add_argument("--service", default=None, metavar="NAME",
                           help="export a single service by name")
    exp_group.add_argument("--composition", action="store_true",
                           help="export every service the composition provides")
    exp_wit.add_argument("--package", default="revl:exported", metavar="NS:NAME",
                         help="WIT package id for the generated file "
                              "(default: revl:exported)")
    exp_wit.add_argument("-o", "--output", default=None,
                         help="output path (default: stdout)")
    exp_wit.add_argument("--json-diagnostics", action="store_true",
                         help="on rejection, print a structured diagnostic instead "
                              "of the human rendering")

    # `revl export client` — item 424 gap (c) slice C1: a typed remote client
    # for a NON-revl consumer, over the canonical value encoding
    # (docs/interop-bridge.md). Pure IR codegen, no runtime, no language change.
    exp_client = exp_sub.add_parser(
        "client",
        help="generate a typed remote client (TypeScript) for a revl service "
             "or composition, over the canonical wire encoding "
             "(docs/interop-bridge.md, item 424 gap c)")
    exp_client.add_argument("files", nargs="+", help=".rvl source files")
    exp_client.add_argument("--lang", default="ts", choices=("ts",),
                            help="target language for the generated client "
                                 "(default: ts)")
    exp_client.add_argument("--face", default="rest", choices=("rest", "webui"),
                            help="which typed boundary to project: `rest` (the "
                                 "default) is the remote client over the "
                                 "canonical encoding; `webui` is a component's "
                                 "Cordis WebUI channel — the reactive state it "
                                 "publishes through `webui.add_entry` plus the "
                                 "RPC methods it provides, the surface the "
                                 "browser reads with `useRpc<T>()` "
                                 "(docs/frontend-assets.md, item 457 S4)")
    exp_client_group = exp_client.add_mutually_exclusive_group(required=True)
    exp_client_group.add_argument("--service", default=None, metavar="NAME",
                                  help="export a client for a single service by name")
    exp_client_group.add_argument("--composition", action="store_true",
                                  help="export a client for every service the "
                                       "composition provides")
    exp_client_group.add_argument("--component", default=None, metavar="NAME",
                                  help="with `--face webui`: export the browser "
                                       "channel of this component")
    exp_client.add_argument("-o", "--output", default=None,
                            help="output path (default: stdout)")
    exp_client.add_argument("--json-diagnostics", action="store_true",
                            help="on rejection, print a structured diagnostic "
                                 "instead of the human rendering")

    # `revl export openapi` — item 457 artifact 4: the inverse of `revl import
    # openapi` over the subset both express. One path item per ROUTED operation;
    # NO `security` derived. Pure IR codegen.
    exp_openapi = exp_sub.add_parser(
        "openapi",
        help="generate an OpenAPI 3.1 document for a revl service's routed "
             "operations (the reverse of `revl import openapi`; item 457). "
             "Carries no `security` requirement — authorization is the handler's "
             "explicit step, not a fact this document can stand in for")
    exp_openapi.add_argument("files", nargs="+", help=".rvl source files")
    exp_openapi.add_argument("--service", required=True, metavar="NAME",
                             help="the service whose routed operations to export")
    exp_openapi.add_argument("-o", "--output", default=None,
                             help="output path (default: stdout)")
    exp_openapi.add_argument("--json-diagnostics", action="store_true",
                             help="on rejection, print a structured diagnostic "
                                  "instead of the human rendering")

    # `revl sourcemap compose` — item 459 F2's remaining half: the chain
    # between a generated file's own map and the bundler's. It reads two (or
    # more) Source Map v3 documents and writes one; it compiles nothing, so it
    # takes no `.rvl` files and lives in its own group rather than under
    # `export`, which projects a revl artifact into an external format.
    smap = sub.add_parser(
        "sourcemap",
        help="compose Source Map v3 documents: chain a generated file's map "
             "into the bundler's so a bundled stack trace walks back to the "
             "template that produced the generated file "
             "(docs/frontend-assets.md, item 459 F2)")
    smap_sub = smap.add_subparsers(dest="sourcemap_command", required=True)
    smap_compose = smap_sub.add_parser(
        "compose",
        help="rewrite every mapping of MAP that points INTO a generated file "
             "through that file's own map, so one document reaches the "
             "original")
    smap_compose.add_argument(
        "map", metavar="MAP",
        help="the OUTER map: the bundler's, describing the artifact a browser "
             "loads")
    smap_compose.add_argument(
        "--through", action="append", required=True, metavar="[NAME=]MAP",
        help="an INNER map: one generated input's own map (the one "
             "`stdlib/template.rvl`'s `source_map` writes). NAME is how the "
             "OUTER map spells that input in its `sources`; without it the "
             "inner map's own `file` is used. Repeatable, applied in order. A "
             "NAME naming no source of the outer map is refused rather than "
             "returning the outer map unchanged")
    smap_compose.add_argument(
        "-o", "--output", default=None,
        help="output path (default: stdout)")

    serve = sub.add_parser(
        "serve",
        help="serve a composition's OWN provided operations, over MCP stdio "
             "(--mcp) or HTTP (--http) — the same compiler-derived projection, "
             "two transports (the fourth quadrant: hints derived by the compiler)")
    serve.add_argument("files", nargs="+")
    serve_transport = serve.add_mutually_exclusive_group()
    serve_transport.add_argument(
        "--mcp", action="store_true",
        help="serve over the MCP stdio protocol")
    serve_transport.add_argument(
        "--http", action="store_true",
        help="serve over HTTP: each provided operation is `POST "
             "/<composition>/<key>/<op>` over the canonical value encoding "
             "(docs/interop-bridge.md), the server face `revl export client` "
             "pairs with (item 424 gap c, D-424c.6)")
    serve.add_argument("--host", default="127.0.0.1", metavar="HOST",
                       help="--http bind address (default: 127.0.0.1 — loopback; "
                            "the face makes no safety claim about the callee, so "
                            "it is not exposed off-host by default)")
    serve.add_argument("--port", type=int, default=8080, metavar="PORT",
                       help="--http bind port (default: 8080)")
    _add_exposure_arguments(serve)
    serve.add_argument("--config", default=None,
                       help="TOML/JSON file of `component-name = { ... }` config "
                            "tables — supplied to each component at boot")
    serve.add_argument("--env", default=None,
                       help="TOML/JSON file of flat `name = value` environment values, injected into the composition's `boot` component — its `config {}` block is the environment contract, and an undeclared key, a missing required field or a value outside a declared `under`/`in` bound refuses the boot (item 350)")
    serve.add_argument("--composition", default="revl",
                       help="tool/route-name prefix (MCP tools are "
                            "`<prefix>.<key>.<op>`; HTTP routes are "
                            "`/<prefix>/<key>/<op>`)")
    _add_serve_operator_arguments(serve)

    run = sub.add_parser("run", help="boot a composition on a Cordis runtime; streams the lifecycle/host trace (hold + REPL, --watch, or --plan). To call one operation once with an exit status, use `revl call`")
    run.add_argument("files", nargs="+")
    run.add_argument("--backend", default="py",
                     type=tier_type(KNOWN_BACKENDS),
                     metavar=tier_metavar(KNOWN_BACKENDS),
                     help="target runtime tier (default: py). All tiers run: "
                          f"{', '.join(RUNNABLE_BACKENDS)} — py boots in-process, "
                          "the rest each boot as a separate process over the bridge "
                          "seam; --once for the boot/teardown round-trip; a missing "
                          "runtime is a skip with a reason and a nonzero exit")
    run.add_argument("--config", default=None,
                     help="TOML/JSON file of `component-name = { ... }` config tables")
    run.add_argument("--env", default=None,
                     help="TOML/JSON file of flat `name = value` environment values, injected into the composition's `boot` component — its `config {}` block is the environment contract, and an undeclared key, a missing required field or a value outside a declared `under`/`in` bound refuses the boot (item 350)")
    run.add_argument("--providers", default=None, metavar="FILE",
                     help="JSON/TOML provider configuration binding each "
                          "`model role` to a runtime adapter (OpenAI-compatible, "
                          "Anthropic, Gemini). Checked before boot against the "
                          "program's placement: an on_device role bound off the "
                          "device, a crossing on an unbound or undeclared role, "
                          "or a credential in the file refuses the run. "
                          "Credentials come from the environment variables the "
                          "file names (docs/model-providers.md)")
    run.add_argument("--policy", default=None, metavar="POLICY",
                     help="boundary policy file (item 33). On every backend, "
                          "and under --placement, the run is refused before boot "
                          "on any violation `revl audit --policy` refuses (deny "
                          "and allow rules, pair and evidence rules, `requires "
                          "approval`); under --watch an edit the policy refuses "
                          "is rejected. With --backend wasm it also enforces the "
                          "item-289 least-authority chain over the emitted host "
                          "imports (docs/boundary-policy.md)")
    run.add_argument("--watch", action="store_true",
                     help="watch the sources and recompile on change; a rejected edit is refused, the run keeps going")
    run.add_argument("--record", action="store_true",
                     help="record the effect accumulator so the REPL can step "
                          "backwards over it (`:timeline`, `:back k`) — see docs/replay.md")
    run.add_argument("--estop-latch", default=None, metavar="FILE",
                     help="watch FILE for an operator E-Stop (item 443). While "
                          "armed, every boundary-crossing seam checks the latch, "
                          "so `revl estop --latch FILE` from another terminal "
                          "halts this run immediately — no unwind, an honest "
                          "in-flight inventory instead. With --placement the "
                          "conductor watches it too and halts every process, "
                          "naming the ones on tiers that have no E-Stop seam "
                          "and were only killed. Equivalent to the "
                          "REVL_ESTOP_LATCH environment variable")
    run.add_argument("--wal", default=None, metavar="FILE",
                     help="persist the effect accumulator as a durable write-ahead "
                          "log (implies --record). On restart, `revl recover --wal "
                          "FILE` rolls forward or back and states a checked verdict "
                          "(docs/crash-recovery.md). With --placement, each process "
                          "writes FILE.<process> and FILE is the run's index")
    run.add_argument("--receipts-out", default=None, metavar="FILE",
                     help="at teardown, write a signed, chained receipt per "
                          "consequential action the run's WAL recorded: each "
                          "emission crossing, and the deferred emissions that "
                          "fired and approval spends the log holds (a plain "
                          "`revl run` journals emission crossings; the others "
                          "come from a session owner that writes them) "
                          "(issue #2757, "
                          "docs/design/570-action-receipt-chain.md). Requires "
                          "--wal, --receipts-worker and a key; a chain that "
                          "cannot be completed is not written and the run "
                          "exits non-zero")
    run.add_argument("--receipts-key", default=None, metavar="PATH",
                     help="the receipt signing key file. Falls back to "
                          "REVL_RECEIPT_KEY_FILE (a path) then "
                          "REVL_RECEIPT_KEY (the secret); never hardcoded")
    run.add_argument("--receipts-worker", default=None, metavar="NAME",
                     help="the identity the receipts attribute the run's "
                          "actions to (the log holds none)")
    run.add_argument("--receipts-session", default=None, metavar="NAME",
                     help="the session name the chain is bound to (default: "
                          "the WAL file's name without its extension)")
    run.add_argument("--require-settled-wal", action="store_true",
                     help="refuse a new run while the WAL contains unresolved emissions")
    run.add_argument("--allow-unsynced-wal", action="store_true",
                     help="explicitly permit fsync failures; WAL durability is not guaranteed")
    run.add_argument("--trace", default=None, metavar="FILE",
                     help="write a causal lifecycle trace (JSONL) — every "
                          "transition carries the cause chain behind it, "
                          "queryable with `revl why <c> --trace FILE` "
                          "(docs/why-runtime.md)")
    run.add_argument("--attestation", default=None, metavar="PATH",
                     help="record this composition's admission attestation in "
                          "the trace: the attestation must bind THIS composition "
                          "(its composition_hash must equal the run's), and its "
                          "composition hash, key id and ruleset digest are "
                          "written on the trace header and copied to every OTel "
                          "span (issue #2730). The signature is not checked here; "
                          "a consumer that wants proof runs `revl attest --verify`")
    run.add_argument("--withdraw", default=None, metavar="COMPONENT",
                     help="one-shot: boot, withdraw this live component while "
                          "recording the causal cascade, then diff the actual "
                          "cascade against the static `withdraw` prediction "
                          "(the runtime oracle) and tear down")
    run.add_argument("--plan", action="store_true",
                     help="print the load plan (order, config, callable keys) and exit, without a runtime")
    run.add_argument("--placement", default=None,
                     help="TOML/JSON placement map: split components across processes and wire the seams")
    run.add_argument("--once", action="store_true",
                     help="bring the composition up, then tear down LIFO and exit "
                          "(with --placement: run probes across processes first; "
                          "with --backend rust/java/wasm: boot the tier's process "
                          "(cordis-rs / cordis4j on a JVM / cordis-wasm on wasmtime), "
                          "prove no residue, exit)")

    run.add_argument(
        "--pool", default=None, choices=["private"],
        help="run the composition on a PRIVATE PEER POOL member instead of "
             "this machine (item 524). The artifact is pinned by hash, the "
             "peer re-hashes what it runs, and the result comes back with a "
             "signed execution receipt that is checked before it is recorded "
             "as delivered. `private` is the only value: a public or swarm "
             "pool needs a different threat model and is absent rather than "
             "unimplemented. Needs --pool-dir, --peer, --peer-addr, "
             "--dispatch-identity and --attest-identity "
             "(docs/design/550-private-peer-pool.md)")
    run.add_argument("--pool-dir", default=None, metavar="DIR",
                     help="with --pool private: the operator's pool directory "
                          "(charter, roster, identities, delivery ledger)")
    run.add_argument("--peer", default=None, metavar="ID",
                     help="with --pool private: the admitted member to run on. "
                          "A peer that is not in the roster is refused on "
                          "`not-a-member`")
    run.add_argument("--peer-addr", default=None, metavar="HOST:PORT",
                     help="with --pool private: where that member's `revl pool "
                          "serve` is listening. The address is how to REACH "
                          "the peer; its identity is the key it signs with")
    run.add_argument("--dispatch-identity", default=None, metavar="PATH",
                     help="with --pool private: the operator's PRIVATE "
                          "identity file that signs the task. The peer holds "
                          "only its public half")
    run.add_argument("--attest-identity", default=None, metavar="PATH",
                     help="with --pool private: the PRIVATE identity file that "
                          "attests the returned receipt. Its fingerprint must "
                          "be in the charter's attest authority (`pool init "
                          "--attest-identity`) or the receipt is checked and "
                          "counts for nothing")
    run.add_argument("--pool-runner", default="run-once-py",
                     choices=["run-once-py", "test-py"],
                     help="with --pool private: what the peer does with the "
                          "artifact. `run-once-py` boots the composition and "
                          "proves teardown leaves no residue (needs a "
                          "cordis-py runtime ON THE PEER); `test-py` runs the "
                          "artifact's own declared tests, which needs only the "
                          "revl frontend. An unlisted runner is refused by the "
                          "peer, never defaulted")
    run.add_argument("--pool-timeout", type=float, default=300.0,
                     metavar="SECONDS",
                     help="with --pool private: how long to wait for the peer "
                          "(default: 300). A timeout leaves the task "
                          "OUTSTANDING in the ledger, because a task whose "
                          "fate is unknown is neither delivered nor dropped")

    dev = sub.add_parser(
        "dev",
        help="run the exemplary web app with its Vite frontend and ambient WebUI host")
    dev.add_argument("files", nargs="*", metavar="FILE",
                     help=".rvl app source (default: examples/app/notes.rvl)")
    dev.add_argument("--frontend", default=None, metavar="DIR",
                     help="Vite frontend directory (default: alongside the app source)")
    dev.add_argument("--host", default="127.0.0.1", metavar="HOST",
                     help="Vite bind host (default: loopback)")
    dev.add_argument("--port", type=int, default=5173, metavar="PORT",
                     help="Vite port (default: 5173)")
    dev.add_argument("--once", action="store_true",
                     help="boot the app, prove teardown has no residue, and exit")
    dev.add_argument("--no-frontend", action="store_true",
                     help="boot only the app host; useful for diagnosing lifecycle failures")

    recover = sub.add_parser(
        "recover",
        help="crash recovery: read a `revl run --wal` write-ahead log and roll "
             "forward (resume the persisted generation) or roll back (run the "
             "boundary inverses LIFO), ending in a checked verdict + residue "
             "proof (docs/crash-recovery.md)")
    recover.add_argument("--wal", required=True, metavar="FILE",
                         help="a write-ahead log written by `revl run --wal`, or "
                              "the index of a `revl run --placement --wal` run, "
                              "whose process WALs are recovered together")
    recover.add_argument("--operator-resolved", type=int, action="append", default=[],
                         metavar="SEQ", help="acknowledge a reconciled crossing by sequence")
    recover.add_argument("--restore", default=None, metavar="SNAPSHOT.json",
                         help="on roll-forward, the item-15 snapshot to re-admit "
                              "so recovery resumes the persisted generation")
    # re-establishing the approval posture on roll-forward (item 246): a snapshot
    # taken under `--approval-policy`/`--policy` refuses to restore into a
    # policy-less session, because that would replay a once-approved class-(c)
    # activation crossing UNPROMPTED. Pass the SAME posture the original serve had
    # so the gate re-arms and the crossing re-prompts (or is refused) as on first
    # boot (docs/crash-recovery.md).
    recover.add_argument("--approval-policy", default=None, metavar="MODE",
                         choices=("auto",),
                         help="on --restore, re-arm the auto-approve policy (item "
                              "246) the snapshot was taken under, so a class-(c) "
                              "activation crossing re-prompts on recovery instead "
                              "of firing unprompted. Required when the snapshot "
                              "records an approval policy")
    recover.add_argument("--policy", default=None, metavar="POLICY",
                         help="the boundary-policy file (item 33). On --restore it "
                              "re-binds the posture the snapshot was taken under so "
                              "the `requires approval` gate re-arms; a `recovery may "
                              "re-issue owed emissions` rule additionally turns on "
                              "the item-440 re-issue seam (off by default)")
    recover.add_argument("--forward", action="store_true",
                         help="design 460 §5: finalize forward a two-phase "
                              "admission (`admit-decided` with no `admit-finalized`) "
                              "whose runtime advanced past the crash and whose "
                              "surface still matches (content CAS). Without it, "
                              "recover reports the classification per un-finalized "
                              "decision and changes nothing, matching `revl estop "
                              "--report`")
    recover.add_argument(
        "--decision", default=None, metavar="FILE",
        help="the conductor's ONE durable decision for this multi-node step: the "
             "`decision.jsonl` `revl deploy` writes next to its state. Settles "
             "this participant's WAL against that record (a commit-approved "
             "record rolls forward; an abort record or a missing file rolls "
             "back; an unreadable record fails closed). Not with --restore, "
             "--forward, --operator-resolved or a placement index (issue #2725)")
    recover.add_argument("--composition", nargs="+", default=None,
                         metavar="FILE",
                         help="replay against the REAL world (issue #1477): the "
                              "composition the WAL was written by, compiled and "
                              "checked against the digest in the WAL header "
                              "(refused on a mismatch). Its discharge "
                              "descriptors are re-issued through its own host "
                              "bodies and the providers they call through, by "
                              "the runtime's abort path")
    recover.add_argument("--config", default=None, metavar="FILE",
                         help="with --composition: the component config (TOML "
                              "or JSON) the composition ran with, as for `revl "
                              "run --config`")
    recover.add_argument("--model-only", action="store_true",
                         help="accept a run against the in-memory model (issue "
                              "#1477). recover has no real world binding yet, so "
                              "every inverse, compensation and re-issue it "
                              "reports is modelled, not performed, and when the "
                              "model stood in for any call it exits 3 rather "
                              "than claim reconciliation. With this "
                              "flag the exit status follows the modelled "
                              "residue instead (0 clean, 1 residue)")
    recover.add_argument("--json", action="store_true", help="machine-readable output")

    call = sub.add_parser(
        "call",
        usage="revl call [options] FILES... key.method [ARG ...]",
        help="call one operation once (issue #3438): boot the composition, "
             "call key.method with the arguments parsed against its declared "
             "parameter types, tear down, print the result as one line of JSON "
             "(an Ok unwrapped) and exit 0 on a value or Ok, 1 on Err or a "
             "failure, 2 when refused before boot. No approval gate unless "
             "--gate. Options go before or after all the words, not between "
             "them")
    call.add_argument("words", nargs="+", metavar="WORD",
                      help="the composition's .rvl files, the operation as "
                           "key.method, then its arguments in declared order "
                           "(Str as text; Int, Float, Bool parsed; records, "
                           "lists, maps and variants as JSON). Options go "
                           "before or after all of these, not between them")
    call.add_argument("--arg", action="append", default=None,
                      metavar="NAME=VALUE",
                      help="bind one argument by parameter name (repeatable)")
    call.add_argument("--args-json", default=None, metavar="FILE|-",
                      help="every argument as one JSON array (in order) or "
                           "object (by name), read from FILE or stdin; the one "
                           "way to pass a Secret parameter")
    call.add_argument("--backend", default="py",
                      help="the tier; only py carries a single call today")
    call.add_argument("--config", default=None,
                      help="TOML or JSON of per-component config, as for "
                           "`revl run`")
    call.add_argument("--env", default=None,
                      help="environment file for the boot component, as for "
                           "`revl run`")
    call.add_argument("--policy", default=None, metavar="POLICY",
                      help="refuse the call before boot when the composition "
                           "violates this boundary policy, as for `revl run`")
    call.add_argument("--wal", default=None, metavar="FILE",
                      help="record the call's effects in this write-ahead log")
    call.add_argument("--record", action="store_true",
                      help="record the activation and the call for replay")
    call.add_argument("--trace", default=None, metavar="FILE",
                      help="write the causal trace of the run to FILE")
    call.add_argument("--quiet", action="store_true",
                      help="no lifecycle trace on stderr; stdout carries the "
                           "result either way")
    call.add_argument("--gate", action="store_true",
                      help="run the call under the approval gate `revl act` "
                           "uses: commit when the result is Ok, abort (undo the "
                           "witnessed effects) when it is Err or the call fails")

    act = sub.add_parser(
        "act",
        help="the agent tool loop in one call per action (issue #1708): boot the "
             "composition under the approval gate, read proposed actions from "
             "stdin (one JSON object per line: key, method, args), and print "
             "each one's class, outcome (executed, deferred or ticket), receipt "
             "and residue, then the commit manifest")
    act.add_argument("files", nargs="+")
    act.add_argument("--wal", default=None, metavar="FILE",
                     help="the session's write-ahead log (default: a file in the "
                          "per-user approval WAL directory)")
    act.add_argument("--commit", action="store_true",
                     help="at end of input, confirm the commit manifest: flush "
                          "the deferred actions and keep the witnessed ones. "
                          "Without it the session is aborted: nothing deferred "
                          "fires and the witnessed actions are undone")

    estop = sub.add_parser(
        "estop",
        help="E-STOP (item 443): the operator's emergency halt. Arm the latch a "
             "running composition watches, so it stops dispatching NEW boundary "
             "crossings immediately and reports what was in flight — instead of "
             "the graceful two-phase LIFO unwind every other stop performs "
             "(docs/design/443-estop.md)")
    estop.add_argument("--latch", default=None, metavar="FILE",
                       help="the latch file the running process watches "
                            "(`revl run --estop-latch FILE`, or the ambient "
                            "REVL_ESTOP_LATCH). Required unless --wal is given, "
                            "which derives FILE.estop")
    estop.add_argument("--wal", default=None, metavar="FILE",
                       help="the running session's write-ahead log. Derives the "
                            "latch as FILE.estop when --latch is omitted, and "
                            "names the log `revl recover` reconciles from")
    estop.add_argument("--reason", default="operator halt", metavar="TEXT",
                       help="why the button was hit. Carried into the halt "
                            "record and into every residue record it produces")
    estop.add_argument("--operator", default=None, metavar="TOKEN",
                       help="the operator token accountable for the halt. An "
                            "E-Stop is an operator authority (item 55's `estop` "
                            "verb): it is never something a composition or an "
                            "agent may invoke on itself")
    estop.add_argument("--report", action="store_true",
                       help="read the latch back and print what was halted, "
                            "WITHOUT arming anything or touching the world")
    estop.add_argument("--clear", action="store_true",
                       help="remove the latch so a FRESH process may boot. This "
                            "is not a resume: the halted instance stays dead and "
                            "its stranded entries stay owed until `revl recover` "
                            "reconciles them (item 443, open question 3)")
    estop.add_argument("--json", action="store_true",
                       help="machine-readable output")
    # `revl slo` — the OBSERVED half of the composition SLO contract (item 473,
    # docs/design/473-slo-contracts.md). The compile-time half needs no verb:
    # it runs whenever the composition resolves. This verb is for the two things
    # that happen against a RECORDED run — measuring it against the declared
    # contract, and gating the next rollout on what that measurement found.
    slo_cmd = sub.add_parser(
        "slo",
        help="the composition SLO contract, observed (item 473): measure a "
             "recorded run against the declared `slo { ... }` block, take the "
             "declared `on breach` response, sign the receipt bound to the "
             "generation, verify one, and gate the next rollout on it "
             "(docs/design/473-slo-contracts.md)")
    slo_cmd.add_argument(
        "--composition", default=None, metavar="FILE",
        help="the composition document whose `slo { ... }` block is the "
             "contract. Its IR is the SAME contract the compile-time gate "
             "admitted, read rather than re-parsed")
    slo_cmd.add_argument(
        "--root", default=None, metavar="DIR",
        help="the composition root its rows resolve against (default: the "
             "document's own directory)")
    slo_cmd.add_argument(
        "--trace", default=None, metavar="FILE",
        help="a recorded causal trace (`revl run --trace FILE`, or a JSON list "
             "of events). The measurement reads this and the --wal records and "
             "nothing else: no metrics backend is called and no service is "
             "scraped")
    slo_cmd.add_argument(
        "--generation", type=int, default=0, metavar="N",
        help="the generation the measurement belongs to; it is carried inside "
             "the signed receipt, and a receipt filed under another generation "
             "is refused")
    slo_cmd.add_argument(
        "--latch", default=None, metavar="FILE",
        help="the latch a `pause` or `halt` response writes — the same latch "
             "`revl estop` arms and a running composition watches (item 443)")
    slo_cmd.add_argument(
        "--wal", default=None, metavar="FILE",
        help="the session's write-ahead log; supplies the PER-CALL latency "
             "population from its `model-decision` records (item 250), derives "
             "the latch as FILE.estop when --latch is omitted, and names the "
             "log `revl recover` reconciles from")
    slo_cmd.add_argument(
        "--key", default=None, metavar="PATH",
        help="the receipt signing key file (else REVL_SLO_KEY_FILE, else "
             "REVL_SLO_KEY). With no key the run is measured and reported but "
             "NOT signed, and the output says so")
    slo_cmd.add_argument(
        "--signer", default=None, metavar="TOKEN",
        help="who issued the receipt, recorded inside the signed body")
    slo_cmd.add_argument(
        "--seal", action="store_true",
        help="sign the receipt even when nothing breached — the GENERATION "
             "BOUNDARY reading, and what a live `Session` does at its own "
             "boundary. Without it a clean run is measured and reported and no "
             "receipt is issued, because in flight a receipt is the account of "
             "an action taken")
    slo_cmd.add_argument(
        "--receipt", default=None, metavar="FILE",
        help="a receipt to act on: with --verify, the one to check; with "
             "--gate, the PREDECESSOR generation's receipt the rollout is "
             "gated against")
    slo_cmd.add_argument(
        "--out", default=None, metavar="FILE",
        help="write the signed receipt to FILE")
    slo_cmd.add_argument(
        "--verify", action="store_true",
        help="verify the --receipt against the key and print what it says. "
             "FAIL CLOSED: a wrong envelope, a wrong key or an altered body is "
             "refused, and nothing is 'valid but unverified'")
    slo_cmd.add_argument(
        "--gate", action="store_true",
        help="REFUSE this rollout when the --receipt of the generation it "
             "replaces measurably breached an objective --composition still "
             "declares. Exits 2 on a refusal, naming the datum, both numbers "
             "and the generation the witness came from")
    slo_cmd.add_argument("--json", action="store_true",
                         help="machine-readable output")
    branch_cmd = sub.add_parser(
        "branch",
        help="session branch lineage over durable write-ahead logs (item 250): "
             "what a WAL is (a branch, a parent frozen at k, or neither), the "
             "branch tree across several WALs, and — with --at — the fork "
             "partition of a recorded tail "
             "(docs/design/250-session-branching.md)")
    branch_cmd.add_argument(
        "--wal", required=True, action="append", metavar="FILE",
        help="a write-ahead log; repeat it to reconstruct the branch tree across "
             "a parent and its branches")
    branch_cmd.add_argument(
        "--at", type=int, default=None, metavar="SEQ",
        help="instead of the lineage, enumerate the fork partition of the tail "
             "above this WAL position: what a fork here would put back, what "
             "already crossed and cannot be undone, and what it would refuse. "
             "-1 is the whole recorded tail. Requires a single --wal; runs "
             "nothing and rewinds nothing")
    branch_cmd.add_argument("--json", action="store_true",
                            help="machine-readable output")

    compare_cmd = sub.add_parser(
        "compare",
        help="compare two recorded session histories that share a fork point "
             "(item 250): what each did after diverging, and what a comparison "
             "of durable logs cannot yet say "
             "(docs/design/250-session-branching.md)")
    compare_cmd.add_argument("left", metavar="LEFT.wal",
                             help="one session's write-ahead log")
    compare_cmd.add_argument("right", metavar="RIGHT.wal",
                             help="the other session's write-ahead log")
    compare_cmd.add_argument("--json", action="store_true",
                             help="machine-readable output")

    replay_cmd = sub.add_parser(
        "replay",
        help="replay-mode readiness over a durable write-ahead log (item 250, "
             "Slice 3b): per mode (exact / tool-only / model-substitute / "
             "counterfactual), whether the WAL's durable model decisions carry "
             "enough to inform that mode, and what the live executor would still "
             "need. Reads the record; runs nothing "
             "(docs/design/250-slice3b-replay-modes.md)")
    replay_cmd.add_argument("wal", metavar="WAL",
                            help="a write-ahead log, ideally one written by a "
                                 "Slice-3a runtime that recorded its model "
                                 "decisions")
    replay_cmd.add_argument(
        "--mode", default=None, choices=list(REPLAY_MODES),
        help="report readiness for one mode only, instead of all four")
    replay_cmd.add_argument(
        "--evidence-key", metavar="PATH", default=None,
        help="the key the run's model-decision evidence objects were sealed "
             "with (roadmap item 517). With it, every sealed crossing on the "
             "WAL is verified and its decision is reconstructed from the "
             "record alone: the placement, what answered, how the prompt was "
             "bound, the candidate set and the choice, the sampling "
             "parameters and the policy in force. Without it a seal is "
             "reported present and UNCHECKED and nothing is read out of it; a "
             "seal that does not verify yields no reading at all. Falls back "
             "to REVL_MODEL_EVIDENCE_KEY_FILE (a path) or "
             "REVL_MODEL_EVIDENCE_KEY (the secret); never hardcoded")
    replay_cmd.add_argument(
        "--under", metavar="POLICY", default=None,
        help="counterfactual incident replay (roadmap item 467): recompute this "
             "policy's reach rules over the crossings the WAL recorded and name "
             "the first dangerous crossing. With --candidate it also reports "
             "whether the candidate composition is admitted; without one it "
             "reports that the question is not answerable from the record, "
             "because a crossing's capability token is not on the WAL")
    replay_cmd.add_argument(
        "--candidate", action="append", nargs="+", default=None, metavar="FILE",
        help="the candidate composition to resolve each recorded crossing's "
             "capability token from, and to admit under --under. Repeat it to "
             "compare competing compositions with --probe. Compiled statically: "
             "no live effect fires")
    replay_cmd.add_argument(
        "--probe", action="store_true",
        help="with --under, print the probe report instead of the "
             "counterfactual: one row per --candidate composition with its "
             "content hash, the recorded crossings regraded, the newly refused "
             "and newly allowed counts, the first dangerous crossing and the "
             "bounds. Ordering evidence only; a clean row admits nothing and a "
             "refusal does not fail the command")
    replay_cmd.add_argument("--json", action="store_true",
                            help="machine-readable output")

    why = sub.add_parser(
        "why",
        help="explain a recorded lifecycle transition — the cause chain for a "
             "component in a `revl run --trace` JSONL trace (docs/why-runtime.md)")
    why.add_argument("component", help="the component whose transition to explain")
    why.add_argument("--trace", required=True, metavar="FILE",
                     help="a JSONL causal trace written by `revl run --trace`")
    why.add_argument("--check", nargs="+", default=None, metavar="FILE",
                     help="also run the oracle: compile these source files and "
                          "diff the static `withdraw` prediction against the "
                          "recorded cascade; a mismatch is a defect (nonzero exit)")
    why.add_argument("--json", action="store_true", help="machine-readable output")

    metrics_cmd = sub.add_parser(
        "metrics",
        help="capability-aware runtime metrics over a `revl run --trace` JSONL "
             "trace (item 122): emission count by capability, failure count by "
             "G-rule, and average lifecycle duration (docs/revl-metrics.md)")
    metrics_cmd.add_argument(
        "trace", metavar="FILE",
        help="a JSONL causal trace written by `revl run --trace`")
    metrics_cmd.add_argument(
        "--json", action="store_true",
        help="machine-readable metrics document instead of the human table")

    trace_cmd = sub.add_parser(
        "trace",
        help="the causal trace with the model hop as a first-class span (item "
             "121): per model completion, the model / tokens / cost / latency / "
             "attempts-vs-ceiling / produced edge / verifying G-rule "
             "(docs/design/121-revl-trace.md)")
    trace_cmd.add_argument(
        "trace", metavar="FILE",
        help="a JSONL causal trace written by `revl run --trace`")
    trace_cmd.add_argument(
        "--json", action="store_true",
        help="the machine-readable trace document instead of the human view")
    trace_cmd.add_argument(
        "--component", metavar="NAME", default=None,
        help="only the hops of this component")
    trace_cmd.add_argument(
        "--model", action="store_true",
        help="only model hops (the LLM view; the default view already is)")
    trace_cmd.add_argument(
        "--otel", action="store_true",
        help="emit the trace through the OTel SDK (delegates to revl.otel)")

    profile_cmd = sub.add_parser(
        "profile",
        help="capability/emission profiling (item 124): diff a component's "
             "DECLARED emission surface against what a `revl run --trace` JSONL "
             "trace actually emitted, flagging over-declaration "
             "(docs/revl-profile.md)")
    profile_cmd.add_argument(
        "composition", metavar="COMPOSITION",
        help="the composition whose declarations to read — a `.rvl` source, a "
             "compiled IR (`revl compile -o`), or an `audit --json` document")
    profile_cmd.add_argument(
        "trace", metavar="FILE",
        help="a JSONL causal trace written by `revl run --trace`")
    profile_cmd.add_argument(
        "--json", action="store_true",
        help="machine-readable profile document instead of the human table")
    profile_cmd.add_argument(
        "--strict", action="store_true",
        help="least-privilege gate: exit nonzero if any component over-declares "
             "an emission the run never exercised")
    profile_cmd.add_argument(
        "--patch", "--minimize", dest="patch", action="store_true",
        help="repair mode (item 307): instead of the profile, PROPOSE the "
             "least-authority `emission[...]` each over-declaring component "
             "should declare (narrowed to the observed reach, never past a `*`). "
             "Printed, never applied: apply it and re-run the gate. Combine "
             "with --json for an agent-consumable patch document")

    pool_cmd = sub.add_parser(
        "pool",
        help="stand up and operate a private peer pool (item 524): declare a "
             "pool and its authority view, admit a peer that proves its "
             "identity and artifact, read the roster, withdraw a peer "
             "(docs/design/550-private-peer-pool.md)")
    pool_sub = pool_cmd.add_subparsers(dest="pool_command", required=True)

    pool_init = pool_sub.add_parser(
        "init",
        help="declare a pool: sign a charter naming its ceiling, its entry "
             "tier, the artifacts it admits and who may admit, revoke and "
             "attest")
    pool_init.add_argument("--dir", required=True, metavar="DIR",
                           help="the pool directory to write charter.json and "
                                "roster.json into")
    pool_init.add_argument("--pool-id", required=True, metavar="ID",
                           help="the pool's name. A peer pins the charter by "
                                "DIGEST, not by this, so renaming a pool does "
                                "not let old terms be reused")
    pool_init.add_argument(
        "--ceiling", action="append", metavar="CAP",
        help="the MOST authority this pool will ever delegate to any member at "
             "any tier, in the capability grammar. Repeatable. Every tier "
             "grant is diffed against it")
    pool_init.add_argument(
        "--entry-caps", action="append", metavar="CAP",
        help="the grant the entry tier hands a newly admitted peer. Repeatable. "
             "Must be covered by --ceiling or the pool refuses to admit anyone")
    pool_init.add_argument(
        "--artifact", action="append", metavar="DIGEST",
        help="an artifact digest this pool admits. Repeatable. A join pins one; "
             "a digest not listed here is refused")
    pool_init.add_argument(
        "--trust-floor", default="verified",
        choices=["verified", "attested", "local", "trusted"],
        help="the minimum attested trust level a joining peer must clear "
             "(default: verified)")
    pool_init.add_argument("--key", metavar="PATH",
                           help="the operator signing key (falls back to "
                                "REVL_ATTEST_KEY_FILE / REVL_ATTEST_KEY)")
    pool_init.add_argument(
        "--identity", default="asymmetric",
        choices=["asymmetric", "shared-key", "mixed"],
        help="which identity backing this pool admits (default: asymmetric). "
             "`asymmetric` means every peer proves itself with a key pair, so "
             "a compromised operator key cannot forge a peer's join. "
             "`shared-key` is the original MAC backing. `mixed` admits both "
             "during a migration, and `pool status` then names the members "
             "still on the weaker one")
    pool_init.add_argument(
        "--revoke-identity", action="append", metavar="PATH",
        help="a public identity file whose fingerprint may also revoke. "
             "Repeatable. Give this when withdrawals should be signed with a "
             "key pair, so a third party can check who removed whom")
    pool_init.add_argument(
        "--attest-identity", action="append", metavar="PATH",
        help="a public identity file whose fingerprint may attest an "
             "execution receipt. Repeatable. An execution receipt is an "
             "ASYMMETRIC record, so without at least one of these no receipt "
             "a peer signs can ever count as evidence and no member can rise "
             "above the entry tier")
    pool_init.add_argument(
        "--tier", action="append", metavar="NAME",
        help="declare a rung of the ladder ABOVE the entry tier. Repeatable. "
             "A rung no pool declares is a rung no member can be moved to, "
             "so `revl pool promote --tier NAME` refuses `unknown-tier` "
             "unless init declared it. The rungs are probation, replayable "
             "and durable; probation is the entry rung and is declared by "
             "--entry-caps instead")
    pool_init.add_argument(
        "--tier-evidence", action="append", metavar="NAME=N",
        help="how many attested execution receipts a member must have "
             "accumulated before `pool promote` will move it to rung NAME. "
             "REQUIRED for every --tier, and deliberately not defaulted: 0 "
             "would make the rung free and any other number would be this "
             "tool inventing a threshold. The count is re-derived from the "
             "signed receipts at promote time, so this states a COST, not a "
             "credit a member can carry")
    pool_init.add_argument(
        "--tier-caps", action="append", metavar="NAME=CAP",
        help="a capability rung NAME hands a member promoted onto it, in the "
             "capability grammar. Repeatable per rung. Every grant is diffed "
             "against --ceiling by the same monotonicity check spawn "
             "attenuation runs, so a rung that widens is refused "
             "`grant-ceiling` at promote time rather than silently narrowed")

    pool_keygen = pool_sub.add_parser(
        "keygen",
        help="the PEER side: draw a key pair on this machine. The private half "
             "is written 0600 and never leaves; the public half is what the "
             "operator pins")
    pool_keygen.add_argument("--peer-id", required=True, metavar="ID",
                             help="this peer's stable identity")
    pool_keygen.add_argument("--out", required=True, metavar="PATH",
                             help="where to write the PRIVATE half. Treat this "
                                  "file as the identity itself: anyone holding "
                                  "it can sign as this peer")
    pool_keygen.add_argument("--public", required=True, metavar="PATH",
                             help="where to write the public half, the file "
                                  "handed to the operator out of band")

    pool_register = pool_sub.add_parser(
        "register",
        help="pin a peer's public key. The only way a key enters the pool's "
             "directory: a join request cannot introduce the key it is checked "
             "under")
    pool_register.add_argument("--dir", required=True, metavar="DIR",
                               help="the pool directory")
    pool_register.add_argument("--public", required=True, metavar="PATH",
                               help="the peer's public identity file. Check "
                                    "its fingerprint against what the peer "
                                    "told you over a second channel before "
                                    "pinning it")

    pool_rotate = pool_sub.add_parser(
        "rotate",
        help="replace a peer's active key. The old key stays in the directory "
             "and keeps verifying what it signed; it authorises nothing from "
             "the rotation onward")
    pool_rotate.add_argument("--dir", required=True, metavar="DIR",
                             help="the pool directory")
    pool_rotate.add_argument("--public", required=True, metavar="PATH",
                             help="the peer's NEW public identity file")
    pool_rotate.add_argument("--reason", default="rotation", metavar="TEXT",
                             help="why, recorded against the superseded key")

    pool_revoke_key = pool_sub.add_parser(
        "revoke-key",
        help="withdraw a key's authority. It keeps verifying, so the records "
             "it signed stay checkable by anyone holding the public half")
    pool_revoke_key.add_argument("--dir", required=True, metavar="DIR",
                                 help="the pool directory")
    pool_revoke_key.add_argument("--peer-id", required=True, metavar="ID",
                                 help="the peer whose key is revoked")
    pool_revoke_key.add_argument("--key-id", required=True, metavar="FP",
                                 help="the key fingerprint to revoke")
    pool_revoke_key.add_argument("--reason", required=True, metavar="TEXT",
                                 help="why, recorded against the key")

    pool_request = pool_sub.add_parser(
        "request",
        help="the PEER side: sign a join request against a charter you were "
             "given, carrying your signed peer offer and the artifact digest "
             "you will run")
    pool_request.add_argument("--charter", required=True, metavar="PATH",
                              help="the pool's signed charter.json. The request "
                                   "pins its DIGEST, so a charter re-signed "
                                   "with different terms invalidates it")
    pool_request.add_argument("--peer-id", required=True, metavar="ID",
                              help="this peer's stable identity")
    pool_request.add_argument("--artifact", required=True, metavar="DIGEST",
                              help="the candidate artifact this peer will run")
    pool_request.add_argument("--out", required=True, metavar="PATH",
                              help="where to write the signed join request")
    pool_request.add_argument("--ceiling", action="append", metavar="CAP",
                              help="the MOST authority this peer will accept. "
                                   "Repeatable. A pool tier grant not covered "
                                   "by it is refused")
    pool_request.add_argument("--trust", default="verified",
                              choices=["verified", "attested", "local",
                                       "trusted"],
                              help="the trust level this peer attests "
                                   "(default: verified)")
    pool_request.add_argument("--region", default="", metavar="NAME",
                              help="the placement region facet this peer "
                                   "attests")
    pool_request.add_argument("--hardware", default="", metavar="NAME",
                              help="the hardware facet this peer attests")
    pool_request.add_argument("--key", metavar="PATH",
                              help="this peer's SHARED key, the one exchanged "
                                   "with the operator out of band. Used only "
                                   "when --identity-key is not given")
    pool_request.add_argument("--identity-key", metavar="PATH",
                              help="this peer's private identity file from "
                                   "`pool keygen`. The join and the offer are "
                                   "both signed with it, and the result is "
                                   "verifiable by any holder of the public "
                                   "half rather than only by the operator")

    pool_join = pool_sub.add_parser(
        "join",
        help="decide a peer's signed join request against the charter. Prints "
             "the receipt and exits 1 on a refusal, naming the link it refused "
             "on")
    pool_join.add_argument("--dir", required=True, metavar="DIR",
                           help="the pool directory")
    pool_join.add_argument("--join", required=True, metavar="PATH",
                           help="the peer's signed join request (JSON)")
    pool_join.add_argument("--peer-key", metavar="PATH",
                           help="the SHARED key exchanged with this peer out "
                                "of band. Needed only for a legacy shared-key "
                                "join; a peer with a pinned public key is "
                                "verified against that and a shared-key join "
                                "from it is refused")
    pool_join.add_argument("--key", metavar="PATH",
                           help="the operator signing key; its fingerprint must "
                                "be in the charter's admit authority")

    pool_status = pool_sub.add_parser(
        "status",
        help="the operator view: members, tiers, what each holds, the effect "
             "class each tier admits, and who may admit, revoke and attest")
    pool_status.add_argument("--dir", required=True, metavar="DIR",
                             help="the pool directory")
    pool_status.add_argument("--json", action="store_true",
                             help="the charter and the full roster, including "
                                  "the append-only event ledger, and the "
                                  "health record")
    pool_status.add_argument(
        "--require-live", type=float, default=None, metavar="SECONDS",
        help="exit 1, naming them, if any member was not verified live "
             "within SECONDS (by `pool probe` or a delivered task). A health "
             "check: it withdraws nobody")

    pool_probe = pool_sub.add_parser(
        "probe",
        help="ask members to prove they are there: send a signed probe, "
             "verify the signed heartbeat under the member's pinned key, and "
             "record the answer in health.json. Changes no authority")
    pool_probe.add_argument("--dir", required=True, metavar="DIR",
                            help="the pool directory")
    pool_probe.add_argument("--peer", action="append", metavar="ID",
                            help="a member to probe. Repeatable. Default: "
                                 "every member")
    pool_probe.add_argument("--peer-addr", default=None, metavar="HOST:PORT",
                            help="where that member's `pool serve` listens. "
                                 "Needs exactly one --peer. Without it, the "
                                 "address of the member's last verified "
                                 "contact is used")
    pool_probe.add_argument("--dispatch-identity", required=True,
                            metavar="PATH",
                            help="the operator's PRIVATE identity file, the "
                                 "one tasks are signed with. The peer refuses "
                                 "a probe that does not verify under the "
                                 "operator key it pinned")
    pool_probe.add_argument("--timeout", type=float, default=10.0,
                            metavar="SECONDS",
                            help="how long to wait for each member "
                                 "(default: 10)")
    pool_probe.add_argument("--json", action="store_true",
                            help="every probe outcome as JSON")

    pool_withdraw = pool_sub.add_parser(
        "withdraw",
        help="remove a peer and report, in three disjoint sets, what that "
             "revokes, what it retains and what it orphans")
    pool_withdraw.add_argument("--dir", required=True, metavar="DIR",
                               help="the pool directory")
    pool_withdraw.add_argument("--peer", required=True, metavar="ID",
                               help="the peer to withdraw")
    pool_withdraw.add_argument("--reason", default="operator withdrawal",
                               metavar="TEXT",
                               help="why, recorded in the event ledger")
    pool_withdraw.add_argument("--key", metavar="PATH",
                               help="the operator signing key; its fingerprint "
                                    "must be in the charter's revoke authority")
    pool_withdraw.add_argument(
        "--identity-key", metavar="PATH",
        help="an operator private identity file. The withdrawal receipt is "
             "then signed with it, so any holder of the matching public key "
             "can check who removed whom. Its fingerprint must be in the "
             "charter's revoke authority (see `pool init --revoke-identity`)")

    pool_promote = pool_sub.add_parser(
        "promote",
        help="move a member up the ladder, by RECOUNTING the signed "
             "execution receipts the delivery ledger already holds for it. "
             "Reads the ledger; states no threshold of its own")
    pool_promote.add_argument("--dir", required=True, metavar="DIR",
                              help="the pool directory")
    pool_promote.add_argument("--peer", required=True, metavar="ID",
                              help="the member to move up the ladder")
    pool_promote.add_argument("--tier", required=True, metavar="NAME",
                              help="the rung to move it to. Must be a rung "
                                   "`pool init --tier` declared, so the cost "
                                   "of the rung was stated by the operator "
                                   "who owns the pool, not by the peer")
    pool_promote.add_argument("--key", metavar="PATH",
                              help="the operator signing key; its fingerprint "
                                   "must be in the charter's admit authority. "
                                   "Promotion is an ADMISSION decision and "
                                   "uses the admitting key, so a peer that "
                                   "compromised the attesting key cannot "
                                   "walk itself up the ladder")
    pool_promote.add_argument(
        "--identity-key", metavar="PATH",
        help="an operator private identity file, so the promotion receipt is "
             "signed with a key pair any holder of the matching public key "
             "can check. Its fingerprint must be in the charter's admit "
             "authority (see `pool init`)")

    pool_serve = pool_sub.add_parser(
        "serve",
        help="the PEER side: listen for signed tasks, run the artifact the "
             "task pins BY HASH, and answer with a signed execution receipt. "
             "Holds no secret that could admit anybody")
    pool_serve.add_argument("--charter", required=True, metavar="PATH",
                            help="the charter this peer joined, as it was "
                                 "handed to it. The task must pin its digest")
    pool_serve.add_argument("--identity-key", required=True, metavar="PATH",
                            help="this peer's PRIVATE identity file "
                                 "(`pool keygen --out`). It signs the receipt "
                                 "and names the peer the task must address")
    pool_serve.add_argument("--operator-public", required=True, metavar="PATH",
                            help="the operator's PUBLIC identity file, pinned "
                                 "out of band. A task that does not verify "
                                 "under it is refused on `task-signature`")
    pool_serve.add_argument("--host", default="127.0.0.1", metavar="HOST",
                            help="bind address (default: loopback)")
    pool_serve.add_argument("--port", type=int, default=0, metavar="PORT",
                            help="bind port; 0 asks the OS for a free one and "
                                 "the chosen port is printed")
    pool_serve.add_argument(
        "--allow-remote", action="store_true",
        help="permit a non-loopback bind. The channel has NO transport "
             "security: every record on it is signed, so nothing can be "
             "forged undetected, and nothing on it is secret — the artifact "
             "source crosses in the clear")
    pool_serve.add_argument("--workdir", default=None, metavar="DIR",
                            help="where artifacts are written and run, and "
                                 "where the ids of the tasks this peer has "
                                 "run are kept, so a restart does not run one "
                                 "again (default: a fresh temporary directory "
                                 "that is removed on exit, which forgets them)")
    pool_serve.add_argument("--timeout", type=float, default=300.0,
                            metavar="SECONDS",
                            help="how long one artifact may run (default: 300)")
    pool_serve.add_argument("--once", action="store_true",
                            help="serve one task and exit")

    pool_ledger = pool_sub.add_parser(
        "ledger",
        help="the delivery ledger: every task dispatched, its state, and the "
             "append-only event log including every refused second delivery")
    pool_ledger.add_argument("--dir", required=True, metavar="DIR",
                             help="the pool directory")
    pool_ledger.add_argument("--json", action="store_true",
                             help="the whole ledger as JSON")

    pool_digest = pool_sub.add_parser(
        "digest",
        help="print the artifact digest to pin with `pool init --artifact` "
             "and `pool request --artifact` for the files `run --pool "
             "private` would send: one file's sha256, or for several files "
             "a bundle digest over every file, its path and its mode")
    pool_digest.add_argument("files", nargs="+", metavar="FILE",
                             help="the composition's files, named relative "
                                  "to the working directory as `run --pool "
                                  "private` will name them")
    pool_digest.add_argument("--json", action="store_true",
                             help="the digest and the bundle manifest as JSON")

    attest_cmd = sub.add_parser(
        "attest",
        help="cryptographic attestation of a verified composition (item 127): "
             "sign a portable record that this exact composition was admitted "
             "(canonical IR hash + verdict + guarantees + timestamp), or "
             "--verify one. With --anchor, sign a chain-neutral record over a "
             "set of named digests instead (docs/revl-attest.md, "
             "docs/revl-anchor.md)")
    attest_cmd.add_argument(
        "target", metavar="TARGET", nargs="?",
        help="what to attest: a composition (a `.rvl` source, a compiled IR, "
             "or an `audit --json` document), or a `.revlbundle` directory, "
             "which is signed as a bundle and gets its `attestation.json` "
             "written for `revl deploy --bundle` (issue #3852). With "
             "--verify, the attestation JSON to check instead. With "
             "--anchor, optional: when given, its canonical composition hash "
             "is added under the name 'composition'")
    attest_cmd.add_argument(
        "--verify", action="store_true",
        help="verify mode: TARGET is an attestation JSON — check its signature "
             "(and, with --against, that the composition still matches). Exits "
             "nonzero if the attestation is invalid")
    attest_cmd.add_argument(
        "--anchor", action="store_true",
        help="anchor mode: sign a chain-neutral record over named sha256 "
             "digests (a composition hash, attestation digests, receipt "
             "digests) to publish to an external log or timestamping service "
             "(docs/revl-anchor.md). Emitted as JSON with --json")
    attest_cmd.add_argument(
        "--digest", action="append", metavar="NAME=DIGEST", default=None,
        help="with --anchor: a named sha256 digest to commit to, repeatable. "
             "The value is 64 lowercase hex characters")
    attest_cmd.add_argument(
        "--against", metavar="COMPOSITION", default=None,
        help="with --verify: the composition to re-hash and check the "
             "attestation against (a `.rvl` source or compiled IR). Omit to "
             "check only the signature over the attestation's embedded hash")
    attest_cmd.add_argument(
        "--key", metavar="PATH", default=None,
        help="the signing/verifying key file. Falls back to the "
             "REVL_ATTEST_KEY_FILE (a path) or REVL_ATTEST_KEY (the secret) "
             "environment variables. Never hardcoded")
    attest_cmd.add_argument(
        "--signer", metavar="NAME", default=None,
        help="an optional signer label recorded in (and signed into) the "
             "attestation; falls back to the REVL_ATTEST_SIGNER env var")
    attest_cmd.add_argument(
        "--certificate", action="store_true",
        help="sign a component certificate instead of an attestation (item "
             "474): the same admitted verdict, plus the recorded per-guarantee "
             "coverage, the proof model, the runtime evidence and the caveats, "
             "all read out of the formal package (docs/revl-attest.md)")
    attest_cmd.add_argument(
        "--verify-certificate", action="store_true",
        help="verify mode for a component certificate: TARGET is a "
             "certificate JSON, checked against its key and re-derived from "
             "the formal artifacts on this machine. Exits nonzero if it is "
             "invalid, if a guarantee's status moved, or if the composition "
             "changed with --against")
    attest_cmd.add_argument(
        "--formal", metavar="DIR", default=None,
        help="the formal package to read the per-guarantee evidence from "
             "(defaults to REVL_FORMAL_DIR, then `formal/` in the working "
             "directory or above this one)")
    attest_cmd.add_argument(
        "--json", action="store_true",
        help="machine-readable output: the attestation document, or the "
             "verify verdict as JSON")

    dash = sub.add_parser(
        "dash",
        help="the supervisor's cockpit (item 63): a READ-ONLY live view over a "
             "session or a recorded run — the dependency graph (realms, seams), "
             "the causal trace streaming, and the pending-decisions queue "
             "(boundary-widening acks, policy exceptions) with evidence "
             "attached (docs/dash.md)")
    dash.add_argument("files", nargs="+",
                      help=".rvl sources — the composition whose graph to show")
    # item 439 slice G8e: a COMPOSITION document argument is RESOLVED, so the
    # graph pane and the `--policy` exception queue read the rows and the
    # providers a `remote` row synthesizes.
    dash.add_argument(
        "--root", default=None, metavar="DIR",
        help="with a COMPOSITION document argument: the project root row "
             "provenance and origins are recorded against (default: the "
             "working directory). Ignored for module arguments")
    dash.add_argument("--trace", default=None, metavar="FILE",
                      help="an item-27 lifecycle JSONL (`revl run --trace`): "
                           "streams the causal pane with no live runtime")
    dash.add_argument("--timeline", default=None, metavar="FILE",
                      help="a replay recording JSON (a `revl_timeline` dump) for "
                           "the effect/emission detail behind the lifecycle")
    dash.add_argument("--live-state", default=None, metavar="FILE",
                      help="a live-state snapshot JSON "
                           "({generation, servedKeys, componentStates}, from a "
                           "running session): colors the graph as it stands now")
    dash.add_argument("--against", default=None, metavar="PREV.json",
                      help="a previous `audit --json` document; the boundary "
                           "additions since it become the widening queue (item 21)")
    dash.add_argument("--accept", action="append", default=[], metavar="CROSSING",
                      help="mark one added crossing as already acknowledged in "
                           "the queue (the token printed after `+`; repeatable)")
    dash.add_argument("--accept-all", action="store_true",
                      help="mark every added crossing as acknowledged")
    dash.add_argument("--policy", default=None, metavar="POLICY",
                      help="a boundary policy file (item 33); its violations over "
                           "the current audit are the policy-exception queue, "
                           "each with its why-trace as evidence")
    # issue #2756: opt in to the rejected-candidates section. The profile the
    # sources compile under decides whether the navigation is the full operator
    # record or the collapsed author verdict (observe._run_dash).
    dash.add_argument("--rejected", action="store_true",
                      help="add the rejected-candidates section: for each "
                           "candidate `--policy` refuses, the refused edge, the "
                           "guarantee it broke and the repairs `navigate` "
                           "allows. Read-only; nothing here runs or admits")
    dash.add_argument("--mcp-scope", action="append", default=[], metavar="COMPONENT",
                      help="treat COMPONENT as MCP/agent-admitted for the policy's "
                           "`mcp` sandbox (repeatable); `*` = every component")
    dash.add_argument("--watch", action="store_true",
                      help="periodic-refresh loop: re-read the sources and reprint "
                           "on an interval (read-only; Ctrl-C to stop)")
    dash.add_argument("--interval", type=float, default=2.0, metavar="SECONDS",
                      help="refresh interval for --watch (default: 2.0)")
    dash.add_argument("--no-color", action="store_true",
                      help="plain output with no ANSI color")
    dash.add_argument("--json", action="store_true",
                      help="print the structured model instead of the text view")

    repair = sub.add_parser(
        "repair",
        help="the repair loop (item 62): a faulting component fixes itself, "
             "within policy — regenerate/reuse -> gauntlet -> policy -> "
             "widening-ack -> hot-swap, unattended, with an incident dossier "
             "(docs/repair-loop.md)")
    repair.add_argument("files", nargs="+",
                        help=".rvl sources — the running composition to repair")
    repair.add_argument("--component", required=True,
                        help="the faulting component to repair")
    repair.add_argument("--trace", default=None, metavar="FILE",
                        help="a JSONL causal trace (`revl run --trace`): the "
                             "fault's why (item 27)")
    repair.add_argument("--candidate", action="append", default=[], metavar="FILE",
                        help="the regenerated repair source(s) — a whole "
                             "composition to swap in (repeatable)")
    repair.add_argument("--self-repair-policy", default=None, metavar="FILE",
                        help="which components may self-repair and which "
                             "capabilities a repair may touch; absent = closed "
                             "(nothing self-repairs)")
    repair.add_argument("--boundary-policy", default=None, metavar="FILE",
                        help="an item-33 boundary policy for the reach gate")
    repair.add_argument("--predicate", default=None, metavar="EXPR",
                        help="a bisect predicate to slice the fault to a step "
                             "(item 40)")
    repair.add_argument("--accept", action="append", default=[], metavar="CROSSING",
                        help="acknowledge a widening crossing (item 21 ack "
                             "token; repeatable)")
    repair.add_argument("--plan", action="store_true",
                        help="run every gate but do not swap (a rehearsal)")
    repair.add_argument("--no-record", action="store_true",
                        help="load without recording (disables the timeline "
                             "slice; the loop still runs)")
    repair.add_argument("--json", action="store_true",
                        help="print the incident dossier as JSON")

    # `revl bundle <sources...> --out DIR` / `revl verify <bundle>` - the
    # reproducible production bundle (roadmap item 305, docs/bundle.md). `bundle`
    # assembles source + IR + lock + per-backend emitted + policy + attestation
    # + gauntlet (+ optional topology) into one directory; `verify` recompiles it
    # and proves it rebuilds bit-for-bit, tier by tier.
    bundle_cmd = sub.add_parser(
        "bundle",
        help="assemble a reproducible production bundle: source, IR, lock, "
             "per-backend emitted artifacts, policy, attestation and gauntlet "
             "evidence in one .revlbundle directory (item 305, docs/bundle.md)")
    bundle_cmd.add_argument("files", nargs="+",
                            help=".rvl sources to bundle (the whole composition)")
    bundle_cmd.add_argument("--out", required=True, metavar="DIR",
                            help="the bundle directory to write (e.g. app.revlbundle)")
    bundle_cmd.add_argument(
        "--backend", action="append", default=[],
        type=tier_type(spelling="dir"), metavar=tier_metavar(),
        help="a backend to emit into the bundle; repeatable. Omit to emit every "
             f"backend ({', '.join(BUNDLE_BACKENDS)}). An emitter that is absent "
             "here is omitted quietly (exit 0); an emitter that REFUSES this IR "
             "is recorded under refusedBackends with its own diagnostic, printed, "
             "and exits 4")
    bundle_cmd.add_argument(
        "--topology", default=None, metavar="PLACEMENT",
        help="a placement/topology map (TOML or JSON) to carry in the bundle as "
             "topology.json; omit for a single-process bundle")
    bundle_cmd.add_argument(
        "--one-file", default=None, metavar="FILE",
        help="also pack the bundle into ONE self-contained file (e.g. "
             "app.revlbundle1) beside the --out directory; `revl verify FILE` "
             "checks it exactly as the directory (item 305)")
    bundle_cmd.add_argument(
        "--force", action="store_true",
        help="overwrite a non-empty --out directory; without it, bundling "
             "refuses to clobber an existing non-empty directory (guards "
             "against deleting unrelated files)")
    bundle_cmd.add_argument("--json", action="store_true",
                            help="print the bundle path and its runtime-manifest as JSON")

    # `revl emit --target temporal` (roadmap item 253): render a backend's
    # emitter in a chosen TARGET, a dimension orthogonal to `--backend`. A target
    # selects a rendering of the backend's emitter (its native runtime by
    # default); `temporal` is the Temporal TS-SDK rendering of the typescript
    # emitter (docs/design/253-temporal-target.md §4). This is NOT a new tier.
    emit_cmd = sub.add_parser(
        "emit",
        help="emit a backend's source in a chosen target (e.g. --target temporal "
             "renders the typescript emitter for the Temporal TS SDK, item 253)")
    emit_cmd.add_argument("files", nargs="+",
                          help=".rvl sources to compile and emit")
    emit_cmd.add_argument("--backend", default="typescript",
                          type=tier_type(spelling="dir"),
                          metavar=tier_metavar(),
                          help="the backend emitter to render (default: typescript)")
    emit_cmd.add_argument("--target", default=None, metavar="TARGET",
                          help="a rendering of the backend's emitter, orthogonal "
                               "to --backend. `temporal` renders the typescript "
                               "emitter for the Temporal TS SDK (item 253); omit "
                               "for the backend's native runtime")
    emit_cmd.add_argument("-o", "--output", default=None, metavar="PATH",
                          help="output path (default: stdout)")
    emit_cmd.add_argument("--runtime-import", default=None, metavar="PATH",
                          help="the import specifier the emitted module writes for the "
                               "runtime (typescript backend only; default "
                               "'../runtime.ts'). The browser target loads a flat "
                               "'./runtime.js' beside the module, so a build outside "
                               "this checkout passes `--runtime-import ./runtime.ts` "
                               "and lists its own runtime copy as a strip input "
                               "(docs/ts-runtime-contract.md, issue #3531)")

    verify_cmd = sub.add_parser(
        "verify",
        help="recompile a .revlbundle and prove it rebuilds bit-for-bit: source "
             "and IR hashes match, deps are locked, emitted artifacts correspond "
             "to each backend, capabilities match policy, evidence is present "
             "(item 305, docs/bundle.md). With --anchor FILE, verify a "
             "chain-neutral anchor record instead (docs/revl-anchor.md)")
    verify_cmd.add_argument(
        "bundle", metavar="BUNDLE", nargs="?",
        help="a bundle written by `revl bundle`: either the .revlbundle "
             "directory or a one-file bundle (--one-file); both verify "
             "identically. Omit when using --anchor")
    verify_cmd.add_argument(
        "--anchor", metavar="FILE", default=None,
        help="verify an anchor record written by `revl attest --anchor`: "
             "recheck its signature, recompute its anchor hash from the "
             "digests it carries, and optionally compare the digests the "
             "verifier holds with --digest. Exits nonzero if it is invalid")
    verify_cmd.add_argument(
        "--key", metavar="PATH", default=None,
        help="with --anchor: the verifying key file. Falls back to "
             "REVL_ATTEST_KEY_FILE (a path) or REVL_ATTEST_KEY (the secret)")
    verify_cmd.add_argument(
        "--digest", action="append", metavar="NAME=DIGEST", default=None,
        help="with --anchor: a named digest the verifier holds; the anchor may "
             "not commit to a different value for that name, or omit it. "
             "Repeatable")
    verify_cmd.add_argument("--json", action="store_true",
                            help="machine-readable tier-by-tier report, or the "
                                 "anchor verdict with --anchor")

    # `revl deploy MAP [--dry-run]` — admit a deploy map (roadmap item 118,
    # docs/design/118-revl-deploy.md §1.1). With --dry-run it is the deploy
    # analogue of `revl plan`: it runs the fallible, effect-free admission half
    # and prints the verdict each target would return, opening no boundary.
    # Without it, an admitted map is DEPLOYED over the process boundary
    # (`via = local`): the coordinated PREPARE/COMMIT/ABORT protocol runs across
    # one participant per process. The cross-machine / container launch
    # orchestration remains a following slice.
    deploy_cmd = sub.add_parser(
        "deploy",
        help="admit a deploy map (an item-56 placement map with per-process "
             "[deploy] tables) and, without --dry-run, deploy it over the "
             "process boundary via the coordinated PREPARE/COMMIT protocol "
             "(item 118)")
    deploy_cmd.add_argument("map", metavar="MAP",
                            help="the deploy/placement map (TOML or JSON): "
                                 "[processes.<p>] with an optional "
                                 "[processes.<p>.deploy] table per process")
    deploy_cmd.add_argument(
        "sources", nargs="*", metavar="SOURCE",
        help="optional .rvl sources compiled for the admission check: with "
             "--dry-run and no --bundle, the map's component names are resolved "
             "against them, so an unknown name is refused at plan time "
             "(issue #3857)")
    deploy_cmd.add_argument(
        "--dry-run", action="store_true",
        help="run the admission plan and stop before any COMMIT (design §1.1): "
             "print the targets, refusals and boundaries without opening a "
             "boundary or activating any participant")
    deploy_cmd.add_argument("--json", action="store_true",
                            help="machine-readable verdict (targets, refusals, "
                                 "boundaries)")
    # §2 attestation-chain admission on the PREPARE path. When --bundle is
    # given, the whole-composition chain is re-hashed against the staged bytes
    # and verified under the operator's own key(s) BEFORE any boundary opens; a
    # refused chain refuses the whole deploy with nothing to roll back.
    deploy_cmd.add_argument(
        "--bundle", metavar="DIR",
        help="an attested reproducible bundle (item 305) to admit before "
             "deploying: its whole-composition attestation chain is re-hashed "
             "against the staged bytes and verified in PREPARE (item 118 §2), "
             "and a refused chain refuses the deploy before any boundary opens")
    deploy_cmd.add_argument(
        "--key", metavar="PATH", action="append",
        help="a file holding the raw HMAC verify key the receiver trusts; "
             "repeatable. Used only with --bundle (each key is selected by its "
             "attestation key_id). With no key the chain cannot be verified and "
             "admission refuses at the signer link")
    deploy_cmd.add_argument(
        "--backend", default="python",
        type=tier_type(spelling="dir"), metavar=tier_metavar(),
        help="the receiver backend whose emitted artifact bytes the chain is "
             "re-hashed over when --bundle is given (default: python)")
    deploy_cmd.add_argument(
        "--require-gauntlet", action="store_true",
        help="with --bundle, REFUSE a chain that binds no item-31 gauntlet "
             "evidence rather than admitting on absent evidence")
    deploy_cmd.add_argument(
        "--require-conformance", action="store_true",
        help="with --bundle, REFUSE a chain that binds no item-306 conformance "
             "cert for --backend rather than admitting on absent evidence")

    # `revl deploy-admit` — the FAR-SIDE runner of the deploy orchestration
    # channel (roadmap item 118, design §1.3 steps 4–5 / step 7). It reads one
    # JSON request per line off stdin and answers each with a verdict its OWN
    # local trust store minted: a PREPARE admit-request runs the chain verify, a
    # COMMIT commit-request runs the load-time measurement. It is the process a
    # transport spawns — locally as `python -m revl deploy-admit ...`, and across
    # a machine boundary as the same command behind `ssh <host>` once the
    # deferred staging + pinned-host-key leg lands. The trust configuration is
    # the runner's own (these flags), never anything the request carries (S2.4).
    admit_cmd = sub.add_parser(
        "deploy-admit",
        help="the far-side deploy runner: read JSON admit/commit requests on "
             "stdin, verify each against THIS host's own trust store, and write "
             "a signed verdict per line to stdout (item 118)")
    admit_cmd.add_argument(
        "--key", metavar="PATH", action="append",
        help="a file holding a raw HMAC verify key THIS host trusts; repeatable. "
             "The file is read the way attest.load_key reads it (one trailing "
             "newline stripped). The request carries no key (S2.4), so with no "
             "--key the chain cannot be verified and admission refuses at the "
             "signer link")
    admit_cmd.add_argument(
        "--host-key", metavar="PATH",
        help="a file holding this host's own signing key (design R5: the "
             "receipt key is the host's identity), read the way attest.load_key "
             "reads it (one trailing newline stripped). PREPARE signs its "
             "admission verdict with it, and COMMIT signs the load-time "
             "measurement with it; with no --host-key a COMMIT refuses rather "
             "than returning an unsigned, unattributable measurement")
    admit_cmd.add_argument(
        "--require-gauntlet", action="store_true",
        help="REFUSE a chain that binds no item-31 gauntlet evidence. The host "
             "is the floor: a request may add this requirement but never turn it "
             "off (S2.4)")
    admit_cmd.add_argument(
        "--require-conformance", action="store_true",
        help="REFUSE a chain that binds no item-306 conformance cert for the "
             "request's backend. The host is the floor: a request may add this "
             "requirement but never turn it off (S2.4)")
    admit_cmd.add_argument(
        "--max-age", metavar="SECONDS", type=float, action=_StoreOnce,
        help="REFUSE an attestation whose signed timestamp is more than SECONDS "
             "old (freshness TTL). Off by default: a host that names no window "
             "accepts any past attestation a trusted key once signed")
    admit_cmd.add_argument(
        "--not-before", metavar="INSTANT", action=_StoreOnce,
        help="REFUSE an attestation signed before INSTANT, a unix timestamp or "
             "an ISO-8601 instant (typically the last deploy this host "
             "accepted). An independent anchor: replaying an old-but-still-in-"
             "window attestation fails against it")
    admit_cmd.add_argument(
        "--capability-ceiling", metavar="NAME", action="append",
        help="REFUSE a staged composition that reaches a capability outside "
             "these names; repeatable. Measured from the signature-bound "
             "ir/ir.json, not from policy.json")
    admit_cmd.add_argument(
        "--revoked-key", metavar="KEY_ID", action="append",
        help="REFUSE a chain signed by KEY_ID; repeatable. Revokes one signer "
             "while the other key files it trusts stay in force")
    admit_cmd.add_argument(
        "--recheck-source", action="store_true",
        help="re-run THIS host's frontend over the staged source and REFUSE "
             "unless it admits and reproduces the staged IR, instead of trusting "
             "the signer's gate run")
    admit_cmd.add_argument(
        "--runtime-version", metavar="NAME=VER", action="append",
        help="a runtime this host reports on its verdicts (e.g. python=3.14); "
             "repeatable. These are the versions bound into the load-time "
             "measurement a later audit correlates against")

    # `revl federation-apply PLAN [--dry-run]`: an all-or-nothing update of
    # several co-located compositions, written as a plan file (issue #2718).
    # The admission half compiles each composition's new source, runs the
    # consumer contracts and the irreversible-crossing rule through
    # `deploy.federation_admission`, and reports any capability the new
    # generation reaches and the one it replaces does not. Without --dry-run it
    # also drives the coordinated PREPARE/COMMIT protocol, runs the plan's
    # health probes after the commit, and unwinds the update when a probe
    # fails, times out or is interrupted.
    fed_cmd = sub.add_parser(
        "federation-apply",
        help="admit a federation plan (new sources, consumer contracts, health "
             "probes) and, without --dry-run, apply it as one co-located "
             "all-or-nothing update (item 2718)")
    fed_cmd.add_argument("plan", metavar="PLAN",
                         help="the federation plan (TOML or JSON): "
                              "[compositions.<id>] tables with each "
                              "composition's `source`, optional `prior` "
                              "generation, `health_probe` and "
                              "`allow_capabilities`, plus [[contracts]] "
                              "consumer surfaces")
    fed_cmd.add_argument(
        "--dry-run", action="store_true",
        help="run only the effect-free admission half and print the verdict; "
             "opens no boundary and moves no composition off its prior "
             "generation")
    fed_cmd.add_argument("--json", action="store_true",
                         help="machine-readable verdict (admission, widened "
                              "capabilities, participant outcomes, probes)")
    fed_cmd.add_argument(
        "--state-dir", metavar="DIR",
        help="the participant state directory for THIS generation (default: "
             "<wal-dir>/federation/<federation>/<generation>). It is locked "
             "for the whole apply and used once: a directory that already "
             "holds a decision record is refused before anything is written")
    fed_cmd.add_argument(
        "--probe-timeout", type=float, default=30.0, metavar="SECONDS",
        help="how long one declared health probe may run before it counts as "
             "failed and its process group is killed (default: 30)")

    # `revl truc <verb> ...` — a namespaced door onto the standalone `truc`
    # binary (roadmap item 136, slice S2). This is a pure passthrough: the tail
    # after `truc` is handed verbatim to truc's own launcher (`revl.truc:main`,
    # the same entry point the `truc` console script calls), so every verb truc
    # grows — `add`/`rm`/`assemble`/`ship` — works through `revl truc <verb>`
    # without this dispatch knowing any of them. REMAINDER captures the tail
    # untouched (flags included), so `revl truc add X` == `truc add X`.
    truc_cmd = sub.add_parser(
        "truc",
        help="the revl component manager — `revl truc <verb>` is the namespaced "
             "form of the standalone `truc <verb>` (add/rm/assemble/ship/"
             "reproduce); the tail is passed through unchanged (docs/truc.md)")
    truc_cmd.add_argument("truc_args", nargs=argparse.REMAINDER, metavar="...",
                          help="the truc verb and its arguments, forwarded as-is")
    _add_trust_exported(parser)
    return parser


#: The commands that do not take `--trust-exported` (issue #2547): `mcp
#: serve`, whose own door decides how each file compiles by `--author-trust`,
#: and `truc`, whose tail is forwarded verbatim to the component manager.
_NO_TRUST_EXPORTED = (("mcp", "serve"), ("truc",))


def _add_trust_exported(parser, path: tuple = ()) -> None:
    """Give every leaf command `--trust-exported` (issue #2547). Without it, a
    file under `.revl/export/` compiles under the authoring profile; with it,
    as the operator's own, for this one command only. Every parser in the tree
    is a `_Parser`, so only the full spelling opts out; one that is not would
    accept an abbreviation, and building the tree refuses it."""
    if not isinstance(parser, _Parser):
        raise TypeError(f"revl {' '.join(path)}: parser is not a revl _Parser, "
                        f"so it would accept an abbreviated {TRUST_EXPORTED}")
    actions = [a for a in parser._actions
               if isinstance(a, argparse._SubParsersAction)]
    if not actions:
        if path not in _NO_TRUST_EXPORTED:
            parser.add_argument(
                TRUST_EXPORTED, action="store_true",
                help="compile files under .revl/export/ as your own instead of "
                     "under the authoring profile they get by default, for "
                     "this command only; stderr names each file it compiled "
                     "that way")
        return
    seen: set[int] = set()
    for action in actions:
        for name, child in action.choices.items():
            if id(child) not in seen:
                seen.add(id(child))
                _add_trust_exported(child, path + (name,))
