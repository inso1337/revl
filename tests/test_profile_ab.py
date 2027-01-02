"""The per-answer A/B of the MCP answer profiles (tools/profile_ab.py).

The agent profile must spend no more received tokens than the full one in
total, must never lose a fact the next loop step acts on, and the committed
table must reproduce from a fresh replay.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _root in (ROOT / "tools", ROOT / "bench"):
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

import profile_ab  # noqa: E402
import shape_ab  # noqa: E402


@pytest.fixture(scope="module")
def answers():
    return profile_ab.measure(shape_ab.corpus())


def test_both_profiles_answer_both_verb_families(answers):
    for verb in profile_ab.VERBS:
        assert profile_ab.pairs(answers, verb), verb


def test_the_agent_profile_loses_no_next_step_fact(answers):
    assert profile_ab.mismatches(answers) == []


def test_the_agent_profile_costs_less_in_total(answers):
    every = [p for verb in profile_ab.VERBS
             for p in profile_ab.pairs(answers, verb)]
    full = sum(f.tokens for f, _ in every)
    agent = sum(a.tokens for _, a in every)
    assert agent < full, (full, agent)


def test_a_lost_fact_is_caught():
    full = profile_ab.Answer("b", "revl_check", "full", 10,
                             (False, "failed", "T1", 3, None, (), False, 0))
    agent = profile_ab.Answer("b", "revl_check", "agent", 5,
                              (False, "failed", "T1", None, None, (), False, 0))
    assert profile_ab.mismatches([full, agent]) == [(full, agent)]


def test_the_committed_table_reproduces(answers, capsys):
    assert profile_ab.compare(answers, profile_ab.DEFAULT_DOC) == 0


def test_compare_is_red_on_a_wrong_row(answers, tmp_path, capsys):
    wrong = tmp_path / "profile-ab.md"
    wrong.write_text(profile_ab.render(answers).replace("| 136 |", "| 137 |"),
                     encoding="utf-8")
    assert profile_ab.compare(answers, wrong) == 1
