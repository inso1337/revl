"""Issue #3991, ts half — a composition-supplied validator, live on node.

The py half (admission pins + the live HTTP-face proof) is
tests/test_auth_composition_validator_3991.py. This file proves the same
refusal on the ts tier: the composition provides its own `auth: Auth` whose
`validate` calls its own session-id minter, and an operation call carrying a
session id the minter rejects is refused BEFORE the operation runs — the
operation extern counts every call it receives, and the rejected call adds
none.

The composition runs the way `revl run --backend ts` runs it: the IR is
narrowed through `ts_safe_ir` (roadmap item 144), which drops the use-imported
`host_validate` (no `@ts` body, issue #1554) that no composed component
reaches, and the narrowed IR is emitted by `placement._emit_ts_module` into
`backends/typescript/_gen/` so its `../runtime.ts` and `cordis` imports
resolve. `revl serve` boots only through the py runtime, so the ts tier has no
HTTP face; the request a user's credential rides is driven here through the
provided `notes_api` operation on the booted cordis context, the same seam the
placement runner's probes use.

The test lives under backends/typescript/ (not tests/) because that is the
tree the `backend-typescript` CI job runs with `npm ci` done — the only job
that provisions cordis-ts — so the gate below skips nowhere it matters
(roadmap item 445: a toolchain-gated test must execute in the job that
provisioned the toolchain).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))
# tests/ is APPENDED so it resolves only `_node_capability`, nothing earlier
# on sys.path provides (the same arrangement as backends/typescript's other
# python tests).
if str(_ROOT / "tests") not in sys.path:
    sys.path.append(str(_ROOT / "tests"))

from revl import compile_files  # noqa: E402
from revl import placement as _placement  # noqa: E402
from _node_capability import node_ts_skip_reason  # noqa: E402

_NODE_REASON = node_ts_skip_reason(
    "node is required to run the emitted ts composition")
_CORDIS_TS_MISSING = not (_HERE / "node_modules" / "cordis").is_dir()

needs_ts_runtime = pytest.mark.skipif(
    _NODE_REASON is not None or _CORDIS_TS_MISSING,
    reason=_NODE_REASON
    or "the cordis-ts runtime is not installed (backends/typescript/"
       "node_modules/cordis missing); set it up with `(cd backends/typescript"
       " && npm ci)`",
)

# The wanted shape, with the composition's own externs carrying @ts bodies.
# `session_validate` is the composition-supplied minter: an opaque session id
# in, a `Principal` out, and (pinned in the py half) admissible ONLY because
# its every use is a direct call inside the provide body of the component
# providing the shipped stdlib `Auth` service. `owned_note` is the operation:
# it counts every call it receives on a global, so a refused request is proven
# to add none — the refusal happens BEFORE the operation runs, not after it.
APP = '''\
use "stdlib/http.rvl" { ApiError }
use "stdlib/auth.rvl" { Auth, Bearer }

type Note = { id: Str, owner: Str }

extern pure fn session_validate(b: Bearer) -> Result[Principal, ApiError] = @ts {
    const tok = (b as any)?.token;
    if (tok === "sess-alice") return { kind: "Ok", value: { subject: "alice" } };
    return { kind: "Err", value: { status: 401n, code: "unauthorized", message: "unknown session id" } };
}

extern pure fn session_subject(who: Principal) -> Str = @ts {
    const s = (who as any)?.subject;
    if (typeof s !== "string" || !s.trim()) throw new Error("Auth.subject: not a principal with a subject");
    return s;
}

extern pure fn owned_note(who: Principal, id: Str) -> Result[Note, ApiError] = @ts {
    const g = globalThis as any;
    g.__revl3991OpCalls = (g.__revl3991OpCalls ?? 0) + 1;
    const subject = (who as any)?.subject;
    const notes: any = { n1: { id: "n1", owner: "alice" } };
    const n = notes[id];
    if (!n || n.owner !== subject)
        return { kind: "Err", value: { status: 404n, code: "not_found", message: "no such note" } };
    return { kind: "Ok", value: n };
}

service NoteStore {
  fn get(who: Principal, id: Str) -> Result[Note, ApiError]
}

component Store provides store: NoteStore {
  provide store {
    fn get(who, id) = owned_note(who, id)
  }
}

service NotesApi {
  route get "/notes/{id}"
  fn get_note(bearer: Bearer, id: Str) -> Result[Note, ApiError]
}

component SessionAuth provides auth: Auth {
  provide auth {
    fn validate(b) = session_validate(b)
    fn subject(who) = session_subject(who)
  }
}

component NotesHttp requires auth: Auth, store: NoteStore
                    provides notes_api: NotesApi {
  provide notes_api {
    fn get_note(bearer, id) {
      return match auth.validate(bearer) {
        Err(e) => Err(e),
        Ok(who) => store.get(who, id),
      }
    }
  }
}
'''

# The driver: boot the emitted module on a real cordis Context exactly as
# backends/typescript/placement_runner.ts boots a placed process (plug each
# component in IR load order, await its fiber), then drive the provided
# operation with an accepted, a rejected and a missing credential, counting
# operation calls around each. Teardown is LIFO, as the runner's is.
HARNESS = '''\
import { Context } from 'cordis'
import { plug } from '../runtime.ts'
const mod = await import('./__MODULE__')
const ctx = new Context()
const fibers: any[] = []
for (const cname of __COMPONENTS__) {
  const fiber = plug(ctx, (mod as any)[cname])
  await fiber
  fibers.push(fiber)
}
const api = (ctx as any).notes_api
const g = globalThis as any
const calls = () => g.__revl3991OpCalls ?? 0
const out: any = {}
let before = calls()
out.accepted = await api.get_note({ token: 'sess-alice' }, 'n1')
out.acceptedOpCalls = calls() - before
before = calls()
out.rejected = await api.get_note({ token: 'sess-mallory' }, 'n1')
out.rejectedOpCalls = calls() - before
before = calls()
out.missing = await api.get_note({}, 'n1')
out.missingOpCalls = calls() - before
for (const f of fibers.reverse()) await f.dispose()
process.stdout.write(JSON.stringify(out, (k, v) =>
  typeof v === 'bigint' ? Number(v) : v))
'''


@needs_ts_runtime
def test_a_rejected_session_id_is_refused_before_the_operation_runs_on_ts(
        tmp_path):
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    ir = compile_files([str(app)])
    load_order = ((ir.get("manifest") or {}).get("loadOrder")
                  or [c["name"] for c in ir.get("components") or []])

    # the RUN path's own emit step: ts_safe_ir narrowing + the emitter, into
    # _gen/ so the module's ../runtime.ts and cordis imports resolve
    run_tmp = Path(tempfile.mkdtemp(prefix="revl_3991_ts_"))
    module: Path | None = None
    harness: Path | None = None
    try:
        module = Path(_placement._emit_ts_module(ir, run_tmp))
        harness = module.parent / f"harness_{run_tmp.name}.ts"
        harness.write_text(
            HARNESS.replace("__MODULE__", module.name).replace(
                "__COMPONENTS__", json.dumps(load_order)),
            encoding="utf-8")
        proc = subprocess.run(
            ["node", str(harness)], capture_output=True, text=True,
            cwd=str(_HERE), timeout=120)
    finally:
        if harness is not None:
            harness.unlink(missing_ok=True)
        if module is not None:
            module.unlink(missing_ok=True)
        shutil.rmtree(run_tmp, ignore_errors=True)

    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    # the accepted session id reaches the operation exactly once, with the
    # subject the composition's own store lookup minted
    assert out["accepted"] == {"kind": "Ok",
                               "value": {"id": "n1", "owner": "alice"}}
    assert out["acceptedOpCalls"] == 1

    # a session id the composition's validator rejects is refused BEFORE the
    # operation runs: the validator's own 401 comes back, and the operation
    # extern records no new call
    assert out["rejected"]["kind"] == "Err"
    assert out["rejected"]["value"]["status"] == 401
    assert out["rejected"]["value"]["message"] == "unknown session id"
    assert out["rejectedOpCalls"] == 0

    # no credential at all is refused the same way, still before the operation
    assert out["missing"]["kind"] == "Err"
    assert out["missing"]["value"]["status"] == 401
    assert out["missingOpCalls"] == 0
