"""#879: an around read accepts a limit that cannot change its one-anchor result.

Failure cases written before the change:

1. ``around + context + limit`` covering the whole window is refused although it
   returns exactly what the same call without limit returns (the observed defect).
2. A limit smaller than the neighbour window truncates or reorders neighbours; limit
   counts matched results per page, and an around read has exactly one (its anchor).
3. ``context=0`` with a limit returns anything but the anchor alone.
4. Accepting limit silently widens the scope: an anchor that is not readable must stay
   ``around_status=unavailable`` with or without limit, and the returned sources must be
   identical (no other Conversation joins the result).
5. A real filter (query/author/has/platform/scope/since/until), a cursor or an order
   with around still applies nothing silently: it remains ``around_with_filters``.
6. Group, private and attachment anchors keep the same events, attachment numbering,
   order and sources as the omitted-limit call.

The whole conversation runs through the real Main loop and tool kernel (fake model,
fake OneBot gateway). Evidence: test-results/tool-result-delivery/<nodeid hash>/.
"""

import json

from tests.integration.test_social_query_delivery import request_evidence
from tests.support.automation_unified_delivery_helpers import setup_run
from tests.support.event_seed import seed_scoped_event
from tests.unit.test_history_dispatch_ownership import _tool

from yuki.domain.conversations import ConversationScope
from yuki.services.main_agent_contract import MainAgentContract
from yuki.workspace.short_state import ShortState


async def test_around_accepts_redundant_limit_without_widening(
    database, tmp_path, tool_delivery_evidence
):
    _, evidence = tool_delivery_evidence
    case = await setup_run(database, tmp_path, mode="silent")
    case.chat.runtime.runner.main_contract = MainAgentContract(
        case.chat, ShortState(case.env.store)
    )
    group, private = [], []
    for index in range(11):
        added = await seed_scoped_event(
            case.env.service.writer,
            scope=ConversationScope.group("80001", "20001"),
            origin_key=f"around-group-{index}",
            sender_user_id="10001",
            direction="inbound",
            content=f"group material {index}",
            segments=({"type": "image", "data": {}},) if index == 5 else (),
        )
        group.append(added.event.id)
    for index in range(5):
        added = await seed_scoped_event(
            case.env.service.writer,
            scope=ConversationScope.private("80001", "10001"),
            origin_key=f"around-private-{index}",
            sender_user_id="10001",
            direction="inbound",
            content=f"private material {index}",
        )
        private.append(added.event.id)
    missing = max(group + private) + 1000
    variants = {
        # name: arguments
        "group_omitted": {"around": group[5], "context": 4},
        "group_redundant": {"around": group[5], "context": 4, "limit": 15},
        "group_small": {"around": group[5], "context": 4, "limit": 3},
        "group_zero_omitted": {"around": group[5], "context": 0},
        "group_zero_limit": {"around": group[5], "context": 0, "limit": 1},
        "private_omitted": {"around": private[2], "context": 4},
        "private_redundant": {"around": private[2], "context": 4, "limit": 50},
        "missing_omitted": {"around": missing, "context": 2},
        "missing_limit": {"around": missing, "context": 2, "limit": 9},
        "filter": {"around": group[5], "context": 4, "limit": 15, "query": "material"},
        "cursor": {"around": group[5], "context": 4, "cursor": "5"},
        "order": {"around": group[5], "context": 4, "order": "oldest"},
    }
    calls = list(variants.items())
    replies: dict[str, dict] = {}
    evidence.update(group_events=group, private_events=private, variants=variants)

    def respond(request):
        evidence.setdefault("requests", []).append(request_evidence(request))
        index = len(case.provider.requests) - 1
        if index:
            replies[calls[index - 1][0]] = json.loads(request.messages[-1].content)
        if index == len(calls):
            return "NO_REPLY"
        name, arguments = calls[index]
        return _tool("read_chat", arguments, f"around-limit-{name}")

    case.provider._responder = respond
    case.clock.advance(2)
    result = await case.dispatch()
    evidence["replies"] = replies
    evidence["run"] = {"id": result.id, "status": str(result.status)}
    assert result.status.value == "succeeded"

    def ids(name):
        return [row["event_id"] for row in replies[name]["events"]]

    # 1/2/6: redundant and smaller limits return the omitted-limit result unchanged.
    assert ids("group_omitted") == group[1:10]
    for name in ("group_redundant", "group_small"):
        assert replies[name] == replies["group_omitted"], name
    anchor = next(row for row in replies["group_omitted"]["events"] if row["event_id"] == group[5])
    assert "attachment" in json.dumps(anchor)
    # 3: context=0 is the anchor alone, limit or not.
    assert ids("group_zero_omitted") == [group[5]]
    assert replies["group_zero_limit"] == replies["group_zero_omitted"]
    # 6: private anchors behave the same.
    assert ids("private_omitted") == private
    assert replies["private_redundant"] == replies["private_omitted"]
    # 4: an unreadable anchor stays unavailable; no other Conversation joins.
    assert replies["missing_omitted"].get("around_status") == "unavailable"
    assert replies["missing_limit"] == replies["missing_omitted"]
    # 5: real filters, a listing cursor and an order are still refused before reading.
    for name in ("filter", "cursor", "order"):
        assert replies[name]["ok"] is False, name
        assert replies[name]["error"] == "around_with_filters", name
        assert "events" not in replies[name]
    assert not any(action.startswith("send_") for action, _ in case.env.bot.calls)
