"""Work 唤醒首请求的缓存布局：离线复现实验与对照（#845，保留现行路径，不改 src）。

依据 issue #845 第 4 条与 docs/architecture/Yuki-Agent操作系统与自主接续任务书-2026-12-15.md
§4 第 3 条。
结论见 docs/architecture/Yuki-Work唤醒首请求缓存布局实验-2026-12-15.md。

Main、Work、内建工作者、Social、WorkScheduler、Gemini 与 Responses 生产适配器、执行器、
诊断写入和 SQLite 都是真实的。只在 HTTP 边界脚本化模型回复，命令 Manager 是本地 Unix
socket 桩。运行资料的 current_time 由测试的虚拟时钟提供。不调用真实模型，没有付费请求。

先列情形（每个都跑 gemini 与 responses 两种协议）：

* L0  同一数据库快照与冻结时钟，两次重放同一次唤醒，首请求的 HTTP 请求体与 Host 协议项
      必须逐字节相同。第三次只把时钟推后一分钟，记录第一处差异。
* L1  无新聊天，上一激活只登记 wait。压缩后再测一次。
* L2  期间有插话。(a) 与 A 无关的闲聊 X 进入公共历史；(b) 插话纠正 A 的要求，前台用
      manage_task(resume, id, event_id) 交给 A，A 立即被唤醒。
* L3  同一回执更新。A 的 run_command 回执由 Manager 回报，从 running 结算为 succeeded。
* L4  增加回执。窗口未满时加一条；新增一条未决回执；一次加 24 条把窗口填满；窗口满后再加一条，
      最旧项滑出。
* L5  公共压缩（/ai compact），分别看 A 与 B。
* L6  交替处理其他 Work。同一会话有两个根 A、B，按 A→B→闲聊 X→A→B 唤醒。每次同时和同根
      上一请求、相邻请求、此前任意请求比较，不能只比相邻两次。
* L7  长间隔。30 天后唤醒，只记录位置，不推断服务端缓存是否仍在。
* L8  未配对精确恢复。唤醒中已付响应的调用未执行即中断，重开同一数据库后恢复。恢复请求只在
      原链末尾追加，原请求的字节不变，不重新购买原请求。
* 另外两项。A 委派五个内建子 Work，错峰交回，其中一个先 wait 再被唤醒，核对子项沿私有原链
  追加。授权撤回指遗忘一位无关人物，全库隐私代次前进，自动装配隐藏 context_note。
* 每个情形另核对它确实发生，否则实验什么也没量到：回执由未决转结算、窗口为 32 加未决、
  子项结果卡进入唤醒、撤回后 context_note 变化、压缩后旧 H 不再是前缀。

每次唤醒首请求记录以下内容，不存正文：
事件数量；段名序列与各段字节（system、history、runtime_context、unobserved_round、
material，material 再细分 header、execution_evidence[i]、tail，以及 host_other、
trigger、current_input）；与同根上一请求的第一处差异（段名、段内序号、偏移）；与上一链
收尾请求、同根上一请求、相邻请求、此前任意请求的共同前缀（字节、条目）；本地估算 token。
位置分 Host 协议项与真实协议序列化两套。真实协议序列化用 gemini 的 content/part 和
responses 的 input 项表示。

离线反事实只在抓到的请求上重排，再用同一个生产适配器重新序列化：
a1 运行资料整块后置；a2 只把 current_time 移到末尾；b 证据按稳定键升序，分 effect_key、
创建时间（窗口 32）和创建时间（不设上限）；c 只带与同根上次不同的证据项；d 删重复投影，
分别删与未观察轮同 effect_key 的证据项、删与根相同的 work_id 字段、两者都删；
e start_subtask 回执不强设 pending，按生产窗口规则重算证据。
四种布局与回执窗口策略分开比，分别是现行、仅移动态材料、工作期间固定会话公共前缀、逐根保留
公共边界。后两种装配为 H、当前 Work 稳定材料与已结算回执、边界后可见新聊天 X（原序、恰好
一次）、未决回执、未读工具结果、时间、本次触发。旧 H 逐字节仍是当前公共投影的前缀时才复用，
否则用最新合法组合。另记两行组合，不计入四种布局：逐根边界＋已结算回执按创建时间升序，
窗口 32 与不设上限各一行。
每个对照都核对是否丢失未决 effect_key、最新更新的 effect_key、补充要求、U 的原 effect_key。

失败情形（对现行行为的回归保护，必须通过）：

* F1  任一未决 effect_key 不在唤醒首请求中。
* F2  最新更新的回执不在唤醒首请求中。
* F3  已交给 A 的补充要求在之后某次唤醒中缺失，包括公共压缩之后。
* F4  重组唤醒缺少未观察轮，或其中调用不带原 effect_key。
* F5  journal 重发。Work 计量与实际请求、调用不符，或同一调用写出两份回执。
* F6  工具声明在主 Agent 请求之间变化。
* F7  私有材料出现在公共历史或普通聊天请求中，包括工作材料、未观察轮、context_note 原文。
* F8  L0 两次重放不逐字节相同。
* F9  L8 恢复请求换链、改写原请求的任何字节或重新购买；子项再次激活不沿原链追加。
* F10 离线重序列化与生产适配器实际发出的请求体不一致，测量方法失效。
* F11 仍有未完成子项时，唤醒首请求里既没有 start_subtask 回执，也没有任何未完成子项的 ID。
      每个对照方案也核对这一项。

另记 M1（只记录，不设门槛）：start_subtask 回执在子项全部交回后的 pending 与 Desktop 步骤
状态。e_started_settled 离线重算"该回执不强设 pending"时同一窗口规则下的证据。

F2 取整棵 Work 树最新更新的回执，不只取窗口内。F4 要求未观察轮每个调用的 effect_key
是该调用自己的原回执。产物另列 scenarios_missing，某个用例中途失败或未运行即不算通过。

位置、字节和反事实收益只写入产物，不设阈值。共同前缀若停在字母数字中间，就退到上一个
非字母数字字节之后，随机标识偶然同前缀不计。请求链 ID 由固定种子生成，回执的 effect_key
与生产一样随机排序，又能逐次复现。

产物是 test-results/work-wake-cache-layout-e2e.json，含 scenarios_passed、
all_scenarios_passed、源码修订号与 src 补丁摘要。即使断言失败也会写出，重复运行结果一致。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle
from tests.integration.test_work_foreground_e2e import _reopen
from tests.integration.test_work_wake_rebase_e2e import _strip
from tests.integration.test_work_wake_rule_e2e import _calls, _is_worker
from tests.support.canonical_identity import ensure_person
from tests.support.commands_and_chat_helpers import inbound
from tests.support.correctness_wire import KINDS
from tests.support.event_seed import seed_scoped_event
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.person_forget import delete_person
from tests.support.runtime_execution import make_child_executor, make_work_resumer
from tests.support.social_identity_cases import social_env
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.client_api.work_projection import public_step
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatMessage, ChatResponse
from yuki.identity.db_models import CanonicalPersonModel
from yuki.llm.base import LLMUnavailableError
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import estimate_request_tokens
from yuki.persistence.database import Database
from yuki.persistence.people_repository import PeopleRepository
from yuki.runtime.effect_outcomes import historical_evidence
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_control import WORK_CONTROL_NAMES
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import effects, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.services.turn_transcript import TurnTranscript

PROTOCOLS = ("gemini", "responses")
ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "work-wake-cache-layout-e2e.json"
RESULTS: dict[str, Any] = {}
HOUR = 3600
BASE = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
HISTORY = "HISTORY_FACT shared earlier discussion; " * 120
CHAT_X = "CHAT_X unrelated weekend plan; " * 20
NOTE_MARK = "PRIVATE_NOTE_A keep the vendor quote private"
SUPPLEMENT = "SUPPLEMENT_A also compare the shipping fee"
PUBLIC_CHECKPOINT = "PUBLIC_CHECKPOINT: the earlier shared discussion is summarised."
EXECUTION_CHECKPOINT = "EXECUTION_CHECKPOINT: unexpected in this experiment."
PRIVATE = ("work_current_material", "work_unobserved_tool_round", NOTE_MARK)
RUN = "00000000-0000-4000-8000-000000000845"
OTHER = "30001"
CHILDREN = range(1, 6)
UNROUND = '{"kind": "work_unobserved_tool_round"'
MATERIAL = '{"kind": "work_current_material"'
VARIANTS = (
    "cur",
    "a1",
    "a2",
    "b_key32",
    "b_created32",
    "b_created_all",
    "c_changed",
    "d_unobserved_dup",
    "d_root_work_id",
    "d_dedup",
    "e_started_settled",
    "L_dyn",
    "L_fix",
    "L_root",
    "L_root_b",
    "L_root_b_all",
)
BOUNDARY = ("L_fix", "L_root", "L_root_b", "L_root_b_all")


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    passed = sorted(
        f"{kind}:{name}"
        for kind, run in RESULTS.items()
        for name, ok in run.get("scenarios", {}).items()
        if ok
    )
    failed = sorted(
        f"{kind}:{name}"
        for kind, run in RESULTS.items()
        for name, ok in run.get("scenarios", {}).items()
        if not ok
    )
    # A test that crashed or was deselected registers nothing; that is not a pass.
    expected = (
        "L0_identical_replay",
        "L8_unpaired_exact_recovery",
        "story_evaluated",
        *(f"wake:{label}" for label in SCENARIOS),
    )
    missing = [
        f"{kind}:{name}"
        for kind in PROTOCOLS
        for name in expected
        if name not in RESULTS.get(kind, {}).get("scenarios", {})
    ]
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_work_wake_cache_layout_e2e.py",
                "issue": 845,
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch_sha256": hashlib.sha256(
                    subprocess.check_output(["git", "diff", "HEAD", "--", "src"], cwd=ROOT)
                ).hexdigest(),
                "unit": "UTF-8 bytes of Host message content / of sorted-key JSON per wire unit",
                "scenarios_passed": passed,
                "scenarios_failed": failed,
                "scenarios_missing": missing,
                "all_scenarios_passed": bool(passed) and not failed and not missing,
                "runs": RESULTS,
            },
            ensure_ascii=False,
            indent=1,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


class VirtualClock(datetime):
    """The runtime-context clock; history keeps the stored event times."""

    hours = 0.0

    @classmethod
    def now(cls, tz=None):
        return BASE + timedelta(hours=cls.hours)


def _text(messages) -> str:
    return "\n".join(message.content or "" for message in messages)


def _notes(label: str, count: int) -> ChatResponse:
    # Same slot and text: the visible short-note block stays byte-stable.
    return _calls(
        *(("set_short_note", {"slot": 1, "text": "stable"}, f"{label}-n{i}") for i in range(count))
    )


def _shown_event(messages, text: str) -> int:
    (identity,) = re.findall(r"(?m)^#(\d+)>" + re.escape(text), _text(messages))
    return int(identity)


class Story:
    """One Conversation, the production Main/Work stack, scripted HTTP model replies."""

    def __init__(self, database, tmp_path, kind, monkeypatch) -> None:
        self.database = database
        self.tmp_path = tmp_path
        self.kind = kind
        self.label = "seed"
        self.scripts: dict[str, list[Any]] = {}
        self.labels: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.raw: list[bytes] = []
        self.layouts: dict[str, tuple[tuple[ChatMessage, ...], ...]] = {}
        self.evidence: list[dict[str, Any]] = []
        self.roots: dict[str, str] = {}
        self.children: dict[int, str] = {}
        self.manager_calls: list[dict[str, Any]] = []
        self.answered: Counter[str] = Counter()
        self.calls: list[str] = []
        self.supplemented: dict[str, int] = {}
        # Seeded chain IDs: effect keys sort as randomly as production uuid4 keys,
        # yet identically run to run.
        chains = random.Random(845)
        monkeypatch.setattr(
            "yuki.services.turn_transcript.uuid4",
            lambda: uuid.UUID(int=chains.getrandbits(128), version=4),
        )
        # A whole-second origin: absolute wait times and deliveries keep fixed lengths.
        self.t0 = float(int(time.time()))
        VirtualClock.hours = 0.0
        monkeypatch.setattr("yuki.services.turn_execution.datetime", VirtualClock)
        finalize = TurnTranscript.finalize_initial

        def capture(transcript, public, host, current_inputs):
            self.layouts[transcript.chain_id] = (public, host, current_inputs)
            return finalize(transcript, public, host, current_inputs)

        monkeypatch.setattr(TurnTranscript, "finalize_initial", capture)
        evidence = WorkSession.execution_evidence

        async def record(session):
            window = await evidence(session)
            repository = session.control.repository
            identity = session.control.current["id"]
            lease = session.control.lease
            every = await repository.effect_evidence(lease, identity)
            pending = await repository.effect_evidence(lease, identity, only_unresolved=True)
            unfinished = await SubagentRepository(repository).unfinished(identity)
            async with repository.database.read_session() as reader:
                times = {
                    row.effect_key: (row.created, row.updated)
                    for row in await reader.execute(
                        select(effects.c.effect_key, effects.c.created, effects.c.updated).where(
                            effects.c.effect_key.in_([item["effect_key"] for item in every])
                        )
                    )
                }
            self.evidence.append(
                {
                    "work_id": identity,
                    "window": [item["effect_key"] for item in window],
                    "all": every,
                    "pending": [item["effect_key"] for item in pending],
                    "times": times,
                    "unfinished_subtasks": [row["work_id"] for row in unfinished],
                }
            )
            return window

        monkeypatch.setattr(WorkSession, "execution_evidence", record)

    def respond(self, request):
        kind = oracle(request)
        if kind != "main":
            self.labels.append(kind)
            text = PUBLIC_CHECKPOINT if kind == "public_compact" else EXECUTION_CHECKPOINT
            return ChatResponse(text, 0)
        label = self.label
        if _is_worker(request):
            text = _text(request.messages)
            (index,) = [i for i in CHILDREN if f"CHILD_GOAL_{i} " in text]
            label = f"child{index}"
        self.labels.append(label)
        queue = self.scripts.get(label) or []
        if not queue:
            return ChatResponse("NO_REPLY", 0)
        item = queue.pop(0)
        response = item(request) if callable(item) else item
        for call in response.tool_calls:
            self.answered[label] += call.function.name not in WORK_CONTROL_NAMES
            self.calls.append(call.id)
        return response

    async def open(self) -> None:
        self.env = await social_env(self.database, self.tmp_path)
        async with self.database.immediate_session() as writer:
            (await writer.get(CanonicalPersonModel, self.env.person)).is_superuser = True
        self.provider = FakeLLMProvider(self.respond)
        self.settings = make_settings(
            self.database.url,
            runtime_work_enabled=True,
            enabled_groups_csv="20001",
            subagents_enabled=True,
        )
        self.router = self.env.router
        harness = build_harness(self.database, self.settings, self.provider)
        await self._bind(harness, self.env.service)

    async def _bind(self, harness, service) -> None:
        bind_main_contract(harness, self.tmp_path)
        chat = harness.processor._chat
        chat._tools.social_service = service
        service.runtime_config = chat._runtime_config
        self.wire = Wire(self.database, self.provider, self.kind)
        await self.wire.__aenter__()
        transport = self.wire.client._transport
        handler = transport.handler

        def keep_raw(request):
            self.raw.append(request.content)
            return handler(request)

        transport.handler = keep_raw
        chat.runtime.runner._models = self.wire.executor
        self.harness, self.chat = harness, chat
        self.repository = WorkRepository(self.database)
        self.sandbox = chat._tools.sandbox_client
        self.executor = make_child_executor(
            self.repository,
            chat=chat,
            config=chat._runtime_config,
            runner=chat.runtime.runner,
            load_tools=chat.runtime.runner.main_contract.definitions,
            sandbox_client=self.sandbox,
            sandbox_tasks=self.sandbox.tasks,
        )

    async def close(self) -> None:
        await self.wire.__aexit__(None, None, None)
        self.sent += self.wire.sent
        self.wire.sent = []

    async def reopen(self) -> None:
        await self.close()
        await self.database.close()
        self.database = Database(self.database.url)
        harness, self.router = _reopen(self.database, self.settings, self.provider, self.env)
        await self._bind(harness, harness.processor._chat._tools.social_service)

    def scheduler(self) -> WorkScheduler:
        chat = self.chat
        resumer = make_work_resumer(
            self.repository,
            ledger=self.harness.ledger,
            scopes=chat._conversation_scopes,
            turns=chat._turn_coordinator,
            router=self.router,
            config=chat._runtime_config,
            generate_self=chat.generate_self_initiative,
            generate_wakeup=chat.generate_main_agent_wakeup,
            bindings=chat.runtime.bindings,
            concurrency=chat._concurrency,
            settings=self.harness.settings,
        )
        scheduler = WorkScheduler(self.repository, resumer.resume, chat_admission_enabled=True)
        scheduler._last_reclaim = time.monotonic()
        return scheduler

    def wait(self, hours: float, call: str) -> ChatResponse:
        """Wait until ten minutes before the planned delivery, as an absolute time."""
        due = datetime.fromtimestamp(self.t0 + hours * HOUR - 600, UTC).isoformat()
        return _calls(("wait", {"for": [{"at": due}]}, call))

    def plan(self, label: str, hours: float, script) -> None:
        VirtualClock.hours = hours
        self.label = label
        self.scripts[label] = list(script)

    async def turn(self, label: str, hours: float, text: str, *script) -> None:
        self.plan(label, hours, script)
        await self.harness.processor.handle(chained(self.env, text, label), MemorySender())

    async def command(self, label: str, hours: float, text: str) -> None:
        self.plan(label, hours, ())
        env = self.env
        message = replace(
            inbound(text, message_id=label, user_id="10001", group_id="20001"),
            bot_user_id="80001",
            person_id=env.person,
            space_id=env.space,
            conversation_id=env.context.conversation_id,
            presence_id=env.presence,
        )
        await self.harness.processor.handle(message, MemorySender())

    async def wake(self, label: str, hours: float, *script) -> int:
        self.plan(label, hours, script)
        delivered = await WorkWaitRepository(self.repository).deliver_due(
            now=self.t0 + hours * HOUR
        )
        await self.scheduler().drain_once()
        return delivered

    async def drain(self, label: str, hours: float, *script) -> None:
        self.plan(label, hours, script)
        await self.scheduler().drain_once()

    @property
    def requests_sent(self) -> int:
        return len(self.sent) + len(self.wire.sent)

    async def child(self, index: int, hours: float, *, deliver: bool = False) -> None:
        VirtualClock.hours = hours
        if deliver:
            assert (
                await WorkWaitRepository(self.repository).deliver_due(now=self.t0 + hours * HOUR)
                == 1
            )
        await self.executor.run(self.children[index])

    async def works(self) -> list[dict[str, Any]]:
        async with self.database.read_session() as reader:
            return [dict(row) for row in (await reader.execute(select(work))).mappings()]

    async def subtask_steps(self) -> list[dict[str, Any]]:
        """Each start_subtask receipt as the Desktop step and as Work evidence see it."""
        async with self.database.read_session() as reader:
            rows = [dict(row) for row in (await reader.execute(select(effects))).mappings()]
        return [
            {
                "effect_key": row["effect_key"],
                "status": public_step(row, b"845")["status"],
                "subtask_id": public_step(row, b"845")["detail"].get("subtask_id"),
                "pending": historical_evidence(
                    json.loads(row["receipt_json"]), state=row["state"], kind=row["kind"]
                ).get("pending"),
            }
            for row in rows
            if json.loads(row["receipt_json"]).get("invocation", {}).get("tool_id")
            == "start_subtask"
        ]

    async def effect_keys(self) -> list[str]:
        async with self.database.read_session() as reader:
            return list(await reader.scalars(select(effects.c.effect_key)))

    async def manager(self, reader, writer) -> None:
        try:
            self.manager_calls.append(json.loads(await reader.readline()))
            receipt = {"run_id": RUN, "status": "running", "pending": True}
            writer.write(json.dumps(receipt).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def settle_run(self) -> None:
        await self.sandbox.tasks.receive(
            {
                "request_id": self.manager_calls[0]["request_id"],
                "run_id": RUN,
                "result": {"run_id": RUN, "status": "succeeded", "pending": False, "exit_code": 0},
            }
        )

    async def revoke(self, hours: float) -> None:
        """Forget an unrelated person: the database-wide privacy generation advances."""
        VirtualClock.hours = hours
        async with self.database.immediate_session() as writer:
            await ensure_person(writer, OTHER)
        await seed_scoped_event(
            self.env.service.writer,
            scope=ConversationScope.private("80001", OTHER),
            origin_key="other-person",
            sender_user_id=OTHER,
            direction="inbound",
            content="unrelated",
        )
        assert await delete_person(PeopleRepository(self.database), OTHER)


# --------------------------------------------------------------------------- capture


def _parts(layout) -> list[tuple[str, ChatMessage]]:
    """Host protocol items of a composed first request, named by their content prefix."""
    public, host, current = layout
    parts: list[tuple[str, ChatMessage]] = []
    for message in public[:-1]:
        system = message.role in {"system", "developer"} and all(
            name == "system" for name, _ in parts
        )
        parts.append(("system" if system else "history", message))
    for index, message in enumerate(host):
        content = (message.content or "").lstrip()
        name = (
            "runtime_context"
            if index == 0 and content.startswith("<runtime_context>")
            else "unobserved_round"
            if content.startswith(UNROUND)
            else "material"
            if content.startswith(MATERIAL)
            else "host_other"
        )
        parts.append((name, message))
    parts.append(("trigger", public[-1]))
    parts.extend(("current_input", message) for message in current)
    return parts


def _material(parts) -> dict[str, Any] | None:
    found = [json.loads(m.content) for name, m in parts if name == "material"]
    return found[0] if found else None


def _material_message(message: ChatMessage, value: dict[str, Any]) -> ChatMessage:
    return replace(message, content="\n\n" + json.dumps(value, ensure_ascii=False) + "\n\n")


def _material_pieces(content: str) -> list[tuple[str, int, int]]:
    """Contiguous byte spans of header, execution_evidence[i] and tail in the material message.

    Each evidence span owns the ", " that follows it, so a difference at an item boundary
    belongs to that item.
    """
    value = json.loads(content)
    items = [json.dumps(item, ensure_ascii=False) for item in value["execution_evidence"]]
    key = '"execution_evidence": ['
    start = content.index(key + ", ".join(items) + "]") + len(key)
    pieces = [("material.header", 0, len(content[:start].encode()))]
    cursor = start
    for index, item in enumerate(items):
        begin = len(content[:cursor].encode())
        cursor += len(item) + (2 if index < len(items) - 1 else 0)
        pieces.append((f"material.evidence[{index}]", begin, len(content[:cursor].encode())))
    pieces.append(("material.tail", pieces[-1][2], len(content.encode())))
    return pieces


def _common(a: bytes, b: bytes) -> int:
    """Common prefix, backed off to the last non-alphanumeric byte when it stops mid-word.

    Random identifiers sometimes share a leading character; such a partial match is
    neither a token match nor reproducible, so it never counts.
    """
    count = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        count += 1
    if count < min(len(a), len(b)):
        while count and chr(a[count - 1]).isalnum():
            count -= 1
    return count


def _host_prefix(a, b) -> dict[str, Any]:
    units = size = 0
    seen: Counter[str] = Counter()
    for (name, left), (_, right) in zip(a, b, strict=False):
        position = seen[name]
        seen[name] += 1
        if (left.role, left.content) == (right.role, right.content):
            units += 1
            size += len((left.content or "").encode())
            continue
        offset = (
            _common((left.content or "").encode(), (right.content or "").encode())
            if left.role == right.role
            else 0
        )
        first: dict[str, Any] = {"segment": name, "index": position, "offset": offset}
        if name == "material":
            for piece, begin, end in _material_pieces(left.content or ""):
                if begin <= offset < end or piece == "material.tail":
                    first.update(piece=piece, piece_offset=offset - begin)
                    break
        return {"units": units, "bytes": size + offset, "first": first}
    return {"units": units, "bytes": size, "first": None}


def _wire_units(kind: str, body: dict[str, Any]) -> list[tuple[str, str]]:
    """The provider sequence: fixed head, then gemini role/part or responses input items."""
    body = _strip(body)
    head = (
        ("systemInstruction", "tools", "toolConfig")
        if kind == "gemini"
        else (
            "instructions",
            "tools",
            "tool_choice",
        )
    )
    units = [(key, body[key]) for key in head if key in body]
    if kind == "gemini":
        for index, content in enumerate(body["contents"]):
            units.append((f"contents[{index}].role", content["role"]))
            units.extend(
                (f"contents[{index}].parts[{part}]", value)
                for part, value in enumerate(content["parts"])
            )
    else:
        units.extend((f"input[{index}]", item) for index, item in enumerate(body["input"]))
    return [
        (label, json.dumps(value, ensure_ascii=False, sort_keys=True)) for label, value in units
    ]


def _unit_text(serialized: str) -> str | None:
    value = json.loads(serialized)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        content = value.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list) and content and isinstance(content[0], dict):
            return content[0].get("text")
    return None


def _wire_prefix(a, b, parts) -> dict[str, Any]:
    units = size = 0
    for (label, left), (_, right) in zip(a, b, strict=False):
        if left == right:
            units += 1
            size += len(left.encode())
            continue
        offset = _common(left.encode(), right.encode())
        text = _unit_text(left)
        segment = next((name for name, m in parts if text and m.content == text), None)
        if label in {"systemInstruction", "instructions"}:
            segment = "system"
        return {
            "units": units,
            "bytes": size + offset,
            "first": {"unit": label, "offset": offset, "segment": segment or label},
        }
    return {"units": units, "bytes": size, "first": None}


def _segments(parts) -> list[list[Any]]:
    out: list[list[Any]] = []
    for name, message in parts:
        size = len((message.content or "").encode())
        if out and out[-1][0] == name:
            out[-1][1] += 1
            out[-1][2] += size
        else:
            out.append([name, 1, size])
    return out


class Serializer:
    """The production adapters' own payload builders, used offline (no HTTP)."""

    def __init__(self, kind: str) -> None:
        cls, _, _ = KINDS[kind]
        self.kind = kind
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: None))
        self.adapter = cls(
            base_url="https://wire.invalid",
            api_key="synthetic",
            timeout_seconds=2,
            max_retries=0,
            client=self.client,
        )

    def units(self, request, messages) -> list[tuple[str, str]]:
        payload = self.adapter._build_payload(replace(request, messages=tuple(messages)))
        return _wire_units(self.kind, payload)


