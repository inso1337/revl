"""`revl emit --target ax`: an EXPERIMENTAL AX task manifest (design note
docs/design/ax-task-manifest.md).

The output is a Workspace and a Task in google/ax's `ax.io/v1alpha1` schema at
the commit `examples/ax` pins. AX is alpha; this target follows that one commit
and is removed or updated when its schema changes.

revl is not a scheduler. What revl knows about the composition (its hash, the
capabilities it reaches, its secrets, budgets, recovery surface and receipt
key) travels as one file, `.revl/authority.json`, inside the Workspace's
`spec.files`, which AX carries without interpreting. Placement, resources and
scheduling stay AX's: the Task's image and command are placeholders the
operator replaces, exactly as in `examples/ax/ax.yaml`.

The documents are written as JSON, which is YAML, so no YAML library is needed.
"""

from __future__ import annotations

import json
import os

#: The google/ax commit this target follows; the same pin as examples/ax.
AX_COMMIT = "9edb7b1b0ca55f71670da02674b5cd6adeb49b7e"
AX_API_VERSION = "ax.io/v1alpha1"
MOUNT = "/workspace/app"
PLACEHOLDER_IMAGE = ("registry.example.com/revl-ax-task@sha256:"
                     + "0" * 64)
NOTICE = (f"revl emit --target ax: EXPERIMENTAL. The output follows google/ax "
          f"commit {AX_COMMIT[:12]} ({AX_API_VERSION}), an alpha schema with "
          f"breaking changes expected; check it with examples/ax/validate.sh.")


def _capability_set(audit: dict) -> dict:
    """component -> the tokens it reaches, read as the policy gate reads them."""
    from .policy import component_reach  # noqa: PLC0415 - lazy, CLI-only path

    return {name: sorted({r.token for r in component_reach(audit, name)})
            for name in sorted(audit.get("boundary") or {})}


def _secret_flow(ir: dict) -> list:
    """Each bound secret: name, capability and the externs it is injected into.
    Never a value: the IR has none."""
    from .audit_diff import _secrets_table  # noqa: PLC0415

    rows = []
    for row in _secrets_table(ir):
        into = sorted(e["name"] for e in ir.get("externs") or []
                      if row["name"] in (e.get("secrets") or ()))
        rows.append({**row, "injected_into": into})
    return rows


def _declared_budgets(ir: dict) -> dict:
    """capability (resource cone) -> its declared ceilings, over every service
    method and extern capability that declares one."""
    from . import cap_order  # noqa: PLC0415

    tokens: list = []
    for svc in (ir.get("services") or {}).values():
        for method in (svc.get("methods") or {}).values():
            tokens.extend(method.get("capabilities") or ())
    for ext in ir.get("externs") or []:
        tokens.extend(ext.get("capabilities") or ())
    out: dict = {}
    for token in tokens:
        try:
            cone, ceilings = cap_order.split_ceilings(
                cap_order.parse_stored_cap(token))
        except cap_order.CapError:
            continue
        if ceilings:
            out[cone.to_str()] = dict(sorted(ceilings.items()))
    return dict(sorted(out.items()))


def _recovery(audit: dict, ir: dict) -> dict:
    """What `revl recover` can undo, and the emissions it can only name."""
    undoable = {e["name"] for e in audit.get("recovery_surface") or []}
    residue = sorted(e["name"] for e in ir.get("externs") or []
                     if e.get("class") == "emission" and e["name"] not in undoable)
    return {"surface": audit.get("recovery_surface") or [],
            "one_way_emissions": residue}


def _receipt_key_id(env) -> str | None:
    """The non-secret fingerprint of the configured receipt key, or None."""
    from .action_receipt import key_id, resolve_keys  # noqa: PLC0415

    keys = resolve_keys(None, env=env, require=False)
    return key_id(keys[0]) if keys else None


def authority(ir: dict, *, env=None) -> dict:
    """The authority record: every field and the function that fills it is
    listed in docs/design/ax-task-manifest.md."""
    from .attest import canonical_hash  # noqa: PLC0415
    from .audit_diff import audit_report  # noqa: PLC0415

    audit = audit_report(ir)
    return {
        "kind": "revl.ax-authority",
        "experimental": True,
        "ax_commit": AX_COMMIT,
        "composition_hash": canonical_hash(ir),
        # no source in revl yet: nothing digests a policy file (design note)
        "policy_digest": None,
        "capabilities": _capability_set(audit),
        "secrets": _secret_flow(ir),
        "budgets": _declared_budgets(ir),
        "recovery": _recovery(audit, ir),
        "receipt_key_id": _receipt_key_id(os.environ if env is None else env),
    }


def emit_manifest(ir: dict, files: list, *, name: str = "revl-gated",
                  env=None) -> str:
    """The Workspace and Task documents, as YAML (JSON) text."""
    record = authority(ir, env=env)
    sources = []
    for path in files:
        with open(path, encoding="utf-8") as handle:
            sources.append({"path": f".revl/{os.path.basename(path)}",
                            "content": handle.read()})
    providers = " ".join(f"--provider {os.path.basename(p)}" for p in files)
    workspace = {
        "apiVersion": AX_API_VERSION, "kind": "Workspace",
        "metadata": {"name": name, "atespace": "default"},
        "spec": {
            "files": [*sources,
                      {"path": ".revl/authority.json",
                       "content": json.dumps(record, indent=2, sort_keys=True) + "\n"}],
            "mcp": {"servers": [{
                "name": "revl-gate", "command": "sh",
                "args": ["-c", f"cd {MOUNT}/.revl && exec env "
                                 f"REVL_WAL_DIR={MOUNT}/.revl/wal "
                                 f"revl mcp serve {providers} --root {MOUNT}"]}]},
        },
    }
    task = {
        "apiVersion": AX_API_VERSION, "kind": "Task",
        "metadata": {"name": f"{name}-task", "atespace": "default"},
        # placement and scheduling are AX's: the operator sets image and command
        "spec": {"image": PLACEHOLDER_IMAGE, "command": ["your-agent"],
                 "workspaces": [{"name": name, "path": MOUNT}],
                 "debug": False},
    }
    return "".join("---\n" + json.dumps(doc, indent=2) + "\n"
                   for doc in (workspace, task))
