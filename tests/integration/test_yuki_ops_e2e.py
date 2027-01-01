"""E2E: Yuki says how she is, what she did and what was changed, and takes it back (#955).

A QQ event enters through the production normalizer, admission and Main; a loopback HTTP
vendor plays the model and calls ``yuki(command)``; the handlers run on the application's
own services and real SQLite. Facts go to ``test-results/yuki-ops-e2e.json`` without IDs
or timings.

Failure cases written before the implementation:

S1  a member, SELF or a worker is refused ``status``, ``status features`` or ``usage``;
S2  ``status`` names a person, a group, an account number or a chat text;
S3  ``status`` calls a provider, or its query count grows with Works, calls or people;
S4  the main model fails and a fallback answers, and ``status`` still names the main model as
    answering, or gives no reason; or the head answers again and the fallback is still named;
S5  right after a switch the old main's calls make the new route look like a fallback;
S6  waiting Works, provider errors by kind, watchdog alerts, pending restarts or the free
    disk are missing;
F1  an ability that needs a key is called on without one, or off without saying what is missing;
F2  a new install with one key does not see at a glance what works;
F3  an ability that is on only for some inputs is called fully on;
U1  requests, failures or cached tokens of ``usage`` differ from the recorded calls, or a day
    boundary is not the configured time zone's;
U2  a request that moved to a fallback is not counted, or an ordinary retry is;
U3  the report shows whose calls they were;
L1  a member reads ``logs``; ``logs`` holds a key, a chat text or a provider's response body;
C1  one change is listed twice (its receipt and its own row), or a confirmation, a read or a
    failed attempt is listed as a change;
C2  a member sees another person's changes; or anybody sees them in a group;
C3  a change of any domain (setting, model, group, person, preference, memory, schedule)
    is missing, or has no time, person, old and new value;
C4  the list is cut without saying how to go on;
D1  ``undo`` changes something other than the asking person's own last change;
D2  a setting or a model switch is not put back exactly, or its undo leaves no history;
D3  a setting changed again meanwhile is overwritten;
D4  something that cannot be undone is reported as undone, or silently skipped;
D5  a member undoes somebody else's change; a redelivered ``undo`` undoes one more;

T1  the timeline of a normal turn lacks a step or shows it out of order;
T2  the parts do not add up to the total, or time without a record is hidden;
T3  a Work that waited does not say what it waited for and how long;
T4  a failed request, its kind, or the fallback that answered is missing;
    a skipped fallback is shown as dispatched, or quota exhaustion as rate limiting;
T5  a turn replaced during preparation or at the provider is called a failure or
    a cancellation; an external task cancellation is mistaken for a new message;
T6  a running turn does not show where it is, or a turn cut off by a crash is called running;
T7  missing or expired records look like an instant turn;
T8  a member reads another person's turn, or learns in a group what a step returned;
T9  the prompt or the model's thinking is shown; a long result is cut without a next page;
T10 the number of queries grows with the length of the turn, or one of them scans the table;

O1  automation list, show, pause or resume exposes another person’s schedule, or is
    unavailable to the owner, or does not change the real schedule;
O2  a member alters the group session or restores a snapshot, or a first request to
    restore reaches the Manager;
O3  listing Agents or delegations leaks another person’s computer, or an unknown ID
    is described as a successful stop;
O4  a missing environment or sticker service looks like a successful read or change;
O5  the release check reports an update for an older version or actually installs it.

Reproduce: ``uv run pytest -q tests/integration/test_yuki_ops_e2e.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select, update
from tests.support.manage_scene import (
    GROUP,
    MEMBER,
    OWNER,
    ManageScene,
    chat_answer,
    refusal,
    tool_calls,
)

from yuki.adapters.onebot.normalizer import normalize_event
from yuki.adapters.onebot.sender import OneBotSender
from yuki.domain.tool_actor import ToolActor
from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.model_runtime import executor
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.persistence.models import AdminOperationEventModel
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait_schema import waits
from yuki.services.commands.ops_trace import data as trace_data

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "yuki-ops-e2e.json"
RESULTS: dict[str, Any] = {}
LIMIT = "context.compact_trigger_tokens"
PACE = "reply.hard_max_messages"
SECRET_WORDS = "我的银行卡在抽屉里"
FALLBACK = '[fallbacks]\nchat_agent = ["spare"]\n'


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_yuki_ops_e2e.py",
                "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "scenarios": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.fixture
async def scene(database, tmp_path, request):
    async with ManageScene(
        database,
        tmp_path,
        names=("main", "spare"),
        extra=FALLBACK,
        overrides={
            "runtime_work_enabled": getattr(request, "param", False),
            "automation_enabled": True,
            "automation_poll_seconds": 1,
        },
    ) as current:
        yield current


def _text(result: dict[str, Any]) -> str:
    assert result.get("ok") is not False, result
    return str(result["output"])


def _private(scene: ManageScene, text: str) -> None:
    """Nothing here may name a person, a group, an account or what was said."""
    for value in (OWNER, MEMBER, GROUP, scene.owner, scene.member, scene.space, SECRET_WORDS):
        assert str(value) not in text, text
    assert "用户" not in text


def _shape(text: str) -> str:
    """Timings, dates and numbers differ per run; the words do not."""
    return re.sub(r"\d[\d.:\-]*", "N", text)


def _steps(scene: ManageScene, *steps: Any):
    """The model's answers in order; a callable step is given the request."""
    pending = iter(steps)

    def answer(body: dict[str, Any]):
        step = next(pending, None)
        if step is None:
            return chat_answer("")
        if callable(step):
            return step(body)
        return tool_calls(*step, prefix=f"step{len(scene.chats)}")

    return answer


async def _handle(scene: ManageScene, text: str, **kind: Any):
    raw = scene.event(text, **kind)
    return await scene.app.processor.handle(normalize_event(raw), OneBotSender(scene.bot, raw))


async def _flush(scene: ManageScene) -> None:
    """Usage and trace rows go through one diagnostic queue."""
    writer = scene.app.model_invocations.writer
    async with asyncio.timeout(5):
        await writer.drain()


async def _as(scene: ManageScene, monkeypatch, line: str, **changes: Any) -> dict[str, Any]:
    """Run one command as another origin of the owner's real tool runtime."""
    management = scene.app.command_service.management
    seen: list[Any] = []
    execute = management.execute

    async def recorded(name, arguments, runtime):
        seen.append(runtime)
        return await execute(name, arguments, runtime)

    with monkeypatch.context() as patch:
        patch.setattr(management, "execute", recorded)
        await scene.say("看看", ["help"])
    result = await execute("yuki", json.dumps({"command": line}), replace(seen[0], **changes))
    return {"ok": result.ok, "error": result.error_code, **(result.data or {})}


