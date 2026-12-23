"""Issue #4085 on `--target temporal`: a word reserved only in strict mode code
is escaped where the workflow module binds it and nowhere else.

A worker registers an activity by name, a client starts a workflow by name and
sends an input object, and a running workflow replays against all of them. So the
activity, workflow, query, input field and record field names must be the source
spelling. The emitted module runs under node with a stub SDK that records what
crosses.
"""

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_source  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402

SDK = ROOT / "backends" / "typescript" / "golden" / "temporal-sdk.d.ts"
TSC = ROOT / "backends" / "typescript" / "node_modules" / ".bin" / "tsc"
WORDS = ("implements", "interface", "package", "private", "protected", "public")
#: The words, the spelling the rename shifts, and a name nothing reserves.
NAMES = WORDS + ("public_", "plain")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")

#: `W` stands for the name. The service crossing uses it as key, method, config
#: field and record field; the extern crossing and the component as themselves.
CROSSINGS = """
type Rec = { W: Str }
service Desk { emission fn W(id: Str) -> Str }
service Mail { emission fn send(id: Str) -> Str }
extern pure fn shut(h: Rec) = @py { return }
extern acquire fn open(n: Int) -> Rec undo shut(result) = @py { return n }
component Trip requires W: Desk, mail: Mail {
  config { W: Str }
  let h = effect open(0) undo shut(h)
  emit W.W(config.W)
  emit mail.send(h.W)
}
"""
EXTERN = """
extern emission fn W(id: Str) -> Str = @py { return id }
component Trip {
  config { W: Str }
  emit W(config.W)
}
"""
COMPONENT = """
service Desk { emission fn open(id: Str) -> Str }
component W requires desk: Desk {
  config { id: Str }
  emit desk.open(config.id)
}
"""

STUB = """
export const calls: unknown[] = []
export const queries: string[] = []
let record: Record<string, string> = {}
export function returning(r: Record<string, string>) { calls.length = 0; record = r }
export function proxyActivities(): any {
  return new Proxy({}, { get: (_t, name) => async (...args: unknown[]) => {
    calls.push([name, ...args.map((a) => typeof a === 'bigint' ? String(a) : a)])
    return record
  } })
}
export class ApplicationFailure extends Error {
  static create(o: any): Error { return new Error(o.message) }
}
export function setHandler(q: string): void { queries.push(q) }
export function defineQuery<T>(name: string): any { return name as unknown as T }
"""


def _temporal(source: str) -> str:
    return backend_emitter("typescript").emit(compile_source(source), target="temporal")


def _named(template: str, name: str) -> str:
    return re.sub(r"\bW\b", name, template)


def _run(tmp_path, template: str, workflow: str, sent: str) -> dict:
    """Start every name's workflow with `{sent: "k1"}`; what crossed, by name."""
    (tmp_path / "sdk.ts").write_text(STUB, encoding="utf-8")
    driver = ["import * as sdk from './sdk.ts'", "const out: Record<string, unknown> = {}"]
    for name in NAMES:
        text = _temporal(_named(template, name)).replace("@temporalio/workflow", "./sdk.ts")
        (tmp_path / f"wf_{name}.ts").write_text(text, encoding="utf-8")
        flow, field = _named(workflow, name), _named(sent, name)
        driver += [
            f"sdk.returning({{ {name}: 'r1' }})",
            f"await (await import('./wf_{name}.ts') as any)['{flow}']({{ {field}: 'k1' }})",
            f"out['{name}'] = [...sdk.calls, sdk.queries.at(-1)]",
        ]
    driver.append("console.log(JSON.stringify(out))")
    (tmp_path / "driver.ts").write_text("\n".join(driver), encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    proc = subprocess.run(["node", "driver.ts"], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_service_config_and_record_names_cross_as_written(tmp_path):
    got = _run(tmp_path, CROSSINGS, "Trip", "W")
    assert got == {name: [
        ["open", "0"], [name + name[0].upper() + name[1:], "k1"], ["mailSend", "r1"],
        "Trip.residue"] for name in NAMES}


@needs_node
def test_an_extern_activity_keeps_its_name(tmp_path):
    got = _run(tmp_path, EXTERN, "Trip", "W")
    assert got == {name: [[name, "k1"], "Trip.residue"] for name in NAMES}


@needs_node
def test_a_workflow_and_its_query_keep_their_names(tmp_path):
    got = _run(tmp_path, COMPONENT, "W", "id")
    assert got == {name: [["deskOpen", "k1"], f"{name}.residue"] for name in NAMES}


def test_the_declared_contracts_carry_the_same_names():
    for name in NAMES:
        text = _temporal(_named(CROSSINGS, name))
        assert f"export interface TripInput {{\n  {name}: string\n}}" in text
        assert f"\n  {name}{name[0].upper()}{name[1:]}(id: string): Promise<string>\n" in text
        assert f"\n  {name}(id: string): Promise<string>\n" in _temporal(_named(EXTERN, name))
        assert f"export interface {name}Input {{" in _temporal(_named(COMPONENT, name))


def test_an_older_reserved_word_keeps_the_spelling_it_had():
    """`delete` has always crossed escaped, and a worker may be registered so."""
    text = _temporal(_named(CROSSINGS, "delete"))
    assert "await delete_Delete_(input.delete_)" in text
    assert "await mailSend(h.delete_)" in text


@pytest.fixture(scope="module")
def selfhost():
    spec = importlib.util.spec_from_file_location(
        "temporal_parity_4085", ROOT / "tests" / "test_selfhost_emit_ts_temporal.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._exec_emitted()["emit_ts_temporal_src"]


@pytest.mark.parametrize("template", [CROSSINGS, EXTERN, COMPONENT],
                         ids=["crossings", "extern", "component"])
def test_the_self_hosted_target_emits_the_same_bytes(selfhost, template):
    for name in NAMES + ("delete", "delete_"):
        source = _named(template, name)
        assert selfhost(compile_source(source)) == _temporal(source), name


@pytest.mark.skipif(not TSC.exists(), reason="backends/typescript is not installed")
def test_the_modules_type_check(tmp_path):
    # a bracket's holder is `unknown` on this target, so its read is left out
    crossings = CROSSINGS.replace("mail.send(h.W)", "mail.send(config.W)")
    for i, template in enumerate((crossings, EXTERN, COMPONENT)):
        for name in WORDS:
            where = tmp_path / f"m{i}_{name}"
            where.mkdir()
            # the emitted interface stands for the worker's own module
            text = _temporal(_named(template, name)).replace(
                "typeof activities", "RevlActivities")
            (where / "wf.ts").write_text(f"type Rec = unknown\n{text}", encoding="utf-8")
            (where / "activities.ts").write_text("export {}\n", encoding="utf-8")
    proc = subprocess.run(
        [str(TSC), "--noEmit", "--strict", "--target", "es2022", "--module", "es2022",
         "--moduleResolution", "bundler", str(SDK),
         *map(str, sorted(tmp_path.rglob("*.ts")))],
        cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout[-2000:]