# --------------------------------------------------------------------------- analysis


def _captures(story: Story, roots: dict[str, str]) -> list[dict[str, Any]]:
    """Every composed first request of a chain (chat turns, Work starts and wakes, workers)."""
    out = []
    seen: set[str] = set()
    for index, item in enumerate(story.sent):
        request = item["request"]
        chain = request.request_chain_id
        layout = story.layouts.get(chain)
        if layout is None or chain in seen or oracle(request) != "main":
            continue
        seen.add(chain)
        public, host, current = layout
        # F10 precondition: the captured split is exactly the request that was sent.
        assert request.messages == (*public[:-1], *host, public[-1], *current), index
        parts = _parts(layout)
        label = story.labels[index]
        material = _material(parts)
        root = (
            label
            if label.startswith("child")
            else roots.get(material["work_id"])
            if material
            else label[len("start") :]
            if label.startswith("start")
            else None
        )
        wake = material is not None and root in roots.values()
        record = None
        if wake:
            keys = [entry["effect_key"] for entry in material["execution_evidence"]]
            record = next(
                r
                for r in reversed(story.evidence)
                if r["work_id"] == material["work_id"] and r["window"] == keys
            )
        out.append(
            {
                "index": index,
                "label": label,
                "root": root,
                "wake": wake,
                "request": request,
                "body": item["body"],
                "parts": parts,
                "material": material,
                "record": record,
            }
        )
    return out


