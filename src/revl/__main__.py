"""CLI: revl <cmd> (the documented happy path) — `python -P -m revl <cmd>`
is the absolute-interpreter fallback for callers that always run a venv's
interpreter by its full path (the `-P` is the PYTHONSAFEPATH safety bit,
issue #317); both spellings reach this module, and the issue #317 / #336
window that bare `-m` has is closed by `drop_cwd_entry` (and fully
avoided by the `revl` console script this file is the entry point of).

`main()` is argument-parser assembly (`revl.cli.parser.build_parser`) plus
dispatch. The per-command handlers live in `revl.cli.{change,interop,observe}`;
the shared-`ir` commands (test / query / erase-report / audit / version /
compile) and the G8 boundary analysis stay here — the latter because
`_boundary`/`_extern_reachability` are the one authoritative boundary walk that
`plan`, `query`, `audit_diff`, `registry`, `profile`, and the mcp server all
import from `revl.__main__`.
"""

from __future__ import annotations

import json
import sys

# issue #317: `-m` puts the working directory at sys.path[0], so a `cordis.py`
# or `yaml.py` next to a composition would be imported instead of the real
# module. Drop it before anything else this entry point pulls in.
from ._safepath import drop_cwd_entry

drop_cwd_entry()

import importlib

from .compiler import compile_files
from .diagnostics import obligations, report
from .errors import RevlError
from .holes import render as render_holes
from .inverse import inverse_class

from .cli.document import (  # noqa: F401 — _wiring_documents re-exported
    _RESOLVES_A_COMPOSITION, _composition_document, _wiring_documents)
from .cli.parser import (
    build_parser, split_program_args, unknown_arguments_message,
)


def _deferred(module: str, name: str):
    """A handler that imports `module` (relative to this package) on its first
    call, then hands `args` to `module.name`.

    Issue #2196: importing every subcommand's handler module here made each
    `revl compile` spawn pay for subsystems it never runs (`revl.run` pulls
    asyncio and ssl). The name keeps its place in this module, so dispatch,
    `from revl.__main__ import _run_plan` and a test that monkeypatches it all
    work as before."""
    def handler(args):
        return getattr(importlib.import_module(module, __package__), name)(args)
    handler.__name__ = handler.__qualname__ = name
    return handler


_run_apply = _deferred(".cli.change", "_run_apply")
_run_branch = _deferred(".cli.change", "_run_branch")
_run_canary = _deferred(".cli.change", "_run_canary")
_run_compare = _deferred(".cli.change", "_run_compare")
_run_estop = _deferred(".cli.change", "_run_estop")
_run_migrate = _deferred(".cli.change", "_run_migrate")
_run_plan = _deferred(".cli.change", "_run_plan")
_run_quarantine = _deferred(".cli.change", "_run_quarantine")
_run_recover = _deferred(".cli.change", "_run_recover")
_run_repair = _deferred(".cli.change", "_run_repair")
_run_replay = _deferred(".cli.change", "_run_replay")
_run_undo = _deferred(".cli.change", "_run_undo")
_run_contract = _deferred(".cli.interop", "_run_contract")
_run_export = _deferred(".cli.interop", "_run_export")
_run_fmt = _deferred(".cli.interop", "_run_fmt")
_run_gen_types = _deferred(".cli.interop", "_run_gen_types")
_run_import = _deferred(".cli.interop", "_run_import")
_run_mcp = _deferred(".cli.interop", "_run_mcp")
_run_serve = _deferred(".cli.interop", "_run_serve")
_run_sourcemap = _deferred(".cli.interop", "_run_sourcemap")
_run_attest = _deferred(".cli.observe", "_run_attest")
_run_changelog = _deferred(".cli.observe", "_run_changelog")
_run_dash = _deferred(".cli.observe", "_run_dash")
_run_diff = _deferred(".cli.observe", "_run_diff")
_run_context = _deferred(".cli.observe", "_run_context")
_run_explain = _deferred(".cli.observe", "_run_explain")
_run_history_query = _deferred(".cli.observe", "_run_history_query")
_run_metrics = _deferred(".cli.observe", "_run_metrics")
_run_profile = _deferred(".cli.observe", "_run_profile")
_run_trace = _deferred(".cli.observe", "_run_trace")
_run_why = _deferred(".cli.observe", "_run_why")
_run_promote = _deferred(".cli.promote", "_run_promote")
_run_slo = _deferred(".cli.slo", "_run_slo")
_run_update = _deferred(".update.cli", "_run_update")


# The G8 boundary walk lives in `revl.boundary` (a CLI-free module) so the
# modules that need it need not import this whole command-dispatch graph
# (issue #543 P-10). Re-exported here because `plan`, `query`, `audit_diff`,
# `registry`, `profile`, `placement`, and the mcp server historically reach
# these names as `revl.__main__._boundary` / `._extern_reachability` / etc.
from .boundary import (  # noqa: F401 — re-exported for back-compat
    _UNKNOWN_DISPATCH, _boundary, _extern_reachability, _fn_call_names,
    _ref_provenance)


def _run_query(args, ir: dict) -> int:
    """`revl query <question> <target> <files...>` — the composition query
    layer (docs/queries.md). A miss (unknown component/service/key) is a
    non-zero exit with the known names, not a crash."""
    from .query import QUERIES, render

    handler = QUERIES[args.query_command]
    if args.query_command == "drift":
        result = handler(ir, args.target, gains=args.gains, losses=args.loses)
    else:
        result = handler(ir, args.target)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render(result))
    return 0 if result.get("ok") else 1


def _run_test(args, ir: dict) -> int:
    """`revl test` — compile and run the composition's `test` blocks."""
    from .test import test_command  # noqa: PLC0415 - lazy, issue #2196
    return test_command(ir, args.backend, sweep=getattr(args, "sweep", False),
                        mock_requires=getattr(args, "mock_requires", False),
                        schedule_seed=getattr(args, "schedule_seed", None),
                        schedule_seeds=getattr(args, "schedule_seeds", None),
                        fault_profile=getattr(args, "fault_profile", None),
                        fault_profile_events=getattr(
                            args, "fault_profile_events", None),
                        list_tests=getattr(args, "list_tests", False),
                        filter_pattern=getattr(args, "filter", None),
                        verbose=getattr(args, "verbose", False),
                        report=getattr(args, "report", None))


def _run_erase_report(args, ir: dict) -> int:
    """`revl erase-report --realm R`: right-to-erasure evidence (docs/erase-report.md).

    With `--receipt-key` (or an exported REVL_ERASURE_KEY* ), the report is
    SIGNED: a portable receipt naming every replica the erasure reaches rides
    inside the document under `receipt` (roadmap item 472, src/revl/
    erasure_receipt.py). Without a key the document is byte-identical to the
    report this command always produced.

    Asking for a receipt that cannot be signed (a key no route can resolve, a
    `--receipt-signer` whose bytes are not UTF-8 text) is an error: a message on
    stderr and exit 1, with no document printed, because a receipt that does not
    exist must not be printed as one."""
    from . import attest  # noqa: PLC0415 — only for attest's signing refusals
    from . import erasure_receipt  # noqa: PLC0415
    from .erase_report import build_report, render  # noqa: PLC0415

    report_doc = build_report(
        ir, args.realm,
        prove_residue=not getattr(args, "no_residue_proof", False))
    key_path = getattr(args, "receipt_key", None)
    receipt = None
    if report_doc.get("ok") and (key_path or erasure_receipt.key_from_env()):
        # A key this process cannot resolve, a key whose bytes are not UTF-8
        # text, and a name the canonical spelling cannot carry are the same
        # class of answer as any other unresolved input: a message on stderr and
        # a nonzero exit before the document is printed, which is what every
        # other verb here does. Letting any of them escape the handler made a
        # missing key or an undecodable --receipt-signer a traceback rather than
        # an answer an operator can act on (issue #824 review, #851 review).
        # `attest.NotCanonicalizable` is a `ValueError`, not a `RevlError`, so it
        # has to be named here: the same pair `deploy.py` catches. A receipt that
        # was never produced prints no report, and the run can be retried without
        # the key.
        try:
            receipt = erasure_receipt.make_receipt(
                report_doc, erasure_receipt.resolve_key(key_path), ir=ir,
                signer=getattr(args, "receipt_signer", None))
        except (RevlError, attest.NotCanonicalizable) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        report_doc["receipt"] = receipt
    if args.json:
        print(json.dumps(report_doc, indent=2))
    else:
        print(render(report_doc))
        if receipt is not None:
            print()
            print(erasure_receipt.render_receipt(receipt))
    if not report_doc.get("ok"):
        return 1
    # a proven state-gone + untouched other realms is a clean report;
    # a bare crossing does not fail (it is enumerated, by design), but an
    # unproven teardown or a breached other realm does.
    state = report_doc["inProcessStateGone"]["noResidueProof"]
    residue_bad = state.get("available") and not state.get("proven")
    breached = not report_doc["otherRealmsUntouched"]["untouched"]
    return 1 if (residue_bad or breached) else 0


