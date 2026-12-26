"""`revl emit --target ax --experimental` (docs/design/ax-task-manifest.md): the
experimental AX task manifest. AX's own decoder is `examples/ax/validate.sh`,
which needs Go and network; these tests check revl's half: the flag gate, the
alpha-schema notice, the document shape the validator asserts, and that each
authority field comes from the function the design note names.
"""

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.__main__ import main  # noqa: E402
from revl.ax_manifest import AX_COMMIT, authority  # noqa: E402
from revl.compiler import compile_files  # noqa: E402

TICKETS = '''\
service Tickets {
  emission[tickets] fn file(title: Str)
}

pub extern emission[tickets] fn host_file(title: Str) = @py {
    return
}

component TicketDesk provides tickets: Tickets {
  provide tickets {
    fn file(title) { emit host_file(title) }
  }
}
'''


def _source(tmp_path):
    src = tmp_path / "tickets.rvl"
    src.write_text(TICKETS, encoding="utf-8")
    return src


def _docs(text):
    return {d["kind"]: d for d in yaml.safe_load_all(text) if d}


def test_the_target_needs_the_experimental_flag(tmp_path, capsys):
    rc = main(["emit", "--target", "ax", str(_source(tmp_path))])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--experimental" in captured.err


def test_the_manifest_carries_a_workspace_and_task_with_a_notice(tmp_path, capsys):
    src = _source(tmp_path)
    out = tmp_path / "ax.yaml"
    rc = main(["emit", "--target", "ax", "--experimental", str(src), "-o", str(out)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "EXPERIMENTAL" in err and "alpha" in err and AX_COMMIT[:12] in err
    docs = _docs(out.read_text(encoding="utf-8"))
    assert set(docs) == {"Workspace", "Task"}
    ws, task = docs["Workspace"], docs["Task"]
    assert ws["apiVersion"] == task["apiVersion"] == "ax.io/v1alpha1"
    # what validate.sh asserts of any manifest
    assert task["spec"]["workspaces"] == [{"name": ws["metadata"]["name"],
                                            "path": "/workspace/app"}]
    assert "@sha256:" in task["spec"]["image"]
    [gate] = ws["spec"]["mcp"]["servers"]
    assert gate["name"] == "revl-gate" and gate["command"] == "sh"
    assert "endpoint" not in gate
    assert "revl mcp serve --provider tickets.rvl" in gate["args"][1]
    files = {f["path"]: f["content"] for f in ws["spec"]["files"]}
    assert files[".revl/tickets.rvl"] == TICKETS
    record = json.loads(files[".revl/authority.json"])
    assert record == authority(compile_files([str(src)]), env={})


def test_the_gate_flags_parse_under_revls_own_parser(tmp_path):
    import shlex

    from revl.cli.parser import build_parser

    out = tmp_path / "ax.yaml"
    assert main(["emit", "--target", "ax", "--experimental",
                 str(_source(tmp_path)), "-o", str(out)]) == 0
    [gate] = _docs(out.read_text(encoding="utf-8"))["Workspace"]["spec"]["mcp"]["servers"]
    words = shlex.split(gate["args"][1])
    start = words.index("revl")
    args = build_parser().parse_args(words[start + 1:])
    assert args.mcp_command == "serve" and args.provider == ["tickets.rvl"]


def test_authority_fields_come_from_the_named_sources(tmp_path):
    from revl.action_receipt import key_id
    from revl.attest import canonical_hash

    ir = compile_files([str(_source(tmp_path))])
    record = authority(ir, env={"REVL_RECEIPT_KEY": "k"})
    assert record["composition_hash"] == canonical_hash(ir)
    assert record["receipt_key_id"] == key_id(b"k")
    assert record["policy_digest"] is None
    assert "tickets" in record["capabilities"]["TicketDesk"]
    assert record["secrets"] == [] and record["budgets"] == {}
    # an emission with no inverse is named as one-way, never as undoable
    assert record["recovery"] == {"surface": [], "one_way_emissions": ["host_file"]}
    assert authority(ir, env={})["receipt_key_id"] is None


def test_declared_budgets_are_collected(tmp_path):
    src = tmp_path / "b.rvl"
    src.write_text(TICKETS.replace("emission[tickets]", "emission[tickets(calls=3)]"),
                   encoding="utf-8")
    budgets = authority(compile_files([str(src)]), env={})["budgets"]
    assert budgets == {"tickets": {"calls": 3}}