def _unobserved_calls(parts) -> list[tuple[str, str | None]]:
    return [
        (call["call_id"], call.get("effect_key"))
        for name, message in parts
        if name == "unobserved_round"
        for call in json.loads(message.content)["calls"]
    ]


def _unobserved_keys(parts) -> list[str | None]:
    return [key for _, key in _unobserved_calls(parts)]


def _latest(record) -> str:
    """The most recently updated receipt of the whole Work tree, not only of the window."""
    return max(record["times"], key=lambda key: (record["times"][key][1], key))


def _replace_part(parts, name, message) -> list[tuple[str, ChatMessage]]:
    return [(n, message if n == name else m) for n, m in parts]


def _runtime_split(message: ChatMessage) -> tuple[ChatMessage, ChatMessage]:
    content = message.content or ""
    head, rest = content.split("<runtime_context>\n", 1)
    body, tail = rest.split("\n</runtime_context>", 1)
    state = json.loads(body)
    clock = {"current_time": state.pop("current_time")}

    def block(value):
        return replace(
            message,
            content=head
            + "<runtime_context>\n"
            + json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            + "\n</runtime_context>"
            + tail,
        )

    return block(state), block(clock)


def _with_evidence(parts, material, evidence, *, strip_work_id=False):
    value = dict(material)
    value["execution_evidence"] = [
        {
            k: v
            for k, v in item.items()
            if not (strip_work_id and k == "work_id" and v == material["work_id"])
        }
        for item in evidence
    ]
    (message,) = [m for n, m in parts if n == "material"]
    return _replace_part(parts, "material", _material_message(message, value))


