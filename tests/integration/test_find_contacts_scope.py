"""#884: find_contacts keeps names, platform accounts and the observed scope apart.

Failure cases written before the change:

1. A platform account number typed into ``name`` (the observed defect) returns an
   empty page with nothing telling the model that name never matches accounts, so it
   concludes the person is not a friend or does not exist.
2. There is no way to look a person or group up by its exact platform account or group
   number; an unnamed group cannot be found by anything the user knows.
3. Account lookup rebuilds ownership from nicknames, old bindings or history: after an
   account transfer it returns the previous owner, or an ended assignment still yields
   a candidate.
4. Account lookup is fuzzy or keyword routed: a numeric nickname is treated as an
   account, or a partial number matches.
5. Same names, aliases and numeric nicknames stop being name matches; a person who never
   sent a message appears in name search (the observed scope widens).
6. An empty page does not say what was covered and what to try next, or a non-empty page
   carries that note (context grows for every successful lookup).
7. Lookup sends anything.

The calls run through the real Main loop and tool kernel (fake model, fake OneBot
gateway). Evidence: test-results/tool-result-delivery/<nodeid hash>/.
"""

import json
from datetime import UTC, datetime

from sqlalchemy import update
from tests.integration.test_social_query_delivery import request_evidence
from tests.support.automation_unified_delivery_helpers import setup_run
from tests.support.canonical_identity import ensure_person, ensure_space
from tests.support.event_seed import seed_scoped_event
from tests.unit.test_history_dispatch_ownership import _tool

from yuki.domain.conversations import ConversationScope
from yuki.identity.canonical_repository import find_account, find_assignment, replace_assignment
from yuki.identity.db_models import CanonicalPersonModel
from yuki.persistence.models import PersonAliasModel
from yuki.services.main_agent_contract import MainAgentContract
from yuki.workspace.short_state import ShortState


async def _speaker(case, account, name, *, speak=True):
    async with case.env.db.immediate_session() as session:
        person = await ensure_person(session, account, display_name=name)
    if speak:
        await seed_scoped_event(
            case.env.service.writer,
            scope=ConversationScope.private("80001", account),
            origin_key=f"contacts-{account}",
            sender_user_id=account,
            direction="inbound",
            content="hi",
        )
    return person


async def test_contacts_separate_name_account_and_observed_scope(
    database, tmp_path, tool_delivery_evidence
):
    _, evidence = tool_delivery_evidence
    case = await setup_run(database, tmp_path, mode="silent")
    case.chat.runtime.runner.main_contract = MainAgentContract(
        case.chat, ShortState(case.env.store)
    )
    now = datetime.now(UTC)
    async with database.immediate_session() as session:
        await session.execute(
            update(CanonicalPersonModel)
            .where(CanonicalPersonModel.id == case.env.person)
            .values(display_name="小明")
        )
        session.add(
            PersonAliasModel(
                alias="明哥",
                alias_type="nickname",
                first_seen_at=now,
                last_seen_at=now,
                canonical_person_id=case.env.person,
            )
        )
        unnamed = await ensure_space(session, "20009")
    numeric = await _speaker(case, "20002", "12345")
    namesake = await _speaker(case, "30003", "小明")
    previous = await _speaker(case, "40004", "旧主人")
    current = await _speaker(case, "40005", "新主人")
    unbound = await _speaker(case, "50005", "已解绑")
    silent = await _speaker(case, "60006", "新朋友", speak=False)
    async with database.immediate_session() as session:
        # Account 40004 moves to the current owner; 50005 is unbound (ended).
        account = await find_account(session, "40004", platform="qq")
        old = await find_assignment(session, "40004", platform="qq")
        await replace_assignment(
            session, account, old.id, await session.get(CanonicalPersonModel, current), now=now
        )
        account = await find_account(session, "50005", platform="qq")
        old = await find_assignment(session, "50005", platform="qq")
        await replace_assignment(session, account, old.id, None, now=now)
    calls = {
        "same_name": {"name": "小明"},
        "numeric_name": {"name": "12345"},
        "numeric_name_as_account": {"account": "12345"},
        "alias": {"name": "明哥"},
        "account_in_name": {"name": "20002", "platform": "qq"},
        "account": {"account": "20002"},
        "account_platform": {"account": "20002", "platform": "qq"},
        "account_other_platform": {"account": "20002", "platform": "telegram"},
        "account_partial": {"account": "2000"},
        "group_by_name": {"name": "测试群", "type": "group"},
        "group_by_number": {"account": "20009", "type": "group"},
        "transferred": {"account": "40004"},
        "ended": {"account": "50005"},
        "silent_by_name": {"name": "新朋友"},
        "silent_by_account": {"account": "60006"},
    }
    plan = list(calls.items())
    replies: dict[str, dict] = {}
    evidence.update(
        calls=calls,
        persons={
            "owner": case.env.person,
            "numeric": numeric,
            "namesake": namesake,
            "previous": previous,
            "current": current,
            "unbound": unbound,
            "silent": silent,
        },
        unnamed_space=unnamed,
        replies=replies,
    )

    def respond(request):
        evidence.setdefault("requests", []).append(request_evidence(request))
        declared = {tool.name: tool for tool in request.tools}["find_contacts"]
        evidence["declaration"] = {
            "description": declared.description,
            "parameters": declared.parameters,
        }
        index = len(case.provider.requests) - 1
        if index:
            replies[plan[index - 1][0]] = json.loads(request.messages[-1].content)
        if index == len(plan):
            return "NO_REPLY"
        name, arguments = plan[index]
        return _tool("find_contacts", arguments, f"contacts-{name}")

    case.provider._responder = respond
    case.clock.advance(2)
    result = await case.dispatch()
    evidence["run"] = {"id": result.id, "status": str(result.status)}
    assert result.status.value == "succeeded"

    def ids(name):
        assert replies[name].get("ok", True), replies[name]
        return [item["id"] for item in replies[name]["items"]]

    # 5: name semantics stay: same names, alias, numeric nickname.
    assert set(ids("same_name")) == {case.env.person, namesake}
    assert ids("alias") == [case.env.person]
    assert ids("numeric_name") == [numeric]
    # 4: a numeric nickname is not an account, and accounts match exactly.
    assert ids("numeric_name_as_account") == []
    assert ids("account_partial") == []
    # 1/2: the account goes in account, platform only narrows.
    assert ids("account_in_name") == []
    assert ids("account") == ids("account_platform") == [numeric]
    assert ids("account_other_platform") == []
    assert ids("group_by_name") == []
    assert ids("group_by_number") == [unnamed]
    # 3: the current assignment decides; ended assignments yield nothing.
    assert ids("transferred") == [current]
    assert ids("ended") == []
    # 5: name search stays within observed speakers; the exact account still resolves.
    assert ids("silent_by_name") == []
    assert ids("silent_by_account") == [silent]
    # 6: only empty pages explain their coverage and the next step.
    for name, reply in replies.items():
        if reply["items"]:
            assert "note" not in reply, name
        else:
            assert "account" in reply["note"] and "name" in reply["note"], name
    assert "account" in evidence["declaration"]["parameters"]["properties"]
    # 7: lookup never sends.
    assert not any(action.startswith("send_") for action, _ in case.env.bot.calls)