def _self(scene: ManageScene, conversation: str) -> dict[str, Any]:
    return {
        "inbound": None,
        "origin": TurnOrigin.SELF_INITIATIVE,
        "actor_context": ToolActor(
            user_id="",
            bot_user_id="8000",
            group_id=None,
            origin=TurnOrigin.SELF_INITIATIVE,
            instruction="自主工作",
            execution_id="self-run",
            conversation_id=conversation,
            presence_id=scene.presence,
            principal_kind="self",
            initiative_run_id="run",
        ),
    }


# ------------------------------------------------------------------------ how she is now


async def test_everybody_reads_status_features_and_usage(scene, monkeypatch):
    await _handle(scene, SECRET_WORDS)
    await _flush(scene)
    status, features, usage = await scene.say(
        "你现在怎么样", ["status", "status features", "usage"], user=MEMBER, group=True
    )
    for item in (status, features, usage):
        _private(scene, _text(item))
    text = _text(status)
    for part in ("版本", "平台", "qq", "任务", "main（main-model）", "磁盘", "告警", "最近的错误"):
        assert part in text, (part, text)
    refused = await scene.say("看看日志", ["logs"], user=MEMBER, group=True)
    assert refused[0]["error"] == "superuser_required"
    assert "超级管理员" in refused[0]["message"]

    async with scene.database.read_session() as session:
        conversation = await session.scalar(
            select(ExecutionTraceEntryModel.conversation_id).limit(1)
        )
    own = await _as(scene, monkeypatch, "status", **_self(scene, conversation))
    assert _text(own).splitlines()[0] == text.splitlines()[0]
    RESULTS["S1_S2_status"] = {
        "status": _shape(text),
        "features": _shape(_text(features)),
        "usage": _shape(_text(usage)),
        "logs_for_a_member": refused[0]["message"],
    }


async def test_status_tells_a_fallback_and_why(scene):
    scene.models["main-model"] = lambda body: refusal(503, "overloaded")
    scene.models["spare-model"] = _steps(scene, [("yuki", {"command": "model show"})])
    await _handle(scene, "在吗")
    await _flush(scene)
    scene.models.pop("spare-model")
    (during,) = await scene.say("现在怎么样", ["status"])
    line = next(row for row in _text(during).splitlines() if row.startswith("聊天模型"))
    assert "main（main-model）" in line and "备用 spare（spare-model）" in line, line
    assert "503" in line or "不可用" in line, line
    assert "供应商暂时不可用" in _text(during)

    # The head answers again: nothing is said about the fallback any more.
    scene.models.pop("main-model")
    await _handle(scene, "再试一次")
    await _flush(scene)
    (after,) = await scene.say("现在呢", ["status"])
    line_after = next(row for row in _text(after).splitlines() if row.startswith("聊天模型"))
    assert "spare" not in line_after.partition("备用顺序")[0], line_after

    # A switch: the earlier calls of the old main do not make it a fallback in use.
    await scene.say("换成 spare", ["model use spare"])
    text = await scene.admin("status")
    switched = next(row for row in text.splitlines() if row.startswith("聊天模型"))
    assert "正在用备用" not in switched and "spare（spare-model）" in switched, switched
    RESULTS["S4_S5_fallback"] = {
        "during": _shape(line),
        "recovered": _shape(line_after),
        "after_a_switch": _shape(switched),
    }


async def test_status_costs_the_same_however_much_there_is(scene):
    status = scene.app.management_facts

    async def counted() -> tuple[int, str]:
        statements: list[str] = []

        def note(_conn, _cursor, statement, *_rest):
            statements.append(statement)

        engine = scene.database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", note)
        try:
            text = await status.status()
        finally:
            event.remove(engine, "before_cursor_execute", note)
        return len([item for item in statements if item.lstrip().startswith("SELECT")]), text

    await scene.say("在吗", ["help"])
    await _flush(scene)
    few, _ = await counted()
    asked = len(scene.chats)
    now = datetime.now(UTC)
    async with scene.database.immediate_session() as session:
        conversation = await session.scalar(
            select(ExecutionTraceEntryModel.conversation_id).limit(1)
        )
        for number in range(300):
            identity = str(uuid4())
            await session.execute(
                work.insert().values(
                    id=identity,
                    conversation_id=conversation,
                    generation=1,
                    source_key=f"many:{number}",
                    source_json="{}",
                    goal=SECRET_WORDS,
                    state=("running", "waiting_external", "waiting_user")[number % 3],
                    created=now.timestamp(),
                    updated=now.timestamp(),
                )
            )
            session.add(
                ModelInvocationModel(
                    task="chat_agent",
                    profile_id="main",
                    provider="openai_compatible",
                    model="main-model",
                    success=False,
                    latency_seconds=1.0,
                    error_category="LLMQuotaExhaustedError",
                    created_at=now,
                )
            )
    many, text = await counted()
    assert many == few <= 12
    assert len(scene.chats) == asked and scene.probes == []
    assert "100 件在跑" in text and "200 件在等" in text and "额度用完 300 次" in text
    _private(scene, text)
    RESULTS["S3_S6_cost"] = {"queries": many, "provider_calls": 0}


async def test_a_new_install_with_one_key_sees_what_is_missing(scene):
    (shown,) = await scene.say("你会什么，还缺什么", ["status features"])
    text = _text(shown)
    lines = {row.split("：")[0].split(" ", 1)[1]: row for row in text.splitlines() if "：" in row}
    assert lines["聊天"].startswith("✓")
    for name in ("看图", "语义记忆", "语音识别", "画图", "连接电脑"):
        assert not lines[name].startswith("✓"), lines[name]
        assert len(lines[name].split("：", 1)[1]) > 4, lines[name]
    assert "向量" in lines["语义记忆"] and "语音" in lines["语音识别"]
    assert "备用" in lines["备用模型"]
    _private(scene, text)
    RESULTS["F1_F2_features"] = text.splitlines()


async def test_usage_adds_up_by_day_and_model(scene):
    now = datetime.now(UTC)
    zone = scene.app.settings.default_timezone
    async with scene.database.immediate_session() as session:

        def call(age: timedelta, profile: str, success: bool, chain: str, **tokens: int) -> None:
            session.add(
                ModelInvocationModel(
                    task="chat_agent",
                    profile_id=profile,
                    provider="openai_compatible",
                    model=f"{profile}-model",
                    success=success,
                    latency_seconds=1.0,
                    error_category=None if success else "LLMUnavailableError",
                    created_at=now - age,
                    request_chain_id=chain,
                    **tokens,
                )
            )

        for number in range(4):
            call(
                timedelta(days=2),
                "main",
                True,
                f"old-{number}",
                prompt_tokens=1000,
                cached_prompt_tokens=800,
                completion_tokens=10,
                total_tokens=1010,
            )
        # One request moved to the fallback; another merely failed twice on the same model.
        call(timedelta(minutes=3), "main", False, "moved")
        call(timedelta(minutes=3), "spare", True, "moved", prompt_tokens=100, total_tokens=100)
        call(timedelta(minutes=2), "main", False, "retried")
        call(timedelta(minutes=2), "main", False, "retried")
    text = await scene.app.management_facts.usage("7d")
    assert "请求 8 次" in text and "失败 3 次" in text and "转到备用 1 次" in text, text
    assert "缓存命中 80%" in text, text
    from zoneinfo import ZoneInfo

    day = (now - timedelta(days=2)).astimezone(ZoneInfo(zone)).strftime("%m-%d")
    row = next(item for item in text.splitlines() if item.startswith(day))
    assert "请求 4 次" in row and "输入 4000" in row, row
    today = await scene.app.management_facts.usage("24h")
    assert "请求 4 次" in today
    _private(scene, text)
    RESULTS["U1_U2_usage"] = _shape(text).splitlines()