def _boundary_layout(cap, boundary, *, settled_order=None, unlimited=False):
    """H (if still a byte prefix) + stable material/settled receipts + X + dynamic tail."""
    parts = cap["parts"]
    history = [(n, m) for n, m in parts if n in {"system", "history"}]
    current = [(m.role, m.content) for _, m in history]
    valid = boundary is not None and current[: len(boundary)] == boundary
    head = history[: len(boundary)] if valid else history
    # The message that started this Work is its own input, not new chat after H. H at
    # the start ended just before it; take it in its history rendering.
    start = f"PROJECT_{cap['root']}:"
    if len(history) > len(head) and start in (history[len(head)][1].content or ""):
        head = history[: len(head) + 1]
    fresh = [("x_chat", m) for _, m in history[len(head) :]]
    material = cap["material"]
    record = cap["record"]
    pending = set(record["pending"])
    source = record["all"] if unlimited else material["execution_evidence"]
    settled = [item for item in source if item["effect_key"] not in pending]
    if settled_order is not None:
        settled = sorted(settled, key=settled_order)
    open_items = [item for item in material["execution_evidence"] if item["effect_key"] in pending]
    (message,) = [m for n, m in parts if n == "material"]
    stable = ("material", _material_message(message, {**material, "execution_evidence": settled}))
    tail: list[tuple[str, ChatMessage]] = []
    if open_items:
        block = {"kind": "work_pending_evidence", "execution_evidence": open_items}
        tail.append(("pending_evidence", _material_message(message, block)))
    for name in ("host_other", "unobserved_round", "runtime_context", "trigger", "current_input"):
        tail.extend((n, m) for n, m in parts if n == name)
    return [*head, stable, *fresh, *tail], valid, current


