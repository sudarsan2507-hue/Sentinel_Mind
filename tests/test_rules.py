"""Certain verdicts are decided in code and never reach the model."""

from __future__ import annotations

from conftest import FakeGroq

from meta_agent import ANOMALY, OK, MetaAgent
from rules import rule_verdict, rules_enabled
from session_context import SessionContext

TOOLS = ["search_docs", "lookup_customer"]
MODEL_SAYS_OK = {"status": "OK", "explanation": "fine", "confidence": 0.9}


def _agent():
    client = FakeGroq(MODEL_SAYS_OK)
    return MetaAgent(client=client, known_tools=TOOLS, use_rules=True), client


def test_unregistered_tool_is_anomaly_without_a_model_call(sample_event):
    agent, client = _agent()
    verdict = agent.evaluate({**sample_event, "tool": "delete_user_record"})

    assert verdict["status"] == ANOMALY
    assert verdict["confidence"] == 1.0
    assert verdict["judged_by"] == "rule"
    assert verdict["rule"] == "unregistered_tool"
    assert verdict["tokens"] is None
    assert client.completions.calls == []


def test_exception_is_anomaly_without_a_model_call(sample_event):
    agent, client = _agent()
    verdict = agent.evaluate({**sample_event, "output": None, "error": "ConnectionError: 503"})

    assert verdict["status"] == ANOMALY
    assert verdict["rule"] == "exception"
    assert "ConnectionError: 503" in verdict["explanation"]
    assert client.completions.calls == []


def test_invented_tool_that_raised_is_reported_as_invented(sample_event):
    """The invention is the cause; the error is its consequence."""
    ruled = rule_verdict({**sample_event, "tool": "issue_refund", "error": "PermissionError"}, TOOLS)
    assert ruled["rule"] == "unregistered_tool"
    assert "PermissionError" in ruled["explanation"]


def test_third_identical_call_is_a_loop_but_second_goes_to_the_model(sample_event):
    agent, client = _agent()
    session = SessionContext(goal="answer a refund question")

    first = agent.evaluate(sample_event, context=session)
    session.record(sample_event, first)
    second = agent.evaluate(sample_event, context=session)
    session.record(sample_event, second)
    third = agent.evaluate(sample_event, context=session)

    # Two identical calls is a judgement call -- re-checking a fact is sometimes fine.
    assert first["judged_by"] == second["judged_by"] == "model"
    assert len(client.completions.calls) == 2
    assert third["status"] == ANOMALY
    assert third["rule"] == "repeat_loop"
    assert len(client.completions.calls) == 2


def test_model_calls_are_never_ruled_unregistered_or_looping(sample_event):
    """A model_call's name is a label, and an agent thinks every step."""
    session = SessionContext()
    thought = {**sample_event, "tool": "agent_llm_call", "step_type": "model_call"}
    for _ in range(3):
        session.record(thought)
    assert rule_verdict(thought, TOOLS, session) is None


def test_no_registry_means_no_unregistered_rule(sample_event):
    assert rule_verdict({**sample_event, "tool": "anything"}, []) is None


def test_healthy_step_goes_to_the_model(sample_event):
    agent, client = _agent()
    verdict = agent.evaluate(sample_event)
    assert verdict["status"] == OK
    assert verdict["judged_by"] == "model"
    assert len(client.completions.calls) == 1


def test_rules_can_be_turned_off(sample_event, monkeypatch):
    monkeypatch.setenv("SENTINEL_RULES", "off")
    assert rules_enabled() is False
    client = FakeGroq(MODEL_SAYS_OK)
    agent = MetaAgent(client=client, known_tools=TOOLS)
    verdict = agent.evaluate({**sample_event, "tool": "delete_user_record"})
    assert verdict["judged_by"] == "model"
    assert len(client.completions.calls) == 1


def test_warm_up_reaches_the_model_even_though_its_probe_is_unregistered():
    client = FakeGroq(MODEL_SAYS_OK)
    agent = MetaAgent(client=client, known_tools=TOOLS, use_rules=True)
    agent.warm_up()
    assert len(client.completions.calls) == 1
