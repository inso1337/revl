"""Issue #3656: an owner-set reach rule — `only component <glob> may reach <cap>`.

The existing reach rules state the EXCLUDED set: `component * may not reach
net.send` refuses everyone, owner included, and `except` is not part of the
grammar. This rule states the OWNER set instead: `only component Owner may
reach net.send` admits Owner reaching `net.send` and refuses any OTHER
component that reaches it. The refusal names the rule, the offending
component and the call chain that reaches the capability, as the other reach
rules do, and the rule composes with `capability <glob> requires approval`.

These tests pin the deliverable:

  * the owner is admitted, any other component reaching the capability is
    refused, and the diagnostic names the rule, the component and the chain;
  * the selector is a glob, so a family of owners can be named;
  * the rule composes with `capability <glob> requires approval` (the approval
    gate still covers the capability for the owner);
  * the JSON form parses to the same policy;
  * malformed forms (`may not reach`, a realm/mcp subject, no capability, a
    whitespace-bearing token) are refused at parse time with file and line;
  * a well-formed rule no non-owner can trip is reported inert rather than
    read as a clean pass (the issue-#1984 precedent).
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.__main__ import main  # noqa: E402
from revl.audit_diff import audit_report  # noqa: E402
from revl.policy import (  # noqa: E402
    InertOnlyPolicyWarning, OnlyRule, PolicyError, capability_verdict, evaluate,
    parse_policy, unpredicted_rules,
)

# `Owner` reaches net.send; `Other` reaches the same capability, so the owner
# set admits one and refuses the other.
OWNER = """
service Net { emission[net.send] fn send(url: Str) }

component Owner requires net: Net {
  emit net.send("https://example.test")
}
component Other requires net: Net {
  emit net.send("https://example.test")
}
"""

ONLY_POLICY = "only component Owner may reach net.send"


def _audit(source: str = OWNER) -> dict:
    return audit_report(compile_source(source))


# ------------------------------------------------------------- evaluation

def test_the_owner_is_admitted_and_any_other_component_is_refused():
    violations = evaluate(parse_policy(ONLY_POLICY), _audit())
    assert [v.kind for v in violations] == ["only"]
    v = violations[0]
    assert v.component == "Other"
    assert v.token == "net.send"
    assert "Owner" not in {x.component for x in violations}


def test_the_refusal_names_the_rule_the_component_and_the_capability():
    v = evaluate(parse_policy(ONLY_POLICY), _audit())[0]
    assert "only component" in v.message
    assert "`Owner`" in v.message
    assert "`Other`" in v.message
    assert "`net.send`" in v.message
    assert "may reach" in v.message


def test_the_diagnostic_names_the_chain_that_reaches_the_capability():
    v = evaluate(parse_policy(ONLY_POLICY), _audit())[0]
    assert v.why.shape == "chain"
    assert [step.name for step in v.why.steps] == ["Other", "net.send"]
    rendered = v.render()
    assert "via emission `net.send`" in rendered


def test_the_selector_is_a_glob_over_component_names():
    source = OWNER + """
component OwnerTwo requires net: Net {
  emit net.send("https://example.test")
}
"""
    policy = parse_policy("only component Owner* may reach net.send")
    violations = evaluate(policy, _audit(source))
    assert [v.component for v in violations] == ["Other"]


def test_a_component_reaching_a_different_capability_is_admitted():
    source = OWNER + """
service Kv { emission[kv.put] fn put(k: Str) }
component Store requires kv: Kv {
  emit kv.put("k")
}
"""
    assert evaluate(parse_policy(ONLY_POLICY), _audit(source)) != []
    policy = parse_policy("only component Owner may reach net.send")
    refused = {v.component for v in evaluate(policy, _audit(source))}
    assert refused == {"Other"}
    assert "Store" not in refused


def test_the_rule_composes_with_the_approval_rule():
    """`only component Owner may reach net.send` bounds WHO may reach, and
    `capability net.send requires approval` bounds WHAT the crossing needs: the
    owner is still admitted by the reach leg while the capability stays under
    the approval gate."""
    policy = parse_policy(ONLY_POLICY + "\ncapability net.send requires approval")
    assert policy.requires_approval()
    assert policy.approval_rule_for("net.send") is not None
    violations = evaluate(policy, _audit())
    assert [v.component for v in violations] == ["Other"]
    # the capability verdict a dry-run reads agrees: owner allowed, other denied
    assert capability_verdict(policy, "Owner", frozenset(), "net.send") == "allow"
    assert capability_verdict(policy, "Other", frozenset(), "net.send") == "deny"


def test_the_deny_list_still_wins_over_the_owner_set():
    """`only` states who may reach, not that the capability is unconditionally
    fine: a deny-list still refuses the owner too."""
    policy = parse_policy(
        "only component Owner may reach net.send\n"
        "component * may not reach net.send")
    refused = {v.component for v in evaluate(policy, _audit())}
    assert refused == {"Owner", "Other"}


def test_an_owner_set_that_no_non_owner_contradicts_warns_inert():
    """The fail-open issue #1984 closed for deny-lists, for the owner form: a
    well-formed rule that no NON-owner reaches the capability under is inert.
    `Store` is outside the owner set but reaches only `kv.put`, so the rule
    refuses nothing in this audit."""
    source = """