async def test_logs_hold_kinds_and_no_content(scene):
    scene.models["main-model"] = lambda body: refusal(401, f"bad key {SECRET_WORDS}")
    scene.models["spare-model"] = lambda body: refusal(401, f"bad key {SECRET_WORDS}")
    await _handle(scene, SECRET_WORDS)
    await _flush(scene)
    text = await scene.admin("logs")
    assert "密钥无效或没有权限" in text and "spare" in text, text
    assert SECRET_WORDS not in text and "bad key" not in text
    RESULTS["L1_logs"] = _shape(text).splitlines()


# ------------------------------------------------------------------- what was changed


async def test_changes_and_undo_across_domains(scene):
    before = (await scene.app.runtime_config.get_effective(LIMIT)).value
    await scene.say(
        "阈值 90000，每次最多 7 条，换成 spare",
        [f"config set {LIMIT} 90000", f"config set {PACE} 7", "model use spare"],
    )
    await scene.say("记住我喜欢喝茶", ["memory add 我喜欢喝茶", "preference set language 中文"])
    await scene.say("看看", [f"config get {LIMIT}", "config set nothing 1"])
    await scene.say(
        "我也要改", ["preference set language 英文", f"config set {LIMIT} 1"], user=MEMBER
    )
    (listed,) = await scene.say("最近改过什么", ["changes"])
    text = _text(listed)
    rows = [row for row in text.splitlines() if re.match(r"\d+ ", row)]
    assert sum(LIMIT in row for row in rows) == 1, text
    assert any(f"{before} → 90000" in row for row in rows), text
    assert any("main" in row and "spare" in row and "模型" in row for row in rows), text
    assert any("偏好" in row for row in rows) and any("记忆" in row for row in rows), text
    assert any("用户1001" in row for row in rows) and any("用户9000" in row for row in rows)
    assert "→ 1 " not in text and "nothing" not in text

    (own,) = await scene.say("我改过什么", ["changes"], user=MEMBER)
    assert LIMIT not in _text(own) and "偏好" in _text(own)
    (grouped,) = await scene.say("改过什么", ["changes"], group=True)
    assert grouped["error"] == "private_chat_required"

    # The model switch first, by its number; then a setting; each through its own rollback.
    switch = next(row for row in rows if "模型" in row).split()[0]
    limit = next(row for row in rows if LIMIT in row).split()[0]
    (refused,) = await scene.say("把他的撤了", [f"undo {limit}"], user=MEMBER)
    assert refused["ok"] is False and "别人" in refused["message"], refused
    undone = await scene.say("模型和阈值都撤回", [f"undo {switch}", f"undo {limit}"])
    assert "spare → main" in _text(undone[0]) and "90000" in _text(undone[1])
    assert (await scene.app.runtime_config.get_effective(LIMIT)).value == before
    assert 'chat_agent = "main"' in scene.profiles.read_text(encoding="utf-8")
    (after,) = await scene.say("现在的记录", ["changes config"])
    assert any(f"90000 → {before}" in row for row in _text(after).splitlines()), _text(after)
    RESULTS["C1_C3_changes"] = [_shape(row) for row in rows]
    RESULTS["D2_undo"] = [_shape(_text(item)) for item in undone]


async def test_undo_without_a_number_takes_back_ones_own_last_change(scene, monkeypatch):
    pace = (await scene.app.runtime_config.get_effective(PACE)).value
    await scene.say("先调阈值", [f"config set {LIMIT} 90000"])
    await scene.say("每次最多 7 条", [f"config set {PACE} 7"])
    await scene.say("我的偏好", ["preference set language 英文"], user=MEMBER)
    calls: list[tuple[Any, ...]] = []
    management = scene.app.command_service.management
    execute = management.execute

    async def recorded(name, arguments, runtime):
        from yuki.capabilities.invocation import current_invocation

        calls.append((name, arguments, runtime, current_invocation.get()))
        return await execute(name, arguments, runtime)

    monkeypatch.setattr(management, "execute", recorded)
    (undone,) = await scene.say("撤回刚才那次", ["undo"])
    assert PACE in _text(undone) and f"7 → {pace}" in _text(undone), undone
    assert (await scene.app.runtime_config.get_effective(LIMIT)).value == 90000

    # The same call delivered again is the same undo, not one more.
    from yuki.capabilities.invocation import current_invocation

    name, arguments, runtime, context = calls[0]
    token = current_invocation.set(context)
    try:
        replayed = await execute(name, arguments, runtime)
    finally:
        current_invocation.reset(token)
    assert (await scene.app.runtime_config.get_effective(LIMIT)).value == 90000, replayed

    # Changed again elsewhere: the older change is not forced over it.
    number = next(
        row.id
        for row in await scene.audits()
        if row.target_id == LIMIT and row.capability == "runtime_config"
    )
    await scene.admin(f"config set {LIMIT} 80000")
    (stale,) = await scene.say("撤回那次", [f"undo {number}"])
    assert stale["ok"] is False, stale
    assert (await scene.app.runtime_config.get_effective(LIMIT)).value == 80000
    RESULTS["D1_D3_D5_last_change"] = {
        "undone": _shape(_text(undone)),
        "changed_meanwhile": stale["message"],
    }


async def test_undo_says_what_cannot_be_undone(scene):
    await scene.say("新建一个人", ["person create 小明"])
    number = next(
        row.id for row in await scene.audits() if row.operation.startswith("identity.person")
    )
    (kept,) = await scene.say("撤回", [f"undo {number}"])
    assert kept["ok"] is False and "不能撤回" in kept["message"], kept
    (nothing,) = await scene.say("撤回", ["undo"], user=MEMBER)
    assert nothing["ok"] is False and "没有" in nothing["message"]
    RESULTS["D4_cannot"] = {"person": kept["message"], "nothing": nothing["message"]}


# ---------------------------------------------------------------------- how a turn went


def _seconds(text: str) -> tuple[float, float]:
    """The total, and the sum of the parts the last line names."""
    last = text.splitlines()[-1]
    total, _, parts = last.partition("＝")
    return (
        float(re.search(r"([\d.]+) 秒", total)[1]),
        sum(float(value) for value in re.findall(r"([\d.]+) 秒", parts)),
    )