def _variant(name, cap, previous, state) -> list[tuple[str, ChatMessage]]:
    parts = cap["parts"]
    if not cap["wake"]:
        return parts
    material, record = cap["material"], cap["record"]
    evidence = material["execution_evidence"]
    times = record["times"]
    if name == "cur":
        return parts
    if name == "a1":
        runtime = [p for p in parts if p[0] == "runtime_context"]
        return [p for p in parts if p[0] != "runtime_context"] + runtime
    if name == "a2":
        (runtime,) = [m for n, m in parts if n == "runtime_context"]
        rest, clock = _runtime_split(runtime)
        return [*_replace_part(parts, "runtime_context", rest), ("runtime_clock", clock)]
    if name == "b_key32":
        return _with_evidence(parts, material, sorted(evidence, key=lambda i: i["effect_key"]))
    if name == "b_created32":
        order = sorted(evidence, key=lambda i: (times[i["effect_key"]][0], i["effect_key"]))
        return _with_evidence(parts, material, order)
    if name == "b_created_all":
        order = sorted(record["all"], key=lambda i: (times[i["effect_key"]][0], i["effect_key"]))
        return _with_evidence(parts, material, order)
    if name == "c_changed":
        before = (
            {json.dumps(i, sort_keys=True) for i in previous["material"]["execution_evidence"]}
            if previous is not None and previous["wake"]
            else set()
        )
        changed = [i for i in evidence if json.dumps(i, sort_keys=True) not in before]
        return _with_evidence(parts, material, changed)
    if name == "e_started_settled":
        # As if start_subtask receipts were not forced pending: the same production
        # window (32 most recently updated plus every unresolved item), recomputed.
        started = {i["effect_key"] for i in record["all"] if i.get("tool") == "start_subtask"}
        items = [
            {**i, "pending": False} if i["effect_key"] in started else i for i in record["all"]
        ]
        recent = sorted(
            items, key=lambda i: (times[i["effect_key"]][1], i["effect_key"]), reverse=True
        )[:32]
        unresolved = sorted(
            (i for i in items if i["effect_key"] in set(record["pending"]) - started),
            key=lambda i: i["effect_key"],
        )
        merged = list({i["effect_key"]: i for i in [*recent, *unresolved]}.values())
        return _with_evidence(parts, material, merged)
    if name.startswith("d_"):
        seen = set(_unobserved_keys(parts)) if name != "d_root_work_id" else set()
        kept = [i for i in evidence if i["effect_key"] not in seen]
        return _with_evidence(parts, material, kept, strip_work_id=name != "d_unobserved_dup")
    if name == "L_dyn":
        order = (
            "system",
            "history",
            "material",
            "host_other",
            "unobserved_round",
            "runtime_context",
            "trigger",
            "current_input",
        )
        return [p for n in order for p in parts if p[0] == n]
    key = "session" if name == "L_fix" else cap["root"]
    stable = name.startswith("L_root_b")
    order = (lambda i: (times[i["effect_key"]][0], i["effect_key"])) if stable else None
    assembled, valid, current = _boundary_layout(
        cap, state.get((name, key)), settled_order=order, unlimited=name == "L_root_b_all"
    )
    state.setdefault("valid", {})[(name, cap["label"])] = valid
    if not valid:
        state[(name, key)] = current
    return assembled


def _losses(cap, parts) -> list[str]:
    text = _text(m for _, m in parts)
    record = cap["record"]
    lost = []
    if any(key not in text for key in record["pending"]):
        lost.append("pending_effect_key")
    # A rebased wake opens a new chain: a window receipt left out is nowhere in context.
    if any(key not in text for key in record["window"]):
        lost.append("window_receipt")
    # Subtasks still running must leave some trace: a start_subtask receipt or an id.
    if record["unfinished_subtasks"] and not (
        '"tool": "start_subtask"' in text
        or any(identity in text for identity in record["unfinished_subtasks"])
    ):
        lost.append("unfinished_subtask_trace")
    if _latest(record) not in text:
        lost.append("latest_updated_effect_key")
    if SUPPLEMENT in _text(m for _, m in cap["parts"]) and SUPPLEMENT not in text:
        lost.append("supplement")
    if any(key and key not in text for key in _unobserved_keys(cap["parts"])):
        lost.append("unobserved_effect_key")
    if text.count("CHAT_X") != _text(m for _, m in cap["parts"]).count("CHAT_X"):
        lost.append("chat_not_exactly_once")
    return lost