service Net { emission[net.send] fn send(url: Str) }
service Kv { emission[kv.put] fn put(k: Str) }
component Owner requires net: Net {
  emit net.send("https://example.test")
}
component Store requires kv: Kv {
  emit kv.put("k")
}
"""
    policy = parse_policy(ONLY_POLICY)
    with pytest.warns(InertOnlyPolicyWarning) as caught:
        assert evaluate(policy, _audit(source)) == []
    message = str(caught[0].message)
    assert "refuses nothing" in message
    assert "Owner" in message
    assert "net.send" in message


# ---------------------------------------------------------------- parsing

def test_the_only_rule_parses_to_the_model():
    policy = parse_policy(ONLY_POLICY)
    assert policy.only_rules == (OnlyRule("Owner", ("net.send",)),)
    assert not policy.is_empty()
    assert policy.only_rules[0].to_dsl() == ONLY_POLICY


def test_the_json_and_dsl_forms_agree():
    dsl = parse_policy(ONLY_POLICY)
    js = parse_policy(json.dumps({
        "only": [{"component": "Owner", "reach": ["net.send"]}]}))
    assert js.only_rules == dsl.only_rules


def test_a_multiple_capability_list_parses():
    policy = parse_policy("only component Owner may reach net.send, mail.send")
    assert policy.only_rules == (OnlyRule("Owner", ("net.send", "mail.send")),)


@pytest.mark.parametrize("line", [
    "only component Owner may not reach net.send",
    "only realm billing may reach db",
    "only mcp may reach llm",
    "only component Owner may reach",
    "only component Owner may reach net send",
    "only Owner may reach net.send",
])
def test_malformed_only_forms_are_refused_at_parse(line):
    with pytest.raises(PolicyError) as caught:
        parse_policy(line, "p.policy")
    message = str(caught.value)
    assert "only component <glob> may reach" in message, message
    assert caught.value.filename == "p.policy", message
    assert caught.value.line == 1, message


def test_the_parse_error_names_the_rule_line_it_refused():
    text = ("component Owner may reach llm\n"
            "# a comment between the rules\n"
            "only component Owner may reach net send\n")
    with pytest.raises(PolicyError) as caught:
        parse_policy(text, "p.policy")
    assert caught.value.line == 3, str(caught.value)
    assert "p.policy:3" in str(caught.value), str(caught.value)


def test_the_json_malformed_token_is_refused():
    with pytest.raises(PolicyError) as caught:
        parse_policy(json.dumps({
            "only": [{"component": "Owner", "reach": ["net send"]}]}), "p.policy")
    assert "net send" in str(caught.value)
    assert caught.value.line == 1


def test_a_predict_refusal_names_the_only_rule_it_cannot_evaluate():
    assert unpredicted_rules(parse_policy(ONLY_POLICY)) == [ONLY_POLICY]


# ------------------------------------------------------------------- CLI

def test_the_cli_gate_refuses_the_non_owner(tmp_path, capsys):
    source = tmp_path / "owner.rvl"
    source.write_text(OWNER, encoding="utf-8")
    policy_file = tmp_path / "owner.policy"
    policy_file.write_text(ONLY_POLICY + "\n", encoding="utf-8")
    code = main(["audit", str(source), "--policy", str(policy_file)])
    assert code == 1
    out = capsys.readouterr().out
    assert "Other" in out
    assert "net.send" in out
    assert "Owner`" not in out.split("Other")[0] or "only component" in out
