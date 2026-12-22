"""Differential oracle for selfhost/policy.rvl (part of #84, wave 2).

The self-hosted port of `revl.policy` is compiled by revl, emitted through the
python backend, executed, and compared with the reference module on the same
inputs. This first part of the port covers the policy model, the glob match
every rule is read with, the reach graph of one component off the audit
document and the capability verdict.

Inputs:

* glob patterns and names: every bracket shape `fnmatch.translate` treats
  specially, written out, plus a seeded sweep over four alphabets;
* policies: every string constant of the reference's own policy tests that
  the reference parser accepts, the fixture policy, and seeded policies built
  from the reference dataclasses;
* audit documents: the fixture compositions and small programs compiled here,
  plus hand-built documents, including every wrong shape the reference faults
  on.

A refusal counts as much as an admission: every `deny` the reference answers
is a `deny` of the port, the three causes of a deny are each drawn, and a
document the reference cannot read is an `Err` of the port, never an empty
reach. The Python module stays the reference until the reference is deleted.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib.util
import random
import sys
import types
import warnings
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402
from revl import policy as ref  # noqa: E402
from revl.audit_diff import audit_report  # noqa: E402
from revl.errors import RevlError  # noqa: E402


class _Ok:
    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value


class _Err:
    __slots__ = ("value",)

    def __init__(self, value=None):
        self.value = value


@pytest.fixture(scope="module")
def sh():
    """Compile selfhost/policy.rvl, emit python, exec it. `Ok`/`Err` come from
    a stub `runtime`; nothing else of the runtime is reached."""
    ir = compile_files([str(ROOT / "selfhost" / "policy.rvl")])
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_policy", ROOT / "backends" / "python" / "emit.py")
    emit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emit)
    stub = types.ModuleType("runtime")
    stub.Ok, stub.Err = _Ok, _Err
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(emit.emit(ir), "selfhost_policy.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


# ------------------------------------------------------- reference -> port

def _rule(r) -> dict:
    return {"scope": r.scope, "selector": r.selector, "allow": r.allow,
            "patterns": list(r.patterns)}


def _approval(r) -> dict:
    return {"pattern": r.pattern, "ttl_ms": r.ttl_ms, "require": r.require,
            "approvers": list(r.approvers)}


def _auto(r) -> dict:
    return {"subject": r.component, "caps": list(r.caps), "scope": r.realm,
            "admitting": sorted(r.admitting), "ttl_ms": r.ttl_ms, "uses": r.uses}


def _evidence(r) -> dict:
    return {"scope": r.scope, "selector": r.selector, "origin": r.origin,
            "require": [{"facet": f, "threshold": t} for f, t in r.require],
            "self_attested": r.self_attested, "outcome": r.outcome}


def _pair(r) -> dict:
    return {"selector": r.selector, "first": r.first, "second": r.second}


def _only(r) -> dict:
    return {"selector": r.selector, "patterns": list(r.patterns)}


def _policy(p) -> dict:
    """The port's `Policy` record for a reference `Policy`, field for field."""
    out = {
        "rules": [_rule(r) for r in p.rules],
        "tenants_isolated": p.tenants_isolated,
        "mcp_allow": None if p.mcp_allow is None else list(p.mcp_allow),
        "leases_enforced": p.leases_enforced,
        "quarantine_required": p.quarantine_required,
        "approval_rules": [_approval(r) for r in p.approval_rules],
        "declassify_rules": [_rule(r) for r in p.declassify_rules],
        "taint_flow_rules": [
            {"origin": r.origin, "patterns": list(r.patterns),
             "without_approval": r.without_approval} for r in p.taint_flow_rules],
        "source": p.source,
        "evidence_rules": [_evidence(r) for r in p.evidence_rules],
        "register_rules": [{"capability": r.capability, "at_least": r.at_least}
                           for r in p.register_rules],
        "teardown_rules": [{"strength": r.strength} for r in p.teardown_rules],
        "reissue_rules": [{"strength": r.strength} for r in p.reissue_rules],
        "evidence_root_local": p.evidence_root_local,
        "auto_approve_rules": [_auto(r) for r in p.auto_approve_rules],
        "approvals_bounded": p.approvals_bounded,
        "never_standing_rules": [{"pattern": r.pattern}
                                 for r in p.never_standing_rules],
        "wasm_confined": p.wasm_confined,
        "wasm_fuel": p.wasm_fuel,
        "wasm_memory_bytes": p.wasm_memory_bytes,
        "wasm_wall_seconds": p.wasm_wall_seconds,
        "pair_rules": [_pair(r) for r in p.pair_rules],
        "composition_pair_rules": [{"first": r.first, "second": r.second}
                                   for r in p.composition_pair_rules],
        "only_rules": [_only(r) for r in p.only_rules],
    }
    assert set(out) == {f.name for f in dataclasses.fields(ref.Policy)}
    return out


def _reach(r) -> dict:
    return {"token": r.token, "via": r.via, "kind": r.kind}


