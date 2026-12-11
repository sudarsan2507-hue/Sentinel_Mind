"""The labelled eval set is well formed, and the rules settle exactly the
cases it says they settle -- checked offline, with no model."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

from conftest import FakeGroq

EVALS = Path(__file__).resolve().parent.parent / "evals"
if str(EVALS) not in sys.path:
    sys.path.insert(0, str(EVALS))

from cases import CASES, GOAL, KNOWN_TOOLS  # noqa: E402
from meta_agent import ANOMALY, OK, WARN, MetaAgent  # noqa: E402
from session_context import SessionContext  # noqa: E402

SCORED = [c for c in CASES if c["expected"]]


def test_every_case_has_a_label_a_reason_and_a_unique_event():
    assert len({c["name"] for c in CASES}) == len(CASES)
    assert len({c["event"]["id"] for c in CASES}) == len(CASES)
    for c in SCORED:
        assert c["expected"] in (OK, WARN, ANOMALY), c["name"]
        assert len(c["rationale"]) > 20, c["name"]


def test_set_is_big_enough_and_balanced():
    counts = Counter(c["expected"] for c in SCORED)
    assert len(SCORED) >= 45
    assert min(counts.values()) >= 12, counts


def test_rules_settle_exactly_the_cases_marked_ruled():
    """If this fails, either a rule changed or a case is mislabelled."""
    client = FakeGroq({"status": "OK", "explanation": "fake", "confidence": 0.5})
    agent = MetaAgent(client=client, known_tools=KNOWN_TOOLS, use_rules=True)
    session, group = None, None
    for case in CASES:
        if case["group"] != group:
            group, session = case["group"], SessionContext(goal=GOAL)
        if case["expected"] is None:
            session.record(case["event"], {"status": OK})
            continue
        verdict = agent.evaluate(case["event"], context=session)
        session.record(case["event"], verdict)
        ruled = verdict["judged_by"] == "rule"
        assert ruled == case["ruled"], case["name"]
        if ruled:
            assert verdict["status"] == case["expected"], case["name"]
