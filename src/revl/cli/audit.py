"""`revl audit`: the composition manifest and the G8 boundary surface, with
the policy gate (`--policy`), the authority-drift gate (`--diff`), the
participant-class plan view (`--deploy-map`), the observed budget ceilings of
a WAL (`--wal`) and the recovery view (`--recovery`).

Moved out of `revl.__main__` (issue #2202); `revl.__main__` keeps the names
through `_deferred`, so dispatch and `from revl.__main__ import ...` work as
before.
"""

from __future__ import annotations

import json
import sys

from ..boundary import _boundary, _ref_provenance
from ..inverse import inverse_class
from .document import _wiring_documents


def _runtime_ceiling_surface(wal_path: str) -> dict:
    """Project observed budget outcomes from one WAL into the audit JSON.

    Keep the source path and WAL sequence beside each copied ceiling record so
    a consumer can verify the values against the original durable record. Do
    not expose the rest of the WAL here: effect arguments and error details can
    contain host data unrelated to the audit surface.
    """
    from ..wal import read_wal  # noqa: PLC0415 — only when a WAL was requested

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


def _run_audit_command(args, ir: dict) -> int:
    """The `revl audit` entry point: `--profile deterministic` runs the
    deterministic-profile check (docs/design/deterministic-profile.md) and
    nothing else; without `--profile` this is exactly `_run_audit`, so the
    plain audit of a program that does not ask for the profile is unchanged."""
    profile = getattr(args, "profile", None)
    if profile is None:
        return _run_audit(args, ir)
    if any(getattr(args, flag, None) for flag in
           ("policy", "diff", "wal", "deploy_map", "spec_results")):
        print("error: `--profile` reports the profile check alone and cannot be "
              "combined with `--policy`, `--diff`, `--wal`, `--deploy-map` or "
              "`--spec-results`", file=sys.stderr)
        return 2
    from ..deterministic import deterministic_report, render  # noqa: PLC0415
    result = deterministic_report(ir)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render(result))
    return 1 if result["refused"] else 0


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
        from ..audit_diff import spec_results_from_report  # noqa: PLC0415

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
        from ..wal import WALIntegrityError  # noqa: PLC0415 — only with --wal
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
        from ..audit_diff import audit_report  # noqa: PLC0415
        from ..policy import (approval_admission, evaluate,  # noqa: PLC0415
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
            from ..attest import load_key  # noqa: PLC0415
            key = load_key(args.key)
        trusted = frozenset(getattr(args, "trusted_publisher", []) or [])
        if getattr(args, "evidence", None):
            from .. import registry as reg  # noqa: PLC0415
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
        from ..audit_diff import audit_report, evaluate, render  # noqa: PLC0415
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
    from ..distribute import distributability  # noqa: PLC0415 - lazy, issue #2196
    distribution = distributability(ir)
    from ..audit_diff import extern_backends, extern_body_digests  # noqa: PLC0415
    from ..cardinality import cardinality  # noqa: PLC0415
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
        from ..interchange import stamp  # noqa: PLC0415
        # item 309 added capability_registers + recovery_surface to
        # audit_report; the interchange body must carry them too so it stays the
        # byte-for-byte unstamped audit report (test_version_is_additive_body_unchanged).
        from ..audit_diff import (  # noqa: PLC0415
            _capability_registers, _env_surface, _function_specs_surface,
            _generated_surface, _recovery_surface, _retention_surface,
            _routes_surface, _secrets_surface)
        from ..cardinality import cardinality  # noqa: PLC0415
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
    from ..audit_diff import _env_table, function_specs_table  # noqa: PLC0415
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
            elif bound.get("kind") == "under":
                shape = f'under "{bound.get("prefix")}"'
            else:
                shape = "in [" + ", ".join(repr(v) for v in bound.get("values") or []) + "]"
            marks = ["required" if row["required"] else "optional", shape]
            if row["secret"]:
                marks.append("secret")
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
    from ..audit_diff import _routes_surface as _routes_plain  # noqa: PLC0415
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
        from ..placement import _load_placement, sandbox_audit_view  # noqa: PLC0415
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
        from ..placement import model_binding_view  # noqa: PLC0415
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
        from .. import participant_classes  # noqa: PLC0415 — lazy, CLI-only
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
    from .. import participant_classes  # noqa: PLC0415 — lazy, CLI-only
    from ..deploy import _load_deploy_map  # noqa: PLC0415 — same reader as deploy

    placement = _load_deploy_map(path)
    # issue #4411: derive the classes once and hand them to plan_refusals, so
    # the view builds the Composition index once instead of twice
    classes = participant_classes.participant_classes(ir, placement)
    return (classes, participant_classes.plan_refusals(ir, placement, classes))


def _retention_surface_rows(ir: dict) -> list:
    """The item-308 F10 retention rows, through the one implementation the
    `--json` document uses, so the two views cannot drift."""
    from ..resources import retention_surface  # noqa: PLC0415
    return retention_surface(ir.get("externs"), ir.get("types"),
                             ir.get("services"))


def _recovery_audit_view(ir: dict) -> list:
    """The `--recovery` replay-class lines (item 309 §"question 4", point 1)."""
    from ..audit_diff import _recovery_surface  # noqa: PLC0415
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