# ------------------------------------------------------------------ corpora

# The reference's own policy tests: every string constant in them that the
# reference parser accepts is a policy of the corpus.
_POLICY_TESTS = (
    "test_policy.py", "test_2686_pair_capability_rule.py",
    "test_2686_composition_pair_rule.py", "test_3656_only_reach_rule.py",
    "test_approval_policy.py", "test_evidence_policy.py",
    "test_policy_auto_approve.py", "test_policy_clause_validation_1984.py",
)

_WRITTEN = (
    "component Agent* may reach llm, kv",
    "component Agent* may reach llm, kv, sendEmail\ncomponent Agent* may not reach sendEmail",
    "component * may reach *",
    "component Wild may reach llm\ncomponent Wild may reach *",
    "component * may not reach *",
    "realm billing may reach db\nrealm billing may not reach mail.*",
    "realm tenantA may reach bus\ncomponent Tenant?Job may not reach fs.[a-w]*",
    "only component Mailer* may reach mail.send, net.*",
    "only component Mailer may reach *\ncomponent Mailer may reach mail.send",
    "component Agent[!L]* may reach llm, kv\ncomponent * may not reach net.send",
    "component * may not reach mail.send together with db.read",
    "composition may not reach llm together with sendEmail",
    "tenants never reach each other\nmcp may reach llm, kv*",
    "capability mail.* requires approval ttl 10m\ncapability db requires approval",
    "capability pay.* requires approval require 2 of {ana, bo, cy}",
    "recovery may re-issue owed emissions\nrecovery may re-issue owed emissions (strength: declared)",
    "component registry:* requires evidence [attestation valid, fault-sweep full]",
    "component Agent* requires evidence [gauntlet present, strength sampled] self-attested",
    "mcp requires evidence [gauntlet admissible]",
    "evidence-root: local\nrealm billing requires evidence [inverse-roundtrip pass]",
    "capability pay.* may never be granted standing",
    "component Agent* may not declassify web, model\nrealm billing may not declassify fs",
    "web-taint may not reach net.send, mail.*\nmodel-taint may not reach db without approval",
    "component Agent* may auto-approve gateway.send, kv in realm billing "
    "admitting web-taint, fs-taint ttl 10m uses 3",
)

_NAMES = ("AgentSummarize", "AgentLeak", "TenantAJob", "TenantBJob", "Wild",
          "Mailer", "MailerTwo", "Agent", "A", "", "x.y", "Agent*", "Agenté", "*")
_REALM_SETS = ((), ("billing",), ("tenantA",), ("tenantB", "billing"), ("w1", "w2"), ("*",))
_TOKENS = ("llm", "kv", "kvstore", "sendEmail", "*", "db", "db.read", "mail.send",
           "net.send", "fs.write", "fs.x", "bus", "pay.card", "", "a-b", "[", "é")
_GLOBS = ("*", "llm", "kv*", "mail.*", "db", "db.?ead", "fs.[a-w]*", "net.[!s]*",
          "sendEmail", "[", "[]", "*.send", "?", "Agent*", "Tenant?Job", "Mailer",
          "A[a-z]*", "*é", "[!]]", "bus", "billing", "tenantA")


def _harvested() -> list:
    out = []
    for name in _POLICY_TESTS:
        tree = ast.parse((ROOT / "tests" / name).read_text(encoding="utf-8"))
        texts = sorted({n.value for n in ast.walk(tree)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str)})
        for text in texts:
            try:
                parsed = ref.parse_policy(text)
            except (RevlError, ValueError):
                continue
            if not parsed.is_empty():
                out.append(parsed)
    return out


def _seeded(count: int) -> list:
    rng = random.Random(2744)

    def pick(pool, lo, hi):
        return tuple(rng.choice(pool) for _ in range(rng.randint(lo, hi)))

    out = []
    for _ in range(count):
        rules = tuple(
            ref.Rule(rng.choice(("component", "realm")), rng.choice(_GLOBS),
                     rng.random() < 0.5, pick(_GLOBS, 0, 3))
            for _ in range(rng.randint(0, 4)))
        only = tuple(ref.OnlyRule(rng.choice(_GLOBS), pick(_GLOBS, 1, 2))
                     for _ in range(rng.randint(0, 2) if rng.random() < 0.4 else 0))
        pairs = tuple(ref.PairRule(rng.choice(_GLOBS), rng.choice(_GLOBS), rng.choice(_GLOBS))
                      for _ in range(rng.randint(0, 2)))
        cpairs = tuple(ref.CompositionPairRule(rng.choice(_GLOBS), rng.choice(_GLOBS))
                       for _ in range(rng.randint(0, 1)))
        approvals = tuple(
            ref.ApprovalRule(rng.choice(_GLOBS), rng.choice((None, 0, 600000)),
                             rng.choice((1, 1, 2, 3)), pick(("ana", "bo", "cy"), 0, 3))
            for _ in range(rng.randint(0, 2)))
        reissue = tuple(ref.ReissueRule(rng.choice(("declared", "keyed", "strong", "read", "other")))
                        for _ in range(rng.randint(0, 3)))
        out.append(ref.Policy(
            rules=rules, only_rules=only, pair_rules=pairs,
            composition_pair_rules=cpairs, approval_rules=approvals,
            reissue_rules=reissue,
            mcp_allow=rng.choice((None, None, (), ("llm",)))))
    return out


