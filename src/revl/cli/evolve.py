"""`revl evolve`: run the evolution controller's preconditions with the real
tools and hand it the records they produced (item 520, issue #1194).

`tools/evolution_controller.py` reduces stage records to one verdict, and until
this verb every record was supplied by its caller. Here the command produces
them. `admit` is the standalone self-extension compile `Gate.propose` runs, its
forbidden-grant rule in both halves, and `attest.run_gate`. `authority` is
`canary.judge_authority` over the two compiled compositions, the measurement
`revl canary` and `revl promote` already take. The controller measures the
changed-file set itself, from a git tree this command builds with the
incumbent as its base commit and the candidate on top. No stage record is read
from the caller or from the disk: the proposal is assembled in memory from what
ran, and the records written beside it are an account of that, not an input.

The gate configuration is a profile built into revl (`PROFILES`), not a field
of anything the candidate supplies, and the report says so. `shadow`, `canary`
and `observe` are not run: they need the two generations side by side (issue
#1192), so they carry no record and a candidate that passes every precondition
is refused at `shadow` rather than promoted on evidence nobody measured.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

#: The named gate configurations. Read from revl itself, never from the
#: candidate or its records, so a proposer cannot widen what admits it.
#: `granted` is the incumbent's declared service set: a candidate that reaches
#: a service the incumbent does not declare has granted itself a capability.
PROFILES = {
    "safe-agent": {
        "mode": "repair",
        "applies_to": "invariant",
        "promotion": "candidate",
        "attempt": 1,
        "budget": 1,
        "allow": ("composition/**",),
        "granted": "the services the incumbent composition declares",
    },
}

#: Where the two generations sit in the measured tree.
TREE_DIR = "composition"

#: The controller stages this command produces a record for.
PRODUCED = ("trigger", "propose", "admit", "authority")

#: The stages this slice cannot run, and why.
NOT_REACHED = {
    "shadow": "needs the incumbent and the candidate running side by side "
              "(issue #1192)",
    "canary": "needs the incumbent and the candidate running side by side "
              "(issue #1192)",
    "observe": "follows a canary, which has not run",
}


def _controller():
    """`tools/evolution_controller.py`, or None outside a source checkout.

    Reuses the module when it is already imported from the same file, so a
    process that imported it by name keeps one copy (issue #1449)."""
    path = (Path(__file__).resolve().parents[3] / "tools"
            / "evolution_controller.py")
    if not path.is_file():
        return None
    loaded = sys.modules.get("evolution_controller")
    if (loaded is not None
            and Path(getattr(loaded, "__file__", "") or "").resolve() == path):
        return loaded
    spec = importlib.util.spec_from_file_location("evolution_controller", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["evolution_controller"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("evolution_controller", None)
        raise
    return module


def _git(tree: Path, *args) -> str:
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    proc = subprocess.run(
        ["git", "-C", str(tree), "-c", "user.name=revl evolve",
         "-c", "user.email=evolve@revl.invalid", "-c", "commit.gpgsign=false",
         *args], capture_output=True, text=True, env=env, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _place(tree: Path, paths) -> None:
    target = tree / TREE_DIR
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for path in paths:
        (target / Path(path).name).write_bytes(Path(path).read_bytes())


def _build_tree(tree: Path, incumbent, candidate) -> str:
    """The measured tree: the incumbent committed as the base, the candidate
    committed on top. Returns the base commit, the operator's pin."""
    tree.mkdir(parents=True)
    _git(tree, "init", "-q")
    _place(tree, incumbent)
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "-m", "incumbent")
    base = _git(tree, "rev-parse", "HEAD")
    _place(tree, candidate)
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "--allow-empty", "-m", "candidate")
    return base


def _service_names(ir: dict) -> list:
    services = ir.get("services") or {}
    if isinstance(services, dict):
        return sorted(str(name) for name in services)
    return sorted(str(s["name"]) for s in services
                  if isinstance(s, dict) and s.get("name"))


def _refused(code: str, reason: str, evidence) -> dict:
    return {"verified": False, "code": code, "reason": reason,
            "evidence": list(evidence)}


def _admit(candidate, granted) -> tuple:
    """`(admit_record, attest_record)`: the self-extension compile, the
    forbidden-grant rule, then the reference gate `revl attest` signs over."""
    from ..admit_profile import AdmissionProfile  # noqa: PLC0415
    from ..attest import run_gate  # noqa: PLC0415
    from ..compiler import compile_files  # noqa: PLC0415
    from ..errors import RevlError  # noqa: PLC0415
    from ..gate import _DECIDER_SERVICES, _forbidden_decider_grant  # noqa: PLC0415

    forbidden = sorted(set(granted) & _DECIDER_SERVICES)
    if forbidden:
        return _refused(
            "FORBIDDEN_GRANT",
            f"the granted set names an admit-control service "
            f"({', '.join(forbidden)}); a candidate holding it reaches the "
            f"admission kernel that judges it",
            [f"granted={';'.join(granted)}"]), None
    try:
        ir = compile_files(list(candidate),
                           profile=AdmissionProfile.self_extension(granted))
    except RevlError as error:
        return _refused(
            getattr(error, "code", None) or "REFUSED",
            f"the self-extension compile refused the candidate: {error}",
            ["AdmissionProfile.self_extension: refused"]), None
    reach = _forbidden_decider_grant(ir, granted)
    if reach is not None:
        return _refused(
            "FORBIDDEN_GRANT",
            f"the granted service {reach!r} is provided by a component that "
            f"reaches the decider crossing (`host_admit`)",
            [f"granted={reach}"]), None
    gate = run_gate(list(candidate))
    attest = {"admitted": bool(gate.admitted), "reason": gate.reason,
              "composition_hash": gate.composition_hash,
              "guarantees": list(gate.guarantees or ()),
              "checker": dict(gate.checker or {})}
    if not gate.admitted:
        return _refused("GATE_REFUSED", gate.reason,
                        ["revl.attest.run_gate: refused"]), attest
    return {"verified": True,
            "reason": "admitted by the self-extension compile and the "
                      "reference gate",
            "evidence": ["AdmissionProfile.self_extension: admitted",
                         f"revl.attest.run_gate: {gate.composition_hash}"]
            }, attest


def _authority(running_ir: dict, candidate) -> dict:
    from ..compiler import compile_files  # noqa: PLC0415
    from ..errors import RevlError  # noqa: PLC0415
    from ..mcp import canary  # noqa: PLC0415

    try:
        candidate_ir = compile_files(list(candidate))
    except RevlError as error:
        return _refused("DIFF_UNVERIFIED",
                        f"the candidate does not compile, so its authority "
                        f"cannot be measured: {error}",
                        ["revl.compiler.compile_files: refused"])
    judged = canary.judge_authority(running_ir, candidate_ir)
    record = {"verified": bool(judged["ok"]), "reason": judged["reason"],
              "evidence": [judged.get("gate")
                           or "revl.mcp.canary.authority_diff"]}
    if "diff" in judged:
        record["diff"] = judged["diff"]
    return record


def _sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write(path: Path, document) -> None:
    path.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n",
                    encoding="utf-8")


def _run_evolve(args) -> int:
    from ..compiler import compile_files  # noqa: PLC0415
    from ..errors import RevlError  # noqa: PLC0415

    ec = _controller()
    if ec is None:
        print("revl evolve: tools/evolution_controller.py is not present; the "
              "command runs from a source checkout", file=sys.stderr)
        return 2
    profile = PROFILES[args.profile]
    out = Path(args.out)
    tree = out / "tree"
    if tree.exists():
        print(f"revl evolve: {tree} already exists; remove it or choose "
              f"another --out", file=sys.stderr)
        return 2
    for side, paths in (("incumbent", args.files),
                        ("candidate", args.candidate)):
        names = [Path(p).name for p in paths]
        if len(set(names)) != len(names):
            print(f"revl evolve: two {side} files share a file name",
                  file=sys.stderr)
            return 2
    try:
        running_ir = compile_files(list(args.files))
    except RevlError as error:
        print(f"revl evolve: the incumbent composition does not compile: "
              f"{error}", file=sys.stderr)
        return 2
    granted = _service_names(running_ir)

    out.mkdir(parents=True, exist_ok=True)
    try:
        base = _build_tree(tree, args.files, args.candidate)
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"revl evolve: cannot build the measured tree: {error}",
              file=sys.stderr)
        return 2

    admit, attest = _admit(args.candidate, granted)
    stages = {
        "trigger": {"verified": True, "kind": "gap", "gap": args.fault,
                    "artifact": str(args.files[0]),
                    "reason": f"fault {args.fault} in the incumbent",
                    "evidence": [f"fault={args.fault}"]},
        "propose": {"verified": True, "reason": "candidate generation read",
                    "evidence": [f"{p}: sha256:{_sha256(p)}"
                                 for p in args.candidate]},
        "admit": admit,
        "authority": _authority(running_ir, args.candidate),
    }
    try:
        digest = ec.own_protocol_digest()
    except Exception:  # noqa: BLE001 - the controller names this itself
        digest = None
    records = {}
    for stage in PRODUCED:
        if isinstance(digest, str):
            stages[stage]["protocol_digest"] = digest
        records[stage] = str(out / f"{stage}.json")
        _write(Path(records[stage]), stages[stage])
    if attest is not None:
        records["attest"] = str(out / "attest.json")
        _write(Path(records["attest"]), attest)

    proposal = {"tree": str(tree), "base": base,
                "scope": [f"{TREE_DIR}/**"], "mode": profile["mode"],
                "fault": args.fault, "applies_to": profile["applies_to"],
                "promotion": profile["promotion"], "granted": granted,
                "attempt": profile["attempt"], "budget": profile["budget"],
                "stages": stages}
    _write(out / "proposal.json", proposal)
    verdict = ec.decide(ec.load_proposal(
        proposal, allow=profile["allow"], base_pin=base,
        base_source=f"revl evolve --profile {args.profile}"))

    report = {
        "kind": "revl.evolve", "version": 1,
        "verdict": verdict.as_dict(),
        "gate_config": {"profile": args.profile,
                        "source": "revl.cli.evolve.PROFILES",
                        "candidate_supplied": False,
                        "allow": list(profile["allow"]), "granted": granted,
                        "base": base},
        "records": records,
        "produced_by": "revl evolve",
        "not_reached": dict(NOT_REACHED),
    }
    _write(out / "verdict.json", report)
    if args.json:
        print(json.dumps(report, indent=1, sort_keys=True))
    else:
        print(verdict.render())
        print(f"gate configuration: profile `{args.profile}`, built into revl "
              f"(revl.cli.evolve.PROFILES); the candidate supplies none of it")
        for stage, why in NOT_REACHED.items():
            print(f"not run: {stage}: {why}")
        print(f"stage records: {out}")
    return ec._EXIT[verdict.decision]
