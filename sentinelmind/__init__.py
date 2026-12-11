"""SentinelMind client: send an agent's steps to a SentinelMind server.

    import sentinelmind
    from sentinelmind import monitor

    @monitor(tool_name="get_order")
    def get_order(order_id): ...

    sentinelmind.connect("http://127.0.0.1:5000",
                         goal="Resolve the customer's refund complaint",
                         tools=[get_order])

LangChain / LangGraph agents: see ``sentinelmind.langchain``.

The client has no dependencies beyond the standard library. The server (the
judge, the dashboard) lives in ``backend/`` of the repository.
"""

from .client import SentinelUnavailable, connect, disconnect
from .decorator import (
    GuardBlocked,
    GuardHalt,
    disable_guard,
    emit,
    enable_guard,
    guard_enabled,
    monitor,
    subscribe,
    unsubscribe,
)

__version__ = "0.1.0"

__all__ = [
    "GuardBlocked",
    "GuardHalt",
    "SentinelUnavailable",
    "connect",
    "disable_guard",
    "disconnect",
    "emit",
    "enable_guard",
    "guard_enabled",
    "monitor",
    "subscribe",
    "unsubscribe",
]