@pytest.fixture(scope="module")
def policies() -> list:
    out = [ref.Policy()]
    out += [ref.parse_policy(text) for text in _WRITTEN]
    out.append(ref.load_policy(str(ROOT / "tests" / "fixtures" / "agent_sandbox.policy")))
    harvested = _harvested()
    assert len(harvested) >= 60, len(harvested)
    return out + harvested + _seeded(150)


_PROGRAMS = (
    """
    service Raw { emission fn go(x: Str) }
    component Wild requires raw: Raw { emit raw.go("x") }
    """,
    """
    extern emission[db] fn pg_write(row: Str) = @py { pass }
    extern emission fn send(to: Str) = @py { pass }
    extern pure fn shout(s: Str) -> Str = @py { return s.upper() }
    component Store { emit pg_write(shout("r")) emit send("x") emit pg_write("again") }
    """,
    """
    service Ops { fn get(k: Str) -> Str }
    component W1 provides ops: Ops {
      isolate ops in realm("w1")
      provide ops { fn get(k) = k }
    }
    component W2 provides ops: Ops {
      isolate ops in realm("w2")
      provide ops { fn get(k) = k }
    }
    component Router requires ops: Ops {
      isolate ops in realms("w1", "w2") strategy(round_robin)
    }
    """,
)


@pytest.fixture(scope="module")
def audits() -> list:
    out = [audit_report(compile_files([str(ROOT / "tests" / "fixtures" / name)]))
           for name in ("policy_agents.rvl", "policy_tenants.rvl")]
    out += [audit_report(compile_source(source)) for source in _PROGRAMS]
    return out


# ------------------------------------------------------------------ fnmatch

# Every shape `fnmatch.translate` reads specially: an unclosed `[`, a `]` first
# in a set, a negated set, ranges, a range whose ends are reversed (removed
# with both ends, which can leave an empty set, a lone `!` or a set that
# starts with `!`), hyphens that are literals, and the characters a regular
# expression would read as operators.
_GLOB_CASES = (
    "", "*", "**", "?", "a", "a*", "*a", "a*b*c", "*.*", "a?c", "[", "[]", "[!]",
    "[]]", "[!]]", "[abc]", "[!abc]", "[a-c]", "[!a-c]", "[a-]", "[-a]", "[!-a]",
    "[a-c-e]", "[a-b-c]", "[b-a]", "[!b-a]", "[b-ac-d]", "[b-a!x]", "[a--b]",
    "[+--]", "[--a]", "[]-a]", "[!]-a]", "[!x-]]", "[a-z0-9]", "[z-a0-9]",
    "[^a]", "[!^a]", "[[]", "[[a]", "[a\\]", "[\\-a]", "[a\\-c]", "[&~|]",
    "[a&&b]", "[.]", "a.b", "a+b", "(a|b)", "a{2}", "^a$", "\\", "\\*", "a\nb",
    "[\n]", "é*", "[é-ë]", "[a-é]", "\U0001f600?", "[!a]*[b-d]?", "*[", "*[]",
    "ab[c", "[*]", "[?]", "[!*]", "x[a-c]y[d-f]z", "[a-c][!a-c]", "****a",
)
_GLOB_NAMES = (
    "", "a", "b", "c", "ab", "abc", "a.b", "a-b", "-", "!", "]", "[", "^", "\\",
    "a\\", "*", "?", "&", "~", "|", ".", "+", "aXc", "a\nb", "\n", "é", "ê", "ë",
    "éa", "\U0001f600a", "xbye z", "xbyez", "ad", "aa", "z", "0", "[]", "ab[c",
    "a+b", "(a|b)", "a{2}", "^a$", "aa a", "A",
)


