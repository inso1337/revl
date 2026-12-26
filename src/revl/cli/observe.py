"""Per-command CLI handlers: read-only inspection (explain / diff / why / dash / metrics / profile / attest / historical query).

Pure move — per-command CLI handlers, byte-identical behavior; see revl.__main__ for dispatch.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from ..compiler import compile_files
from .document import _composition_document
from ..diagnostics import explain
from ..errors import RevlError


def _run_explain(args) -> int:
    """`revl explain <code>` — the other half of a structured diagnostic. A
    rejection hands back a code; this turns the code back into the guarantee
    it enforces and the rewrite that satisfies it, without a round trip to
    DESIGN.md."""
    record = explain(args.code)
    if args.json:
        # issue #2858: the shared answer envelope, beside every key the
        # record carried before
        from ..answer import cli_envelope  # noqa: PLC0415
        print(json.dumps(cli_envelope("revl explain", record,
                                      refusal_code="UNKNOWN_CODE"), indent=2))
        return 0 if record["ok"] else 1
    if not record["ok"]:
        print(f"error: {record['message']}", file=sys.stderr)
        print(f"known codes: {', '.join(record['known'])}", file=sys.stderr)
        return 1
    headline = record.get("guarantee") or record.get("meaning", "")
    print(f"{record['code']}  {headline}")
    if record.get("category"):
        print(f"  category: {record['category']}")
    if record.get("guarantee") and record.get("meaning"):
        print(f"  {record['meaning']}")
    if record.get("fix"):
        print(f"  fix: {record['fix']}")
    if record.get("repairs"):
        # issue #2759: the mechanical ways out the fixgen engine can verify,
        # listed by kind so an author knows what `repairs` will carry on a
        # refusal of this code.
        print(f"  repairs: {', '.join(record['repairs'])}")
    return 0


def _run_context(args) -> int:
    """`revl context FILE... [--component X]`: the declarations an edit may
    depend on and nothing else, so an agent grounds on signatures instead of
    reading the composition (docs/context.md)."""
    from ..context import context
    try:
        record = context(args.files, component=args.component, budget=args.budget)
    except RevlError as error:
        if args.json:
            # the structured diagnostic the MCP verb answers with
            from ..diagnostics import report
            print(json.dumps(report(error), indent=2))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(record, indent=2))
        return 0 if record["ok"] else 1
    if not record["ok"]:
        diagnostic = record["diagnostics"][0]
        print(f"error: {diagnostic['message']}", file=sys.stderr)
        print(f"components: {', '.join(diagnostic['available'])}", file=sys.stderr)
        return 1
    print(record["pack"], end="")
    return 0


def _run_why(args) -> int:
    """`revl why <component> --trace run.jsonl` — the runtime companion to the
    compile-time why-traces: the cause chain behind a component's recorded
    lifecycle transition, and (with --check) the prediction-vs-actuality
    oracle (docs/why-runtime.md)."""
    from .. import why_runtime

    try:
        trace = why_runtime.Trace.load(args.trace)
    except (OSError, ValueError) as error:
        print(f"error: cannot read trace {args.trace}: {error}", file=sys.stderr)
        return 1

    frames = trace.cause_chain(args.component)
    report = None
    if args.check is not None:
        try:
            ir = compile_files(args.check)
        except RevlError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        report = why_runtime.oracle(ir, args.component, trace)

    if args.json:
        payload = {
            "component": args.component,
            "chain": [
                {"component": f.component, "event": f.event,
                 "transition": f.transition, "cause": f.cause, "note": f.note}
                for f in frames
            ],
        }
        if report is not None:
            payload["oracle"] = report
        print(json.dumps(payload, indent=2))
    else:
        print(why_runtime.render_chain(args.component, frames))
        if report is not None:
            print("\n" + why_runtime.render_oracle(report))

    if report is not None and report.get("ok") and report.get("conforms") is False:
        return 1
    if not frames or (frames and frames[0].cause.get("kind") == "unrecorded"):
        return 1
    return 0


def _dash_watch_refresh(args, board, load_json):
    """Re-read the dash's file inputs when they changed, for `--watch`.

    Each input is re-read only when its (mtime, size) moved since the last
    read, so an idle tick costs one `stat` per input and no parse; a file
    caught mid-write (unreadable or unparseable) keeps its previous value and
    is retried on the next tick. Changed values are pushed into the board,
    whose caches rebuild only on a real change (issue #4398, PERF-49). The
    composition sources themselves are not recompiled here.
    """
    from .. import why_runtime  # noqa: PLC0415
    from ..policy import PolicyError, load_policy  # noqa: PLC0415

    readers = []
    if args.trace:
        readers.append(("trace", args.trace, why_runtime.read_trace))
    if args.timeline:
        readers.append(("timeline", args.timeline, load_json))
    if args.live_state:
        readers.append(("live_state", args.live_state, load_json))
    if args.against:
        readers.append(("prev_audit", args.against, load_json))
    if args.policy:
        readers.append(("policy", args.policy, load_policy))

    stats = {}
    for name, path, _read in readers:
        try:
            st = os.stat(path)
            stats[name] = (st.st_mtime_ns, st.st_size)
        except OSError:
            stats[name] = None

    def refresh() -> None:
        changed = {}
        for name, path, read in readers:
            try:
                st = os.stat(path)
                stat = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue  # deleted for now: keep the last good value
            if stats.get(name) == stat:
                continue
            try:
                value = read(path)
            except (OSError, ValueError, PolicyError):
                continue  # mid-write: keep the old value, retry next tick
            stats[name] = stat
            changed[name] = value
        if changed:
            board.update(**changed)

    return refresh


def _run_dash(args) -> int:
    """`revl dash <files...>` — the supervisor's cockpit (item 63). A READ-ONLY
    live view: the dependency graph (realms, seams), the causal trace, and the
    pending-decisions queue (widening acks, policy exceptions) with evidence.

    It sources everything from the read surfaces — `query` for the graph,
    `why_runtime` for the trace, `audit_diff`/`policy` for the queue — and
    mutates nothing. Live vs recorded is a matter of which optional inputs are
    given: a `--live-state` snapshot colors the graph as it stands now; a
    `--trace`/`--timeline` renders a recorded run with no runtime at all."""
    from .. import dash, why_runtime  # noqa: PLC0415

    def _load_json(path):
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    # item 439 (issue #118), slice G8e: the third door onto the item-33
    # boundary policy. `--policy` renders the POLICY-EXCEPTION queue — the
    # violations a supervisor has to rule on — and a composition document
    # compiled as a MODULE has an empty audit graph, so the queue printed
    # "nothing pending: no policy exception to rule on" for a composition whose
    # synthesized `remote ... through a2a` provider reaches `net.<host>` and is
    # refused by that same policy under `revl audit --policy`. An empty
    # decision queue is read as an absence of decisions, so it failed OPEN, and
    # the dependency-graph pane above it was empty for the same reason.
    # issue #2756: when the opt-in section is requested, collect the export
    # rule's decision through issue #1779's report out-parameter. A source under
    # `.revl/export/` is author-written (issue #2547) and puts the whole compile
    # under the authoring profile, and the section has to follow it. The report
    # never enters the IR, so its bytes are unchanged.
    compile_report = ({} if getattr(args, "rejected", False)
                      and not getattr(args, "trust_exported", False) else None)
    resolved = _composition_document(args, label="dash",
                                     read_report=compile_report)
    if isinstance(resolved, int):
        return resolved
    try:
        ir = (compile_files(args.files, report=compile_report)
              if resolved is None else resolved)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    trace = timeline = live_state = prev_audit = policy = None
    try:
        if args.trace:
            trace = why_runtime.read_trace(args.trace)
        if args.timeline:
            timeline = _load_json(args.timeline)
        if args.live_state:
            live_state = _load_json(args.live_state)
        if args.against:
            prev_audit = _load_json(args.against)
    except (OSError, ValueError) as error:
        print(f"error: cannot read dash input: {error}", file=sys.stderr)
        return 1
    if args.policy:
        from ..policy import load_policy, PolicyError  # noqa: PLC0415
        try:
            policy = load_policy(args.policy)
        except (OSError, PolicyError) as error:
            print(f"error: cannot read policy {args.policy}: {error}",
                  file=sys.stderr)
            return 1

    # issue #2756: the rejected-candidates view carries the profile the sources
    # were compiled under. A file under `.revl/export/` is author-written
    # (issue #2547), so its compile uses the authoring profile and this view
    # must be the collapsed author verdict: the full `navigate` record would
    # rebuild the operator's policy topology. `--trust-exported` says the file
    # is the operator's own, so the full record is shown. Only the opt-in
    # section reads this; the default model and `--json` output stay unchanged.
    profile = None
    if compile_report is not None and compile_report.get("export_authored"):
        from ..export_area import author_profile  # noqa: PLC0415
        profile = author_profile()

    board = dash.Dashboard(
        ir, live_state=live_state, trace=trace, timeline=timeline,
        prev_audit=prev_audit, accepted=set(args.accept),
        accept_all=args.accept_all, policy=policy, mcp_scope=args.mcp_scope,
        rejected=args.rejected, profile=profile)

    if args.json:
        print(json.dumps(board.snapshot(), indent=2))
        return 0

    color = (not args.no_color) and sys.stdout.isatty()
    if args.watch:
        import time  # noqa: PLC0415
        refresh = _dash_watch_refresh(args, board, _load_json)
        last = None
        try:
            while True:
                refresh()
                frame = board.render(color=color)
                if frame != last:
                    sys.stdout.write("\033[2J\033[H" if color else "\n")
                    print(frame, flush=True)
                    last = frame
                time.sleep(max(0.1, args.interval))
        except KeyboardInterrupt:
            return 0
    print(board.render(color=color))
    return 0


def _run_metrics(args) -> int:
    """`revl metrics <run.jsonl> [--json]` — capability-aware runtime metrics
    over a recorded lifecycle trace (docs/revl-metrics.md, roadmap item 122):
    emission count by capability, failure count by G-rule, and average
    lifecycle duration. A read-only rollup, not a gate — it always exits 0. A
    v1 trace (or one missing `ts`) degrades the duration metric to
    `unavailable` rather than failing."""
    from .. import metrics as _metrics  # noqa: PLC0415

    try:
        computed = _metrics.metrics_from_file(args.trace)
    except (OSError, ValueError) as error:
        print(f"error: cannot read trace {args.trace}: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(computed, indent=2))
    else:
        print(_metrics.render(computed))
    return 0


def _run_trace(args) -> int:
    """`revl trace <run.jsonl> [--json] [--component] [--model] [--otel]` — the
    causal trace with the model hop as a first-class span (item 121,
    docs/design/121-revl-trace.md). A read-only projection, not a gate — it
    always exits 0. `--otel` delegates to :mod:`revl.otel` (the same OTel SDK
    export the `--otel` flag drives elsewhere); the LLM `llm` payload rides onto
    the emit span with GenAI-convention names and a `model-produced` SpanLink
    that appears only when the fiber-local value-flow token proved the edge."""
    from .. import trace as _trace  # noqa: PLC0415

    try:
        events = _trace.read_trace(args.trace)
    except (OSError, ValueError) as error:
        print(f"error: cannot read trace {args.trace}: {error}", file=sys.stderr)
        return 1

    if getattr(args, "otel", False):
        from .. import otel as _otel  # noqa: PLC0415
        if args.json or not _otel.otel_available():
            spans = _otel.build_spans(events)
            print(json.dumps([_otel._model_to_dict(s) for s in spans], indent=2))
        else:
            result = _otel.export_to_otel(events)
            if not result.get("exported"):
                print(result.get("reason", "export failed"), file=sys.stderr)
            else:
                print(f"exported {result['spans']} spans to OpenTelemetry",
                      file=sys.stderr)
        return 0

    doc = _trace.compute_trace(events)
    doc = _trace.filter_document(
        doc, component=getattr(args, "component", None),
        model_only=getattr(args, "model", False))

    if args.json:
        print(json.dumps(doc, indent=2))
    else:
        print(_trace.render(doc))
    return 0


def _run_profile(args) -> int:
    """`revl profile <composition> <run.jsonl> [--json] [--strict]` — the
    least-privilege companion to `revl audit`/`revl metrics` (item 124). Diffs a
    component's declared emission surface (the static G8 walk) against the
    emissions a recorded run exercised (`emit` events), and flags
    over-declaration: a declared emission the run never used.

    Descriptive by default (exit 0 — a profile is not a gate). `--strict` turns
    it into an authority-drift gate: nonzero when anything is over-declared. A
    composition/trace mismatch (an emission used but not declared, or an emitter
    with no declared surface) is surfaced as a warning either way, never faked."""
    from .. import profile as _profile  # noqa: PLC0415

    try:
        computed = _profile.profile_from_files(args.composition, args.trace)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"error: cannot profile: {error}", file=sys.stderr)
        return 1

    # --patch (item 307): reuse the same declared-vs-observed profile, but emit
    # the proposed least-authority repair patch rather than the profile itself.
    # It is a SUGGESTION, never a gate, so it always exits 0 (even with --strict:
    # the patch is what you apply to *clear* a strict failure, not the check).
    if getattr(args, "patch", False):
        patch = _profile.compute_repair_patch(computed)
        if args.json:
            print(json.dumps(patch, indent=2))
        else:
            print(_profile.render_patch(patch))
        return 0

    if args.json:
        print(json.dumps(computed, indent=2))
    else:
        print(_profile.render(computed))

    if args.strict and computed["summary"]["overDeclaredKeys"] > 0:
        return 1
    return 0


def _run_attest(args) -> int:
    """`revl attest <comp> [--json] [--key ...]` — sign a portable record that
    a composition was admitted; `revl attest --verify <att> [--against comp]`
    checks one (docs/revl-attest.md, roadmap item 127).

    Sign mode takes COMPOSITION SOURCE (signing runs the gate over it) and exits
    0 on success; a composition the frontend refuses, and a pre-compiled IR
    document with no source to check, both exit nonzero. Verify mode is a check:
    it exits nonzero when the attestation is invalid (bad signature/key,
    tampered, an envelope this build does not accept, or — with --against — the
    composition changed).

    `--certificate` and `--verify-certificate` are the same verb over the
    wider envelope (item 474): a signed component certificate that carries the
    recorded per-guarantee coverage, its boundaries and its caveats beside the
    admitted verdict."""
    from .. import attest as _attest  # noqa: PLC0415
    from ..composition_diff import load_composition  # noqa: PLC0415 — READ-ONLY IR loader

    # Only the anchor paths at `_run_anchor` and `run_anchor_verify` read
    # `args.digest`. In sign mode a silently dropped digest would produce a
    # signed record that omits a commitment the operator asked for, so the
    # option is refused before any key is resolved.
    if getattr(args, "digest", None) and not getattr(args, "anchor", False):
        print("error: --digest applies only with --anchor", file=sys.stderr)
        return 2

    if not getattr(args, "anchor", False) and not args.target:
        if args.verify or getattr(args, "verify_certificate", False):
            print("error: this mode needs a record to check as TARGET",
                  file=sys.stderr)
        else:
            print("error: attest needs a composition TARGET (or --anchor with "
                  "at least one --digest)", file=sys.stderr)
        return 2

    try:
        key = _attest.resolve_key(args.key)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if getattr(args, "anchor", False):
        return _run_anchor(args, key, load_composition)

    if getattr(args, "certificate", False) or getattr(args, "verify_certificate", False):
        if args.verify:
            print("error: --verify checks an attestation; use "
                  "--verify-certificate for a component certificate",
                  file=sys.stderr)
            return 1
        if getattr(args, "certificate", False) and args.verify_certificate:
            print("error: --certificate signs a component certificate and "
                  "--verify-certificate checks one; give exactly one of them",
                  file=sys.stderr)
            return 1
        return _run_certificate(args, key, load_composition)

    # issue #3852: a `.revlbundle` DIRECTORY target is signed as a bundle, not a
    # composition: the deploy attestation over the staged chain (per-backend
    # artifacts, policy, lock, gauntlet, conformance) is written to the
    # bundle's `attestation.json`, so `revl deploy MAP --bundle DIR --key KEY`
    # admits it on the command surface, no Python snippet needed. A bundle
    # whose chain is incomplete (source no longer admits, staged IR stale) is
    # REFUSED rather than signed with guarantees nothing measured.
    if (args.target and not args.verify and not getattr(args, "anchor", False)
            and not getattr(args, "certificate", False)
            and not getattr(args, "verify_certificate", False)
            and os.path.isdir(args.target)
            and (Path(args.target) / "ir" / "ir.json").is_file()):
        from .. import deploy as _deploy  # noqa: PLC0415
        signer = args.signer or os.environ.get(_attest.SIGNER_ENV)
        try:
            bundle_att = _deploy.make_deploy_attestation(
                args.target, key, signer=signer)
        except (RevlError, ValueError) as error:
            print(f"error: the bundle chain is refused, nothing signed: {error}",
                  file=sys.stderr)
            return 1
        written = Path(args.target) / _deploy.ATTESTATION_NAME
        written.write_text(json.dumps(bundle_att, sort_keys=True),
                           encoding="utf-8")
        if args.json:
            print(json.dumps(bundle_att, indent=2))
        else:
            print(f"wrote {written}")
        return 0

    if args.verify:
        try:
            att = _attest.load_attestation(args.target)
        except RevlError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        ir = None
        if args.against:
            try:
                ir = load_composition(args.against)
            except RevlError as error:
                print(f"error: cannot load composition {args.against}: {error}",
                      file=sys.stderr)
                return 1
        ok, reason = _attest.verify_attestation(att, key, ir)
        if args.json:
            print(json.dumps({"valid": ok, "reason": reason,
                              "composition_hash": att.get("composition_hash"),
                              "checked_composition": bool(ir)}, indent=2))
        else:
            print(_attest.render_verify(ok, reason, att))
        return 0 if ok else 1

    # Sign mode RUNS THE GATE. An attestation records a measurement, so the
    # target must be a composition this toolchain compiles and admits; a
    # pre-compiled IR document is refused rather than signed. `revl attest` used
    # to accept one through `load_composition` and sign the whole guarantee list
    # over an IR that nothing had ever checked (item 127 F2).
    verdict = _attest.run_gate(paths=[args.target])
    if not verdict.admitted:
        print(f"error: nothing to attest for {args.target}: {verdict.reason}",
              file=sys.stderr)
        return 1
    signer = args.signer or os.environ.get(_attest.SIGNER_ENV)
    try:
        att = _attest.make_attestation(verdict.ir, key, verdict=verdict,
                                       signer=signer)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(att, indent=2))
    else:
        print(_attest.render_attestation(att))
    return 0


def _run_anchor(args, key: bytes, load_composition) -> int:
    """`revl attest --anchor [COMPOSITION] --digest NAME=DIGEST ...`: sign a
    chain-neutral record over a set of existing sha256 digests (issue #2723,
    docs/revl-anchor.md).

    The digests are supplied by name; a COMPOSITION target is a convenience
    that adds its canonical hash under the name `composition`. No gate runs:
    an anchor records that a set of digests existed and was signed, not that a
    composition was admitted, and `revl attest` without `--anchor` remains the
    verb for that claim."""
    from .. import anchor as _anchor  # noqa: PLC0415
    from .. import attest as _attest  # noqa: PLC0415
    import os  # noqa: PLC0415 (lazy: localized to this handler)

    if (args.verify or args.against or getattr(args, "certificate", False)
            or getattr(args, "verify_certificate", False)):
        print("error: --anchor signs a new anchor record; it cannot be "
              "combined with --verify, --against, --certificate or "
              "--verify-certificate", file=sys.stderr)
        return 1

    digests: dict[str, str] = {}
    try:
        for spec in args.digest or []:
            name, value = _anchor.parse_digest_arg(spec)
            if name in digests:
                raise RevlError("<anchor>", 0,
                                f"digest {name!r} is given more than once")
            digests[name] = value
        if args.target:
            if "composition" in digests:
                raise RevlError(
                    "<anchor>", 0,
                    "the composition TARGET supplies the 'composition' "
                    "digest; drop the explicit --digest composition=...")
            try:
                ir = load_composition(args.target)
            except RevlError as error:
                print(f"error: cannot load composition {args.target}: {error}",
                      file=sys.stderr)
                return 1
            digests["composition"] = _attest.canonical_hash(ir)
        if not digests:
            print("error: --anchor needs at least one --digest NAME=DIGEST, "
                  "or a composition TARGET", file=sys.stderr)
            return 1
        signer = args.signer or os.environ.get(_attest.SIGNER_ENV)
        document = _anchor.make_anchor(digests, key, signer=signer)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(document, indent=2))
    else:
        print(_anchor.render_anchor(document))
    return 0


def run_anchor_verify(args) -> int:
    """`revl verify --anchor FILE [--key ...] [--digest NAME=DIGEST ...]`:
    check an anchor record offline (issue #2723, docs/revl-anchor.md).

    Exit 2 means the record or key could not be read; exit 1 means it was read
    and is invalid. A `--digest NAME=DIGEST` the verifier holds is compared
    with the anchored set, so the check can tie the record to artifacts in the
    verifier's hands rather than only to itself."""
    from .. import anchor as _anchor  # noqa: PLC0415
    from .. import attest as _attest  # noqa: PLC0415

    try:
        key = _attest.resolve_key(args.key)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    try:
        document = _anchor.load_anchor(args.anchor)
    except RevlError as error:
        print(f"revl verify: cannot verify: {error.message}", file=sys.stderr)
        return 2
    expected: dict[str, str] = {}
    try:
        for spec in args.digest or []:
            name, value = _anchor.parse_digest_arg(spec)
            if name in expected:
                raise RevlError("<anchor>", 0,
                                f"digest {name!r} is given more than once")
            expected[name] = value
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    ok, reason = _anchor.verify_anchor(document, key,
                                       expected=expected or None)
    if args.json:
        print(json.dumps({"valid": ok, "reason": reason,
                          "anchor_hash": document.get("anchor_hash"),
                          "digests": document.get("digests")}, indent=2))
    else:
        print(_anchor.render_verify(ok, reason, document))
    return 0 if ok else 1


def _run_certificate(args, key: bytes, load_composition) -> int:
    """The certificate modes of `revl attest` (item 474, issue #826).

    Sign mode runs the same gate the attestation runs, and then reads the
    recorded proof state out of the formal package, so the record it signs
    states what the composition's guarantees rest on rather than only that the
    composition was admitted. Verify mode re-derives that state from the
    artifacts on this machine: it never reads a status out of the document it
    is checking, which is what makes the coverage claim checkable rather than
    merely signed."""
    from .. import attest as _attest  # noqa: PLC0415
    from .. import cert as _cert  # noqa: PLC0415

    formal = getattr(args, "formal", None)

    if args.verify_certificate:
        try:
            document = _cert.load_certificate(args.target)
        except RevlError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        ir = None
        if args.against:
            try:
                ir = load_composition(args.against)
            except RevlError as error:
                print(f"error: cannot load composition {args.against}: {error}",
                      file=sys.stderr)
                return 1
        ok, reason = _cert.verify_certificate(document, key, against=ir,
                                              formal=formal)
        if args.json:
            print(json.dumps({"valid": ok, "reason": reason,
                              "kind": document.get("kind"),
                              "composition_hash": (document.get("subject")
                                                   or {}).get("composition_hash"),
                              "checked_composition": bool(ir)}, indent=2))
        else:
            print(_cert.render_verify(ok, reason, document))
        return 0 if ok else 1

    verdict = _attest.run_gate(paths=[args.target])
    if not verdict.admitted:
        print(f"error: nothing to certify for {args.target}: {verdict.reason}",
              file=sys.stderr)
        return 1
    import os  # noqa: PLC0415 — lazy: localized to this handler
    signer = args.signer or os.environ.get(_attest.SIGNER_ENV)
    try:
        document = _cert.make_certificate(verdict.ir, key, verdict=verdict,
                                          source_path=args.target,
                                          formal=formal, signer=signer)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(document, indent=2))
    else:
        print(_cert.render_certificate(document))
    return 0


def _run_history_query(args) -> int:
    """`revl query {emitted-between,touched}` — the historical mode
    (docs/queries.md §9): the same query envelope answered against a RECORDED
    run rather than a static IR. Reads a replay-recording JSON and/or an
    item-27 lifecycle JSONL, never source."""
    from .. import query, why_runtime  # noqa: PLC0415

    def _load_json(path):
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    if args.query_command == "emitted-between":
        try:
            timeline = _load_json(args.timeline)
        except (OSError, ValueError) as error:
            print(f"error: cannot read timeline {args.timeline}: {error}",
                  file=sys.stderr)
            return 1
        result = query.emitted_between(timeline, args.frm, args.to,
                                       args.component)
    else:  # touched
        record = {}
        if args.timeline:
            try:
                record["timeline"] = _load_json(args.timeline)
            except (OSError, ValueError) as error:
                print(f"error: cannot read timeline {args.timeline}: {error}",
                      file=sys.stderr)
                return 1
        if args.trace:
            try:
                record["trace"] = why_runtime.read_trace(args.trace)
            except (OSError, ValueError) as error:
                print(f"error: cannot read trace {args.trace}: {error}",
                      file=sys.stderr)
                return 1
        if not record:
            print("error: give --trace and/or --timeline (a recorded run to "
                  "query)", file=sys.stderr)
            return 1
        result = query.lifetime(record, args.component)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(query.render(result))
    return 0 if result.get("ok") else 1


def _run_diff(args) -> int:
    """`revl diff BEFORE AFTER` — semantic composition diff (docs/revl-diff.md).

    Its own two-input loader (each side an IR/interchange doc or a source), so
    it is routed before the single shared compile step every other command
    uses."""
    from ..composition_diff import diff as composition_diff  # noqa: PLC0415
    from ..composition_diff import load_composition, render as render_diff

    try:
        before = load_composition(args.before)
        after = load_composition(args.after)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    delta = composition_diff(before, after)
    if args.json:
        print(json.dumps(delta, indent=2))
    else:
        print(render_diff(delta, args.before, args.after))
    return 0


def _run_changelog(args) -> int:
    """`revl changelog --from OLD --to NEW` — the derived release note (item
    261). Two-input loader (each side an IR/interchange doc or a source), like
    `diff`, so it is routed before the single shared compile step. Always a
    render: exit 0, no acknowledgement model (the audit gate is the wall)."""
    from ..changelog import derive_changelog, render  # noqa: PLC0415
    from ..composition_diff import load_composition  # noqa: PLC0415

    try:
        before = load_composition(args.from_)
        after = load_composition(args.to)
    except RevlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    doc = derive_changelog(
        before, after,
        previous_version=getattr(args, "current_version", None),
        no_semver=getattr(args, "no_semver", False),
        from_label=args.from_, to_label=args.to)
    # `--json` is the legacy alias; when it is set it forces JSON regardless of
    # `--format`, otherwise `--format` (default `markdown`) chooses the form.
    fmt = "json" if getattr(args, "json", False) else getattr(args, "format",
                                                              "markdown")
    print(render(doc, title=getattr(args, "title", None), fmt=fmt))
    return 0