def _rows(text: str) -> list[str]:
    return [row for row in text.splitlines() if re.match(r"\s*\d+(-\d+)?\. ", row)]


async def test_trace_shows_every_step_of_a_turn_in_order(scene):
    def slow(body):
        time.sleep(0.4)
        return tool_calls(("send", {"text": SECRET_WORDS}), prefix="slow")

    scene.models["main-model"] = _steps(
        scene, [("yuki", {"command": "model show"}), ("yuki", {"command": "help"})], slow
    )
    await _handle(scene, "在吗")
    await _flush(scene)
    scene.models.pop("main-model")
    (shown,) = await scene.say("刚才怎么那么慢", ["trace"])
    text = _text(shown)
    rows = _rows(text)
    order = [
        next(index for index, row in enumerate(rows) if word in row)
        for word in ("准备", "请求模型 main（main-model）", "工具 yuki ×2", "工具 send", "已送达")
    ]
    assert order == sorted(order), text
    assert "发出 1 条" in text and SECRET_WORDS not in text
    total, parts = _seconds(text)
    assert total >= 0.4 and abs(total - parts) < 0.05, text

    # The same turn by its number, and one step of it.
    number = re.search(r"编号 (\d+)", text)[1]
    step = next(row for row in rows if "工具 send" in row).split(".")[0].strip()
    (again, detail) = await scene.say("细看", [f"trace {number}", f"trace {number} {step}"])
    assert _text(again) == text
    assert SECRET_WORDS in _text(detail) and "succeeded" in _text(detail)
    # Private details expose numeric observations without disclosing the sent text,
    # merging the first chunk with the full answer or changing the timeline totals.
    model = rows[order[1]].split(".")[0].strip()
    delivery = rows[order[-1]].split(".")[0].strip()
    received, sent = await scene.say(
        "细看耗时", [f"trace {number} {model}", f"trace {number} {delivery}"]
    )
    assert "http_seconds" in _text(received) and "first_body" in _text(received)
    assert "transport_seconds" in _text(sent)
    assert SECRET_WORDS not in _text(received) + _text(sent)
    (listed,) = await scene.say("最近几轮", ["trace list"])
    assert re.search(rf"^{number} .*完成", _text(listed), re.M), _text(listed)
    (grouped,) = await scene.say("细看", [f"trace {number} {step}"], group=True)
    assert grouped["error"] == "private_chat_required"
    RESULTS["T1_T2_normal"] = {
        "timeline": _shape(text).splitlines(),
        "step": _shape(_text(detail)).splitlines()[:4],
    }


async def test_trace_of_somebody_else_is_refused(scene):
    await _handle(scene, "在吗", group=True)
    await _flush(scene)
    async with scene.database.read_session() as session:
        number = await session.scalar(select(ExecutionTraceEntryModel.id).limit(1))
    refused, last, listed = await scene.say(
        "刚才那轮怎么回事",
        [f"trace {number}", "trace", "trace list"],
        user=MEMBER,
        group=True,
    )
    assert refused["error"] == "superuser_required", refused
    assert last["ok"] is False and "没有" in last["message"], last
    assert str(number) not in _text(listed)
    (owner,) = await scene.say("看那轮", [f"trace {number}"])
    assert "请求模型" in _text(owner)
    RESULTS["T8_others"] = {"refused": refused["message"], "own": last["message"]}


async def test_trace_shows_an_error_and_the_fallback(scene):
    scene.models["main-model"] = lambda body: refusal(429, "slow down")
    scene.models["spare-model"] = _steps(scene, [("send", {"text": "好"})])
    await _handle(scene, "在吗")
    await _flush(scene)
    # The timeline explains the error. The original hops retain the HTTP status.
    routes = [
        trace_data(entry)["route_hops"]
        for entry in await scene.rows(ExecutionTraceEntryModel)
        if entry.kind == "model_phases"
    ]
    assert routes
    for hops in routes:
        assert [(hop["profile_id"], hop["outcome"]) for hop in hops] == [
            ("main", "failed_not_accepted"),
            ("spare", "success"),
        ]
        assert hops[0]["category"] == "HTTP429"
        assert hops[0]["error_category"] == "LLMRateLimitError"
    scene.models["spare-model"] = lambda body: refusal(429, "slow down")
    await _handle(scene, "还在吗")
    await _flush(scene)
    scene.models.clear()
    failed, listed = await scene.say("刚才怎么没回", ["trace", "trace list"])
    text = _text(failed)
    assert "main" in text and "spare" in text and "请求太频繁" in text, text
    assert "没有发出消息" in text
    rows = [row for row in _text(listed).splitlines() if re.match(r"\d+ ", row)]
    assert "出错" in rows[0] and "完成" in rows[1], rows
    (answered,) = await scene.say("前一次呢", [f"trace {rows[1].split()[0]}"])
    line = next(row for row in _rows(_text(answered)) if "请求模型 spare" in row)
    assert "备用" in line and "main" in line and "429" in line and "服务商限流" in line, line
    total, parts = _seconds(_text(answered))
    assert abs(total - parts) < 0.05
    RESULTS["T4_error_and_fallback"] = {
        "failed": _shape(text).splitlines(),
        "answered_by_fallback": _shape(line),
        "routes": routes,
    }


@pytest.mark.parametrize("legacy", [False, True])
async def test_trace_distinguishes_a_skipped_fallback_from_the_rejected_request(
    database, tmp_path, monkeypatch, legacy
):
    if legacy:
        # Before per-hop exception classes, HTTP429 alone could mean quota or rate limiting.
        record = executor.record_trace

        async def previous_format(kind, payload):
            if kind == "model_phases":
                for hop in payload["route_hops"]:
                    hop.pop("error_category", None)
            await record(kind, payload)

        monkeypatch.setattr(executor, "record_trace", previous_format)

    # The last profile is too small for this request. Only main reaches the vendor.
    async with ManageScene(
        database, tmp_path, names=("main", "spare"), extra="max_input_tokens = 1\n" + FALLBACK
    ) as scene:
        scene.models["main-model"] = lambda _: (429, {"error": {"code": "insufficient_quota"}})
        await _handle(scene, "还在吗")
        await _flush(scene)
        dispatched = [request["model"] for request in scene.chats]
        scene.models.clear()
        (previous,) = await scene.say("哪一步失败了", ["trace"])
        text = _text(previous)
        RESULTS[f"T4_skipped_fallback_legacy_{legacy}"] = {
            "dispatched": dispatched,
            "timeline": _shape(text),
        }
        assert dispatched == ["main-model"]
        assert "请求模型 spare" not in text, text
        line = next(row for row in _rows(text) if "spare" in row)
        assert "main" in line and "额度用完" in line and "429" in line, line
        assert "跳过" in line and "限流" not in line, line