def _run_policy(args) -> int:
    """`revl policy evaluate` (item 290) — the dry-run explain verb. Runs the
    SAME `policy.evaluate` and reports, per component, which rules select it and
    which clauses pass/fail with the recorded fact vs the threshold. Never
    admits, refuses, or mutates: exit 0 clean, 1 when anything would be refused,
    2 on a parse/usage error."""
    from .audit_diff import audit_report  # noqa: PLC0415
    from .compiler import compile_source  # noqa: PLC0415
    from .policy import (PolicyError, explain, load_policy,  # noqa: PLC0415
                         render_explain)

    try:
        policy = load_policy(args.policy_file)
    except (PolicyError, RevlError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    key = None
    if getattr(args, "key", None):
        from .attest import load_key  # noqa: PLC0415
        key = load_key(args.key)
    trusted = frozenset(getattr(args, "trusted_publisher", []) or [])

    evidence: dict = {}
    origins: dict = {}
    evidence_ir: dict = {}
    recompute = bool(getattr(args, "recompute", False))
    recompute_ir: dict = {}
    recompute_gauntlet = None
    # the source set the cold gauntlet producer compiles under --recompute
    # (§4): the .rvl files in source mode, the entry's source text in registry
    # mode. Only assembled when --recompute is on.
    gauntlet_args: dict | None = None

    try:
        if getattr(args, "registry", None):
            # registry mode: evaluate a published entry as if admitted (§7).
            from . import registry as reg  # noqa: PLC0415
            if not args.candidate:
                print("error: --registry needs --candidate NAME",
                      file=sys.stderr)
                return 2
            registry = reg.Registry.from_dir(args.registry)
            entry = next((e for e in registry.entries
                          if e.name == args.candidate), None)
            if entry is None:
                print(f"error: no registry entry named {args.candidate!r}",
                      file=sys.stderr)
                return 2
            # issue #2563: name the entry's REAL `component.rvl`, the file it
            # was read from. A label here (`component.rvl`) answers no file,
            # so the export rule sees nothing and an entry whose source lives
            # in an export directory evaluated with the operator's trust.
            ir = compile_source(entry.source, entry.source_path)
            audit = audit_report(ir)
            name = next(iter(audit.get("boundary") or {}), args.candidate)
            evidence[name] = entry.evidence_bundle or reg.EvidenceBundle()
            origins[name] = "registry"
            evidence_ir[name] = reg._normalize_ir_for_attest(
                compile_source(entry.source, entry.source_path))
            if recompute:
                recompute_ir[name] = ir
                # the cold gauntlet compiles the same file, by the same real
                # path, so it cannot be the one compile that still sees a label
                gauntlet_args = {"files": [entry.source_path]}
        else:
            if not args.files:
                print("error: policy evaluate needs a POLICY and PROGRAM.rvl "
                      "(or --registry --candidate)", file=sys.stderr)
                return 2
            # item 439 (issue #118), slice G8e: a COMPOSITION document
            # argument. `revl audit --policy` runs this same `policy.evaluate`
            # over a RESOLVED composition (slice G8c); this verb compiled the
            # same document as a MODULE, so it read an empty audit graph,
            # selected no component and printed "clean" with exit 0 for a
            # composition the gate itself refuses. A dry run of a gate is read
            # as what the gate would do, so that silence failed OPEN: it is the
            # ONE positive verdict on this path, and it disagreed with the gate
            # it previews. A refusal here exits 2 (usage), because 1 already
            # means "a component would be refused".
            resolved = _composition_document(args, label="policy evaluate",
                                             refuse_code=2)
            if isinstance(resolved, int):
                return resolved
            ir = compile_files(args.files) if resolved is None else resolved
            audit = audit_report(ir)
            comps = list(audit.get("boundary") or {})
            for name in comps:
                origins[name] = "source"
                if recompute:
                    recompute_ir[name] = ir
            if recompute:
                gauntlet_args = {"files": list(args.files)}
            if getattr(args, "evidence", None):
                from . import registry as reg  # noqa: PLC0415
                bundle = reg.load_evidence_bundle(args.evidence)
                target = args.component or (comps[0] if len(comps) == 1 else None)
                if target is None:
                    print("error: --evidence needs --component NAME when the "
                          "composition has more than one component",
                          file=sys.stderr)
                    return 2
                evidence[target] = bundle
                origins[target] = "registry"
                evidence_ir[target] = reg._normalize_ir_for_attest(ir)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    # §4: the cold gauntlet is operator-run at evaluation time (needs no
    # attestation root). Guarded broadly — the gauntlet grades rather than
    # raises, but a runtime/toolchain gap must degrade to "no dossier", never
    # crash the dry-run; every other facet still recomputes.
    if recompute and gauntlet_args is not None:
        try:
            from .mcp import gauntlet as _gauntlet  # noqa: PLC0415
            from .mcp.session import Session  # noqa: PLC0415
            recompute_gauntlet = _gauntlet.run(Session(), gauntlet_args,
                                               over_the_transport=False)
        except Exception:  # noqa: BLE001 — a producer gap is not a dry-run crash
            recompute_gauntlet = None

    scope = getattr(args, "mcp_scope", []) or []
    mcp_components = (frozenset(audit.get("boundary") or {})
                     if "*" in scope else frozenset(scope))

    # the producer that RUNS the program under --recompute (issue #1780: it is
    # passed in, so revl.policy never imports the runtime)
    recompute_producer = None
    if recompute:
        from .evidence_recompute import recompute_component as recompute_producer  # noqa: PLC0415

    result = explain(policy, audit, mcp_components, evidence=evidence,
                     origins=origins, trusted_publishers=trusted, key=key,
                     evidence_ir=evidence_ir, recompute=recompute,
                     recompute_ir=recompute_ir,
                     recompute_gauntlet=recompute_gauntlet,
                     recompute_producer=recompute_producer,
                     component=args.component)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render_explain(result))
    return 1 if result["refused"] else 0


def _run_simulate_swap(args) -> int:
    """`revl simulate swap OLD NEW --history RUN.wal` (issue #2713) — re-run a
    recorded history against a changed component.

    Slice 1 is the preflight: read the history, name every fact that keeps it
    from being re-runnable (a torn or unfinished recording, a crossing with no
    recorded outcome, no `determinism` record, a parameterized method whose
    arguments are not on the record, a component outside the pure subset), and
    run nothing while one is missing. Slice 2 runs only when the preflight is
    clean: OLD must reproduce every recorded outcome, NEW is executed for each
    recorded call, and the first returned value that moved is named and stops
    the run. The execution is offline against a stub host, so no effect fires
    and the recording is untouched.

    Exit 0 when the history is replayable, OLD reproduces every step and NEW
    changes nothing; 1 when the preflight names a missing fact or the first
    difference is found (including a value OLD could not reproduce); 2 on a
    usage, read or compile error."""
    from .simulate_swap import SwapError, ok, render, swap

    try:
        document = swap(args.old, args.new, args.history,
                        component=getattr(args, "component", None))
    except SwapError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(document, indent=2))
    else:
        print(render(document))
    return 0 if ok(document) else 1


def _run_simulate(args) -> int:
    """`revl simulate policy-diff OLD NEW --history RUN.wal` (item 468 / issue
    #820) — the bounded preview a policy change over recorded history opens.

    Reads the action set out of one WAL, decides each recorded action under OLD
    and under NEW through the two legs `policy.capability_verdict` reads (the
    deny-lists and the closed allow-lists), and prints the newly allowed set, the
    newly denied set, and a blast radius bounded by the recorded action set
    rather than by a number this command invents.

    The admission refuses a crossing on more legs than those two: the
    agent-sandbox allow-list, the taint-flow tier, the approval and declassify
    rules, the declaration-strength floors, the evidence bundle and the recovery
    surface decide by facts a WAL does not carry. `policy_diff.LEGS` names every
    leg with the fact it reads, a recorded pair whose surface moves on one of
    them is reported undecided with the leg named rather than unchanged, and no
    writer records the declared capability scope at all, so the action set of a
    WAL a recorder wrote is empty and those records are withheld instead of
    printing as a clean diff.

    Never admits, refuses or mutates. Exit 0 when the change newly allows no
    recorded crossing, leaves none undecided and withholds none; 1 when any of
    those is true, so a preview that could not decide an action, could not name
    one, or could not read the history whole (a torn tail, or a recording that
    never reached its `activation-complete` record) does not report the change
    clean; 2 on a usage, parse or read error."""
    if args.simulate_command == "swap":
        return _run_simulate_swap(args)
    from .policy import PolicyError, component_realms, load_policy
    from .policy_diff import PolicyDiffError, diff, load_history, render, widened

    if args.simulate_command != "policy-diff":
        print(f"error: unknown simulate verb `{args.simulate_command}`",
              file=sys.stderr)
        return 2
    try:
        old = load_policy(args.old)
    except (PolicyError, RevlError, OSError) as error:
        print(f"error: cannot read policy `{args.old}`: {error}", file=sys.stderr)
        return 2
    try:
        new = load_policy(args.new)
    except (PolicyError, RevlError, OSError) as error:
        print(f"error: cannot read policy `{args.new}`: {error}", file=sys.stderr)
        return 2

    # A realm-scoped rule decides an action by the realms its component joins,
    # and the WAL records none. The composition is the only source of them, so
    # an action a realm rule selects is undecided without `--composition`.
    realms: dict = {}
    if args.composition:
        # item 439 (issue #118), slice G8e: `--composition` takes the same
        # COMPOSITION document `revl audit` resolves, and compiling it as a
        # MODULE produced an empty manifest — so every action a realm-scoped
        # rule selects was reported undecided, exactly as if the operator had
        # not passed `--composition` at all. That direction is the refusing
        # one, so this is a correction rather than a repair: undecided is not a
        # clean diff, but it is a false statement about a document that DOES
        # name the realms its rows join. A refusal exits 2, this verb's usage
        # status, for the same reason `policy evaluate` uses 2.
        resolved = _composition_document(args, label="simulate policy-diff",
                                         files=args.composition, refuse_code=2)
        if isinstance(resolved, int):
            return resolved
        try:
            document = (compile_files(args.composition)
                        if resolved is None else resolved)
            manifest = document.get("manifest") or {}
        except RevlError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        for entry in manifest.get("components") or []:
            realms[entry.get("name")] = component_realms(manifest,
                                                         entry.get("name"))
    try:
        wal = load_history(args.history)
    except PolicyDiffError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    result = diff(old, new, wal, realms=realms, label=args.history)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render(result))
    return 1 if widened(result) else 0