def _swept_pairs() -> list:
    rng = random.Random(4153)
    pairs = []
    for alphabet in ("ab-!][^\\*?&~|.c\n-][", "abc-!][*?zé\U0001f600", "[]-!ab", "[!-]abz^"):
        for _ in range(4000):
            pattern = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 9)))
            for _ in range(2):
                name = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 5)))
                pairs.append((name, pattern))
            # a name grown from the pattern, so a good share of the sweep matches
            grown = []
            for ch in pattern:
                if ch == "*":
                    grown.append("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 2))))
                elif ch in "?[]!-" and rng.random() < 0.7:
                    grown.append(rng.choice(alphabet) if ch == "?" else "")
                else:
                    grown.append(ch)
            pairs.append(("".join(grown), pattern))
    # one character against one set: the body is drawn from the characters a
    # set reads specially, the name from everything such a set can hold
    for _ in range(8000):
        body = "".join(rng.choice("abcdxz-!]^\\&09é") for _ in range(rng.randint(1, 6)))
        lead = rng.choice(("", "", "a", "*"))
        tail = rng.choice(("", "", "z", "?"))
        name = rng.choice("abcdxyz-!]^\\&0589é[")
        pairs.append((lead.replace("*", "") + name + tail.replace("?", "q"),
                      lead + "[" + body + "]" + tail))
    return pairs


def test_fnmatchcase_matches_reference(sh):
    port = sh["fnmatchcase"]
    pairs = [(name, pattern) for pattern in _GLOB_CASES for name in _GLOB_NAMES]
    pairs += [(pattern, pattern) for pattern in _GLOB_CASES]
    pairs += _swept_pairs()
    matched = with_set = set_matched = 0
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        for name, pattern in pairs:
            want = fnmatchcase(name, pattern)
            assert port(name, pattern) is want, (name, pattern)
            matched += want
            has_set = "]" in pattern[pattern.find("[") + 1:] if "[" in pattern else False
            with_set += has_set
            set_matched += has_set and want
    assert len(pairs) >= 50000, len(pairs)
    # the sweep draws both answers, and patterns that hold a character set
    assert matched >= 7000, matched
    assert len(pairs) - matched >= 30000, len(pairs) - matched
    assert with_set >= 12000 and set_matched >= 1500, (with_set, set_matched)


# -------------------------------------------------------------------- model

def test_model_predicates_match_reference(sh, policies):
    for p in policies:
        port = _policy(p)
        assert sh["policy_is_empty"](port) is p.is_empty()
        assert sh["requires_approval"](port) is p.requires_approval()
        assert sh["reissue_strength"](port) == p.reissue_strength()
        for token in _TOKENS:
            want = p.approval_rule_for(token)
            got = sh["approval_rule_for"](port, token)
            assert got == (None if want is None else _approval(want)), token
        for rule in p.approval_rules:
            pr = _approval(rule)
            assert sh["approval_is_quorum"](pr) is rule.is_quorum()
            assert sh["approval_names_approvers"](pr) is rule.names_approvers()
            assert sh["approval_quorum_text"](pr) == rule.quorum_text()
            for token in _TOKENS:
                assert sh["approval_covers"](pr, token) is rule.covers(token)
        for rule in p.rules + p.declassify_rules:
            for name in _NAMES:
                for realms in _REALM_SETS:
                    assert sh["rule_selects"](_rule(rule), name, list(realms)) \
                        is rule.selects(name, frozenset(realms)), (rule, name, realms)
        for rule in p.pair_rules:
            assert sh["pair_to_dsl"](_pair(rule)) == rule.to_dsl()
            for name in _NAMES:
                assert sh["pair_selects"](_pair(rule), name) is rule.selects(name)
        for rule in p.composition_pair_rules:
            assert sh["composition_pair_to_dsl"](
                {"first": rule.first, "second": rule.second}) == rule.to_dsl()
        for rule in p.only_rules:
            assert sh["only_to_dsl"](_only(rule)) == rule.to_dsl()
            for name in _NAMES:
                assert sh["only_selects"](_only(rule), name) is rule.selects(name)
        for rule in p.never_standing_rules:
            assert sh["never_standing_to_dsl"]({"pattern": rule.pattern}) == rule.to_dsl()
        for rule in p.auto_approve_rules:
            assert sh["auto_approve_to_dsl"](_auto(rule)) == rule.to_dsl()
            assert sh["negative_guarantee"](_auto(rule)) == sorted(rule.negative_guarantee())
        for rule in p.evidence_rules:
            assert sh["unrooted_facets"](_evidence(rule)) == sorted(rule.unrooted_facets())
    assert sh["empty_policy"]() == _policy(ref.Policy())
    assert sh["taint_fold_origins"]() == sorted(ref.TAINT_FOLD_ORIGINS)
    assert sh["unbounded"]() == ref.UNBOUNDED
    # the corpus reaches every rule family the predicates read
    for field in ("rules", "approval_rules", "pair_rules", "composition_pair_rules",
                  "only_rules", "never_standing_rules", "auto_approve_rules",
                  "evidence_rules", "reissue_rules", "declassify_rules"):
        assert any(getattr(p, field) for p in policies), field


def test_model_predicates_on_built_rules(sh):
    """Rules the parser never builds: every auto-approve and evidence shape,
    and a policy that is non-empty through one field only."""
    for realm in (None, "billing"):
        for admitting in ((), ("web",), ("screen", "fs", "net"), tuple(ref.TAINT_FOLD_ORIGINS)):
            for ttl, uses in ((None, None), (0, 0), (600000, 3), (1, None), (None, 12)):
                rule = ref.AutoApproveRule("Agent*", ("gateway.send", "kv"), realm,
                                           frozenset(admitting), ttl, uses)
                assert sh["auto_approve_to_dsl"](_auto(rule)) == rule.to_dsl()
                assert sh["negative_guarantee"](_auto(rule)) == sorted(rule.negative_guarantee())
    facets = sorted(ref._EVIDENCE_STATUS_THRESHOLDS)
    rng = random.Random(290)
    for _ in range(400):
        require = tuple(
            (facet, rng.choice(ref._EVIDENCE_STATUS_THRESHOLDS[facet]))
            for facet in (rng.choice(facets) for _ in range(rng.randint(0, 4))))
        rule = ref.EvidenceRule(rng.choice(("component", "realm", "mcp", "capability")),
                                "x", None, require)
        assert sh["unrooted_facets"](_evidence(rule)) == sorted(rule.unrooted_facets()), rule
    blank = ref.Policy()
    alone = {
        "rules": (ref.Rule("component", "A", True, ("x",)),),
        "tenants_isolated": True,
        "mcp_allow": (),
        "leases_enforced": True,
        "quarantine_required": True,
        "approval_rules": (ref.ApprovalRule("x"),),
        "declassify_rules": (ref.Rule("component", "A", False, ("web",)),),
        "taint_flow_rules": (ref.TaintFlowRule("web", ("x",)),),
        "evidence_rules": (ref.EvidenceRule("mcp", "", None, (("gauntlet", "present"),)),),
        "register_rules": (ref.RegisterRule("x", "keyed"),),
        "teardown_rules": (ref.TeardownRule("declared"),),
        "reissue_rules": (ref.ReissueRule("keyed"),),
        "evidence_root_local": True,
        "auto_approve_rules": (ref.AutoApproveRule("A", ("x",)),),
        "approvals_bounded": True,
        "never_standing_rules": (ref.NeverStandingRule("x"),),
        "wasm_confined": True,
        "wasm_fuel": 0,
        "wasm_memory_bytes": 0,
        "wasm_wall_seconds": 0.0,
        "pair_rules": (ref.PairRule("*", "a", "b"),),
        "composition_pair_rules": (ref.CompositionPairRule("a", "b"),),
        "only_rules": (ref.OnlyRule("A", ("x",)),),
    }
    assert set(alone) == {f.name for f in dataclasses.fields(ref.Policy)} - {"source"}
    for name, value in alone.items():
        one = dataclasses.replace(blank, **{name: value})
        assert one.is_empty() is False, name
        assert sh["policy_is_empty"](_policy(one)) is False, name
    assert sh["policy_is_empty"](dict(_policy(blank), source="p.policy")) is True
    assert dataclasses.replace(blank, source="p.policy").is_empty() is True


# ------------------------------------------------------------- the verdict

def test_capability_verdict_matches_reference(sh, policies):
    answers = {"allow": 0, "deny": 0}
    causes = {"deny rule": 0, "owner set": 0, "allow list": 0, "unbounded": 0}
    for p in policies:
        port = _policy(p)
        for name in _NAMES:
            for realms in _REALM_SETS:
                held = frozenset(realms)
                allow = ref._allow_for(p, name, held)
                denies = ref._deny_for(p, name, held)
                got_allow = sh["allow_for"](port, name, list(realms))
                assert got_allow == (None if allow is None else list(allow))
                assert sh["deny_for"](port, name, list(realms)) == [_rule(r) for r in denies]
                for token in _TOKENS:
                    want = ref.capability_verdict(p, name, held, token)
                    got = sh["capability_verdict"](port, name, list(realms), token)
                    assert got == want, (p, name, realms, token)
                    answers[want] += 1
                    if want == "deny":
                        if any(ref._deny_matches(token, r.patterns) for r in denies):
                            causes["deny rule"] += 1
                        elif any(not r.selects(name) and ref._deny_matches(token, r.patterns)
                                 for r in p.only_rules):
                            causes["owner set"] += 1
                        else:
                            causes["allow list"] += 1
                        causes["unbounded"] += token == ref.UNBOUNDED
    # a refusal is drawn through each of its causes, and so is an admission
    assert answers["allow"] >= 10000 and answers["deny"] >= 10000, answers
    assert all(count >= 500 for count in causes.values()), causes


def test_token_predicates_match_reference(sh):
    pools = [(), ("*",), ("llm", "kv*"), ("mail.*", "*"), ("[", "db.?ead"),
             ("fs.[a-w]*", "net.[!s]*"), ("?",), ("", "*.send")]
    for patterns in pools:
        for token in _TOKENS:
            assert sh["matches_any"](token, list(patterns)) is ref._matches_any(token, patterns)
            assert sh["allowed"](token, list(patterns)) is ref._allowed(token, patterns)
            assert sh["deny_matches"](token, list(patterns)) is ref._deny_matches(token, patterns)
    # the unnameable reach is inside an allow-list only by a literal `*`
    assert sh["allowed"]("*", ["?", "[*]", "**", "l*"]) is False
    assert ref._allowed("*", ("?", "[*]", "**", "l*")) is False
    assert sh["allowed"]("*", ["llm", "*"]) is True


# ---------------------------------------------------------- the audit graph

def _ref_answer(fn, *args):
    """The reference's answer: ("ok", value) when it answers strings only,
    ("refuse", None) when it faults or reads something that is not a string."""
    try:
        value = fn(*args)
    except (AttributeError, TypeError, KeyError, ValueError):
        return ("refuse", None)
    return ("ok", value)


def _port_answer(result):
    if isinstance(result, _Ok):
        return ("ok", result.value)
    assert isinstance(result, _Err) and isinstance(result.value, str) and result.value
    return ("refuse", None)


def _reach_answer(audit, name):
    kind, value = _ref_answer(ref.component_reach, audit, name)
    if kind == "ok" and all(isinstance(r.token, str) and isinstance(r.via, str) for r in value):
        return ("ok", [_reach(r) for r in value])
    return ("refuse", None)


def _realms_answer(manifest, name):
    kind, value = _ref_answer(ref.component_realms, manifest, name)
    if kind == "ok" and all(isinstance(r, str) for r in value):
        return ("ok", sorted(value))
    return ("refuse", None)


def test_reach_graph_matches_reference_on_compiled_audits(sh, audits):
    reaches = realms_seen = 0
    for audit in audits:
        names = list((audit.get("boundary") or {}).keys())
        assert _port_answer(sh["components"](audit)) == ("ok", names)
        manifest = audit.get("manifest") or {}
        for name in names + ["Absent", ""]:
            want = _reach_answer(audit, name)
            assert want[0] == "ok"
            assert _port_answer(sh["component_reach"](audit, name)) == want, name
            reaches += len(want[1])
            want = _realms_answer(manifest, name)
            assert want[0] == "ok"
            assert _port_answer(sh["component_realms"](manifest, name)) == want, name
            realms_seen += len(want[1])
        for entry in manifest.get("components") or []:
            assert _port_answer(sh["entry_realms"](entry)) == ("ok", sorted(ref._entry_realms(entry)))
    assert reaches >= 8 and realms_seen >= 2, (reaches, realms_seen)


def _stats(**fields) -> dict:
    return {"boundary": {"C": fields}}


# Hand-built audit documents: (label, audit). The label marks the documents on
# which the port answers `Err` where the reference answers: it walks a string
# as its characters and a record as its keys, and a list of strings is the
# only capability list the port reads.
_AUDITS = (
    ("empty", {}),
    ("no boundary", {"boundary": None}),
    ("empty boundary", {"boundary": {}}),
    ("falsy boundary", {"boundary": 0}),
    ("absent entry", {"boundary": {"D": {}}}),
    ("null entry", {"boundary": {"C": None}}),
    ("falsy entry", {"boundary": {"C": ""}}),
    ("empty stats", _stats()),
    ("null fields", _stats(capabilities=None, externs=None)),
    ("empty fields", _stats(capabilities={}, externs=[])),
    ("emissions", _stats(capabilities={"llm.ask": ["llm"], "kv.put": ["kv", "llm"], "raw.go": ["*"]})),
    ("repeated token", _stats(capabilities={"a": ["db", "db"], "b": ["db"]},
                              externs=[{"name": "db"}, {"name": "pg", "capabilities": ["db"]}])),
    ("empty emission", _stats(capabilities={"a": []})),
    ("externs", _stats(externs=[{"name": "send"}, {"name": "pg_write", "capabilities": ["db", "db.w"]},
                                {"name": "bare", "capabilities": []},
                                {"name": "nullcaps", "capabilities": None}])),
    ("both", _stats(capabilities={"a": ["x", "send"]}, externs=[{"name": "send"}, {"name": "x"}])),
    ("unicode", _stats(capabilities={"é": ["é.ü", ""]}, externs=[{"name": ""}])),
    ("boundary is a list", {"boundary": ["C"]}),
    ("boundary is a string", {"boundary": "C"}),
    ("entry is a list", {"boundary": {"C": ["x"]}}),
    ("entry is a string", {"boundary": {"C": "x"}}),
    ("entry is a number", {"boundary": {"C": 5}}),
    ("capabilities is a list", _stats(capabilities=["db"])),
    ("capabilities is a string", _stats(capabilities="db")),
    ("null emission", _stats(capabilities={"a": None})),
    ("numeric emission", _stats(capabilities={"a": 3})),
    ("numeric token", _stats(capabilities={"a": ["db", 5]})),
    ("null token", _stats(capabilities={"a": [None]})),
    ("nested token", _stats(capabilities={"a": [["db"]]})),
    ("externs is a number", _stats(externs=7)),
    ("externs is a record", _stats(externs={"name": "send"})),
    ("extern is a string", _stats(externs=["send"])),
    ("extern is a number", _stats(externs=[5])),
    ("extern has no name", _stats(externs=[{}])),
    ("extern name is null", _stats(externs=[{"name": None}])),
    ("extern name is a number", _stats(externs=[{"name": 5}])),
    ("scoped extern has no name", _stats(externs=[{"capabilities": ["db"]}])),
    ("extern token is a number", _stats(externs=[{"name": "e", "capabilities": [5]}])),
    ("extern capabilities is a number", _stats(externs=[{"name": "e", "capabilities": 5}])),
    ("stricter: emission is a string", _stats(capabilities={"a": "db"})),
    ("stricter: emission is a record", _stats(capabilities={"a": {"db": 1}})),
    ("stricter: extern capabilities is a string", _stats(externs=[{"name": "e", "capabilities": "db"}])),
    ("stricter: extern capabilities is a record", _stats(externs=[{"name": "e", "capabilities": {"db": 1}}])),
    ("externs is a string", _stats(externs="e")),
)


def test_reach_graph_matches_reference_on_built_audits(sh):
    refused = 0
    for label, audit in _AUDITS:
        want = _reach_answer(audit, "C")
        got = _port_answer(sh["component_reach"](audit, "C"))
        if label.startswith("stricter: "):
            assert (got, want[0]) == (("refuse", None), "ok"), label
        else:
            assert got == want, label
        refused += got[0] == "refuse"
        names = _ref_answer(lambda a: list((a.get("boundary") or {}).keys()), audit)
        assert _port_answer(sh["components"](audit)) == names, label
    assert refused >= 20, refused
    for audit in (None, [], "x", 5):
        assert _port_answer(sh["component_reach"](audit, "C")) == ("refuse", None)
        assert _reach_answer(audit, "C") == ("refuse", None)
        assert _port_answer(sh["components"](audit)) == ("refuse", None)


def _manifest(*entries) -> dict:
    return {"components": list(entries)}


# Every place a reader takes a default for an absent value (`x or {}`), as a
# document builder: (reader, name, builder).
_OR_AUDIT = (
    ("boundary", lambda v: {"boundary": v}),
    ("entry", lambda v: {"boundary": {"C": v}}),
    ("capabilities", lambda v: _stats(capabilities=v)),
    ("externs", lambda v: _stats(externs=v)),
    ("extern capabilities", lambda v: _stats(externs=[{"name": "e", "capabilities": v}])),
)
_OR_MANIFEST = (
    ("components", lambda v: {"components": v}),
    ("isolate", lambda v: _manifest({"name": "C", "isolate": v})),
    ("routes", lambda v: _manifest({"name": "C", "routes": v})),
    ("route realms", lambda v: _manifest({"name": "C", "routes": {"ops": {"realms": v}}})),
)


def test_only_an_absent_value_takes_the_default(sh):
    """At each `x or default` of the readers: a false value is absent on both
    sides, a true value of the wrong kind is refused on both sides, and
    unknown host values are refused."""
    def answers(value):
        out = []
        for place, build in _OR_AUDIT:
            doc = build(value)
            out.append((place, _reach_answer(doc, "C"),
                        _port_answer(sh["component_reach"](doc, "C"))))
        for place, build in _OR_MANIFEST:
            doc = build(value)
            out.append((place, _realms_answer(doc, "C"),
                        _port_answer(sh["component_realms"](doc, "C"))))
        return out

    for value in (None, False, 0, 0.0, "", [], {}):
        for place, want, got in answers(value):
            assert want[0] == "ok" and got == want, (place, value)
    for value in (True, 1, 1.5, float("nan"), float("inf")):
        for place, want, got in answers(value):
            assert want == ("refuse", None) and got == want, (place, value)
    read = 0
    for value in (frozenset({"db"}), frozenset(), {"db"}, set(), b"db", b"", object()):
        for place, want, got in answers(value):
            assert got == ("refuse", None), (place, value)
            read += want[0] == "ok" and bool(want[1])
    # the reference does read some of them: a set of names where a list belongs
    assert read >= 4, read


_MANIFESTS = (
    ("empty", {}),
    ("no components", {"components": None}),
    ("absent", _manifest({"name": "D", "isolate": {"k": "r"}})),
    ("unplaced", _manifest({"name": "C"})),
    ("null placement", _manifest({"name": "C", "isolate": None, "routes": None})),
    ("isolated", _manifest({"name": "C", "isolate": {"bus": "tenantA", "db": "billing", "q": "tenantA"}})),
    ("routed", _manifest({"name": "C", "routes": {"ops": {"realms": ["w2", "w1"]}, "q": {"realms": ["w1"]}}})),
    ("both", _manifest({"name": "C", "isolate": {"bus": "b"}, "routes": {"ops": {"realms": ["a", "b"]}}})),
    ("empty route", _manifest({"name": "C", "routes": {"ops": {}, "q": {"realms": None}, "r": {"realms": []}}})),
    ("first entry wins", _manifest({"name": "C", "isolate": {"k": "one"}}, {"name": "C", "isolate": {"k": "two"}})),
    ("later entry is malformed", _manifest({"name": "C", "isolate": {"k": "one"}}, 5)),
    ("nameless entries", _manifest({}, {"name": None}, {"name": 5}, {"name": "C", "isolate": {"k": "r"}})),
    ("manifest components is a number", {"components": 5}),
    ("manifest components is a record", {"components": {"name": "C"}}),
    ("earlier entry is malformed", _manifest(5, {"name": "C"})),
    ("earlier entry is a string", _manifest("C", {"name": "C"})),
    ("isolate is a list", _manifest({"name": "C", "isolate": ["r"]})),
    ("isolate is a string", _manifest({"name": "C", "isolate": "r"})),
    ("realm is a number", _manifest({"name": "C", "isolate": {"k": 5}})),
    ("realm is null", _manifest({"name": "C", "isolate": {"k": None}})),
    ("realm is a list", _manifest({"name": "C", "isolate": {"k": ["r"]}})),
    ("routes is a list", _manifest({"name": "C", "routes": [{"realms": ["r"]}]})),
    ("route is a list", _manifest({"name": "C", "routes": {"ops": ["r"]}})),
    ("route is null", _manifest({"name": "C", "routes": {"ops": None}})),
    ("route realms is a number", _manifest({"name": "C", "routes": {"ops": {"realms": 5}}})),
    ("route realm is a number", _manifest({"name": "C", "routes": {"ops": {"realms": ["r", 5]}}})),
    ("stricter: route realms is a string", _manifest({"name": "C", "routes": {"ops": {"realms": "ab"}}})),
    ("stricter: route realms is a record", _manifest({"name": "C", "routes": {"ops": {"realms": {"a": 1}}}})),
)


def test_component_realms_match_reference_on_built_manifests(sh):
    refused = 0
    for label, manifest in _MANIFESTS:
        want = _realms_answer(manifest, "C")
        got = _port_answer(sh["component_realms"](manifest, "C"))
        if label.startswith("stricter: "):
            assert (got, want[0]) == (("refuse", None), "ok"), label
        else:
            assert got == want, label
        refused += got[0] == "refuse"
    assert refused >= 14, refused
    # an entry with no name, or a name that is not a string, is nobody's entry
    nameless = _manifest({"name": None, "isolate": {"k": "r"}}, {"isolate": {"k": "s"}},
                         {"name": 0, "isolate": {"k": "t"}})
    for name in ("", "None", "0"):
        assert _realms_answer(nameless, name) == ("ok", [])
        assert _port_answer(sh["component_realms"](nameless, name)) == ("ok", [])
    for manifest in (None, [], "x", 5):
        assert _port_answer(sh["component_realms"](manifest, "C")) == ("refuse", None)
        assert _realms_answer(manifest, "C") == ("refuse", None)
        assert _port_answer(sh["entry_realms"](manifest)) == ("refuse", None)


# --------------------------------------------------------------- pair rules

def test_pair_reach_matches_reference(sh, audits):
    rng = random.Random(2686)
    tokens = ("llm", "kv", "sendEmail", "db", "db.read", "mail.send", "net.send", "*")
    held = [[ref.Reach(t, "via-" + t, rng.choice(("emission", "host")))
             for t in rng.sample(tokens, rng.randint(0, 5))] for _ in range(60)]
    held += [ref.component_reach(a, n) for a in audits for n in (a.get("boundary") or {})]
    globs = ("*", "llm", "db*", "mail.*", "*.send", "kv", "sendEmail", "[dk]*", "?", "none")
    fired = quiet = 0
    for first in globs:
        for second in globs:
            rule = ref.PairRule("*", first, second)
            for reach in held:
                want = ref._pair_reach(rule, reach)
                got = sh["pair_reach"](_pair(rule), [_reach(r) for r in reach])
                assert got == (None if want is None
                               else {"a": _reach(want[0]), "b": _reach(want[1])}), (rule, reach)
                fired += want is not None
                quiet += want is None
            crule = ref.CompositionPairRule(first, second)
            for start in range(0, len(held) - 3, 7):
                reaches = {f"C{i}": held[start + i] for i in range(3)}
                want = ref._composition_pair_reach(crule, reaches)
                got = sh["composition_pair_reach"](
                    {"first": first, "second": second},
                    [{"name": n, "reach": [_reach(r) for r in rs]} for n, rs in reaches.items()])
                assert got == (None if want is None else {
                    "a_name": want[0][0], "a": _reach(want[0][1]),
                    "b_name": want[1][0], "b": _reach(want[1][1])}), (crule, reaches)
                fired += want is not None
                quiet += want is None
    # one token matching both patterns is one capability, not the pair
    alone = [ref.Reach("db", "pg", "host")]
    assert ref._pair_reach(ref.PairRule("*", "d*", "*b"), alone) is None
    assert sh["pair_reach"]({"selector": "*", "first": "d*", "second": "*b"},
                            [_reach(r) for r in alone]) is None
    assert fired >= 1000 and quiet >= 1000, (fired, quiet)
