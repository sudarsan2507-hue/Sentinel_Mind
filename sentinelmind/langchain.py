"""LangChain / LangGraph integration: watch an agent with one callback handler.

    import sentinelmind
    from sentinelmind.langchain import SentinelCallbackHandler

    sentinelmind.connect("http://127.0.0.1:5000",
                         goal="Answer the customer's refund question",
                         tools=tools)              # LangChain tools, by .name
    handler = SentinelCallbackHandler()

    agent.invoke({"messages": [...]}, config={"callbacks": [handler]})

Every tool call the agent makes becomes a SentinelMind step with the same shape
``@monitor`` produces, so the judge, the rules and the dashboard see no
difference.

**Invented tools.** When the model asks for a tool that does not exist,
LangGraph's ``ToolNode`` answers with an error message without running anything,
so no tool callback fires. The only place that call is visible is the model's
own output -- turn on ``include_model_calls`` and the step where the model
picked the invented tool is reported, with the name in it.

**Watching, not guarding.** A callback sees a tool call as it starts but cannot
turn it into a tool result for the agent, so guard mode (blocking a call before
it runs) needs the tool's function itself wrapped. Put ``@monitor`` under
LangChain's ``@tool``:

    @tool
    @monitor(tool_name="refund_order", risky=True)
    def refund_order(order_id: str) -> str:
        "Refund an order."

and connect with ``guard=True``. Don't also pass this handler for those tools,
or each call is reported twice -- or pass ``skip_tools=["refund_order"]``.

Model calls are off by default: an agent thinks every step, and judging each
thought roughly doubles the judge's token use. Turn them on with
``include_model_calls=True``.

Requires ``langchain-core`` (``pip install sentinelmind[langchain]``).
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

try:
    from langchain_core.callbacks import BaseCallbackHandler
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError(
        "sentinelmind.langchain needs langchain-core: pip install 'sentinelmind[langchain]'"
    ) from exc

from .decorator import _describe, emit


def _content(value: Any) -> Any:
    """A ToolMessage or AIMessage carries its text in ``.content``."""
    return getattr(value, "content", value)


class SentinelCallbackHandler(BaseCallbackHandler):
    """Reports each LangChain tool call (and optionally model call) as a step.

    Args:
        include_model_calls: Also report each LLM / chat-model call as a
            ``model_call`` step.
        model_tool_name: Tool name model calls are reported under. Register it
            with ``connect(tools=[...])`` if you turn model calls on.
        skip_tools: Tool names not to report -- those already wrapped with
            ``@monitor``, which report themselves.
    """

    # Monitoring must never break the agent. LangChain re-raises handler errors
    # only when this is True.
    raise_error = False

    def __init__(
        self,
        include_model_calls: bool = False,
        model_tool_name: str = "agent_llm_call",
        skip_tools: Iterable[str] = (),
    ) -> None:
        super().__init__()
        self.include_model_calls = include_model_calls
        self.model_tool_name = model_tool_name
        self.skip_tools = set(skip_tools)
        self._open: dict[uuid.UUID, tuple[dict, float]] = {}

    # -- building and finishing events -------------------------------------

    def _start(self, run_id: uuid.UUID, tool: str, step_type: str, the_input: dict) -> None:
        event = {
            "id": f"evt_{uuid.uuid4().hex[:12]}",
            "tool": tool,
            "step_type": step_type,
            "input": the_input,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "output": None,
            "error": None,
            "duration_ms": 0.0,
        }
        self._open[run_id] = (event, time.perf_counter())

    def _finish(self, run_id: uuid.UUID, output: Any = None, error: BaseException | None = None) -> None:
        opened = self._open.pop(run_id, None)
        if opened is None:
            return  # a start we skipped, or never saw
        event, started = opened
        event["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
        if error is not None:
            event["error"] = f"{type(error).__name__}: {error}"
        else:
            event["output"] = _describe(_content(output))
        emit(event)

    # -- tools --------------------------------------------------------------

    def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        *,
        run_id: uuid.UUID,
        inputs: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        name = (serialized or {}).get("name") or kwargs.get("name") or "unknown_tool"
        if name in self.skip_tools:
            return
        the_input = (
            {"args": [], "kwargs": _describe(inputs)}
            if inputs
            else {"args": [_describe(input_str)], "kwargs": {}}
        )
        self._start(run_id, name, "tool_call", the_input)

    def on_tool_end(self, output: Any, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        self._finish(run_id, output=output)

    def on_tool_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        self._finish(run_id, error=error)

    # -- model calls (opt-in) ----------------------------------------------

    def _model_start(self, run_id: uuid.UUID, prompt: Any) -> None:
        if self.include_model_calls:
            self._start(run_id, self.model_tool_name, "model_call",
                        {"args": [_describe(prompt)], "kwargs": {}})

    def on_llm_start(self, serialized: dict[str, Any], prompts: list[str], *,
                     run_id: uuid.UUID, **kwargs: Any) -> None:
        self._model_start(run_id, prompts[-1] if prompts else "")

    def on_chat_model_start(self, serialized: dict[str, Any], messages: list[list[Any]], *,
                            run_id: uuid.UUID, **kwargs: Any) -> None:
        last = messages[-1][-1] if messages and messages[-1] else ""
        self._model_start(run_id, _content(last))

    def on_llm_end(self, response: Any, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        text: Any = ""
        try:
            gen = response.generations[0][0]
            message = getattr(gen, "message", None)
            text = _content(message) if message is not None else gen.text
            calls = getattr(message, "tool_calls", None)
            if calls and not text:
                # The model chose tools and said nothing: report what it chose.
                text = {"tool_calls": [{"name": c.get("name"), "args": c.get("args")} for c in calls]}
        except (AttributeError, IndexError, TypeError):
            pass
        self._finish(run_id, output=text)

    def on_llm_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        self._finish(run_id, error=error)