def _run_goal(args, ir: dict) -> int:
    """`revl goal audit` — the blind-spot report (item 441 / issue #120, S2).

    A pure function of the compiled IR: the class-(c) capabilities the run
    reaches that the termination contract's cone does not observe
    (`goal_audit.blind_spot`). A composition with no goal service has no
    contract, and the command says so and exits 0 (there is nothing to audit;
    §5.3's empty-contract refusal is a session freeze rule, not a `revl check`
    fact, and is S3's)."""
    from .goal_audit import blind_spot, render  # noqa: PLC0415 — lazy
    if args.goal_command == "audit":
        report = blind_spot(ir)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(render(report))
        return 0
    raise AssertionError(f"unknown goal subcommand {args.goal_command!r}")


def _runtime_ceiling_surface(wal_path: str) -> dict:
    """Project observed budget outcomes from one WAL into the audit JSON.

    Keep the source path and WAL sequence beside each copied ceiling record so
    a consumer can verify the values against the original durable record. Do
    not expose the rest of the WAL here: effect arguments and error details can
    contain host data unrelated to the audit surface.
    """
    from .wal import read_wal  # noqa: PLC0415 — only when a WAL was requested

    loaded = read_wal(wal_path)
    outcomes = {"emission-complete", "emitted-then-refused",
                "emission-refused", "emission-failed"}
    records = []
    for entry in loaded["records"]:
        if not isinstance(entry, dict) or entry.get("record") not in outcomes:
            continue
        ceiling = entry.get("ceiling")
        seq = entry.get("seq")
        if type(seq) is not int or not isinstance(ceiling, dict) or not ceiling:
            continue
        records.append({"record": entry["record"], "seq": seq,
                        "ceiling": ceiling})
    return {"wal": wal_path,
            "activation_complete": bool(loaded["complete"]),
            "torn": bool(loaded["torn"]),
            "records": records}


