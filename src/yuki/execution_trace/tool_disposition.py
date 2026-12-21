"""Tool-pair diagnostics, independent of presentation, billing and dispatch."""

from __future__ import annotations

import logging
from typing import Any

from yuki.execution_trace.recorder import record_trace

logger = logging.getLogger(__name__)


def observed_execution(fact: dict[str, Any], *, reused: bool) -> bool | None:
    """The current pairing never re-executes the operation in a read-back receipt."""
    if reused:
        return False
    executed = fact.get("executed")
    return executed if isinstance(executed, bool) else None


async def record_tool_disposition(
    call_id: str,
    tool: str,
    fact: dict[str, Any],
    *,
    reused: bool,
    business_span: bool = False,
) -> None:
    ok, error = fact.get("ok"), fact.get("error_code")
    executed = observed_execution(fact, reused=reused)
    logger.info(
        "agent_tool_complete tool=%s ok=%s error=%s reused=%s executed=%s",
        tool,
        ok,
        error,
        reused,
        executed,
    )
    if not business_span:
        # Controls, early refusals and original receipt reads bypass tool spans.
        await record_trace(
            "tool_disposition",
            {
                "call_id": call_id,
                "tool": tool,
                "ok": ok,
                "error_code": error,
                "executed": executed,
                "reused": reused,
            },
        )