async def _analyse(story: Story, scenarios: dict[str, list[str]]) -> dict[str, Any]:
    serializer = Serializer(story.kind)
    caps = _captures(story, {identity: name for name, identity in story.roots.items()})
    checks: dict[str, Any] = {}
    # F10: offline serialization equals what the production adapter sent.
    checks["offline_serialization_matches_wire"] = all(
        serializer.units(c["request"], c["request"].messages) == _wire_units(story.kind, c["body"])
        for c in caps
    )
    # F6: one tool declaration digest across Main (non-worker) requests.
    tools = {
        hashlib.sha256(json.dumps(item["body"].get("tools"), sort_keys=True).encode()).hexdigest()
        for item, label in zip(story.sent, story.labels, strict=True)
        if not label.startswith("child") and oracle(item["request"]) == "main"
    }
    checks["tool_declarations_digests"] = len(tools)
    # F7: no private material in any public history or plain chat request.
    leaks = []
    for c in caps:
        history = _text(m for n, m in c["parts"] if n == "history")
        if any(marker in history for marker in PRIVATE):
            leaks.append(c["label"])
        if c["root"] is None and any(marker in _text(c["request"].messages) for marker in PRIVATE):
            leaks.append(c["label"])
    # The public compaction input is public history too.
    compactions = [
        item
        for item, label in zip(story.sent, story.labels, strict=True)
        if label == "public_compact"
    ]
    leaks.extend(
        "public_compact"
        for item in compactions
        if any(marker in _text(item["request"].messages) for marker in PRIVATE)
    )
    checks["public_compactions_seen"] = len(compactions)
    checks["private_material_leaks"] = leaks

    transformed: dict[str, list[tuple[list, list]]] = {name: [] for name in VARIANTS}
    state: dict[Any, Any] = {}
    for c in caps:
        boundary = [(m.role, m.content) for n, m in c["parts"] if n in {"system", "history"}]
        if c["label"] == "startA":
            for name in BOUNDARY:
                state[(name, "session" if name == "L_fix" else "A")] = boundary
        if c["label"] == "startB":
            for name in BOUNDARY[1:]:
                state[(name, "B")] = boundary
    wakes = []
    for position, c in enumerate(caps):
        previous = next(
            (p for p in reversed(caps[:position]) if p["root"] == c["root"] and c["root"]), None
        )
        for name in VARIANTS:
            parts = _variant(name, c, previous, state)
            units = serializer.units(c["request"], [m for _, m in parts])
            transformed[name].append((parts, units))
        if not c["wake"]:
            continue
        before = caps.index(previous) if previous is not None else None
        record = c["record"]
        text = _text(c["request"].messages)
        unobserved = _unobserved_calls(c["parts"])
        receipts = {item["effect_key"] for item in record["all"]}
        invariants = {
            "F1_pending_present": all(key in text for key in record["pending"]),
            "F2_latest_present": _latest(record) in text,
            "F3_supplement_present": c["index"] < story.supplemented.get(c["root"], len(story.sent))
            or SUPPLEMENT in text,
            # The original receipt of that very call, not merely some key.
            "F4_unobserved_with_keys": bool(unobserved)
            and all(
                key is not None and key in receipts and key.endswith(":" + call_id)
                for call_id, key in unobserved
            ),
            "F7_history_private_free": c["label"] not in leaks,
        }
        closing = None
        if previous is not None:
            chain = previous["request"].request_chain_id
            closing_index = max(
                i
                for i, item in enumerate(story.sent)
                if item["request"].request_chain_id == chain and oracle(item["request"]) == "main"
            )
            closing = story.sent[closing_index]
        adjacent = caps[position - 1] if position else None
        variants = {}
        for name in VARIANTS:
            parts, units = transformed[name][position]
            row: dict[str, Any] = {
                "bytes": sum(len((m.content or "").encode()) for _, m in parts),
                "wire_bytes": sum(len(u.encode()) for _, u in units),
                "estimated_tokens": estimate_request_tokens(
                    replace(c["request"], messages=tuple(m for _, m in parts))
                ),
                "losses": _losses(c, parts),
            }
            if before is not None:
                prev_parts, prev_units = transformed[name][before]
                row["prev_root"] = {
                    "host": _host_prefix(parts, prev_parts),
                    "wire": _wire_prefix(units, prev_units, parts),
                }
            if adjacent is not None:
                row["adjacent_wire_bytes"] = _wire_prefix(
                    units, transformed[name][position - 1][1], parts
                )["bytes"]
            row["best_any_wire_bytes"] = max(
                (
                    _wire_prefix(units, other[1], parts)["bytes"]
                    for other in transformed[name][:position]
                ),
                default=0,
            )
            if name in BOUNDARY:
                row["boundary_reused"] = state["valid"][(name, c["label"])]
                row["x_chat_bytes"] = sum(
                    len((m.content or "").encode()) for n, m in parts if n == "x_chat"
                )
            if before is not None and previous["wake"]:
                # The material compared alone, as the issue compared its two evidence lists.
                (mine,) = [m.content or "" for n, m in parts if n == "material"]
                (theirs,) = [
                    m.content or "" for n, m in transformed[name][before][0] if n == "material"
                ]
                row["material_prefix_bytes"] = _common(mine.encode(), theirs.encode())
            variants[name] = row
        evidence = c["material"]["execution_evidence"]
        entry = {
            "label": c["label"],
            "root": c["root"],
            "scenarios": scenarios.get(c["label"], []),
            "events": {
                "history_messages": sum(n == "history" for n, _ in c["parts"]),
                "evidence": len(evidence),
                "evidence_pending": len(record["pending"]),
                "receipts_total": len(record["all"]),
                "unobserved_calls": len(unobserved),
                "current_inputs": sum(n == "current_input" for n, _ in c["parts"]),
                "unfinished_subtasks": len(record["unfinished_subtasks"]),
                # Subtask ids the wake request names anywhere (only a count is kept).
                "subtask_ids_named": sum(i in text for i in story.children.values()),
                "subtask_ids_named_outside_evidence": sum(
                    i in _text(m for n, m in c["parts"] if n != "material")
                    for i in story.children.values()
                ),
            },
            "segments": _segments(c["parts"]),
            "evidence_bytes": [len(json.dumps(i, ensure_ascii=False).encode()) for i in evidence],
            "evidence_alignment": _alignment(evidence, previous),
            "material_keys_changed": sorted(
                key
                for key in {*c["material"], *previous["material"]} - {"execution_evidence"}
                if c["material"].get(key) != previous["material"].get(key)
            )
            if previous is not None and previous["wake"]
            else [],
            "invariants": invariants,
            "variants": variants,
        }
        if closing is not None:
            # The closing request's own messages, named after the first request's segments.
            names = [n for n, _ in previous["parts"]]
            closing_parts = [
                (names[i] if i < len(names) else "appended", m)
                for i, m in enumerate(closing["request"].messages)
            ]
            entry["prev_close"] = {
                "host": _host_prefix(c["parts"], closing_parts),
                "wire": _wire_prefix(
                    _wire_units(story.kind, c["body"]),
                    _wire_units(story.kind, closing["body"]),
                    c["parts"],
                ),
                "messages_extend_first_request": closing["request"].messages[
                    : len(previous["parts"])
                ]
                == previous["request"].messages,
            }
        wakes.append(entry)
    await serializer.client.aclose()
    return {"wakes": wakes, "checks": checks, "summary": _summary(wakes)}


def _alignment(evidence, previous) -> list[list[int]]:
    """Runs [new_start, old_start, length] of identical evidence items (0-based)."""
    if previous is None or not previous["wake"]:
        return []
    old = [json.dumps(i, sort_keys=True) for i in previous["material"]["execution_evidence"]]
    runs: list[list[int]] = []
    for index, item in enumerate(json.dumps(i, sort_keys=True) for i in evidence):
        if item not in old:
            continue
        where = old.index(item)
        if runs and runs[-1][0] + runs[-1][2] == index and runs[-1][1] + runs[-1][2] == where:
            runs[-1][2] += 1
        else:
            runs.append([index, where, 1])
    return runs


def _summary(wakes: list[dict[str, Any]]) -> dict[str, Any]:
    """Per variant: total wire bytes and bytes after the best earlier prefix (local proxy)."""
    out = {}
    for name in VARIANTS:
        total = sum(w["variants"][name]["wire_bytes"] for w in wakes)
        reused = sum(w["variants"][name]["best_any_wire_bytes"] for w in wakes)
        same_root = sum(
            w["variants"][name].get("prev_root", {}).get("wire", {}).get("bytes", 0) for w in wakes
        )
        out[name] = {
            "material_prefix_bytes": sum(
                w["variants"][name].get("material_prefix_bytes", 0) for w in wakes
            ),
            "x_chat_bytes": sum(w["variants"][name].get("x_chat_bytes", 0) for w in wakes),
            "estimated_tokens": sum(w["variants"][name]["estimated_tokens"] for w in wakes),
            "wire_bytes": total,
            "best_prefix_bytes": reused,
            "after_best_prefix_bytes": total - reused,
            "prev_root_prefix_bytes": same_root,
            "wakes_with_losses": sum(bool(w["variants"][name]["losses"]) for w in wakes),
        }
    return out


# --------------------------------------------------------------------------- scenarios

START_A = "PROJECT_A: compare the vendor quotes every hour."
NOTE = {"next_steps": [{"text": NOTE_MARK, "refs": ["goal"]}]}
SCENARIOS = {
    "A1": ["A_first_wake"],
    "A2": ["L1_no_new_chat"],
    "B1": ["B_first_wake", "L6_A_to_B"],
    "A3": ["L2a_chat_X", "L6_B_X_to_A"],
    "B2": ["L6_A_to_B"],
    "A4": ["L6_B_to_A"],
    "A5": ["L4_one_receipt_window_open"],
    "A6": ["L4_one_pending_receipt"],
    "A7": ["L3_same_receipt_updated"],
    "A8": ["L4_bulk_fills_window"],
    "A9": ["L4_one_receipt_window_full"],
    "A10": ["child_return"],
    "A11": ["child_return", "L2a_chat_X"],
    "A12": ["child_return"],
    "A13": ["child_return", "L2a_chat_X"],
    "A14": ["child_return_after_child_wake"],
    "A15": ["L2b_supplement_correction"],
    "A16": ["authorization_revocation"],
    "A17": ["L5_public_compaction"],
    "A18": ["L1_after_compaction"],
    "A19": ["L7_long_interval"],
    "B3": ["L5_public_compaction", "L6_back_to_B", "L7_long_interval"],
}


def _start(label: str, goal: str) -> ChatResponse:
    return _calls(("manage_task", {"action": "start", "goal": goal}, f"{label}-begin"))


def _finish(index: int) -> ChatResponse:
    result = {"action": "finish", "result": f"CHILD_RESULT_{index}"}
    return _calls(("manage_task", result, f"child{index}-finish"))