def _run_audit(args, ir: dict) -> int:
    """`revl audit` — composition manifest + G8 boundary surface, with the
    item-33 policy gate (`--policy`), the authority-drift gate (`--diff`), and
    the issue-#2725 participant-class plan view (`--deploy-map`)."""
    deploy_map_path = getattr(args, "deploy_map", None)
    if deploy_map_path is not None:
        if getattr(args, "policy", None) or getattr(args, "diff", None):
            print("error: `--deploy-map` cannot be combined with `--policy` or "
                  "`--diff`", file=sys.stderr)
            return 2
        try:
            participant_surface = _participant_surface(deploy_map_path, ir)
        except (OSError, ValueError) as error:
            print(f"error: cannot read deploy map {deploy_map_path!r}: {error}",
                  file=sys.stderr)
            return 2
    else:
        participant_surface = None
    runtime_ceilings = None
    spec_results = None
    if getattr(args, "spec_results", None):
        if getattr(args, "policy", None) or getattr(args, "diff", None):
            print("error: `--spec-results` lists recorded function-spec checks "
                  "in the plain audit report and cannot be combined with "
                  "`--policy` or `--diff`", file=sys.stderr)
            return 2
        # issue #2705: the audit is static, so the result of checking a
        # function's `ensures` spec is a RECORDED fact. Read the `function_specs`
        # section of the last `revl test --report json` run; anything else is
        # refused rather than silently read as "never run".
        from .audit_diff import spec_results_from_report  # noqa: PLC0415

        try:
            with open(args.spec_results, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError) as error:
            print(f"error: cannot read spec results {args.spec_results}: {error}",
                  file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print(f"error: spec results {args.spec_results} is not a "
                  "`revl test --report json` document", file=sys.stderr)
            return 2
        spec_results = spec_results_from_report(payload)
    if getattr(args, "wal", None):
        if not args.json or getattr(args, "policy", None) or getattr(args, "diff", None):
            print("error: `--wal` requires the plain `revl audit --json` report "
                  "and cannot be combined with `--policy` or `--diff`",
                  file=sys.stderr)
            return 2
        from .wal import WALIntegrityError  # noqa: PLC0415 — only with --wal
        try:
            runtime_ceilings = _runtime_ceiling_surface(args.wal)
        except (OSError, ValueError, WALIntegrityError) as error:
            print(f"error: cannot read audit WAL {args.wal}: {error}",
                  file=sys.stderr)
            return 2
    if getattr(args, "policy", None):
        # the third leg of the gate (item 33): absolute authority. The policy
        # is evaluated as set operations over the same audit graph `--diff`
        # and `--json` already build; a violation refuses admission with a
        # why-trace naming the offending chain.
        from .audit_diff import audit_report  # noqa: PLC0415
        from .policy import (approval_admission, evaluate,  # noqa: PLC0415
                             load_policy, render_report)

        policy = load_policy(args.policy)
        audit = audit_report(ir)
        scope = args.mcp_scope
        mcp_components = (frozenset(audit.get("boundary") or {})
                         if "*" in scope else frozenset(scope))
        # item 290 plumbing: give the gate the evidence bundle, key, and trust
        # set when the policy carries evidence rules. Absent otherwise, so a
        # policy with none evaluates exactly as before.
        evidence: dict = {}
        origins: dict = {}
        evidence_ir: dict = {}
        key = None
        if getattr(args, "key", None):
            from .attest import load_key  # noqa: PLC0415
            key = load_key(args.key)
        trusted = frozenset(getattr(args, "trusted_publisher", []) or [])
        if getattr(args, "evidence", None):
            from . import registry as reg  # noqa: PLC0415
            comps = list(audit.get("boundary") or {})
            target = comps[0] if len(comps) == 1 else None
            if target is not None:
                evidence[target] = reg.load_evidence_bundle(args.evidence)
                origins[target] = "registry"
                evidence_ir[target] = reg._normalize_ir_for_attest(ir)
        violations = evaluate(policy, audit, mcp_components=mcp_components,
                              evidence=evidence, origins=origins,
                              trusted_publishers=trusted, key=key,
                              evidence_ir=evidence_ir)
        # item 522 (issue #1196), the confirmation gate's missing half.
        # `capability C requires approval` is the operator's authority raising
        # `C` to confirm-required. `policy.approval_admission` enforces it —
        # but it was only ever CALLED from `mcp.session`, so it was a session
        # gate, and the surface an operator actually reads before shipping,
        # `revl audit --policy`, reported the very same composition CLEAN.
        # Measured on this tree before this line: a computer-use agent that
        # reaches `ui.click` with no covering `with` edge, under a policy
        # reading `capability ui.click requires approval`, printed "boundary
        # policy: clean — every component's reach is within its declared
        # authority" and exited 0, while loading it in a session refused it.
        # A gate whose static surface says clean is a gate an operator learns
        # not to consult. `evaluate` is untouched (every other caller keeps its
        # exact contract); this is the ONE surface that claimed to be the gate.
        violations = violations + approval_admission(policy, ir)
        if args.json:
            print(json.dumps(
                {"policy": args.policy,
                 "violations": [{"kind": v.kind, "component": v.component,
                                 "token": v.token, "message": v.message,
                                 "why": v.why.to_json()} for v in violations],
                 "refused": bool(violations)}, indent=2))
        else:
            print(render_report(policy, violations))
        return 1 if violations else 0
    if getattr(args, "diff", None):
        from .audit_diff import audit_report, evaluate, render  # noqa: PLC0415
        with open(args.diff, encoding="utf-8") as handle:
            prev = json.load(handle)
        new = audit_report(ir)
        result = evaluate(prev, new, accepted=set(args.accept),
                          accept_all=args.accept_all)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(render(result, args.diff))
        return 1 if result["widened"] else 0
    boundary = _boundary(ir)
    from .distribute import distributability  # noqa: PLC0415 - lazy, issue #2196
    distribution = distributability(ir)
    from .audit_diff import extern_backends, extern_body_digests  # noqa: PLC0415
    from .cardinality import cardinality  # noqa: PLC0415
    card = cardinality(ir)
    manifest = ir.get("manifest") or {}
    declared_externs = [
        {"name": ext["name"], "class": ext.get("class"),
         # issue #2692: the derived inverse-provenance class. Always present,
         # `unknown` included, so a consumer never reads "no fact" as "no field".
         # Must match `audit_report`'s entry key-for-key.
         "inverse": inverse_class(ext),
         # item 396: a ref-only extern crosses on its ref tier, so the shared
         # helper unions the ref backends in (`audit_report` calls the same one).
         "backends": extern_backends(ext),
         # issue #3182: a digest per host body or ref pin (`audit_report` calls
         # the same helper). Absent when the extern has no host code.
         **({"body_digests": digests}
            if (digests := extern_body_digests(ext)) else {}),
         # item 373: carry the reach onto the audit extern entry so the surface
         # can name what a crossing is bounded to. Absent unless declared, so the
         # `--json` audit of every existing composition is byte-identical.
         **({"reach": ext["reach"]} if ext.get("reach") else {}),
         # item 484: carry the `deferred` modifier onto the audit extern entry.
         # The IR has always recorded it (`lower._lower_externs`), the surface
         # syntax has always admitted it (`extern emission deferred fn`), and
         # `revl.session_commit`/`revl.mcp.approval` have always branched on it —
         # but the audit surface, the one a reviewer reads to enumerate the
         # boundary, dropped it, so a deferrable crossing rendered
         # byte-identically to an immediate one. Absent unless declared, so an
         # immediate emission's entry stays byte-identical to today's.
         **({"deferred": True} if ext.get("deferred") else {}),
         # item 396 option B: the ref provenance (`tier: "path#symbol"`), so a
         # review can see WHERE a crossing's implementation lives when it moved
         # out of the audited document. item 410 prefixes the root KIND
         # (`stdlib:path#symbol`) so a reviewer sees which trust domain the
         # crossing reaches into at a glance. Absent unless a ref is used.
         **({"refs": {tier: _ref_provenance(r)
                      for tier, r in (ext.get("refs") or {}).items()}}
            if ext.get("refs") else {})}
        for ext in ir.get("externs") or []
    ]
    if args.json:
        # The manifest + G8 audit as the versioned interchange format
        # (docs/interchange-format.md, roadmap item 28): `stamp` adds the
        # `schema_version`/`kind` header additively, over the same body
        # earlier consumers already read.
        from .interchange import stamp  # noqa: PLC0415
        # item 309 added capability_registers + recovery_surface to
        # audit_report; the interchange body must carry them too so it stays the
        # byte-for-byte unstamped audit report (test_version_is_additive_body_unchanged).
        from .audit_diff import (  # noqa: PLC0415
            _capability_registers, _env_surface, _function_specs_surface,
            _generated_surface, _recovery_surface, _retention_surface,
            _routes_surface, _secrets_surface)
        from .cardinality import cardinality  # noqa: PLC0415
        document = stamp(
            {"manifest": manifest, "boundary": boundary,
             "externs": declared_externs,
             "distributability": distribution,
             "capability_registers": _capability_registers(ir),
             "recovery_surface": _recovery_surface(ir),
             # item 260: the per-component crossing-count ceilings, next to
             # distributability. Must match audit_report byte-for-byte
             # (test_version_is_additive_body_unchanged), so it is the same call.
             "cardinality": cardinality(ir),
             # item 256 Slice 2: the audit secrets table (name + capability only).
             # ADDITIVE and present only when a secret is bound, so this must match
             # audit_report byte-for-byte (test_version_is_additive_body_unchanged);
             # `_secrets_surface` spreads `{}` for a secret-free composition.
             **_secrets_surface(ir),
             # item 350: the environment-contract table (the `boot` component's
             # config schema — name/type/required/secret/bound, never a value).
             # ADDITIVE and present only when a boot component is declared, so
             # this must match audit_report byte-for-byte
             # (test_version_is_additive_body_unchanged).
             **_env_surface(ir),
             # item 308 F10: the report-only retaining-extern surface. ADDITIVE
             # and present only when a resource handle reaches a non-inverse
             # callee; must match audit_report byte-for-byte
             # (test_version_is_additive_body_unchanged), so it is the same call.
             **_retention_surface(ir),
             # issue #1896: the model digest behind each generated types file;
             # must match audit_report byte-for-byte, so it is the same call.
             **_generated_surface(ir),
             # issue #2705: the functions that state an `ensures` spec, with
             # the last recorded check. Must match audit_report byte-for-byte
             # when no recorded run is supplied (the additive-body test does
             # not pass --spec-results), so it is the same call.
             **_function_specs_surface(ir, spec_results),
             # issue #3851: the route table. Must match audit_report
             # byte-for-byte (test_version_is_additive_body_unchanged), so it
             # is the same call. Additive, present only when a route exists.
             **_routes_surface(ir)})
        if runtime_ceilings is not None:
            document["runtime_ceilings"] = runtime_ceilings
        if participant_surface is not None:
            classes, refusals = participant_surface
            # Issue #2725: additive, and only when `--deploy-map` was given, so
            # every existing `revl audit --json` body is byte-identical.
            document["participantClasses"] = classes
            if refusals:
                document["participantRefusals"] = refusals
        print(json.dumps(document, indent=2))
        return 1 if participant_surface is not None and participant_surface[1] else 0
    print("composition (providers first):", " -> ".join(manifest.get("loadOrder") or []))
    for row in ir.get("generated_from") or []:
        print(f"generated: {row['file']} from {row['model']} "
              f"(sha256 {row['sha256'][:12]}, checked against the model)")
    # issue #2705: the functions that state an `ensures` spec, with the result
    # of the last recorded check. "unrun" is not a failure: the audit is a
    # static surface, so a spec no recorded `revl test --report json` run has
    # checked yet says exactly that (docs/function-specs.md).
    from .audit_diff import _env_table, function_specs_table  # noqa: PLC0415
    specs = function_specs_table(ir, spec_results)
    if specs:
        print("\nfunction specs (last recorded result):")
        for row in specs:
            print(f"  fn {row['function']} ensures {row['spec']}  "
                  f"(last result: {row['last_result']})")
    # item 350: the environment contract, printed before the components — it is
    # what the host must inject BEFORE any of them can load. Name, type,
    # requiredness and the author-written bound only; a value never reaches the
    # audit (it arrives at `revl run --env` time and never enters the IR).
    contract = _env_table(ir)
    if contract:
        print(f"\nenvironment contract (boot component {contract['component']}):")
        for row in contract["fields"] or []:
            bound = row.get("bound")
            if not bound:
                shape = "unbounded"
            elif bound.get("negated") or any(
                    isinstance(v, dict) for v in bound.get("values") or []):
                # issue #3506: `not` and `lo..hi` ranges, spelled as written
                from .run import _bound_render  # noqa: PLC0415
                shape = _bound_render(bound)
            elif bound.get("kind") == "under":
                shape = f'under "{bound.get("prefix")}"'
            else:
                shape = "in [" + ", ".join(repr(v) for v in bound.get("values") or []) + "]"
            marks = ["required" if row["required"] else "optional", shape]
            if row["secret"]:
                marks.append("secret")
            source = row.get("source")
            if source:
                marks.append(f'from {source.get("kind")} "{source.get("name")}"')
            print(f"  {row['name']}: {row['type']}  ({', '.join(marks)})")
        if not contract["fields"]:
            print("  — (declares no fields: the host injects nothing)")
    for entry in manifest.get("components") or []:
        name = entry["name"]
        isolate = entry.get("isolate") or {}

        def _decorate(key: str) -> str:
            return f"{key}@{isolate[key]}" if key in isolate else key

        print(f"\ncomponent {name}  ({entry.get('file') or '?'})")
        print(f"  requires: {', '.join(_decorate(k) for k in entry.get('inject') or []) or '—'}")
        print(f"  provides: {', '.join(_decorate(k) for k in entry.get('provides') or []) or '—'}")
        for key, metadata in (entry.get("intercept") or {}).items():
            print(f"  intercept: {key} {metadata}")
        stats = boundary.get(name)
        if stats is None:
            continue
        host = stats.get("externs") or []
        if stats["emissions"] or stats["awaits"] or host \
                or stats.get("compensatedHostEmissions"):
            detail = []
            if stats["emissions"]:
                caps = stats.get("capabilities") or {}

                def _scoped(label: str) -> str:
                    scope = caps.get(label) or ["*"]
                    return (f"{label} [{', '.join(scope)}]"
                            if scope != ["*"] else label)

                # the union is the G8 answer to "where can this component
                # reach"; `*` in it means some dependency's declaration
                # makes no promise, which is the thing worth seeing
                reach = sorted({c for scope in caps.values() for c in scope})
                # issue #940: `compensated` is a count of the LABELS in this
                # list that carry a compensating undo, so "of them" is the
                # claim the number actually supports — it can never exceed the
                # list, and a label compensated at two sites counts once.
                detail.append(f"emissions: {', '.join(_scoped(e) for e in stats['emissions'])}"
                              f" ({stats['compensated']} of them compensated)")
                if reach:
                    detail.append(f"capabilities: {', '.join(reach)}")
            # issue #940: compensation reached through an emitting HOST fn or
            # extern has no `key.method` label, so it is not in the list above
            # and not in that count. Naming it keeps the two from reading as
            # one population.
            if stats.get("compensatedHostEmissions"):
                detail.append("compensated host emissions: "
                              + ", ".join(stats["compensatedHostEmissions"]))
            if stats["awaits"]:
                detail.append(f"iteration boundaries: {stats['awaits']}")
            if host:
                def _host_extern(e: dict) -> str:
                    if e.get("class") == "first-class dispatch":
                        return (f"{e['name']} (reached through first-class "
                                "function dispatch — what runs is not statically "
                                "boundable)")
                    # item 247: a scoped extern renders its declared token the
                    # same way a scoped emission does (`label [db]` above),
                    # because that token — not the name below it — is what a
                    # `capability <glob>` policy rule selects on. An unscoped
                    # extern has no scope to show and renders as before.
                    scope = (f" [{', '.join(e['capabilities'])}]"
                             if e.get("capabilities") else "")
                    base = (f"{e['name']}{scope} ({e['class']}, "
                            f"{'+'.join(e['backends']) or 'no bodies'})")
                    # item 396 option B: name WHERE a ref crossing's host code
                    # lives, so a review sees the implementation moved out of the
                    # audited document.
                    if e.get("refs"):
                        prov = ", ".join(f"@{tier} ref {loc}"
                                         for tier, loc in sorted(e["refs"].items()))
                        base += f" [{prov}]"
                    return base

                rendered = ", ".join(_host_extern(e) for e in host)
                detail.append(f"host code: {rendered}")
            # item 260: the per-capability crossing-count ceiling, under the
            # capabilities line. Bounded tokens join one clause; every unbounded
            # token is loud on its own clause, never folded into a comma list
            # (docs/design/260 §1.2).
            card_entry = card.get(name)
            if card_entry:
                per_cap = card_entry.get("per_capability") or {}
                bounded = [f"{token} <= {info['bound']} per activation"
                           for token, info in per_cap.items()
                           if info.get("kind") == "bounded"]
                # a certified iteration whose initial fuel is still a config
                # field: the ceiling is symbolic until composition pins it
                # (docs/design/260 §2.2, §1.2).
                bounded += [f"{token} <= {info['expr']} per activation "
                            f"({info['per_iter']} per iteration)"
                            for token, info in per_cap.items()
                            if info.get("kind") == "bounded-symbolic"]
                if bounded:
                    detail.append(f"cardinality: {', '.join(bounded)}")
                for token, info in per_cap.items():
                    if info.get("kind") == "unbounded":
                        detail.append(
                            f"cardinality: {token} UNBOUNDED "
                            f"({info.get('reason')})")
            print(f"  boundary: {'; '.join(detail)}")
        else:
            print("  boundary: none — fully revertible (G8)")
    # issue #3851: the plain-text audit prints the same route table as the
    # JSON `routes` key, so the human view answers "what can POST /notes
    # reach" without reading the IR.
    from .audit_diff import _routes_surface as _routes_plain  # noqa: PLC0415
    routes = _routes_plain(ir).get("routes") or []
    if routes:
        print("\nroutes:")
        for r in routes:
            auth = f"  auth {r['auth']}" if r.get("auth") else ""
            caps = (f"  reaches {', '.join(r['capabilities'])}"
                    if r.get("capabilities") else "")
            print(f"  {r['method']} {r['path']}  -> {r['op']}  "
                  f"(handler {r['component']}{auth}{caps})")
    templates = manifest.get("templates") or []
    if templates:
        # G8: the instance dimension is dynamic (docs/design-v2-instances.md,
        # decision 7). These are spawn targets — runtime instances, not
        # static composition members — so their multiplicity is `× dynamic`.
        print("\ninstance-parametric components (× dynamic — spawned at runtime, "
              "each in its own local realm):")
        for name in templates:
            stats = boundary.get(name) or {}
            emissions = stats.get("emissions") or []
            surface = (f"emissions: {', '.join(emissions)}"
                       if emissions else "no emissions")
            print(f"  {name} × dynamic  ({surface})")
    instances = manifest.get("instances") or []
    if instances:
        # Capability attenuation per instance (item 66,
        # docs/capability-attenuation.md): the spawner → child narrowing.
        # A child's granted set is a checked subset of what the spawner
        # holds; `attenuated` is the authority dropped on the way down —
        # the least-authority proof, per lineage edge.
        print("\ncapability attenuation (per instance — lineage narrows, "
              "never widens):")
        for edge in instances:
            holds = ", ".join(edge.get("holds") or []) or "—"
            granted = ", ".join(edge.get("granted") or []) or "—"
            dropped = ", ".join(edge.get("attenuated") or [])
            tail = f"  (dropped: {dropped})" if dropped else ""
            print(f"  {edge['parent']} → {edge['child']}: "
                  f"holds [{holds}] ⊇ grants [{granted}]{tail}")
    if declared_externs:
        print("\nexterns (verbatim host code — unchecked inside, typed at the boundary):")
        for ext in declared_externs:
            # item 373: name the REACH between the classification and the
            # backends, so a confined crossing is visibly distinct from an
            # unconfined one (`engine_run [emission] reach: confined(cwd)
            # backends: py, ts`). A bare emission carries no reach and prints
            # exactly as before — byte-compatible.
            reach = ext.get("reach")
            # issue #2971: `reach` now carries the item-373 confinement
            # (`kind`/`target`) and/or the declared host-body reach
            # (`caps`/`basis`). Print each half only when it is present, so an
            # extern that writes only `reaches [...]` renders as
            # `reach: reaches [fs]`, and the item-373 output is unchanged.
            reach_parts = []
            if reach and "kind" in reach:
                reach_parts.append(f"{reach['kind']}({reach['target']})")
            if reach and "caps" in reach:
                reach_parts.append(f"reaches [{', '.join(reach['caps'])}]")
            reach_str = (f"  reach: {'; '.join(reach_parts)}"
                         if reach_parts else "")
            # item 484: the `deferred` modifier reads INSIDE the bracket, in the
            # same order the declaration is written (`extern emission deferred fn
            # outbox_deliver`), so a deferrable crossing is distinguishable from
            # an immediate one. `deferred` is emission-only (`lower.py` rule 1 of
            # `_check_deferred_extern`), so the class word is always `emission`
            # here. Absent unless declared — a bare emission prints exactly as
            # before, byte-compatible.
            deferred_str = " deferred" if ext.get("deferred") else ""
            print(f"  {ext['name']}  [{ext['class']}{deferred_str}]{reach_str}  "
                  f"backends: {', '.join(ext['backends']) or '—'}")
    if distribution:
        print("\ndistributability (interop-bridge §4: which services may cross a process seam):")
        width = max(len(name) for name in distribution)
        for name in sorted(distribution):
            verdict = distribution[name]
            print(f"  {name:<{width}}  {verdict['verdict']:<20} "
                  f"{'; '.join(verdict['reasons'])}")
    # item 308 F10 (docs/design/308-effect-ownership-modes.md, "The honest
    # limitation: retaining externs"): the report-only retention surface. B1
    # refuses a borrow that escapes through a revl position; a host body that
    # keeps the handle it was handed escapes through a surface no clause can
    # see, because the declaration does not say "retains". So the frontier is
    # LISTED for a human instead of refused, and the section is printed only
    # when there is one — a handle-free composition renders exactly as before.
    retention = _retention_surface_rows(ir)
    if retention:
        print("\nretention surface (item 308 F10 — report-only: a host body may "
              "keep a handle it is handed; revl cannot see inside one):")
        width = max(len(row["callee"] or "") for row in retention)
        for row in retention:
            print(f"  {row['callee']:<{width}}  [{row['class']}]  "
                  f"{row['kind']}  param {row['index']} `{row['param']}`: "
                  f"{row['type']} (carries {row['resource']})")
        print("  a declared inverse is excluded — teardown closing a handle is "
              "the contract working, not a retention hazard")
    # item 411, Slice 1: the sandbox envelope + effective reach per sandboxed
    # process, when a placement is supplied. `net=none` is printed alongside
    # each seam-served key's provider reach, so it is never readable as a
    # total-egress claim about the composition.
    if getattr(args, "placement", None):
        from .placement import _load_placement, sandbox_audit_view  # noqa: PLC0415
        lines, sb_err = sandbox_audit_view(ir, _load_placement(args.placement))
        if sb_err:
            print(f"\nsandbox placement: error: {sb_err}")
            return 1
        if lines:
            print()
            for line in lines:
                print(line)
        # item 515 S5: each model role's binding per host and the bindings
        # digest. Prints nothing for a composition with no routed model action.
        from .placement import model_binding_view  # noqa: PLC0415
        if _wiring_documents(list(args.files))[0]:
            # A composition document's rows are resolved, not parsed as
            # modules, and this view reads modules; say so rather than print
            # nothing, which would read as "no bindings".
            lines, mb_err = (["model bindings (item 515): not computed for a "
                              "composition document; run `revl audit` over "
                              "its modules with --placement"], None)
        else:
            lines, mb_err = model_binding_view(
                list(args.files), _load_placement(args.placement))
        if mb_err:
            print(f"\nmodel bindings: error: {mb_err}")
            return 1
        if lines:
            print()
            for line in lines:
                print(line)
    # item 309: `revl audit --recovery` — the replay-class view. Every inverse,
    # deferred emission, and compensation with its replay class (`replay: free`
    # for a declared/keyed idempotent entry, `replay: fenced` for an undeclared
    # inverse, `recovery: human-finish` for an unkeyed owed emission) and its
    # register (`declared`/`keyed`/item 440's `read`).
    if getattr(args, "recovery", None):
        for line in _recovery_audit_view(ir):
            print(line)
    if participant_surface is not None:
        classes, refusals = participant_surface
        from . import participant_classes  # noqa: PLC0415 — lazy, CLI-only
        print(f"\nparticipant classes (deploy map {deploy_map_path}):")
        for line in participant_classes.render(classes, refusals):
            print(line)
        if refusals:
            return 1
    return 0


def _participant_surface(path: str, ir: dict) -> tuple[dict, list]:
    """The `revl audit --deploy-map` view: one typed class per participant and
    the plan-time refusals those classes raise (issue #2725).

    The map is the SAME deploy map `revl deploy` reads, and the class derivation
    is the same `participant_classes.plan_refusals` deploy admission appends, so
    the reporting surface and the gate cannot disagree about a plan.
    """
    from . import participant_classes  # noqa: PLC0415 — lazy, CLI-only
    from .deploy import _load_deploy_map  # noqa: PLC0415 — same reader as deploy

    placement = _load_deploy_map(path)
    return (participant_classes.participant_classes(ir, placement),
            participant_classes.plan_refusals(ir, placement))


def _retention_surface_rows(ir: dict) -> list:
    """The item-308 F10 retention rows, through the one implementation the
    `--json` document uses, so the two views cannot drift."""
    from .resources import retention_surface  # noqa: PLC0415
    return retention_surface(ir.get("externs"), ir.get("types"),
                             ir.get("services"))


def _recovery_audit_view(ir: dict) -> list:
    """The `--recovery` replay-class lines (item 309 §"question 4", point 1)."""
    from .audit_diff import _recovery_surface  # noqa: PLC0415
    surface = _recovery_surface(ir)
    lines = ["recovery surface (item 309): replay class per boundary crossing"]
    if not surface:
        lines.append("  (none — no inverse, deferred emission, or compensation)")
        return lines
    for entry in surface:
        register = entry.get("register")
        kind = entry.get("kind")
        if kind == "inverse":
            # item 440: the read tier is its own class — a `undo pure` inverse is
            # re-dispatched with no key and no fence, and never escalates.
            cls = ("replay: read" if register == "read"
                   else "replay: free" if register else "replay: fenced")
        elif kind == "owed-emission":
            # item 440 §(b): the seam can now ACT on this classification, but only
            # under the operator's `recovery may re-issue owed emissions` knob, so
            # the class says "re-issuable" rather than promising a fire.
            cls = ("replay: re-issuable" if register in ("read", "keyed")
                   else "recovery: human-finish")
        else:  # compensation
            cls = ("compensate: keyed-retry" if register == "keyed"
                   else "compensate: best-effort")
        reg = f"idempotent: {register}" if register else "idempotent: none (fenced)"
        lines.append(f"  {entry['name']:<24} {kind:<14} {cls:<24} {reg}")
    return lines


def _run_version(args, ir: dict) -> int:
    """`revl version` — derive the required semver bump from the interface diff
    (docs/derived-versioning.md)."""
    from .version import derive, render  # noqa: PLC0415
    if args.emit_manifest:
        # the diff input for a later `--against`: the compiled composition,
        # which (unlike an audit report) carries the `services` table.
        print(json.dumps(ir, indent=2))
        return 0
    if not args.against:
        print("error: `revl version` needs --against PREV.json (a previous "
              "compiled composition) or --emit-manifest", file=sys.stderr)
        return 2
    try:
        with open(args.against, encoding="utf-8") as handle:
            previous = json.load(handle)
    except OSError as error:
        print(f"error: cannot read {args.against}: {error}", file=sys.stderr)
        return 1
    try:
        result = derive(previous, ir, previous_version=args.current_version)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render(result, args.against))
    return 0


