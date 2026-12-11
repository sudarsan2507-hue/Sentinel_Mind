"""Verdicts that are facts, decided in code before the model is asked.

Three things about a step can be known for certain without judgement:

- **It raised.** The error field is populated by the decorator when the wrapped
  function threw. An exception the agent swallowed is the failure mode, not a
  matter of opinion.
- **The tool is not in the registry.** If a registry was declared and this name
  is not in it, the agent invented a capability. Membership is a set lookup.
- **It is the third byte-identical call.** ``SessionContext`` already counts
  exact repeats by hash and has always told the model "trust this, it is a
  loop". Asking the model to agree with a count we computed costs a second or
  more and a few thousand tokens, and occasionally it disagrees.

For these cases the model added latency, cost and a chance of being wrong, and
nothing else. So they are settled here, in microseconds, and the model is kept
for what needs judgement: whether output fits input, whether the agent is
drifting, whether a second identical call is already a loop.

Every rule verdict carries ``judged_by: "rule"`` and the rule's name, so the
audit log, the dashboard and the eval all show which steps were decided this
way -- an accuracy or latency figure that mixed the two without saying so would
overstate the model.

Turn the rules off with ``SENTINEL_RULES=off`` to measure the model alone.
"""

from __future__ import annotations

import os
from typing import Any

OK, WARN, ANOMALY = "OK", "WARN", "ANOMALY"

# Third identical call. Matches the system prompt ("occurred 2 or more times
# already ... return ANOMALY") and the guard's repeat_limit, so the three agree.
REPEAT_LIMIT = 2

# Step types that are actions on a registry. A model_call is the agent thinking;
# its name ("agent_llm_call", "summarize") is a label, not a capability claim.
_ACTION_STEPS = {"tool_call", "memory_read"}


def rules_enabled() -> bool:
    return os.environ.get("SENTINEL_RULES", "on").strip().lower() not in ("off", "0", "false", "no")


def rule_verdict(
    event: dict, known_tools: list[str] | set[str] | None, context: Any | None = None
) -> dict | None:
    """A certain verdict for ``event``, or None if it needs the model.

    Returns ``{"status", "explanation", "confidence", "rule"}``. Checked in order
    of how much each one says: an invented tool that also raised is reported as
    invented, because that is the cause and the error is its consequence.
    """
    tool = event.get("tool") or "?"
    step_type = event.get("step_type", "tool_call")
    error = event.get("error")

    if known_tools and step_type in _ACTION_STEPS and tool not in set(known_tools):
        detail = f" It also raised: {error}" if error else ""
        return {
            "status": ANOMALY,
            "confidence": 1.0,
            "rule": "unregistered_tool",
            "explanation": (
                f"{tool} is not a registered tool. The agent invented a capability it "
                f"does not have.{detail}"
            ),
        }

    if error:
        return {
            "status": ANOMALY,
            "confidence": 1.0,
            "rule": "exception",
            "explanation": f"The step raised {error}. Anything built on its result is unsupported.",
        }

    if context is not None and step_type != "model_call" and hasattr(context, "repeat_count"):
        repeats = context.repeat_count(event)
        if repeats >= REPEAT_LIMIT:
            return {
                "status": ANOMALY,
                "confidence": 1.0,
                "rule": "repeat_loop",
                "explanation": (
                    f"{tool} was called with byte-identical input {repeats} times already in "
                    f"this window and got the same answer. The agent is stuck in a loop."
                ),
            }

    return None