async def _begin(story: Story, *, children: bool) -> None:
    await story.turn(
        "seed", 0, "Please record this.", _calls(("send", {"text": HISTORY}, "seed-history"))
    )
    spawn = (
        _calls(
            *(
                ("start_subtask", {"goal": f"CHILD_GOAL_{i} inspect vendor {i}"}, f"startA-c{i}")
                for i in CHILDREN
            )
        ),
    )
    await story.turn(
        "startA",
        0.1,
        START_A,
        _start("startA", "PROJECT_A compare vendor quotes"),
        _notes("startA", 6),
        _calls(("manage_task", {"action": "update", "note": NOTE}, "startA-note")),
        *(spawn if children else ()),
        story.wait(1, "startA-wait"),
    )
    rows = await story.works()
    (root,) = [row for row in rows if row["parent_work_id"] is None]
    story.roots["A"] = root["id"]
    workers = sorted(
        (r for r in rows if r["parent_work_id"] == root["id"]), key=lambda r: r["goal"]
    )
    story.children = {index: row["id"] for index, row in zip(CHILDREN, workers, strict=False)}


async def _story(story: Story) -> None:
    s = story
    await _begin(s, children=True)
    s.scripts["child1"] = [s.wait(15.5, "child1-wait"), _finish(1)]
    for index in (2, 3, 4, 5):
        s.scripts[f"child{index}"] = [_finish(index)]
    await s.child(1, 0.15)
    await s.turn(
        "startB",
        0.2,
        "PROJECT_B: track the parcel delivery every few hours.",
        _start("startB", "PROJECT_B track the parcel"),
        _notes("startB", 3),
        s.wait(3, "startB-wait"),
    )
    s.roots["B"] = next(
        r["id"] for r in await s.works() if r["parent_work_id"] is None and r["id"] != s.roots["A"]
    )
    assert await s.wake("A1", 1, s.wait(2, "A1-wait")) == 1
    assert await s.wake("A2", 2, s.wait(4, "A2-wait")) == 1
    assert await s.wake("B1", 3, s.wait(5, "B1-wait")) == 1
    await s.turn(
        "X1", 3.5, "Anyone up for a hike this weekend?", _calls(("send", {"text": CHAT_X}, "X1"))
    )
    assert await s.wake("A3", 4, s.wait(6, "A3-wait")) == 1
    assert await s.wake("B2", 5, s.wait(1000, "B2-wait")) == 1
    assert await s.wake("A4", 6, _notes("A4", 1), s.wait(7, "A4-wait")) == 1
    run = _calls(("run_command", {"command": "python -i", "tty": True}, "A5-run"))
    assert await s.wake("A5", 7, run, s.wait(8, "A5-wait")) == 1
    assert await s.wake("A6", 8, s.wait(9, "A6-wait")) == 1
    VirtualClock.hours = 8.5
    await s.settle_run()
    assert await s.wake("A7", 9, _notes("A7", 24), s.wait(10, "A7-wait")) == 1
    assert await s.wake("A8", 10, _notes("A8", 1), s.wait(11, "A8-wait")) == 1
    assert await s.wake("A9", 11, s.wait(12, "A9-wait")) == 1
    for step, index in enumerate((2, 3, 4, 5)):
        await s.child(index, 11.5 + step)
        if step % 2:
            # Group chat keeps going while A works (more X behind the boundary).
            chat = f"CHAT_X{step} dinner menu and seating; " * 30
            await s.turn(
                f"X{step + 1}",
                11.6 + step,
                "Any dinner ideas?",
                _calls(("send", {"text": chat}, f"X{step + 1}")),
            )
        label = f"A{10 + step}"
        assert await s.wake(label, 12 + step, s.wait(13 + step + (step == 3), f"{label}-wait")) == 1
    await s.child(1, 15.5, deliver=True)
    assert await s.wake("A14", 17, s.wait(18, "A14-wait")) == 1

    def forward(request):
        event = _shown_event(request.messages, SUPPLEMENT)
        arguments = {"action": "resume", "id": s.roots["A"], "event_id": event}
        return _calls(("manage_task", arguments, "S1-forward"))

    await s.turn("S1", 17.5, SUPPLEMENT, forward)
    s.supplemented["A"] = s.requests_sent
    await s.drain("A15", 17.6, s.wait(19, "A15-wait"))
    await s.revoke(18.5)
    assert await s.wake("A16", 19, s.wait(20, "A16-wait")) == 1
    await s.command("compact", 19.5, "/ai compact")
    assert await s.wake("A17", 20, s.wait(21, "A17-wait")) == 1
    assert await s.wake("A18", 21, s.wait(741, "A18-wait")) == 1
    assert await s.wake("A19", 741, s.wait(5000, "A19-wait")) == 1
    assert await s.wake("B3", 1000, s.wait(5000, "B3-wait")) == 1


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Unix socket Manager")
@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_wake_first_request_layout_story(database, tmp_path, kind, monkeypatch):
    """L1-L7, A/B, five staggered children, revocation, compaction; F1-F7, F9 (child), F10."""
    story = Story(database, tmp_path, kind, monkeypatch)
    await story.open()
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        story.sandbox.socket = Path(folder) / "manager.sock"
        async with await asyncio.start_unix_server(story.manager, str(story.sandbox.socket)):
            try:
                await _story(story)
            finally:
                await story.close()
    analysis = await _analyse(story, SCENARIOS)
    run = RESULTS.setdefault(kind, {"scenarios": {}})
    rows = await story.works()
    meters = {
        name: {
            "model_requests": row["model_requests"],
            "requests_sent": sum(
                label == f"start{name}" or re.fullmatch(f"{name}\\d+", label) is not None
                for label in story.labels
            ),
            "tool_calls": row["tool_calls"],
            "business_calls_answered": sum(
                count
                for label, count in story.answered.items()
                if label == f"start{name}" or re.fullmatch(f"{name}\\d+", label)
            ),
        }
        for name, identity in story.roots.items()
        for row in rows
        if row["id"] == identity
    }
    keys = await story.effect_keys()
    duplicated = sorted(
        call for call in story.calls if sum(key.endswith(":" + call) for key in keys) > 1
    )
    child = [i for i, label in enumerate(story.labels) if label == "child1"]
    first, woken = (story.sent[i]["request"] for i in child[:2])
    child_units = [_wire_units(kind, story.sent[i]["body"]) for i in child[:2]]
    checks = analysis["checks"]
    checks.update(
        meters=meters,
        duplicated_receipts=duplicated,
        child_chain={
            "same_chain": first.request_chain_id == woken.request_chain_id,
            "messages_extend": woken.messages[: len(first.messages)] == first.messages,
            "wire_units_extend": child_units[1][: len(child_units[0])] == child_units[0],
            "appended_messages": len(woken.messages) - len(first.messages),
        },
        prev_close_equals_prev_root=all(
            w["prev_close"]["host"]["bytes"] == w["variants"]["cur"]["prev_root"]["host"]["bytes"]
            for w in analysis["wakes"]
            if "prev_close" in w
        ),
    )
    run["story"] = analysis
    labels = [w["label"] for w in analysis["wakes"]]
    for wake in analysis["wakes"]:
        run["scenarios"][f"wake:{wake['label']}"] = all(wake["invariants"].values())
    run["scenarios"]["F5_meters_and_receipts"] = not duplicated and all(
        m["model_requests"] == m["requests_sent"]
        and m["tool_calls"] == m["business_calls_answered"]
        for m in meters.values()
    )
    run["scenarios"]["F6_tool_declarations"] = checks["tool_declarations_digests"] == 1
    run["scenarios"]["F7_private_material"] = (
        not checks["private_material_leaks"] and checks["public_compactions_seen"] > 0
    )
    run["scenarios"]["F9_child_original_chain"] = all(
        checks["child_chain"][key] for key in ("same_chain", "messages_extend", "wire_units_extend")
    )
    run["scenarios"]["F10_offline_serialization"] = checks["offline_serialization_matches_wire"]
    # The previous chain only appended to its first request, so a prefix measured
    # against that first request is the prefix against its closing request.
    run["scenarios"]["previous_chain_appends_only"] = all(
        w["prev_close"]["messages_extend_first_request"]
        for w in analysis["wakes"]
        if "prev_close" in w
    )
    # The experiment measured each situation only if the situation actually happened.
    by = {w["label"]: w for w in analysis["wakes"]}
    run["scenarios"]["setup:L3_receipt_settled"] = len(story.manager_calls) == 1 and (
        by["A6"]["events"]["evidence_pending"] == by["A7"]["events"]["evidence_pending"] + 1
    )
    run["scenarios"]["setup:L4_window_full"] = all(
        by[label]["events"]["evidence"] == 32 + by[label]["events"]["evidence_pending"]
        for label in ("A8", "A9")
    )
    run["scenarios"]["setup:child_result_cards"] = all(
        by[f"A{n}"]["events"]["current_inputs"] >= 2 for n in range(10, 15)
    )
    run["scenarios"]["setup:revocation_hides_note"] = by["A16"]["material_keys_changed"] == [
        "context_note"
    ]
    # M1 (recorded, not a gate): how the start_subtask receipts read once every
    # subtask has returned, as Work evidence and as the Desktop step.
    steps = await story.subtask_steps()
    started = {step["effect_key"] for step in steps}
    checks["subtask_steps_after_all_returned"] = [
        {"pending": s["pending"], "status": s["status"], "links_subtask": bool(s["subtask_id"])}
        for s in steps
    ]
    checks["wakes_with_started_subtask_pending"] = sum(
        bool(started & set(record["pending"])) for record in story.evidence
    )
    # F11: while a subtask is unfinished, the wake request keeps some trace of it.
    run["scenarios"]["F11_unfinished_subtask_trace"] = all(
        "unfinished_subtask_trace" not in w["variants"]["cur"]["losses"] for w in analysis["wakes"]
    )
    run["scenarios"]["setup:compaction_breaks_old_H"] = not any(
        by[label]["variants"]["L_root"]["boundary_reused"] for label in ("A17", "B3")
    )
    # Registered last: every story scenario above was evaluated.
    run["scenarios"]["story_evaluated"] = labels == list(SCENARIOS)

    assert labels == list(SCENARIOS), labels
    failed = {k: v for k, v in run["scenarios"].items() if not v}
    assert not failed, (failed, checks, [w["invariants"] for w in analysis["wakes"]])
    assert checks["prev_close_equals_prev_root"], analysis["wakes"]