def _run_compile(args, ir: dict) -> int:
    """`revl compile` — the default: write the compiled IR document."""
    rendered = json.dumps(ir, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(rendered + "\n")
    else:
        print(rendered)
    return 0


def _run_emit(args) -> int:
    """`revl emit` — render a backend's emitter in a chosen target (item 253).

    A target is a dimension orthogonal to `--backend`: it selects a RENDERING of
    the backend's emitter, defaulting to that backend's native runtime.
    `--target temporal` renders the typescript emitter for the Temporal TS SDK
    (docs/design/253-temporal-target.md §4). Wiring it as a target rather than a
    seventh runnable backend is what keeps it a variant, not a tier."""
    from .bundle import _emitter  # noqa: PLC0415 — lazy, the shared emitter loader

    try:
        ir = compile_files(args.files)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    module = _emitter(args.backend)
    if module is None or not hasattr(module, "emit"):
        print(f"error: no emitter for backend {args.backend!r}", file=sys.stderr)
        return 2

    target = args.target
    if target is not None and args.backend != "typescript":
        print(f"error: --target {target!r} is only available for the typescript "
              f"backend in this release (item 253)", file=sys.stderr)
        return 2

    # issue #3531: the browser target loads a flat ./runtime.js beside the
    # module, so a build outside this checkout names its own runtime copy.
    runtime_import = getattr(args, "runtime_import", None)
    if runtime_import is not None and args.backend != "typescript":
        print("error: --runtime-import is only available for the typescript "
              "backend in this release", file=sys.stderr)
        return 2

    try:
        kwargs = {}
        if target is not None:
            kwargs["target"] = target
        if runtime_import is not None:
            kwargs["runtime_import"] = runtime_import
        rendered = module.emit(ir, **kwargs)
    except (RevlError, ValueError) as error:
        # ValueError covers the emitter's own EmitError channel (a closed-
        # allowlist refusal travels here with its why-trace).
        print(f"error: {error}", file=sys.stderr)
        return 1

    if isinstance(rendered, dict):  # a multi-file emitter (wasm)
        rendered = "\n".join(f"// === {name} ===\n{text}"
                             for name, text in sorted(rendered.items()))
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(rendered)
    else:
        sys.stdout.write(rendered)
    return 0


def _run_idiom(args) -> int:
    """`revl idiom [NAME] [--json]`: the minimal admitted example of one
    construct and the rules that make it correct (issue #1701,
    `revl.idioms`); with no name, the list."""
    import json  # noqa: PLC0415

    from . import idioms  # noqa: PLC0415 - reads the idiom files on first use

    if args.name is None:
        rows = [{"name": n, "summary": idioms.get(n)["summary"]} for n in idioms.names()]
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            width = max(len(r["name"]) for r in rows)
            for row in rows:
                print(f"{row['name']:<{width}}  {row['summary']}")
        return 0
    entry = idioms.get(args.name)
    if entry is None:
        print(f"error: no idiom named {args.name!r}; the idioms are "
              f"{', '.join(idioms.names())}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(idioms.served(entry), indent=2))
    else:
        sys.stdout.write(idioms.render(entry))
    return 0


def _run_grammar(args) -> int:
    """`revl grammar` — the language surface small enough to carry in a prompt.

    Default prints the short human-readable summary (the same text `revl_grammar`
    hands back over MCP); `--prompt` prints the dense, complete grammar meant
    for direct injection into an LLM authoring system prompt (roadmap item 346,
    also shipped verbatim as docs/syntax-2.0.prompt.txt). Both live in
    `grammar_summary.py`, not duplicated here."""
    from .grammar_summary import PROMPT_GRAMMAR, PROSE_GRAMMAR

    if getattr(args, "tool", None):
        return _run_tool_grammar(args)
    if (getattr(args, "format", None) or getattr(args, "notes", False)
            or getattr(args, "write", False) or getattr(args, "check", False)):
        return _run_source_grammar(args)
    sys.stdout.write(PROMPT_GRAMMAR if args.prompt else PROSE_GRAMMAR)
    return 0


def _run_tool_grammar(args) -> int:
    """`revl grammar --tool Service.operation`: the argument half of a tool
    contract, derived from the service declaration (issue #2704).

    A `validated` emission already ships its return type as a schema and a
    grammar; this does the same for what a model may ask the program to do, and
    reports the operation's declared effect (`emission`, `capabilities`). The
    output is one JSON document: the schema, its GBNF grammar, the JSON-Schema
    dialect, the digests and the effect, all compile-time constants. It adds no
    runtime and claims no argument-value refinement, which needs the caller's
    held authority at the host's call boundary."""
    from . import tool_schema  # noqa: PLC0415 - lazy, keeps the CLI import lean
    from .compiler import compile_files  # noqa: PLC0415

    if not args.sources:
        print("error: `grammar --tool` needs the sources that declare the "
              "service (e.g. `revl grammar --tool Mail.send app.rvl`)",
              file=sys.stderr)
        return 2
    service, _, operation = args.tool.partition(".")
    if not service or not operation:
        print("error: --tool takes SERVICE.OPERATION (e.g. Mail.send)",
              file=sys.stderr)
        return 2
    try:
        ir = compile_files(args.sources)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    try:
        contract = tool_schema.tool_contract(ir, service, operation)
    except tool_schema.ToolSchemaError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(contract, indent=2, sort_keys=True) + "\n")
    return 0


def _run_source_grammar(args) -> int:
    """`revl grammar --format/--notes/--write/--check`: the grammar of revl
    source derived from the parser (issue #1661, `revl.source_grammar`)."""
    from pathlib import Path  # noqa: PLC0415

    from . import source_grammar  # noqa: PLC0415 - lazy: reads the parser's source

    root = Path(__file__).resolve().parents[2]
    if args.check:
        stale = source_grammar.drifted(root)
        for path in stale:
            print(f"stale: {path}", file=sys.stderr)
        if stale:
            print("regenerate with: revl grammar --write", file=sys.stderr)
            return 1
        print(f"{source_grammar.COMMITTED_DIR}/ matches a fresh derivation from the parser")
        return 0
    if args.write:
        for path in source_grammar.write(root):
            print(f"wrote {path}")
        return 0
    if args.notes:
        sys.stdout.write(source_grammar.notes_text())
        return 0
    try:
        sys.stdout.write(source_grammar.render(args.format, args.category))
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


def _run_scaffold(args) -> int:
    """`revl scaffold` — a typed, holed skeleton from a spec (docs/scaffold.md).

    The generator is the new work; the rest reuses the same compile and
    obligation path every other verb shares. Human output writes the `.rvl`
    (or prints it) and lists the open holes on stderr, exactly as `revl
    compile` does for a draft; `--json` hands back the skeleton, its
    obligations, and each hole's fill spec in one document."""
    from .scaffold import ScaffoldError, build_spec, build_skeleton, scaffold_document

    try:
        spec = build_spec(
            service=args.service, provides=args.provides,
            component=args.component, requires=args.requires,
            capabilities=args.capabilities, methods=args.method,
            emits=args.emits, config=args.config, effect=not args.no_effect,
            resource_type=args.resource)
    except ScaffoldError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    filename = args.out or f"{spec.component}.rvl"

    if args.json:
        document = scaffold_document(spec, filename)
        document["path"] = args.out
        print(json.dumps(document, indent=2))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(document["source"])
        return 0

    source = build_skeleton(spec)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(source)
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        print(source, end="")

    # The obligations are the point: a scaffold is a draft, so report the holes
    # the way `revl compile` reports a draft's — on stderr, so a redirected
    # skeleton stays exactly the skeleton.
    holes = compile_source_holes(source, filename)
    if holes:
        plural = "s" if len(holes) > 1 else ""
        print(f"{len(holes)} open hole{plural} — a scaffold is a draft: it "
              f"compiles, admission refuses it until every hole is filled "
              f"(docs/holes.md)", file=sys.stderr)
        for rendered in render_holes(holes):
            print(f"  {rendered}", file=sys.stderr)
    return 0


def compile_source_holes(source: str, filename: str) -> list[dict]:
    """The open holes in a freshly compiled skeleton, or [] if it somehow has
    none. The generator only ever emits drafts, so this is the obligation list
    the human output renders."""
    from .compiler import compile_source
    return compile_source(source, filename).get("holes") or []


def _parse_overlay(overrides: list[str]) -> dict:
    """`--set @db.pool=16` into the invocation overlay (426 S2, §3.1 level 3).

    VALUES ONLY, never structure: the spelling reaches a field of a row that
    already exists and there is no `--add` or `--remove`, because the last level
    is where dynamic configuration lives and structure is the part that is
    declared, checked and diffable.
    """
    overlay: dict = {}
    for raw in overrides or []:
        target, sep, value = raw.partition("=")
        label, dot, field_name = target.strip().lstrip("@").partition(".")
        if not sep or not dot or not label or not field_name:
            raise RevlError("<invocation>", 1,
                            f"`--set {raw}` is not `@row.field=value`",
                            hint="the overlay names one field of one row: "
                                 "`--set @db.pool=16`")
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = value                    # a bare word is a string
        overlay[(label, field_name)] = parsed
    return overlay


def _print_table(table, document=None, provenance: bool = False) -> None:
    """The ROWS / WIRING panels, shared by `revl composition` and
    `revl layer check`."""
    from .composition import claim_str  # noqa: PLC0415

    print(f"COMPOSITION  {table.name}  (origin `{table.origin}`, "
          f"{len(table.rows)} rows)")
    print(f"             {table.source}")
    if table.slo:
        # item 473: the declared SLO contract is a composition-level promise, so
        # it is printed with the composition's identity rather than among the
        # rows. Absent for every composition that declares no `slo` block, so
        # this panel changes no existing output. The observed half prints the
        # response a live breach takes, marking the one the document did not
        # choose so a reader can tell a decision from a default.
        from .parser import SLO_DEFAULT_RESPONSE  # noqa: PLC0415
        _slo_windows_ir = table.slo_windows
        print()
        print("SLO")
        for key, (value, line) in table.slo.items():
            action, target = table.slo_responses.get(
                key, (SLO_DEFAULT_RESPONSE, None))
            breach = f"on breach {action}"
            if target:
                breach += f" -> {target}"
            if key not in table.slo_responses:
                breach += " (default)"
            # `_slo_windows` is the one renamer (`over` -> `overMs`), so this
            # reads the IR spelling rather than the surface one; reading the
            # surface spelling here would silently print nothing.
            window = _slo_windows_ir.get(key) or {}
            # The window is part of the promise, so it prints beside the
            # target rather than under it. A datum that declared none prints
            # exactly the line it printed before slice 3.
            spelled = " ".join(
                part for part in (
                    f"over {window['overMs']}ms" if "overMs" in window else "",
                    f"min {window['minSamples']}" if "minSamples" in window
                    else "",
                    f"of {window['of']}" if "of" in window else "")
                if part)
            shown = f"{value} {spelled}" if spelled else f"{value}"
            print(f"  {key:<24} {shown}   {breach}   "
                  f"(declared at line {line})")
    print()
    print("ROWS")
    for row in table.rows:
        print(f"  {row.qualified:<24} {row.component}  ({row.source})")
        if row.extra_claims:
            # 426 §1.4: upstream ADDED a provision. The row keeps its label —
            # that is decision 1 earning its keep — and the addition is loud
            # rather than silent.
            gained = ", ".join(claim_str(c) for c in row.extra_claims)
            print(f"  {'':<24}   also provides {gained}, not asserted here")
        if row.granted is not None:
            listed = ", ".join(f"`{k}`" for k in row.granted) or "<empty>"
            print(f"  {'':<24}   granted {listed}")
        if provenance and any(level for level, _, _ in row.provenance):
            # 426 §3.3 step 5: which (level, layer, op) touched this row, in
            # order. Recording it is what makes a row's provider never a
            # mystery — every layer that reached the row is named.
            trail = " -> ".join(f"{op} by `{layer}` (L{level})"
                                for level, layer, op in row.provenance)
            print(f"  {'':<24}   {trail}")
        if row.remote is not None:
            # item 424 C2. The peer, the reach and the failure mode are the
            # ADMISSION facts a remote row adds; the WIRING panel below prints
            # nothing different for it, which is D-424c.1 visible in the output.
            info = row.remote
            print(f"  {'':<24}   REMOTE peer {info['peer']}  "
                  f"reach `{info['capability']}`  "
                  f"on_failure {info['onFailure']}  "
                  f"redirect {info.get('redirect', 'refuse')}")
            if info.get("pin"):
                # Issue #2719: the admission fact the run-time check enforces.
                print(f"  {'':<24}   pinned TLS leaf "
                      f"sha256:{info['pin']}")
            print(f"  {'':<24}   synthesized from service "
                  f"`{info['service']}` ({info['serviceSource']}); "
                  "NO inverse — a remote effect survives unwind")
    print()
    print("WIRING")
    for label, edges in table.wiring().items():
        claims = ", ".join(edges["claims"]) or "nothing"
        needs = ", ".join(f"`{k}`" for k in edges["requires"]) or "nothing"
        print(f"  {label:<24} claims {claims}; requires {needs}")
    if table.uses:
        print()
        print("USES")
        for path in table.uses:
            print(f"  {path}")
    print()
    if document is None:
        print("RESOLVED     header-only: no component body was lowered. "
              "Re-run with --admit to compile the rows.")
    else:
        print("ADMITTED     load order "
              f"{' -> '.join(document['manifest']['loadOrder'])}")


def _run_layer(args) -> int:
    """`revl layer check FILE` — fold a composition's declared layers into its
    row table (roadmap item 426, slice S2).

    426 exit test 12: every row id resolves and the whole wiring renders with no
    component body lowered. The fold itself never calls the gate (§3.3), so a
    bug here can only over-refuse; `_link` still decides admission."""
    from .composition import resolve_file  # noqa: PLC0415

    try:
        table = resolve_file(args.file, args.root, _parse_overlay(args.overrides))
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(table.to_ir(), indent=2))
        return 0
    _print_table(table, provenance=True)
    return 0


