"""#984 R13. A sparse rejection may omit output or follow already-paid output.

Before changing refusal handling: check free and metered failed frames without
output, a completed item with no added frame, an actual delta, a terminal
output with no item frames, and a failure containing its own output. Only an
explicit, unmetered refusal before output can buy the backup request.
"""

import pytest
from tests.integration import test_chatgpt_plan_e2e as plan
from tests.integration.test_runtime_dispatch_cost_e2e import save


@pytest.mark.parametrize("case", ["free", "metered", "item", "terminal", "failed_output", "delta"])
async def test_stream_refusal_without_added(database, monkeypatch, tmp_path, case):
    refusal = {"type": "error", "error": {"code": "rate_limit_exceeded"}}
    item = plan._call("send", {"text": "must not execute"}, "partial")
    failed = {"type": "response.failed", "response": {"error": refusal["error"]}}
    if case == "metered":
        failed["response"]["usage"] = {"input_tokens": 2}
    if case == "failed_output":
        failed["response"]["output"] = [item]
    events = {
        "free": [failed],
        "metered": [failed],
        "failed_output": [failed],
        "item": [{"type": "response.output_item.done", "item": item}, refusal],
        "terminal": [{"type": "response.completed", "response": {"output": [item]}}, refusal],
        "delta": [{"type": "response.output_text.delta", "delta": "first"}, refusal],
    }
    backup = plan._Upstream(plan.CHAT_ONLY_RESPONSES)
    async with plan._openai(monkeypatch, events[case]) as server, backup as url:
        executor = plan._executor(
            database, await plan._signed_in(server, tmp_path), plan._plan(server), plan._backup(url)
        )
        try:
            error, result = await plan._outcome(executor)
        finally:
            await executor.close()
    details = error.diagnostics if error else {}
    save(
        f"refusal-{case}",
        dict(
            error=type(error).__name__ if error else None,
            code=details.get("code"),
            metered=details.get("rejection_reported_usage"),
            attempts=len(server.bodies),
            backup=backup.requests,
        ),
    )
    assert len(server.bodies) == 1
    if case == "free":
        assert backup.requests == 1 and result.content == "backup"
    else:
        assert backup.requests == 0 and result is None
        assert details["code"] == "rate_limit_exceeded"
        if case == "metered":
            assert details["rejection_reported_usage"] is True
