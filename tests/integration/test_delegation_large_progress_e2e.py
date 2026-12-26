"""E2E: finding the open approvals of a delegation does not load its whole progress.

Production 2026-12-26 06:08 UTC: a coding agent reports both full texts of a file with every
edit, so three running delegations held 300 MB of progress. The list of approvals an owner's
Desktop polls read all of it to find that nothing was waiting: about 220 MB per request, and
the requests overlapped. The Bot was killed for memory three times within two minutes, and
the task those delegations belonged to failed.

Failure cases, written before the implementation:

M1  Reading the open requests, or a delegation's card, takes memory in proportion to the
    progress the agent reported.
M2  Requests that overlap multiply it.
M3  Reading less misses an open request, or lists one that was resolved: by the connector
    (``permission_resolved``) or by Codex (``serverRequest/resolved``).
M4  A resolution from another connection closes a request that is still open.

The artifact ``test-results/delegation-large-progress/result.json`` is byte-identical for
identical input.
"""

import asyncio
import json
import tracemalloc
from pathlib import Path

from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work, directory
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate

from yuki.external_agents.delegation import Delegations, pending_requests

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "delegation-large-progress"
EDITS, CHARACTERS = 40, 250_000


async def _peak(run) -> int:
    tracemalloc.start()
    try:
        await run()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


async def test_open_requests_are_found_without_loading_the_progress(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance, session_id = await directory(bridge)
        async with accepted_work(bridge) as control:
            identity, operation = await _delegate(bridge, control, instance, session_id)

            async def asks(native: str) -> None:
                await computer.event(
                    operation.id,
                    "permission",
                    {"native_request_id": native, "connection_id": "one", "tool": "Bash"},
                )

            async def reports(payload: dict) -> None:
                await computer.event(operation.id, "progress", payload)

            for native in ("by-connector", "by-codex", "elsewhere", "open"):
                await asks(native)
            for index in range(EDITS):
                text = f"{index} " + "改" * CHARACTERS
                await reports({"native": {"sessionUpdate": "tool_call_update", "content": text}})
            await reports({"permission_resolved": "by-connector", "connection_id": "one"})
            await reports(
                {"native_method": "serverRequest/resolved", "native": {"requestId": "by-codex"}}
            )
            await reports({"permission_resolved": "elsewhere", "connection_id": "two"})

            async def read() -> list[dict]:
                async with bridge.database.read_session() as reader:
                    return await pending_requests(reader, identity, "delegate")

            async def card() -> dict:
                async with bridge.database.read_session() as reader:
                    return await Delegations(bridge.database).card(reader, identity)

            async def six_cards() -> None:
                await asyncio.gather(*(card() for _ in range(6)))

            open_requests = [item["permission_id"] for item in await read()]
            asked = {
                item["permission_id"]: item["payload"]["native_request_id"]
                for item in (await _timeline(bridge, identity))["events"]
                if item["kind"] == "permission"
            }
            one_report = 2 * CHARACTERS
            peaks = {
                "requests": await _peak(read),
                "card": await _peak(card),
                "six_cards": await _peak(six_cards),
            }
    finally:
        await computer.close()

    # Everything the agent reported is forty times ``one_report``.
    assert {name: peak < 4 * one_report for name, peak in peaks.items()} == {
        name: True for name in peaks
    }, peaks
    assert [asked[item] for item in open_requests] == ["elsewhere", "open"]
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "result.json").write_text(
        json.dumps(
            {
                "reported_characters": EDITS * CHARACTERS,
                "asked": sorted(asked.values()),
                "open": [asked[item] for item in open_requests],
                "memory_below_four_reports": sorted(peaks),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


async def _timeline(bridge, identity: str) -> dict:
    async with bridge.database.read_session() as reader:
        return await Delegations(bridge.database).timeline(reader, identity, None, 100)