def _run_composition(args) -> int:
    """`revl composition FILE` — resolve a composition document's ROW TABLE
    (roadmap item 426, slice S1), with its declared layers folded in (S2).

    Header-only by default: every row id resolves and the whole wiring renders
    without lowering a single component body (426 exit test 12). `--admit` also
    compiles the rows the table names, which is where `_link` runs G2/G3 — the
    resolver itself never calls the gate (§3.3). Admission is INCREMENTAL by
    default (S3): a composition with layers admits only the resolved delta into
    its already-admitted base; `--full` forces the whole composition, to the
    same verdict."""
    from .composition import (admit_composition, resolve,  # noqa: PLC0415
                              resolve_file, sole_composition)
    from .parser import parse_file  # noqa: PLC0415

    trust = bool(getattr(args, "trust_host_code", False))
    try:
        overlay = _parse_overlay(getattr(args, "overrides", []))
        table = resolve_file(args.file, args.root, overlay)
        document = admit_composition(args.file, args.root, overlay,
                                     full=getattr(args, "full", False),
                                     confine=True, trust_host_code=trust) \
            if args.admit else None
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if getattr(args, "panel", False):
        # 426 S5: the authority panel over base -> folded candidate. A set of
        # qualified labels trusts exactly the non-first-party rows when
        # --trust-host-code is given.
        from . import authority_panel  # noqa: PLC0415
        base = resolve(sole_composition(parse_file(args.file), args.file),
                       args.file, args.root)
        thc = True if trust else False
        result = authority_panel.panel(base, table, trust_host_code=thc)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(authority_panel.render(result))
        return 0 if result["clean"] else 2

    if args.json:
        out = table.to_ir()
        if document is not None:
            out["loadOrder"] = document["manifest"]["loadOrder"]
        print(json.dumps(out, indent=2))
        return 0

    _print_table(table, document, provenance=True)
    return 0