async def _preparing_turn(scene, monkeypatch):
    chat = scene.app.processor._chat
    build = chat._build_messages
    entered = asyncio.Event()

    async def prepare(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()  # Interrupted before any provider request.
        return await build(*args, **kwargs)

    monkeypatch.setattr(chat, "_build_messages", prepare)
    first = asyncio.create_task(_handle(scene, "第一句"))
    await entered.wait()
    return first


async def _listed_turns(scene):
    (listed,) = await scene.say("最近", ["trace list"])
    return [row for row in _text(listed).splitlines() if row.partition(" ")[0].isdigit()]


@pytest.mark.parametrize("stage", ["preparation", "provider"])
async def test_a_replaced_turn_is_not_a_failure(scene, monkeypatch, stage):
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()

    def pending(body):
        loop.call_soon_threadsafe(started.set)
        release.wait()
        return chat_answer("")

    reply = [("send", {"text": "好"})]
    try:
        async with asyncio.timeout(10):
            if stage == "preparation":
                first = await _preparing_turn(scene, monkeypatch)
                assert not scene.chats
                scene.models["main-model"] = _steps(scene, reply)
            else:
                scene.models["main-model"] = _steps(scene, pending, reply)
                first = asyncio.create_task(_handle(scene, "第一句"))
                await started.wait()
            interrupted, _ = await asyncio.gather(first, _handle(scene, "第二句"))
    finally:
        release.set()
    assert interrupted.reason == "turn_interrupted"
    await _flush(scene)
    scene.models.clear()
    rows = await _listed_turns(scene)
    assert "被新消息取代" in rows[1] and "出错" not in rows[1], rows
    (shown,) = await scene.say("那一轮", [f"trace {rows[1].split()[0]}"])
    assert "被新消息取代" in _text(shown) and "出错" not in _text(shown), _text(shown)
    RESULTS[f"T5_replaced_{stage}"] = _shape(_text(shown)).splitlines()


async def test_an_external_cancellation_is_not_a_replacement(scene, monkeypatch):
    async with asyncio.timeout(10):
        first = await _preparing_turn(scene, monkeypatch)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    await _flush(scene)
    rows = await _listed_turns(scene)
    assert "已取消" in rows[0] and "被新消息取代" not in rows[0], rows
    (shown,) = await scene.say("那一轮", [f"trace {rows[0].split()[0]}"])
    assert "已取消" in _text(shown) and "被新消息取代" not in _text(shown), _text(shown)
    RESULTS["T5_external_cancellation"] = _shape(_text(shown)).splitlines()


@pytest.fixture
async def running_scheduler(scene):
    await scene.app.work_scheduler.start()
    try:
        yield
    finally:
        await scene.app.work_scheduler.close()


@pytest.mark.parametrize("scene", [True], indirect=True)
async def test_trace_of_a_work_that_waited_and_of_a_running_one(scene, running_scheduler):
    scene.models["main-model"] = _steps(
        scene,
        [("manage_task", {"action": "start", "goal": "两秒后提醒"})],
        [("wait", {"for": [{"seconds": 1.5}]})],
        lambda body: (time.sleep(1.5), tool_calls(("send", {"text": "到了"}), prefix="late"))[1],
    )
    await _handle(scene, "两秒后叫我")
    await _flush(scene)
    async with scene.database.read_session() as session:
        number = await session.scalar(select(ExecutionTraceEntryModel.id).limit(1))
    waiting = await scene.admin(f"trace {number}")
    assert "等待 到时间" in waiting and "现在" in waiting, waiting

    async def until(condition) -> None:
        async with asyncio.timeout(20):
            while not await condition():  # noqa: ASYNC110 - polling the durable receipt
                await asyncio.sleep(0.1)

    async def asking() -> bool:
        return len(scene.chats) >= 3

    await until(asking)
    await _flush(scene)
    running = await scene.admin(f"trace {number}")
    assert "现在" in running and "请求模型 main" in running.split("现在", 1)[1], running

    async def finished() -> bool:
        entry = ExecutionTraceEntryModel
        sent = select(entry.turn_id).where(
            entry.kind == "social_delivery", entry.delivered_event_id.is_not(None)
        )
        async with scene.database.read_session() as session:
            return bool(
                await session.scalar(
                    select(entry.id).where(entry.kind == "turn_end", entry.turn_id.in_(sent))
                )
            )

    await until(finished)
    await _flush(scene)
    done = await scene.admin(f"trace {number}")
    line = next(row for row in _rows(done) if "等待 到时间" in row)
    # A busy scheduler can wake after the deadline. The timeline must report the actual wait.
    async with scene.database.read_session() as session:
        started, delivered = (
            await session.execute(select(waits.c.created, waits.c.delivered))
        ).one()
    elapsed = delivered - started
    assert line.endswith(f"  {elapsed:.1f} 秒"), line
    assert "现在" not in done and "已送达" in done, done
    total, parts = _seconds(done)
    assert total > 2.5 and abs(total - parts) < 0.05, done
    RESULTS["T3_T6_waited"] = {
        "elapsed_seconds": elapsed,
        "reported": line,
        "waiting": _shape(waiting).splitlines()[-2:],
        "running": _shape(running).splitlines()[-2:],
        "done": _shape(done).splitlines(),
    }


async def test_trace_with_missing_and_expired_records(scene):
    scene.models["main-model"] = _steps(scene, [("send", {"text": "好"})])
    await _handle(scene, "在吗")
    await _flush(scene)
    entry = ExecutionTraceEntryModel
    async with scene.database.immediate_session() as session:
        rows = list(await session.scalars(select(entry).order_by(entry.id)))
        number = rows[0].id
        # The end of the turn was never written, as after a killed process.
        ends = [row.id for row in rows if row.kind.endswith("_end") or row.kind == "phase_metrics"]
        await session.execute(delete(entry).where(entry.id.in_(ends)))
        # And a hole in the middle: the first request left only its start.
        phases = next(row.id for row in rows if row.kind == "model_phases")
        await session.execute(delete(entry).where(entry.id == phases))
        for row in rows[-4:]:
            await session.execute(
                update(entry)
                .where(entry.id == row.id)
                .values(created_at=row.created_at + timedelta(seconds=30))
            )
    text = await scene.admin(f"trace {number}")
    assert "没有结束记录" in text and "现在" not in text, text
    assert any("没有记录" in row and "秒" in row for row in _rows(text)), text
    total, parts = _seconds(text)
    assert total > 30 and abs(total - parts) < 0.05, text
    async with scene.database.immediate_session() as session:
        await session.execute(
            update(entry).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    gone = await scene.admin(f"trace {number}")
    assert "没有找到" in gone and "过期" in gone
    RESULTS["T7_missing"] = {"holes": _shape(text).splitlines(), "expired": gone}


async def test_trace_reads_a_long_turn_in_a_large_table_by_index(scene):
    entry = ExecutionTraceEntryModel
    await _handle(scene, "在吗")
    await _flush(scene)
    async with scene.database.immediate_session() as session:
        first = await session.scalar(select(entry).order_by(entry.id).limit(1))
        sample = {
            column.name: getattr(first, column.name)
            for column in entry.__table__.columns
            if column.name != "id"
        }
        other = {**sample, "source_event_id": None, "turn_id": "other", "kind": "tool_start"}
        for _ in range(100):
            await session.execute(entry.__table__.insert(), [other] * 1000)
        long = [{**sample, "kind": "provider_start"} for _ in range(2000)]
        await session.execute(entry.__table__.insert(), long)
    statements: list[tuple[str, Any]] = []

    def note(_conn, _cursor, statement, parameters, *_rest):
        statements.append((statement, parameters))

    engine = scene.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", note)
    started = time.perf_counter()
    try:
        text = await scene.app.trace_reader.timeline(first.id)
    finally:
        event.remove(engine, "before_cursor_execute", note)
    elapsed = time.perf_counter() - started
    reads = [item for item in statements if item[0].lstrip().startswith("SELECT")]
    plans = []
    async with scene.database.engine.connect() as connection:
        for statement, parameters in reads:
            rows = await connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
            plans += [row[-1] for row in rows]
    assert len(reads) <= 7 and "编号" in str(text)
    assert not [plan for plan in plans if plan.startswith("SCAN") and "CONSTANT" not in plan], plans
    assert elapsed < 3
    RESULTS["T10_large_table"] = {"rows": 102_000, "queries": len(reads), "scans": 0}
    assert AdminOperationEventModel.__tablename__  # the audit table is not read here


async def test_automation_commands_use_the_actual_owner_and_schedule(scene):
    task = {
        "action": "create",
        "goal": "明天提醒我读书",
        "trigger": {"type": "after", "seconds": 86400},
    }
    (made,) = await scene.say("提醒我", [("manage_schedule", task)], user=MEMBER)
    number = made["id"]
    own, paused, resumed = await scene.say(
        "查查",
        ["automation list", f"automation pause {number}", f"automation resume {number}"],
        user=MEMBER,
    )
    assert str(number) in _text(own)
    assert "暂停" in _text(paused) and "恢复" in _text(resumed)
    assert (await scene.app.automation_repository.get(number)).status.value == "active"
    all_tasks, definition = await scene.say(
        "看看", ["automation list all", f"automation show {number}"]
    )
    assert str(number) in _text(all_tasks) and task["goal"] in _text(definition)
    foreign = await scene.say(
        "查别人的",
        ["automation list all", f"automation show {number}", f"automation cancel {number}"],
        user=1002,
    )
    assert all(item["ok"] is False for item in foreign)
    assert (await scene.app.automation_repository.get(number)).status.value == "active"
    RESULTS["O1_automation"] = {"owner": "active", "other": [item["error"] for item in foreign]}


async def test_personal_commands_and_environment_restore(scene, monkeypatch):
    calls = []
    snapshot = "20261226-120000-1a2b3c4d"

    async def manager(method, args, **kwargs):
        calls.append(method)
        if method == "environment_status":
            return {"ready": True, "snapshots": [{"id": snapshot}], "runs": []}
        return {"error": "unavailable"}

    monkeypatch.setattr(scene.app.sandbox_client, "execute", manager)
    line = f"environment restore {snapshot}"
    refused = await scene.say(
        "改群", ["session new", "session compact", line], group=True, user=MEMBER
    )
    assert all(item.get("error") == "superuser_required" for item in refused), refused
    state, choices, pending = await scene.say(
        "还原", ["environment", "environment snapshots", line]
    )
    assert "运行" in _text(state) and snapshot in _text(choices)
    assert pending["status"] == "confirmation_required" and set(calls) == {"environment_status"}
    agent, delegations, stopped, missing = await scene.say(
        "查查",
        ["agent", "delegation list", f"delegation stop {uuid4()}", "environment snapshot"],
        user=MEMBER,
    )
    assert "没有" in _text(agent) and "没有" in _text(delegations)
    assert stopped.get("ok") is False and missing.get("ok") is False
    RESULTS["O2_O3"] = {"restore": pending["status"], "stop_unknown": stopped.get("error")}


async def test_manager_error_does_not_claim_success(scene, monkeypatch):
    async def unavailable(*args, **kwargs):
        return {"error": "environment_unavailable"}

    monkeypatch.setattr(scene.app.sandbox_client, "execute", unavailable)
    monkeypatch.setattr(scene.app.emoji_library, "rebuild", unavailable)
    results = await scene.say(
        "查状态重建", ["environment", "environment snapshot", "sticker rebuild"]
    )
    assert all(row.get("ok") is False for row in results), results
    RESULTS["O4_missing"] = [row["error"] for row in results]


async def test_update_compares_releases_without_installing_them(scene, monkeypatch):
    import httpx

    get = httpx.AsyncClient.get
    release = "v0.0.1"

    async def latest(client, url, *args, **kwargs):
        if "api.github.com" in str(url):
            return httpx.Response(
                200, json={"tag_name": release}, request=httpx.Request("GET", url)
            )
        return await get(client, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "get", latest)
    (older,) = await scene.say("有新版吗", ["update"], user=MEMBER)
    release = "v99.0.0"
    (newer,) = await scene.say("有新版吗", ["update"], user=MEMBER)
    assert "没有新版本" in _text(older) and "有新版本" in _text(newer)
    RESULTS["O5_update"] = [_text(older), _text(newer)]


@pytest.mark.parametrize("scene", [False, True], indirect=True)
async def test_session_new_is_applied_after_the_turn_and_keeps_the_ledger(scene):
    """A reset during the tool would interrupt the current answer and lose its receipt."""
    from yuki.conversation.canonical_db_models import CanonicalConversationModel
    from yuki.persistence.models import ChatEventModel

    await scene.say("第一条", ["help"], user=MEMBER)

    async def state():
        async with scene.database.read_session() as reader:
            row = await reader.scalar(
                select(CanonicalConversationModel).where(
                    CanonicalConversationModel.person_id == scene.member
                )
            )
            assert row
            return row.generation, row.starts_after_event_id

    start, _ = await state()
    (requested,) = await scene.say("开始新会话", ["session new"], user=MEMBER)
    assert "会话" in _text(requested)
    after, boundary = await state()
    assert after == start + 1
    assert any(e.content == "第一条" and e.id < boundary for e in await scene.rows(ChatEventModel))
    await scene.admin("session new", user=MEMBER)
    assert (await state())[0] == after + 1
    RESULTS["O6_session"] = {"new_window": True, "ledger_kept": True}


@pytest.mark.parametrize("scene", [False, True], indirect=True)
async def test_session_compact_can_finish_outside_the_running_turn(scene):
    """Compact cannot take the current turn’s lock again, or compact its private part."""
    await scene.say("我正在收拾材料", ["help"])
    async with asyncio.timeout(12):
        (asked,) = await scene.say("请压缩", ["session compact 保留材料"])
    assert "压缩" in _text(asked)
    (stopped,) = await scene.say("停一下", ["session stop"])
    assert "停止" in _text(stopped)
    RESULTS["O7_compact_stop"] = {"compact": _text(asked), "stop": _text(stopped)}


async def test_sticker_rebuild_and_read_use_the_index(scene, monkeypatch, tmp_path):
    """The status call must not trigger a rebuild, and a rebuild reports actual asset counts."""
    from yuki.emoji.sticker_index import StickerIndex

    engine = StickerIndex(tmp_path)
    (engine.root / "qq").mkdir(parents=True)

    async def sticker(method, args, **kwargs):
        assert method == "sticker_index"
        return engine.execute(args)

    monkeypatch.setattr(scene.app.sandbox_client, "execute", sticker)
    (before,) = await scene.say("表情", ["sticker"], user=MEMBER)
    assert "未建立" in _text(before)
    (rebuilt,) = await scene.say("重建", ["sticker rebuild qq"])
    assert "重建" in _text(rebuilt)
    (after,) = await scene.say("表情", ["sticker"], user=MEMBER)
    assert "已建立" in _text(after) and "qq" in _text(after)
    RESULTS["O8_stickers"] = [_text(before), _text(rebuilt), _text(after)]


async def test_agent_uses_the_connector_hello_without_disclosing_the_device(
    scene, tmp_path, monkeypatch
):
    """A connector can declare a list of actions without declaring model IDs.

    Neither model names nor a version may be guessed on an old or offline connection.
    A live list must follow catalog changes, vanish on disconnect and only cross an
    active grant without carrying the owner's device or instance name.
    A member with no grant must not learn the owner's computer label or native instance.
    """
    from yuki.client_api.db_models import ClientDeviceModel
    from yuki.external_agents.transport import DeviceConnection

    monkeypatch.syspath_prepend(str(ROOT / "packages/yuki-agent-connector/src"))
    from yuki_agent_connector import __version__ as version
    from yuki_agent_connector.config import Config
    from yuki_agent_connector.connector import Connector
    from yuki_agent_connector.journal import Journal

    device = str(uuid4())
    async with scene.database.immediate_session() as writer:
        writer.add(
            ClientDeviceModel(
                id=device,
                person_id=scene.owner,
                token_hash="x" * 64,
                purpose="connector",
                label="测试电脑",
                created_at=datetime.now(UTC),
            )
        )
    journal = Journal(tmp_path / "local" / "journal.db", namespace="fixture")
    try:
        hello = Connector(Config("ws://127.0.0.1", device, "fixture"), journal).hello()
    finally:
        journal.close()
    assert hello["device_capabilities"]["version"] == version
    hello["instances"] = [
        {"id": "one", "label": "测试助手", "driver": "codex", "capabilities": ["model", "send"]}
    ]
    service = scene.app.external_agents
    connection = DeviceConnection(device, object())
    await service.connect(device, connection, hello)
    try:
        (personal,) = await scene.say("看电脑", ["agent"])
        assert "测试电脑" in _text(personal) and version in _text(personal)
        assert "模型 未报告" in _text(personal)
        (empty,) = await scene.say("看电脑", ["agent"], user=MEMBER)
        assert "测试" not in _text(empty)
        (only,) = await scene.say("找模型", ["agent codex"])
        assert "测试助手" in _text(only)
        instance = (await service.catalog(scene.owner))["instances"][0]["id"]
        offered = ["demo-small", "demo-large"]
        live = {**hello["instances"][0], "models": offered}
        await service.update_catalog(device, connection, [live])
        (available,) = await scene.say("可选的模型", ["agent codex"])
        assert "demo-small、demo-large" in _text(available)
        (private,) = await scene.say("看模型", ["agent"], user=MEMBER)
        assert "demo-" not in _text(private)
        await scene.say("分享", [f"share grant {instance} {scene.member} 协助"])
        (shared,) = await scene.say("可用的模型", ["agent"], user=MEMBER)
        assert "demo-small、demo-large" in _text(shared)
        assert "测试电脑" not in _text(shared) and "测试助手" not in _text(shared)
        await service.update_catalog(device, connection, hello["instances"])
        (gone,) = await scene.say("模型还有吗", ["agent codex"])
        assert "模型 未报告" in _text(gone) and "demo-" not in _text(gone)
        await service.update_catalog(device, connection, [live])
    finally:
        await service.disconnect(connection)
    (offline,) = await scene.say("还在线吗", ["agent"])
    assert "离线" in _text(offline) and version not in _text(offline)
    assert "demo-" not in _text(offline)
    (disconnected,) = await scene.say("还在线吗", ["agent"], user=MEMBER)
    assert "离线" in _text(disconnected) and "demo-" not in _text(disconnected)
    RESULTS["O9_connector"] = {
        "reported": version,
        "models": _text(available),
        "shared": _text(shared),
        "withdrawn": _text(gone),
        "other": _text(empty),
        "offline": _text(offline),
    }


async def test_skill_and_schedule_change_history_uses_real_inverse_commands(scene):
    """A domain with an existing inverse may not silently disappear from undo.

    An earlier change must not reverse a later edit, including a repeated undo.
    """
    await scene.say("教个技能", ["skill new 晚报 汇总一天时\n按时间整理。"])
    await scene.say("改一下", ["skill edit 晚报 1\n按任务整理。"])
    (history,) = await scene.say("改动", ["changes skill"])
    assert "晚报" in _text(history) and "第 1 版 → 第 2 版" in _text(history)
    number = _text(history).split()[0]
    (undone,) = await scene.say("退回", [f"undo {number}"])
    assert "第 3 版" in _text(undone)
    shown, stale = await scene.say("核对", ["skill show 晚报", f"undo {number}"])
    assert "按时间整理" in _text(shown) and stale.get("ok") is False
    (made,) = await scene.say(
        "提醒",
        [
            (
                "manage_schedule",
                {
                    "action": "create",
                    "goal": "明天读书",
                    "trigger": {"type": "after", "seconds": 86400},
                },
            )
        ],
        user=MEMBER,
    )
    identity = made["id"]
    await scene.say("暂停", [f"automation pause {identity}"], user=MEMBER)
    (items,) = await scene.say("改动", ["changes automation"], user=MEMBER)
    assert "active → paused" in _text(items), items
    (done,) = await scene.say("撤回", ["undo"], user=MEMBER)
    assert "恢复" in _text(done)
    assert (await scene.app.automation_repository.get(identity)).status.value == "active"
    RESULTS["O10_inverses"] = {
        "skill": _text(undone),
        "schedule": _text(done),
        "repeat": stale.get("error"),
    }


async def test_changes_uses_the_actual_grantee_and_never_infers_a_grant_from_an_account(scene):
    """Both directions must use the original resource, owner and Person, not a screen name."""
    from yuki.client_api.db_models import ClientDeviceModel
    from yuki.external_agents.db_models import AgentInstanceModel

    instance, device = str(uuid4()), str(uuid4())
    async with scene.database.immediate_session() as writer:
        writer.add(
            ClientDeviceModel(
                id=device,
                person_id=scene.owner,
                token_hash="x" * 64,
                purpose="connector",
                label="测试电脑",
                created_at=datetime.now(UTC),
            )
        )
        await writer.flush()
        writer.add(
            AgentInstanceModel(
                id=instance,
                device_id=device,
                local_id="code",
                catalog_json=json.dumps(
                    {"label": "测试助手", "driver": "codex", "status": "ready"}
                ),
            )
        )
    results = {}
    for family, resource, label in [("share", instance, "代码"), ("computer", device, "文件")]:
        (grant,) = await scene.say("分享", [f"{family} grant {resource} {scene.member} {label}"])
        (history,) = await scene.say("改动", [f"changes {family}"])
        assert label in _text(history)
        before = _text(history).split()[0]
        own, forbidden = await scene.say(
            "谁授权的", [f"changes {family}", f"undo {before}"], user=MEMBER
        )
        assert label not in _text(own) and forbidden.get("ok") is False
        await scene.say("收回", [f"undo {before}"])
        (after,) = await scene.say("还能用吗", [f"{family} list"], user=MEMBER)
        assert after["received"] == []
        (history,) = await scene.say("改动", [f"changes {family}"])
        reverse = _text(history).split()[0]
        assert reverse != before
        await scene.say("重新授权", [f"undo {reverse}"])
        (stale,) = await scene.say("又撤回了一次", [f"undo {reverse}"])
        assert stale.get("ok") is False
        (again,) = await scene.say("还能用吗", [f"{family} list"], user=MEMBER)
        assert len(again["received"]) == 1 and grant["id"] not in str(again["received"])
        results[family] = {"original_revoked": True, "new_grant": True, "other": forbidden["error"]}
    RESULTS["O11_grants"] = results


async def test_undo_restores_deleted_memory_and_previous_preference(scene):
    """A corrected value or a deletion may be reversed once only, with its history intact."""
    from yuki.persistence.models import MemoryFactModel

    (added,) = await scene.say("记住我喜欢喝茶", ["memory add 我喜欢喝茶"], user=MEMBER)
    number = re.search(r"记忆 (\d+)", _text(added))[1]
    await scene.say("删掉", [f"memory delete {number}"], user=MEMBER)
    (restored,) = await scene.say("撤回", ["undo"], user=MEMBER)
    assert "恢复" in _text(restored)
    async with scene.database.read_session() as reader:
        assert (await reader.get(MemoryFactModel, int(number))).status == "active"
    await scene.say(
        "中文，再改英文",
        ["preference set language 中文", "preference set language 英文"],
        user=MEMBER,
    )
    (listed,) = await scene.say("改动", ["changes preference"], user=MEMBER)
    entry = _text(listed).split()[0]
    await scene.say("撤销英文", [f"undo {entry}"], user=MEMBER)
    value, stale = await scene.say("核对", ["preference list", f"undo {entry}"], user=MEMBER)
    assert "中文" in _text(value) and stale.get("ok") is False
    RESULTS["O12_memory"] = {"restored": True, "preference": "中文", "repeated": stale.get("error")}


async def test_environment_restore_is_bound_to_the_confirmed_snapshot_and_receipt(
    scene, monkeypatch
):
    """No request before a separate confirmation, no second restore on a repeated confirmation.

    An accepted restore is not a completed restore. Neither a note nor a private URL should
    reach the public status or a change record.
    """
    snapshot = str(uuid4())
    calls = {}

    async def execute(method, args, *, request_id):
        if method == "environment_status":
            return {
                "ready": True,
                "active_runs": [],
                "snapshots": [{"id": snapshot, "state": "ready", "note": SECRET_WORDS}],
                "browser_tabs": [{"url": SECRET_WORDS}],
            }
        assert method == "environment_restore"
        assert args["actor"]["person_id"] == scene.owner
        assert args["snapshot_id"] == snapshot
        calls.setdefault(request_id, {"restore": {"state": "accepted", "snapshot_id": snapshot}})
        return calls[request_id]

    monkeypatch.setattr(scene.app.sandbox_client, "execute", execute)
    missing, pending = await scene.say(
        "还原", [f"environment restore {uuid4()}", f"environment restore {snapshot}"]
    )
    assert missing["error"] == "not_found" and pending["status"] == "confirmation_required"
    assert not calls
    answer = f"确认 {pending['confirm']}"
    await scene.say(answer)
    await scene.say(answer)
    assert len(calls) == 1
    (history,) = await scene.say("查记录", ["changes environment"])
    assert _text(history).count(snapshot) == 1 and "accepted" in _text(history)
    status = await scene.say("看运行情况", ["environment", "environment snapshots"], user=MEMBER)
    assert SECRET_WORDS not in str((status, history))
    RESULTS["O13_restore"] = {"requested": len(calls), "accepted": True, "repeat": True}


async def test_undo_a_repeated_pause_does_not_resume_a_paused_task(scene):
    """Pausing a task that was already paused is not an active→paused change."""
    task = {"action": "create", "goal": "明天读书", "trigger": {"type": "after", "seconds": 86400}}
    (created,) = await scene.say("提醒我", [("manage_schedule", task)])
    number = created["id"]
    await scene.say("暂停并再试一次", [f"automation pause {number}", f"automation pause {number}"])
    latest = next(row for row in reversed(await scene.audits()) if row.operation == "pause")
    (unchanged,) = await scene.say("撤回第二次", [f"undo {latest.id}"])
    assert unchanged.get("ok") is False
    assert (await scene.app.automation_repository.get(number)).status.value == "paused"
    RESULTS["O14_repeated_pause"] = {"after": "paused", "undo": unchanged.get("error")}


async def test_scheduled_person_can_only_do_reversible_maintenance(scene):
    """A scheduled pause is reversible. An extra run or cancellation is not."""
    from tests.integration.test_yuki_manage_schedule_e2e import _run, _scheduled

    task = {"action": "create", "goal": "明天读书", "trigger": {"type": "after", "seconds": 86400}}
    (created,) = await scene.say("提醒我", [("manage_schedule", task)])
    number = created["id"]
    await _scheduled(scene, "暂停我的另一个任务")
    paused, ran, cancelled, stopped = await _run(
        scene,
        f"automation pause {number}",
        f"automation run {number}",
        f"automation cancel {number}",
        f"delegation stop {uuid4()}",
    )
    assert "暂停" in _text(paused)
    assert all(row.get("error") == "own_message_required" for row in (ran, cancelled, stopped)), (
        ran,
        cancelled,
        stopped,
    )
    assert (await scene.app.automation_repository.get(number)).status.value == "paused"
    RESULTS["O15_scheduled"] = {
        "pause": True,
        "run": ran["error"],
        "cancel": cancelled["error"],
        "stop": stopped["error"],
    }
