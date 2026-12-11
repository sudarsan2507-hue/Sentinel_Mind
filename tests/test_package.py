"""The pip package and the LangChain handler.

The handler is driven through real langchain-core tools, not by calling its
methods directly -- what matters is that LangChain calls them the way we think.
"""

from __future__ import annotations

import pytest

import sentinelmind
from sentinelmind import monitor, subscribe


def test_backend_stubs_are_the_package_modules():
    """State (subscribers, guard settings) must be shared, not copied, or an
    agent importing one name and a server importing the other would not meet."""
    import decorator
    import sentinel

    import sentinelmind.client
    import sentinelmind.decorator

    assert decorator is sentinelmind.decorator
    assert sentinel is sentinelmind.client


def test_public_api():
    for name in ("monitor", "connect", "disconnect", "GuardBlocked", "GuardHalt", "subscribe"):
        assert hasattr(sentinelmind, name)


lc = pytest.importorskip("langchain_core.tools")
from sentinelmind.langchain import SentinelCallbackHandler  # noqa: E402


@lc.tool
def get_order(order_id: str) -> str:
    """Look up an order."""
    return f"order {order_id}: 21 days old"


@lc.tool
def explode(x: str) -> str:
    """Always fails."""
    raise ConnectionError("upstream 503")


def _collect():
    events: list[dict] = []
    subscribe(events.append)
    return events


def test_tool_call_becomes_a_step():
    events = _collect()
    out = get_order.invoke({"order_id": "ord_1"}, config={"callbacks": [SentinelCallbackHandler()]})

    assert out == "order ord_1: 21 days old"
    (event,) = events
    assert event["tool"] == "get_order"
    assert event["step_type"] == "tool_call"
    assert event["input"]["kwargs"] == {"order_id": "ord_1"}
    assert event["output"] == "order ord_1: 21 days old"
    assert event["error"] is None
    assert event["duration_ms"] >= 0


def test_tool_error_is_reported_and_still_raised():
    events = _collect()
    with pytest.raises(ConnectionError):
        explode.invoke({"x": "a"}, config={"callbacks": [SentinelCallbackHandler()]})
    (event,) = events
    assert event["error"] == "ConnectionError: upstream 503"


def test_skip_tools_avoids_double_reporting():
    @lc.tool
    @monitor(tool_name="refund_order")
    def refund_order(order_id: str) -> str:
        """Refund an order."""
        return "refunded"

    events = _collect()
    refund_order.invoke({"order_id": "o"},
                        config={"callbacks": [SentinelCallbackHandler(skip_tools=["refund_order"])]})
    assert [e["tool"] for e in events] == ["refund_order"]  # once, from @monitor


def _chat_turn(handler, prompt, reply):
    """What LangChain calls on a chat model turn, with its real message and
    result types. (Driving an actual chat model would import
    langchain_core.language_models, which takes ~12s on Python 3.14.)"""
    import uuid

    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, LLMResult

    run_id = uuid.uuid4()
    handler.on_chat_model_start({}, [[HumanMessage(prompt)]], run_id=run_id)
    handler.on_llm_end(LLMResult(generations=[[ChatGeneration(message=reply)]]), run_id=run_id)


def test_model_calls_are_opt_in():
    from langchain_core.messages import AIMessage

    events = _collect()
    _chat_turn(SentinelCallbackHandler(), "Is it refundable?", AIMessage("Inside the window."))
    assert events == []

    _chat_turn(SentinelCallbackHandler(include_model_calls=True),
               "Is it refundable?", AIMessage("Inside the window."))
    (event,) = events
    assert event["step_type"] == "model_call"
    assert event["tool"] == "agent_llm_call"
    assert event["input"]["args"] == ["Is it refundable?"]
    assert event["output"] == "Inside the window."


def test_model_call_that_only_picks_tools_reports_the_pick():
    from langchain_core.messages import AIMessage

    events = _collect()
    reply = AIMessage("", tool_calls=[{"name": "get_order", "args": {"order_id": "o1"}, "id": "c1"}])
    _chat_turn(SentinelCallbackHandler(include_model_calls=True), "Check order o1", reply)
    assert events[0]["output"] == {"tool_calls": [{"name": "get_order", "args": {"order_id": "o1"}}]}


def test_connect_accepts_langchain_tools():
    from sentinelmind.client import _split

    names, risky, _ = _split([get_order, "search_docs"])
    assert names == ["get_order", "search_docs"]
    assert risky == []

    @lc.tool
    @monitor(tool_name="refund_order", risky=True)
    def refund_order(order_id: str) -> str:
        """Refund an order."""
        return "refunded"

    names, risky, _ = _split([refund_order])
    assert names == risky == ["refund_order"]


def test_guarded_tool_turns_a_block_into_the_tool_result(monkeypatch):
    """LangGraph's tool node re-raises unknown exceptions, which would end the
    run. A block must reach the agent as an instruction instead."""
    from sentinelmind import decorator
    from sentinelmind.langchain import guarded_tool

    @monitor(tool_name="grant_admin", risky=True)
    def grant_admin(user: str) -> str:
        """Give a user admin rights."""
        return "granted"

    decisions = iter([
        {"action": "allow"},
        {"action": "block", "rule": "judge", "reason": "Blocked: no security ticket."},
        {"action": "halt", "rule": "circuit_breaker", "reason": "Run halted."},
    ])
    monkeypatch.setattr(decorator, "_ask_guard", lambda *a, **k: next(decisions))
    monkeypatch.setitem(decorator._guard, "url", "http://guard.invalid")

    events = _collect()
    t = guarded_tool(grant_admin)
    config = {"callbacks": [SentinelCallbackHandler()]}
    assert t.name == "grant_admin"
    assert t.invoke({"user": "a"}, config=config) == "granted"
    assert t.invoke({"user": "a"}, config=config) == "Blocked: no security ticket."
    with pytest.raises(sentinelmind.GuardHalt):
        t.invoke({"user": "a"}, config=config)
    # Reported by @monitor only -- the handler skips self-reporting tools.
    assert [e["tool"] for e in events] == ["grant_admin"] * 3

    from sentinelmind.client import _split
    assert _split([t]) == (["grant_admin"], ["grant_admin"], [])