async def _replay_from(story: Story, snapshot: Path, label: str, hours: float, *script):
    shutil.rmtree(story.tmp_path)
    shutil.copytree(snapshot, story.tmp_path)
    story.database = Database(story.database.url)
    harness, story.router = _reopen(story.database, story.settings, story.provider, story.env)
    await story._bind(harness, harness.processor._chat._tools.social_service)
    raw = len(story.raw)
    try:
        await story.drain(label, hours, *script)
        index = next(
            i for i, item in enumerate(story.wire.sent) if oracle(item["request"]) == "main"
        )
        item = story.wire.sent[index]
        layout = story.layouts[item["request"].request_chain_id]
        return {"raw": story.raw[raw + index], "parts": _parts(layout), "body": item["body"]}
    finally:
        await story.close()
        await story.database.close()


@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_identical_snapshot_replays_are_byte_identical(database, tmp_path, kind, monkeypatch):
    """L0, F8: same database snapshot and frozen clock give the same first wake request."""
    story = Story(database, tmp_path, kind, monkeypatch)
    await story.open()
    try:
        await _begin(story, children=False)
        assert await story.wake("A1", 1, story.wait(2, "A1-wait")) == 1
        delivered = await WorkWaitRepository(story.repository).deliver_due(now=story.t0 + 2 * HOUR)
        assert delivered == 1
    finally:
        await story.close()
    await story.database.close()
    snapshot = tmp_path.parent / f"{tmp_path.name}-snapshot"
    shutil.copytree(tmp_path, snapshot)
    replays = [
        await _replay_from(story, snapshot, "A2", hours, story.wait(3, "A2-wait"))
        for hours in (2, 2, 2 + 1 / 60)
    ]
    shutil.rmtree(snapshot)
    same, later = replays[1], replays[2]
    units = [_wire_units(kind, replay["body"]) for replay in replays]
    result = {
        "raw_body_sha256_equal": replays[0]["raw"] == same["raw"],
        "raw_body_bytes": len(same["raw"]),
        "host_equal": [(m.role, m.content) for _, m in replays[0]["parts"]]
        == [(m.role, m.content) for _, m in same["parts"]],
        "clock_plus_one_minute": {
            "host": _host_prefix(later["parts"], same["parts"]),
            "wire": _wire_prefix(units[2], units[1], later["parts"]),
            "host_bytes": sum(len((m.content or "").encode()) for _, m in later["parts"]),
        },
    }
    run = RESULTS.setdefault(kind, {"scenarios": {}})
    run["L0"] = result
    run["scenarios"]["L0_identical_replay"] = (
        result["raw_body_sha256_equal"] and result["host_equal"]
    )
    assert run["scenarios"]["L0_identical_replay"], result


@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_unpaired_recovery_only_appends_to_the_original_chain(
    database, tmp_path, kind, monkeypatch
):
    """L8, F9: the paid response's calls run after reopen; its request bytes stay unchanged."""
    story = Story(database, tmp_path, kind, monkeypatch)
    await story.open()
    try:
        await _begin(story, children=False)
        assert await story.wake("A1", 1, story.wait(2, "A1-wait")) == 1
        coordinator = story.chat.runtime.runner._tool_coordinator
        execute = coordinator.execute_batch
        stopped: list[str] = []

        async def interrupt(*args, **kwargs):
            if story.label == "A2" and not stopped:
                stopped.append(story.label)
                raise LLMUnavailableError("fixture stop before the paid calls run")
            return await execute(*args, **kwargs)

        monkeypatch.setattr(coordinator, "execute_batch", interrupt)
        assert await story.wake("A2", 2, _notes("A2", 2), story.wait(3, "A2-wait")) == 1
        assert stopped == ["A2"]
        await story.reopen()
        await retry_due_now(story.database)
        await story.scheduler().drain_once()
    finally:
        await story.close()
    rows = await story.works()
    keys = await story.effect_keys()
    paid, recovered = (story.sent[i] for i, label in enumerate(story.labels) if label == "A2")
    original, resumed = paid["request"], recovered["request"]
    before, after = _wire_units(kind, paid["body"]), _wire_units(kind, recovered["body"])
    # Original messages stay as they are; the recovered pair follows as continuation items.
    appended = [
        type(item).__name__ + (f":{item.role}" if isinstance(item, ChatMessage) else "")
        for item in (*resumed.messages[len(original.messages) :], *resumed.continuation_items)
    ]
    (row,) = [r for r in rows if r["id"] == story.roots["A"]]
    result = {
        "same_chain": original.request_chain_id == resumed.request_chain_id,
        "messages_extend": resumed.messages[: len(original.messages)] == original.messages,
        "wire_units_extend": after[: len(before)] == before,
        "wire_units": [len(before), len(after)],
        "appended": appended,
        "appended_runtime_context": any(
            (m.content or "").lstrip().startswith("<runtime_context>")
            for m in resumed.messages[len(original.messages) :]
        ),
        "calls_once": [sum(k.endswith(":" + c) for k in keys) for c in ("A2-n0", "A2-n1")],
        "model_requests": row["model_requests"],
        "requests_sent": sum(
            label == "startA" or re.fullmatch(r"A\d+", label) is not None for label in story.labels
        ),
    }
    run = RESULTS.setdefault(kind, {"scenarios": {}})
    run["L8"] = result
    run["scenarios"]["L8_unpaired_exact_recovery"] = (
        result["same_chain"]
        and result["messages_extend"]
        and result["wire_units_extend"]
        and not result["appended_runtime_context"]
        and result["calls_once"] == [1, 1]
        and result["model_requests"] == result["requests_sent"]
    )
    assert run["scenarios"]["L8_unpaired_exact_recovery"], result