def _run_analyze(args) -> int:
    """`revl analyze` — Petri-net reachability liveness (roadmap item 438).

    Report-only. Compiles the composition sources (or loads a precompiled IR
    with `--ir`), derives the net in `revl.liveness`, and prints a per-
    composition verdict: live, deadlock (naming the stranded activation), or
    bounded-inconclusive. Only a PROVEN deadlock exits nonzero — the check
    reports the cycle, it does not refuse admission (question 3)."""
    from .liveness import analyze_document, render, to_json  # noqa: PLC0415 — lazy

    if args.ir:
        try:
            with open(args.ir, encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, json.JSONDecodeError) as error:
            print(f"error: cannot read IR document {args.ir}: {error}", file=sys.stderr)
            return 1
        name = args.ir
    else:
        if not args.files:
            print("error: `revl analyze` needs source files or --ir DOC.json",
                  file=sys.stderr)
            return 1
        try:
            document = compile_files(args.files)
        except RevlError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        name = args.files[0]

    report = analyze_document(
        document, name=name,
        max_states=args.max_states, max_tokens=args.max_tokens)
    if args.json:
        print(json.dumps(to_json(report), indent=2))
    else:
        for line in render(report):
            print(line)
    return report.exit_code()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    # issue #3767: `revl run`/`revl serve` hand the words after `--` to the
    # program (its `from arg` fields); revl parses only the words before it.
    words, program_args = split_program_args(
        list(sys.argv[1:] if argv is None else argv))
    args, extra = parser.parse_known_args(words)
    if extra:
        parser.error(unknown_arguments_message(getattr(args, "command", None),
                                               extra))
    args.program_args = program_args
    # the raw arguments, for a command that re-executes itself under another
    # interpreter (`revl mcp serve`, issue #1692)
    args.raw_argv = list(sys.argv[1:] if argv is None else argv)
    # issue #2547: a file under `.revl/export/` is author-written whoever loads
    # it, so every compile this command runs takes it under the authoring
    # profile (the rule is on by default in every process), unless this one
    # command was given `--trust-exported`. `revl mcp serve` turns it off: the
    # server decides by its own path rule and `--author-trust`.
    from .export_area import cli_rule  # noqa: PLC0415

    with cli_rule(getattr(args, "trust_exported", False),
                  off=_serves_the_compiler(args),
                  offer_flag=hasattr(args, "trust_exported")):
        return _dispatch(args)


def _serves_the_compiler(args) -> bool:
    """`revl mcp serve`: the compiler as an MCP server, whose own door
    (`mcp.server.compile_under_authoring`) decides how each file compiles,
    by the operator's `--author-trust`."""
    return args.command == "mcp" and getattr(args, "mcp_command", None) == "serve"


