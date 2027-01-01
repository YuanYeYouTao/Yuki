"""Legacy commands and management tools share the result audience (#802, #799).

Regressions to catch before changing the implementation:
* a member or superuser reads cross-chat aliases, counts, preferences or an automation
  definition through a typed command, default list, historical alias, or management tool;
* private inspection or a legitimate in-group mutation disappears along with the leak;
* per-user or per-group chat denials produce more inbound triggers; the first accepted
  request, next allowed request, private chats or explicit command notices disappear.
"""

import json
from pathlib import Path

import pytest
from tests.support.manage_scene import MEMBER, OWNER, ManageScene

from yuki.persistence.models import ChatEventModel
from yuki.services.processor import RATE_LIMIT_MESSAGE
from yuki.services.rate_limit import SlidingWindowRateLimiter

pytestmark = pytest.mark.usefixtures("loopback_provider")


@pytest.fixture
async def chat(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        yield scene


@pytest.fixture
def facts(request):
    data = {}
    yield data
    root = Path("test-results/phase1-audience")
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{request.node.name}.json").write_text(json.dumps(data, indent=2) + "\n")


async def typed(scene, user, line, *, group=True):
    start, calls = len(scene.bot.calls), len(scene.chats)
    await scene.deliver(scene.event("/ai " + line, group=group, user=user))
    assert len(scene.chats) == calls
    return "\n".join(scene.sent(start))


@pytest.mark.parametrize("user", [OWNER, MEMBER], ids=["admin", "member"])
async def test_private_automation_details(chat, facts, user):
    goal = "私人提醒仅供本人查看"
    (created,) = await chat.say(
        "创建安排",
        [
            (
                "manage_schedule",
                {"action": "create", "goal": goal, "trigger": {"type": "after", "seconds": 86400}},
            )
        ],
        user=user,
    )
    task = created["id"]
    show = f"automation show {task}"
    assert goal in await typed(chat, user, show, group=False)
    private = [
        "automation",
        "automation list",
        "automation completed",
        "automation archive",
        show,
        f"automation history {task}",
    ]
    replies = [await typed(chat, user, line) for line in private]
    (tool,) = await chat.say("看提醒", [show], user=user, group=True)
    facts["private_only"] = ["私聊" in text and goal not in text for text in replies]
    facts["tool"] = tool.get("error")
    assert all(facts["private_only"]), replies
    assert facts["tool"] == "private_chat_required"
    pause = await typed(chat, user, f"automation pause {task}")
    assert "暂停" in pause and goal not in pause
    assert (await chat.app.automation_repository.get(task)).status.value == "paused"


@pytest.mark.parametrize("user", [OWNER, MEMBER], ids=["admin", "member"])
async def test_group_profile_and_preferences(chat, facts, user):
    previous = "只有本人知道"
    assert previous in await typed(chat, user, "preference set language " + previous, group=False)
    assert previous in await typed(chat, user, "preference list", group=False)
    own = await typed(chat, user, "whoami", group=False)
    assert "已知别名" in own and "个人记忆数" in own and "群成员关系数" in own
    identity = await typed(chat, user, "whoami")
    assert "当前群" in identity and "本群群名片" in identity
    facts["identity_scoped"] = not any(
        field in identity for field in ("已知别名", "个人记忆数", "群成员关系数")
    )
    replies = [
        await typed(chat, user, line)
        for line in ("preference list", "admin preference list", "memory list")
    ]
    facts["private_only"] = ["私聊" in text and previous not in text for text in replies]
    assert all(facts["private_only"]) and facts["identity_scoped"], replies
    changed = await typed(chat, user, "preference set language 中文")
    assert previous not in changed and "已设置" in changed
    assert "中文" in await typed(chat, user, "preference list", group=False)


@pytest.mark.parametrize("scope", ["user", "group"])
async def test_group_chat_excess_is_silent_but_explicit_commands_and_private_notices_remain(
    chat, facts, scope
):
    now = 0
    limiter = SlidingWindowRateLimiter(
        per_user=1 if scope == "user" else 10,
        per_group=1 if scope == "group" else 10,
        clock=lambda: now,
    )
    chat.app.processor._rate_limiter = limiter
    incoming = [await chat.deliver(chat.event(str(i), user=MEMBER, group=True)) for i in range(6)]
    facts.update(
        model=len(chat.chats),
        denials=[r.reason for r in incoming[1:]],
        notices=chat.sent().count(RATE_LIMIT_MESSAGE),
    )
    assert facts["model"] == 1 and facts["denials"] == [scope + "_rate_limited"] * 5
    assert not facts["notices"] and all(not r.sent_messages for r in incoming[1:])
    assert not any(
        e.direction == "outbound" and e.content == RATE_LIMIT_MESSAGE
        for e in await chat.rows(ChatEventModel)
    )
    assert "pong" in await typed(chat, MEMBER, "ping")
    assert RATE_LIMIT_MESSAGE in await typed(chat, MEMBER, "ping")
    if scope == "user":
        limited = await chat.deliver(chat.event("私聊", user=MEMBER))
        assert limited.sent_messages and chat.sent()[-1] == RATE_LIMIT_MESSAGE
    now += 61
    await chat.deliver(chat.event("新消息", user=MEMBER, group=True))
    assert len(chat.chats) == 2
    facts["resumed"] = True


@pytest.mark.parametrize("user", [OWNER, MEMBER], ids=["admin", "member"])
async def test_private_memory_by_number_and_other_read_paths(chat, facts, user):
    """A direct ID or the conflicts command must not bypass the list audience."""
    from yuki.persistence.models import MemoryFactModel

    private = "个人私聊里的测试事实"
    await typed(chat, user, "memory add " + private, group=False)
    (memory,) = await chat.rows(MemoryFactModel)
    show = f"memory show {memory.id}"
    assert private in await typed(chat, user, show, group=False)
    commands = [
        show,
        f"memory explain {memory.id}",
        f"memory evidence {memory.id}",
        f"memory history {memory.id}",
        "memory conflicts",
        "memory list",
        "memory profile show private",
        "memory resident status private",
    ]
    if user == OWNER:
        commands.append(f"admin memory list user {chat.owner}")
    replies = [await typed(chat, user, line) for line in commands]
    facts["commands"] = [x.split()[1] for x in commands]
    facts["private_only"] = ["私聊" in text and private not in text for text in replies]
    assert all(facts["private_only"]), facts
    receipt = await typed(chat, user, f"memory update {memory.id} 已更新")
    assert private not in receipt and "已更新" in receipt


@pytest.mark.parametrize("user", [OWNER, MEMBER], ids=["admin", "member"])
async def test_schedule_tool_keeps_public_directory_and_same_chat_reads(chat, facts, user):
    """Bypassing the command catalog must not copy a private definition into a group turn."""
    private = "定时任务私聊专属要求"
    trigger = {"type": "after", "seconds": 86400}
    ids = []
    for grouped, goal in [(False, private), (True, "群里创建的提醒")]:
        (receipt,) = await chat.say(
            "创建安排",
            [("manage_schedule", {"action": "create", "goal": goal, "trigger": trigger})],
            user=user,
            group=grouped,
        )
        ids.append(receipt["id"])
    directory, definition, history, here = await chat.say(
        "查我的安排",
        [
            ("get_schedules", {}),
            ("get_schedules", {"id": ids[0]}),
            ("get_schedules", {"id": ids[0], "history": True}),
            ("get_schedules", {"id": ids[1]}),
        ],
        user=user,
        group=True,
    )
    facts["public"] = sorted(x["id"] for x in directory["schedules"])
    facts["refusals"] = [x.get("error") for x in (definition, history)]
    assert facts["public"] == sorted(ids)
    assert private not in json.dumps([directory, definition, history], ensure_ascii=False)
    assert all(facts["refusals"])
    assert here["goal"] == "群里创建的提醒"
    (own,) = await chat.say("看私人安排", [("get_schedules", {"id": ids[0]})], user=user)
    assert own["goal"] == private
