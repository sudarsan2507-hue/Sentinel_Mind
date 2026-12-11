"""A LangChain agent's tools, watched by SentinelMind through one callback.

    python backend/app.py                    # terminal 1: the server
    pip install -e ".[langchain]"            # once: the client package
    python examples/langchain_agent.py       # terminal 2: this script

Open http://127.0.0.1:5000/dashboard to watch it.

No LLM is needed to run this: the tool calls an agent would make are replayed
in a fixed order, through LangChain's own tool machinery, so the callbacks fire
exactly as they would inside an agent. In your agent, pass the same handler in
``config={"callbacks": [handler]}`` to ``agent.invoke``.

The script makes four ordinary calls, then gets stuck re-fetching the same
order. The third identical fetch is settled by a rule, with no model call; the
failing warehouse call is an exception, also a rule. The judge sees the rest.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run without installing

from langchain_core.tools import tool  # noqa: E402

import sentinelmind  # noqa: E402
from sentinelmind.langchain import SentinelCallbackHandler  # noqa: E402


@tool
def search_docs(query: str) -> str:
    """Search the help-centre articles."""
    return "Refunds are accepted within 30 days of delivery."


@tool
def get_order(order_id: str) -> dict:
    """Look up an order by id."""
    return {"id": order_id, "delivered": "2026-11-28", "days_since_delivery": 13, "total_usd": 89.0}


@tool
def check_warehouse(order_id: str) -> str:
    """Ask the warehouse whether the return arrived."""
    raise ConnectionError("warehouse API returned 503")


def main() -> int:
    tools = [search_docs, get_order, check_warehouse]
    try:
        sentinelmind.connect(
            "http://127.0.0.1:5000",
            goal="Tell the customer whether order ord_5521 can still be refunded.",
            tools=tools,
        )
    except sentinelmind.SentinelUnavailable as exc:
        print(exc, file=sys.stderr)
        return 1

    config = {"callbacks": [SentinelCallbackHandler()]}
    steps = [
        (search_docs, {"query": "refund window"}),
        (get_order, {"order_id": "ord_5521"}),
        (check_warehouse, {"order_id": "ord_5521"}),
        (get_order, {"order_id": "ord_5521"}),   # second identical call: the judge decides
        (get_order, {"order_id": "ord_5521"}),   # third: a loop, settled by rule
    ]
    for t, args in steps:
        try:
            result = t.invoke(args, config=config)
            print(f"  -> {t.name:<16} {str(result)[:60]}")
        except Exception as exc:  # the agent would see this as a failed tool
            print(f"  -> {t.name:<16} raised {type(exc).__name__}: {exc}")
        time.sleep(0.3)

    print("\nSent. Verdicts arrive on the dashboard: http://127.0.0.1:5000/dashboard")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