def _dispatch(args) -> int:
    """Run the parsed command."""
    if args.command == "truc":
        from .truc import main as _truc_main  # noqa: PLC0415 — lazy, pulls cordis
        return _truc_main(args.truc_args)
    if args.command == "bundle":
        from .bundle import run_bundle  # noqa: PLC0415 — lazy, pulls the compiler
        return run_bundle(args)
    if args.command == "verify":
        anchor = getattr(args, "anchor", None)
        if anchor:
            if args.bundle:
                print("error: give a bundle or --anchor FILE, not both",
                      file=sys.stderr)
                return 2
            from .cli.observe import run_anchor_verify  # noqa: PLC0415 (lazy)
            return run_anchor_verify(args)
        if not args.bundle:
            print("error: revl verify needs a bundle, or --anchor FILE",
                  file=sys.stderr)
            return 2
        if getattr(args, "key", None) or getattr(args, "digest", None):
            print("error: --key and --digest apply only with --anchor FILE",
                  file=sys.stderr)
            return 2
        from .bundle import run_verify  # noqa: PLC0415 — lazy
        return run_verify(args)
    if args.command == "deploy":
        from .deploy import deploy_command  # noqa: PLC0415 — lazy
        return deploy_command(args)
    if args.command == "deploy-admit":
        from .deploy import deploy_admit_command  # noqa: PLC0415 — lazy
        return deploy_admit_command(args)
    if args.command == "federation-apply":
        from .federation_apply import federation_apply_command  # noqa: PLC0415 (lazy)
        return federation_apply_command(args)
    if args.command == "composition":
        return _run_composition(args)
    if args.command == "analyze":
        return _run_analyze(args)
    if args.command == "layer":
        return _run_layer(args)
    if args.command == "emit":
        return _run_emit(args)
    if args.command == "explain":
        return _run_explain(args)
    if args.command == "context":
        return _run_context(args)
    if args.command == "split":
        from .split import run_split  # noqa: PLC0415
        return run_split(args)
    if args.command == "grammar":
        return _run_grammar(args)
    if args.command == "idiom":
        return _run_idiom(args)
    if args.command == "adapt":
        from .cli.adapt import _run_adapt
        return _run_adapt(args)
    if args.command == "doctor":
        from .doctor import doctor_command  # noqa: PLC0415 — lazy: no heavy imports
        return doctor_command(args)
    if args.command == "scaffold":
        return _run_scaffold(args)
    if args.command == "repair":
        return _run_repair(args)
    if args.command == "fmt":
        return _run_fmt(args)
    if args.command == "run":
        if getattr(args, "pool", None):
            # item 524: the composition runs on a pool MEMBER, not here. The
            # branch is taken before any local runtime is touched, so nothing
            # boots on the operator's machine on the way to dispatching it.
            from .pool_dispatch import run_pool_command  # noqa: PLC0415 — lazy
            return run_pool_command(args)
        from .run import run_command  # noqa: PLC0415 - lazy: asyncio, ssl (#2196)
        return run_command(args)
    if args.command == "dev":
        from .dev import dev_command  # noqa: PLC0415 — process orchestration is optional
        return dev_command(args)
    if args.command == "why":
        return _run_why(args)
    if args.command == "metrics":
        return _run_metrics(args)
    if args.command == "trace":
        return _run_trace(args)
    if args.command == "profile":
        return _run_profile(args)
    if args.command == "pool":
        from .peer_pool import pool_command  # noqa: PLC0415 — lazy
        return pool_command(args)
    # issue #2757: export and verify signed action-receipt chains. Routed
    # before the shared compile step because both verbs read a JSON document,
    # not `.rvl` sources.
    if args.command == "receipts":
        from .cli.receipts import _run_receipts  # noqa: PLC0415
        return _run_receipts(args)
    if args.command == "attest":
        return _run_attest(args)
    if args.command == "dash":
        return _run_dash(args)
    if args.command == "act":
        from .cli.interop import _run_act  # noqa: PLC0415 - lazy
        return _run_act(args)
    if args.command == "recover":
        return _run_recover(args)
    if args.command == "estop":
        return _run_estop(args)
    if args.command == "slo":
        return _run_slo(args)
    if args.command == "branch":
        return _run_branch(args)
    if args.command == "compare":
        return _run_compare(args)
    if args.command == "replay":
        return _run_replay(args)
    if args.command == "serve":
        return _run_serve(args)
    if args.command == "update":
        return _run_update(args)
    if args.command == "mcp":
        return _run_mcp(args)
    if args.command == "import":
        return _run_import(args)
    if args.command == "gen-types":
        return _run_gen_types(args)
    if args.command == "docs":
        from .cli.docs import _run_docs  # noqa: PLC0415 — lazy
        return _run_docs(args)
    if args.command == "export":
        return _run_export(args)
    if args.command == "sourcemap":
        return _run_sourcemap(args)
    if args.command == "plan":
        return _run_plan(args)
    if args.command == "apply":
        return _run_apply(args)
    if args.command == "undo":
        return _run_undo(args)
    if args.command == "canary":
        return _run_canary(args)
    if args.command == "promote":
        return _run_promote(args)
    if args.command == "quarantine":
        return _run_quarantine(args)
    if args.command == "contract":
        return _run_contract(args)
    if args.command == "diff":
        return _run_diff(args)
    # `revl migrate` reads its own three documents (two versions and the real
    # consumer composition), so it is routed before the shared compile step.
    if args.command == "migrate":
        return _run_migrate(args)
    # `revl changelog` has its own two-input loader (like `diff`), so it is
    # routed before the shared single-source compile step.
    if args.command == "changelog":
        return _run_changelog(args)
    # historical query mode reads a recorded run (files, not source), so it is
    # routed before the compile-from-source step every other command shares
    if args.command == "query" and args.query_command in ("emitted-between",
                                                           "touched"):
        return _run_history_query(args)

    # `revl policy evaluate` (item 290) compiles its own sources (or reads a
    # registry entry), so it is routed before the shared compile step, like the
    # history query.
    if args.command == "policy":
        return _run_policy(args)

    # `revl simulate` (item 468) also reads its own inputs (two policies and a
    # recorded WAL), so it is routed before the shared compile step too.
    if args.command == "simulate":
        return _run_simulate(args)

    # `revl retention-receipt` (item 472) MUST be routed before the shared
    # compile step, and not merely for convenience: past a `retention` policy's
    # deadline the composition that persists a value under it is refused
    # (`G-RETAIN`), and that refusal is the reason the erasure is being
    # requested. A receipt verb behind the compile gate would be unusable in
    # the one case it exists for.
    if args.command == "retention-receipt":
        from .cli.retention import _run_retention_receipt  # noqa: PLC0415
        return _run_retention_receipt(args)

    # item 439 (issue #118): a COMPOSITION document argument, for the commands
    # that share the module compile step below. That step compiles its
    # arguments as MODULES, so a composition — whose rows, and whose
    # SYNTHESIZED remote providers, exist only once the row table is resolved —
    # used to reach every one of these commands as an EMPTY compilation.
    # `_composition_document` resolves it instead, and refuses by name for the
    # shapes it cannot.
    #
    # `goal` is in this set (issue #3532): `goal audit` over a composition reads
    # its resolved rows, and with no goal service still exits 0 (458 S2).
    ir = None
    if args.command in _RESOLVES_A_COMPOSITION:
        # `goal` is a command group: name the subcommand an operator runs, so a
        # refusal's hint is a command line that works (`revl goal audit X`).
        resolved = _composition_document(
            args, label=(f"goal {args.goal_command}"
                         if args.command == "goal" else None))
        if isinstance(resolved, int):
            return resolved
        ir = resolved

    if ir is None:
        try:
            profile = None
            bind_realm = getattr(args, "bind_realm", None)
            if getattr(args, "taint_strict", False) or bind_realm:
                from .admit_profile import AdmissionProfile  # noqa: PLC0415 — lazy
                from .realm_placeholders import parse_bindings  # noqa: PLC0415
                try:
                    bindings = parse_bindings(bind_realm)
                except ValueError as bad:
                    print(f"error: {bad}", file=sys.stderr)
                    return 2
                profile = AdmissionProfile(
                    taint_strict=bool(getattr(args, "taint_strict", False)),
                    realm_bindings=bindings)
            ir = compile_files(args.files, profile=profile)
        except RevlError as error:
            if getattr(args, "json_diagnostics", False):
                print(json.dumps(report(error), indent=2))
            else:
                print(f"error: {error}", file=sys.stderr)
            return 1

    # Open obligations go to stderr so a piped/redirected IR document stays
    # exactly the IR document; the same list is in `ir["holes"]` for anything
    # reading the JSON (docs/holes.md).
    open_holes = ir.get("holes") or []
    if open_holes:
        if getattr(args, "json_diagnostics", False):
            print(json.dumps(obligations(open_holes), indent=2), file=sys.stderr)
        else:
            plural = "s" if len(open_holes) > 1 else ""
            print(f"{len(open_holes)} open hole{plural} — this is a draft: it "
                  f"compiles, admission will refuse it (docs/holes.md)",
                  file=sys.stderr)
            for rendered in render_holes(open_holes):
                print(f"  {rendered}", file=sys.stderr)

    # roadmap 422 F7: a `use "stdlib/..."` that did not land on the stdlib this
    # compiler ships. Same channel and the same reason as the holes report -
    # stderr, so a piped IR document stays exactly the IR document, with the
    # fact also on `ir["stdlib_shadow"]` for anything reading the JSON. Not a
    # refusal: shadowing is supported (a local `stdlib/` wins by design, item
    # 319, and vendoring is stamped and drift-checked, item 389). It is said out
    # loud because concluding "confined witnessed fs" from the SPELLING of
    # `use "stdlib/fs.rvl"` is unsound while the file it names is unpinned.
    for shadow in ir.get("stdlib_shadow") or []:
        print(f"note: `use \"{shadow['written']}\"` resolved to "
              f"{shadow['resolved']} ({shadow['origin']}), not the stdlib this "
              f"compiler ships, read that module, not the import line, for "
              f"what its externs are classified and confined to",
              file=sys.stderr)

    if args.command == "test":
        return _run_test(args, ir)
    if args.command == "query":
        return _run_query(args, ir)
    if args.command == "erase-report":
        return _run_erase_report(args, ir)
    if args.command == "audit":
        return _run_audit(args, ir)
    if args.command == "goal":
        return _run_goal(args, ir)
    if args.command == "version":
        return _run_version(args, ir)
    return _run_compile(args, ir)


if __name__ == "__main__":
    sys.exit(main())
