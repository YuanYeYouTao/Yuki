"""#924: a parent never completes over a child's result its model has not seen.

Failure cases, written before the change. P is the parent Work, A and B its children: a
delegation to a native Agent on a device, or Yuki's own worker.

U1  P accepts complete (by ``finish`` or by a plain final text) while its child runs, so
    its completion is deferred. The child's result arrives. Failure: P completes and no
    model request ever carries the result; or the result is shown more than once.
    P may itself be a worker.
U2  P has read the result and ends again. Failure: P does not end ``completed``, or any
    later scheduler pass buys another request.
U3  The result arrives while the model is still producing the ending of the same round.
    Failure: that ending is committed over the unread result.
U4  Two children return one after the other: each result must be shown, one request each.
    They return together: a byte cutoff splits results that fit one model request,
    or joining them overflows a small model even though either would fit alone.
    Failure: the later result overtakes the first, a card is truncated, lost, shown
    twice or marked consumed off-request. A large result followed by the signal of
    its own wait fits together, but the signal is deferred or buys an extra request.
    At the capacity boundary, the pair fits only if the wake's runtime context is
    omitted. Selecting both before that context is added must not fail a Work whose
    complete requests can each fit one card. Both cards must reach the parent once.
    Without a token limit, two result images fit separately but together exceed
    the request's frame count or encoded bytes. Failure: suspension, either card
    detached from its pixels, lost or reordered, or a split when both quotas fit.
U5  P waits for something else. Failure: a result wakes P early, in either order:
    a. P waits all(A, B) and A returns;
    b. A returns while the model is producing ``wait(B)``, so the wait is settled over an
       unread result. The wait must stay active and be the accepted decision.
U6  The worker only pauses (its notice says ``suspended``). Failure: P buys a request
    instead of completing. (A worker that waits is W1/W2 in test_work_wake_rule_e2e.)
U7  Nobody has to be asked: a. P cancelled the child itself, then finishes; b. P fails
    with the result unread; c. P was cancelled while deferred and the result comes later.
    Failure: one more request, or P leaves its terminal state.
    d. The counterpart: the native turn was interrupted by someone else. P did not do
    that, so it is a returned result and is shown once.
U8  A background command P owns ends normally. Failure: its completion notice buys a
    request instead of letting the accepted completion settle.
U9  The result and P's completion race. Failure: a lost result or a second question.
    a. The result is committed before, after or together with P's settlement.
    b. The process restarts after the result is stored and before P is settled again,
       with P still queued or already in an activation.
    c. The worker's ending is committed and the process dies before its result reaches
       P's mailbox (two transactions). P is re-settled in that gap. Failure: P completes,
       and the result that maintenance publishes afterwards is never read.
U10 (#709) Another Work resumes the delegation after its first result reached P unread.
    Failure: P asks about a delegation it no longer owns, or receives the resumed run's
    result; the resumer does not receive it.
U11 Settlement cost. Failure: the statements of a completion grow with the number of
    children, or a query scans runtime_work, runtime_work_inputs or runtime_subagents.
U12 A running ACP delegation speaks in public before it ends (``acp_message``,
    ``acp_preview``). Those are events, not a returned result. Failure: P is asked while
    the delegation still runs, or more than once after it has really ended.

Boundary: real group ingress, Main, Work control, worker executor, WorkScheduler,
SubagentRepository.maintain and SQLite, and the bridge suite's TLS device WebSocket with
its protocol double (U12: the real connector and an ACP Agent process). Only model
replies are scripted (no paid call). A request "shows" a result when the exact card of
the child's ``worker-result`` notice is in its messages.

Artifact: ``test-results/unread-subtask-result/<scenario>.json`` with labels, states and
counts only, written even when an assertion fails, reproducible run to run.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
from base64 import b64encode
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, select, update
from tests.conftest import MemorySender, make_settings
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_acp_connector_delegation_e2e import connected_acp, traced, until
from tests.integration.test_delegation_next_result_e2e import Device, Scene, _source
from tests.integration.test_external_agent_bridge import accepted_work, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_foreground_receipt_e2e import _checkpoint
from tests.integration.test_send_image_separately import png
from tests.integration.test_work_completion_lookup_e2e import start
from tests.integration.test_work_foreground_e2e import _reopen
from tests.support.runtime_execution import make_child_executor
from tests.support.work_deployment import redeploy

from yuki.domain.messages import ChatMessage, ChatResponse, ToolCall, ToolFunction
from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import ModelCapacity, estimate_request_tokens, message_token_cost
from yuki.persistence.database import Database
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.sandbox.task_repository import SandboxTaskRepository

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "unread-subtask-result"
WORKER_MARK = '"cwd": "/workspace/tasks/'
DEFERRED = ["waiting_external", "work_owned_execution_pending"]
COMPLETED = ["completed", "completed"]
GOAL = "整理巡检结果"


def finish(key: str, result: str = "已交出") -> tuple[str, dict[str, Any], str]:
    return "manage_task", {"action": "finish", "result": result}, key


class Script(FakeLLMProvider):
    """Scripted decisions for P and, separately, for Yuki's workers.

    A step is a reply or an async callable that returns one, so a fact can arrive while
    the model is producing that very reply. An exhausted script answers with a plain
    final text; the request count shows it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.steps: list[Any] = []
        self.worker_steps: list[Any] = []
        self.entered: list[Any] = []
        self.results: dict[str, Any] = {}
        self.unscripted = 0

    async def _complete(self, request):
        worker = any(WORKER_MARK in (item.content or "") for item in request.messages)
        steps = self.worker_steps if worker else self.steps
        if not worker:
            self.entered.append(request)
            self.results.update(scene._tool_results(request))
        self.requests.append(request)
        if not steps:
            self.unscripted += 1
            return ChatResponse("好的。", 0)
        step = steps.pop(0)
        value = await step() if callable(step) else step
        if isinstance(value, str):
            return ChatResponse(value, 0)
        calls = value if isinstance(value, list) else [value]
        return ChatResponse(
            "",
            0,
            tool_calls=tuple(
                ToolCall(key, ToolFunction(name, json.dumps(arguments)))
                for name, arguments, key in calls
            ),
        )


class Stage(Scene):
    """The next-result scene, for a parent that ends before its children return."""

    def __init__(self, name, bridge, database, provider, peer):
        super().__init__(name, bridge, database, None, None, provider, provider, peer)
        self.facts = {"scenario": name, **_source(), "timeline": [], "checks": {}}
        self.facts["activations"] = []
        self.facts["deliveries"] = []
        self.executor = None
        self.assemble()

    def assemble(self, **settings_overrides) -> None:
        """Build the application over this database, as a process start does."""
        settings = make_settings(
            self.database.url,
            runtime_work_enabled=True,
            enabled_groups_csv="20001",
            subagents_enabled=True,
            **settings_overrides,
        )
        self.harness, self.router = _reopen(self.database, settings, self.provider, self.bridge.env)
        chat = self.harness.processor._chat
        redeploy(chat, subagents_enabled=True, external_agents=self.bridge.service)
        runner = chat.runtime.runner
        self.executor = make_child_executor(
            WorkRepository(self.database),
            chat=chat,
            config=chat._runtime_config,
            runner=runner,
            load_tools=runner.main_contract.definitions,
        )

    # ---- facts -------------------------------------------------------------------

    async def state(self, label: str = "P") -> list[str | None]:
        (row,) = await self.rows(work, work.c.id == self.labels[label])
        return [row["state"], row["reason"]]

    async def cards(self, label: str) -> list[str]:
        """The exact result cards ``label`` has returned, as its notices carry them."""
        return [
            json.loads(row["payload_json"])["text"]
            for row in sorted(await self.rows(inputs), key=lambda item: item["id"])
            if row["source_key"].startswith(f"worker-result:{self.labels[label]}:")
        ]

    async def shown(self, label: str) -> list[int]:
        """Per request of P: how many times that request first adds a card of ``label``.

        A request repeats its own chain, so a card counts where its occurrences grow.
        """
        cards = await self.cards(label)
        added = []
        seen = 0
        for request in self.provider.entered:
            text = "\n".join(str(item.content or "") for item in request.messages)
            count = sum(text.count(card) for card in cards)
            added.append(max(0, count - seen))
            seen = max(seen, count)
        return added

    async def record(self, step: str) -> dict[str, Any]:
        facts: dict[str, Any] = {
            "step": step,
            "requests": len(self.provider.entered),
            "states": {label: await self.state(label) for label in sorted(self.labels)},
            "shown": {
                label: sum(await self.shown(label)) for label in sorted(self.labels) if label != "P"
            },
            "unread_results": sorted(
                item["child"]
                for item in await self.mailbox()
                if item["kind"] == "result" and item["state"] in {"pending", "staged"}
            ),
        }
        self.facts["timeline"].append(facts)
        return facts

    # ---- driving -----------------------------------------------------------------

    async def open(self, *delegations: str, end: Any, middle: tuple[Any, ...] = ()) -> None:
        """A group request: P delegates each label, runs ``middle`` and ends by ``end``."""
        if self.peer is not None:
            self.instance, _ = await directory(self.bridge)
        self.provider.steps = [
            start(GOAL, "parent"),
            *(
                (
                    "start_subtask",
                    {
                        "goal": f"检查{label}",
                        "executor": {"agent": self.instance},
                        "cwd": f"/{label}",
                    },
                    label,
                )
                for label in delegations
            ),
            *middle,
            end,
        ]
        handled = await self.harness.processor.handle(
            scene._group(self.bridge.env, GOAL, "parent"), MemorySender()
        )
        assert handled.reason == "chat", handled
        assert not self.provider.steps
        await settled(self.bridge)
        await self.know(*delegations)

    async def know(self, *delegations: str) -> None:
        """Learn the IDs P's own tool results named, and each delegation's operation."""
        self.labels["P"] = self.provider.results["parent"]["id"]
        for label in delegations:
            self.labels[label] = self.provider.results[label]["id"]
            (row,) = await self.rows(
                AgentOperationModel.__table__,
                AgentOperationModel.work_id == self.labels[label],
                AgentOperationModel.action == "prompt",
            )
            self.ops[label] = row["id"]

    async def returns(self, label: str, status: str = "completed", length: int = 1) -> None:
        """The native turn of ``label`` ends."""
        await self.peer.fact(
            self.ops[label],
            "completed",
            {"status": status, "text": f"{label} 的结果" * length},
        )

    def returning(self, *labels: str, then: Any):
        """A step whose reply is still being produced when ``labels`` return."""

        async def step():
            await settled(self.bridge)
            await self.know(*labels)
            for label in labels:
                await self.returns(label)
            return then(self) if callable(then) else then

        return step

    def spawn(self, coroutine) -> asyncio.Task[Any]:
        """Run beside P, in a context of its own as a scheduler task is."""
        return asyncio.create_task(coroutine, context=contextvars.Context())

    async def finish(self, status: str = "passed") -> None:
        self.facts.pop("deliveries")
        if "P" in self.labels:
            await self.record("end")
            self.facts["shown_per_request"] = {
                label: await self.shown(label) for label in sorted(self.labels) if label != "P"
            }
        self.facts.update(
            status=status,
            model_requests=len(self.provider.entered),
            unscripted_finals=self.provider.unscripted,
        )
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{self.name}.json").write_text(
            json.dumps(self.facts, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )


@asynccontextmanager
async def _staged(request, database, bridge, peer):
    name = re.sub(r"[^a-z0-9]+", "-", request.node.name.removeprefix("test_")).strip("-")
    s = Stage(name, bridge, database, Script(), peer)
    failed = request.session.testsfailed
    try:
        yield s
    finally:
        await s.finish("failed" if request.session.testsfailed > failed else "passed")


@pytest.fixture
async def stage(request, database, bridge):
    peer = await Device(bridge).start()
    try:
        async with _staged(request, database, bridge, peer) as s:
            yield s
    finally:
        await peer.close()


@pytest.fixture
async def acp_stage(request, database, bridge, tmp_path, monkeypatch):
    """The device is the real connector, driving a real ACP Agent process."""
    async with (
        connected_acp(bridge, tmp_path, monkeypatch) as (instance, project, trace),
        _staged(request, database, bridge, None) as s,
    ):
        s.instance, s.project, s.trace = instance["id"], project, trace
        yield s


async def _quiet(s: Stage, passes: int = 2) -> None:
    """U2: every existing driver runs again; none of them buys a request."""
    before = len(s.provider.entered)
    for _ in range(passes):
        await SubagentRepository(WorkRepository(s.database)).maintain(None)
        await s.tick("quiet")
        await s.drain("quiet")
    assert len(s.provider.entered) == before, s.facts["timeline"]


async def _reads_once_and_ends(s: Stage, *labels: str, requests: int = 1) -> None:
    """The next activation shows each unread result once; P then ends for good (U1, U2)."""
    for label in labels:
        assert sum(await s.shown(label)) == 0
    s.provider.steps = [
        [("send", {"text": "结果已核对"}, "report"), finish(f"finish-{uuid4().hex[:6]}", "核对完")]
    ]
    asked = await s.drain("result_arrived")
    facts = await s.record("result_read")
    assert asked == requests, facts
    assert {label: facts["shown"][label] for label in labels} == dict.fromkeys(labels, 1), facts
    assert facts["states"]["P"] == COMPLETED, facts
    assert facts["unread_results"] == [], facts
    sent = [args for action, args in s.bridge.env.bot.calls if action == "send_group_msg"]
    assert s.facts["checks"].setdefault("group_messages", len(sent)) == 1
    await _quiet(s)
    assert await s.state() == COMPLETED


# ------------------------------------------------------------------------ U1 U2 (delegation)


@pytest.mark.parametrize("ending", ["finish", "final_text"])
async def test_delegation_result_after_the_ending_is_read_once(stage, ending):
    s = stage
    await s.open("A", end=finish("finish") if ending == "finish" else "已经交给电脑处理。")
    facts = await s.record("ended_while_running")
    assert facts["states"]["P"] == DEFERRED, facts
    await s.returns("A")
    assert (await s.record("result_stored"))["unread_results"] == ["A"]
    await _reads_once_and_ends(s, "A")


# ---------------------------------------------------------------------------- U1 U2 (worker)


async def _worker_scene(s: Stage, *worker_steps: Any, crash: bool = False) -> None:
    """P starts worker A, which is in flight when P ends; then A runs its script."""
    entered, release = asyncio.Event(), asyncio.Event()
    running: list[asyncio.Task[Any]] = []

    async def held():
        entered.set()
        await release.wait()
        return worker_steps[0]

    async def ending():
        s.labels["A"] = s.provider.results["A"]["id"]
        running.append(s.spawn(s.executor.run(s.labels["A"])))
        await asyncio.wait_for(entered.wait(), 5)
        return finish("finish")

    s.provider.worker_steps = [held, *worker_steps[1:]]
    try:
        await s.open(middle=(("start_subtask", {"goal": "检查 A"}, "A"),), end=ending)
        facts = await s.record("ended_while_running")
        assert facts["states"]["P"] == DEFERRED, facts
        assert facts["states"]["A"][0] == "running", facts
        if crash:

            async def died(lease):
                raise asyncio.CancelledError("process died before the result was published")

            s.executor.children.finish = died
    finally:
        release.set()
        ended = await asyncio.wait_for(asyncio.gather(*running, return_exceptions=True), 10)
    assert crash == isinstance(ended[0], asyncio.CancelledError), ended


async def test_worker_result_after_the_ending_is_read_once(stage):
    s = stage
    await _worker_scene(s, finish("w-finish", "A 的结果"))
    facts = await s.record("result_stored")
    assert facts["states"]["A"][0] == "completed", facts
    assert facts["unread_results"] == ["A"], facts
    await _reads_once_and_ends(s, "A")


async def test_worker_reads_its_own_delegation_before_it_completes(stage):
    """A worker that delegates is a parent too, through the same settlement."""
    s = stage

    async def delegate():
        executor = {"agent": s.instance}
        return ("start_subtask", {"goal": "检查 B", "executor": executor, "cwd": "/B"}, "B")

    s.provider.worker_steps = [delegate, finish("w-finish", "A 的结果")]
    await s.open(
        middle=(("start_subtask", {"goal": "检查 A"}, "A"),),
        end=("wait", {"for": [{"seconds": 3600}]}, "parent-wait"),
    )
    s.labels["A"] = s.provider.results["A"]["id"]
    await s.executor.run(s.labels["A"])
    await settled(s.bridge)
    (child,) = await s.rows(work, work.c.parent_work_id == s.labels["A"])
    s.provider.results["B"] = {"id": child["id"]}
    await s.know("B")
    facts = await s.record("worker_ended_while_running")
    assert facts["states"]["A"] == DEFERRED, facts
    await s.returns("B")
    (card,) = await s.cards("B")
    before = len(s.provider.requests)
    s.provider.worker_steps = [finish("w-finish-2", "A 核对了 B")]
    await s.executor.run(s.labels["A"])
    facts = await s.record("worker_read_it")
    assert len(s.provider.requests) == before + 1, facts
    assert card in "\n".join(str(item.content or "") for item in s.provider.requests[-1].messages)
    assert facts["states"]["A"][0] == "completed", facts
    assert facts["unread_results"] == ["A"], facts


async def test_failed_worker_is_a_returned_result(stage):
    """A failing worker gives up its lease with its ending: maintenance publishes it (U9c)."""
    s = stage
    await _worker_scene(s, ("manage_task", {"action": "fail", "text": "缺少资料"}, "w-fail"))
    assert await s.drain("before_maintenance") == 0
    facts = await s.record("worker_failed")
    assert facts["states"]["A"][0] == "failed", facts
    assert facts["states"]["P"] == DEFERRED, facts
    await SubagentRepository(WorkRepository(s.database)).maintain(None)
    assert (await s.record("result_stored"))["unread_results"] == ["A"]
    await _reads_once_and_ends(s, "A")


# --------------------------------------------------------------------------------------- U3


@pytest.mark.parametrize("ending", ["finish", "final_text"])
async def test_result_arriving_under_the_ending_is_read_first(stage, ending):
    s = stage
    end = finish("finish") if ending == "finish" else "已经交给电脑处理。"
    await s.open("A", end=s.returning("A", then=end))
    facts = await s.record("ended_over_an_unread_result")
    assert facts["states"]["P"][0] == "queued", facts
    assert facts["unread_results"] == ["A"], facts
    await _reads_once_and_ends(s, "A")


# --------------------------------------------------------------------------------------- U4


async def test_results_returned_one_after_another_are_each_read(stage):
    s = stage
    await s.open("A", "B", end=finish("finish"))
    assert await s.state() == DEFERRED
    await s.returns("A")
    s.provider.steps = [finish("finish-2", "A 已核对")]
    assert await s.drain("a_returned") == 1
    facts = await s.record("a_read_b_running")
    assert facts["shown"] == {"A": 1, "B": 0}, facts
    assert facts["states"]["P"] == DEFERRED, facts
    await s.returns("B")
    await _reads_once_and_ends(s, "B")
    assert sum(await s.shown("A")) == 1


async def test_results_returned_together_are_read_in_one_request(stage):
    s = stage
    await s.open("A", "B", end=finish("finish"))
    await s.returns("A")
    await s.returns("B")
    await _reads_once_and_ends(s, "A", "B", requests=1)


async def _runtime_boundary_budget(s: Stage, tmp_path: Path) -> int:
    """Calibrate on an independent wake of exactly these two unread results."""
    path = tmp_path / "calibration.db"
    await asyncio.to_thread(_checkpoint, s.database.engine.url.database, path)
    snapshot = Database(f"sqlite+aiosqlite:///{path.as_posix()}")
    try:
        sample = Stage("calibration", s.bridge, snapshot, Script(), s.peer)
        sample.labels.update(s.labels)
        sample.provider.steps = [finish("finish-2")]
        assert await sample.drain("both_returned") == 1
        (pair,) = sample.provider.entered
    finally:
        await snapshot.close()
    (runtime,) = [
        m for m in pair.messages if (m.content or "").lstrip().startswith("<runtime_context>")
    ]
    without = replace(pair, messages=tuple(m for m in pair.messages if m is not runtime))
    low = estimate_request_tokens(without)
    high = estimate_request_tokens(pair)
    budget = (low + high) // 2
    s.facts["checks"].update(without_runtime=low, with_runtime=high, budget=budget)
    assert low < budget < high
    return budget


@pytest.mark.parametrize("capacity", ["roomy", "limited", "boundary"])
async def test_large_results_returned_together_are_all_read(stage, monkeypatch, tmp_path, capacity):
    """The model fits both cards, or only one at a time, including its actual prefix."""
    s = stage
    await s.open("A", "B", end=finish("finish"))
    await s.returns("A", length=1000)
    await s.returns("B", length=1000)
    (a,), (b,) = await s.cards("A"), await s.cards("B")
    before = len(s.provider.entered)
    # Scale the model fixture with the actual tool catalog. Verify the resulting
    # capacity against the complete wake request below, not this setup estimate.
    together = capacity == "roomy"
    if capacity == "boundary":
        budget = await _runtime_boundary_budget(s, tmp_path)
    else:
        card = message_token_cost(ChatMessage("user", a)).items.tokens
        prefix = estimate_request_tokens(s.provider.entered[-1])
        budget = prefix + card * (2 if together else 1) + card // 2
    models = s.harness.processor._chat.runtime.runner._models
    monkeypatch.setattr(models, "capacity", lambda _: ModelCapacity(input_tokens=budget))
    s.provider.steps = [finish("finish-2")]
    if not together:
        s.provider.steps.append(finish("finish-3"))
    await s.drain("both_returned")
    facts = await s.record("results_read")
    requests = s.provider.entered[before:]
    batches = [
        [
            name
            for message in req.messages
            for name, text in (("A", a), ("B", b))
            if text in (message.content or "")
        ]
        for req in requests
    ]
    sizes = [estimate_request_tokens(req) for req in requests]
    s.facts["checks"].update(budget=budget, input_tokens=sizes, batches=batches)
    assert batches == ([["A", "B"]] if together else [["A"], ["B"]]), facts
    assert max(sizes) <= budget
    if not together:
        first, second = requests
        (extra,) = [m for m in second.messages if b in (m.content or "")]
        joined = estimate_request_tokens(replace(first, messages=(*first.messages, extra)))
        s.facts["checks"]["combined_tokens"] = joined
        assert joined > budget
    assert facts["shown"] == {"A": 1, "B": 1}, facts
    assert not facts["unread_results"]
    assert facts["states"]["P"] == COMPLETED, facts
    await _quiet(s)


@pytest.mark.parametrize("limit", ["roomy", "frames", "bytes"])
async def test_large_result_images_fit_the_request_without_a_token_limit(stage, limit):
    s = stage
    urls = [f"data:image/png;base64,{b64encode(png(c)).decode()}" for c in ("red", "blue")]
    frames = 1 if limit == "frames" else len(urls)
    sizes = list(map(len, urls))
    byte_limit = max(sizes) if limit == "bytes" else sum(sizes)
    s.assemble(vision_max_frames_per_turn=frames, vision_max_prepared_bytes=byte_limit)
    runner = s.harness.processor._chat.runtime.runner
    assert runner._models.capacity(runner._task).input_budget() is None
    await s.open("A", "B", end=finish("finish"))
    cards = {}
    for label in ("A", "B"):
        await s.returns(label, length=1000)
        (cards[label],) = await s.cards(label)

    # Supply an inline prepared image on each pending result, leaving its real
    # owner, publication revision, ordering and consumption path intact.
    rows = await s.rows(inputs, inputs.c.work_id == s.labels["P"], inputs.c.kind == "subagent")
    async with s.database.immediate_session() as writer:
        for row, url in zip(sorted(rows, key=lambda r: r["id"]), urls, strict=True):
            payload = json.loads(row["payload_json"])
            payload["images"] = [{"data_url": url}]
            await writer.execute(
                update(inputs)
                .where(inputs.c.id == row["id"])
                .values(payload_json=json.dumps(payload))
            )

    before = len(s.provider.entered)
    s.facts["checks"].update(frames=frames, byte_limit=byte_limit, image_sizes=sizes)
    s.provider.steps = [finish("finish-2"), finish("finish-3")]
    await s.drain("both_returned")
    labels = dict(zip(urls, cards, strict=True))
    batches = []
    for req in s.provider.entered[before:]:
        batch = []
        for message in req.messages:
            for image in message.images:
                label = labels[image.data_url]
                assert cards[label] in message.content
                batch.append(label)
        batches.append(batch)
    s.facts["checks"]["images"] = batches
    assert batches == ([["A", "B"]] if limit == "roomy" else [["A"], ["B"]])
    facts = await s.record("results_read")
    assert facts["shown"] == {"A": 1, "B": 1}
    assert facts["states"]["P"] == COMPLETED and not facts["unread_results"]
    await _quiet(s)


async def test_large_result_and_its_wait_signal_share_a_request(stage):
    s = stage

    async def wait_for_a():
        return "wait", {"for": [{"run": s.provider.results["A"]["id"]}]}, "wait-a"

    await s.open("A", end=wait_for_a)
    await s.returns("A", length=1000)
    assert await s.tick("a_returned") == 1
    (binding,) = await s.bindings()
    before = len(s.provider.entered)
    s.provider.steps = [finish("finish-2")]
    await s.drain("a_returned")
    rows = sorted(await s.rows(inputs, inputs.c.work_id == s.labels["P"]), key=lambda r: r["id"])
    items = [row for row in rows if row["source_key"].startswith(("worker-result:", "wait:"))]
    signals = [
        sum(binding["id"] in (m.content or "") and "work_signal" in m.content for m in req.messages)
        for req in s.provider.entered[before:]
    ]
    s.facts["checks"].update(
        mailbox=await s.mailbox(),
        signals=signals,
        attempts=len({row["attempt_id"] for row in items if row["attempt_id"] is not None}),
    )
    result, signal = items
    assert signal["source_key"] == f"wait:{binding['id']}"
    assert signals == [1], s.facts["checks"]
    assert (await s.shown("A"))[before:] == [1]
    assert result["state"] == signal["state"] == "consumed"
    assert result["attempt_id"] and result["attempt_id"] == signal["attempt_id"]
    assert await s.state() == COMPLETED
    await _quiet(s)


# --------------------------------------------------------------------------------------- U5


async def _active_wait(s: Stage) -> bool:
    parent = await s.parent()
    accepted = json.loads(parent["checkpoint_json"]).get("accepted_control") or {}
    active = [row["id"] for row in await s.bindings() if row["status"] == "active"]
    return len(active) == 1 and accepted.get("wait_id") == active[0]


async def test_all_wait_is_not_cut_short_by_one_result(stage):
    s = stage

    async def wait_for_both():
        ids = [s.provider.results[label]["id"] for label in "AB"]
        return "wait", {"for": [{"run": item} for item in ids], "all": True}, "wait-all"

    await s.open("A", "B", end=wait_for_both)
    await s.returns("A")
    assert await s.tick("a_returned") == 0
    assert await s.drain("a_returned") == 0
    facts = await s.record("a_returned")
    assert facts["states"]["P"][0] == "waiting_external", facts
    assert await _active_wait(s)
    await s.returns("B")
    assert await s.tick("b_returned") == 1
    await _reads_once_and_ends(s, "A", "B")


async def test_wait_settled_over_an_unread_result_keeps_waiting(stage):
    s = stage
    await s.open(
        "A",
        "B",
        end=s.returning(
            "A",
            then=lambda s: (
                "wait",
                {"for": [{"run": s.provider.results["B"]["id"]}]},
                "wait-b",
            ),
        ),
    )
    await s.know("A", "B")
    facts = await s.record("waiting_for_b_with_a_unread")
    assert facts["unread_results"] == ["A"], facts
    assert facts["states"]["P"][0] == "waiting_external", facts
    assert await _active_wait(s)
    assert await s.drain("a_returned") == 0
    await s.returns("B")
    assert await s.tick("b_returned") == 1
    await _reads_once_and_ends(s, "A", "B")


# --------------------------------------------------------------------------------------- U6


async def test_worker_that_only_pauses_buys_no_request(stage):
    s = stage
    await _worker_scene(s, ("manage_task", {"action": "pause"}, "w-pause"))
    requests = len(s.provider.entered)
    facts = await s.record("worker_paused")
    assert facts["states"]["A"][0] == "suspended", facts
    await _quiet(s)
    facts = await s.record("after_drain")
    assert facts["states"]["P"] == COMPLETED, facts
    assert facts["states"]["A"][0] == "suspended", facts
    assert len(s.provider.entered) == requests


# --------------------------------------------------------------------------------------- U7


async def test_child_cancelled_by_the_parent_buys_no_request(stage):
    s = stage

    async def cancel():
        await settled(s.bridge)
        return (
            "manage_task",
            {"action": "cancel", "id": s.provider.results["A"]["id"], "text": "不需要了"},
            "cancel-a",
        )

    await s.open("A", middle=(cancel,), end=finish("finish"))
    facts = await s.record("cancelled_then_finished")
    assert facts["states"]["A"][0] == "cancelled", facts
    # The native turn P cancelled ends later; P's completion waits only for that.
    assert facts["states"]["P"] == DEFERRED, facts
    await s.returns("A", status="interrupted")
    requests = len(s.provider.entered)
    await _quiet(s)
    assert (await s.record("after_drain"))["states"]["P"] == COMPLETED
    assert len(s.provider.entered) == requests


async def test_worker_cancelled_under_the_ending_buys_no_request(stage):
    """The stop evidence is still unread when P's completion is settled."""
    s = stage

    async def finish_and_cancel():
        cancelled = {"action": "cancel", "id": s.provider.results["A"]["id"], "text": "不需要了"}
        return [("manage_task", cancelled, "cancel-a"), finish("finish")]

    await s.open(middle=(("start_subtask", {"goal": "检查 A"}, "A"),), end=finish_and_cancel)
    s.labels["A"] = s.provider.results["A"]["id"]
    requests = len(s.provider.entered)
    await _quiet(s)
    facts = await s.record("after_drain")
    assert facts["states"]["A"][0] == "cancelled", facts
    assert facts["states"]["P"] == COMPLETED, facts
    assert len(s.provider.entered) == requests


async def test_failing_parent_is_not_asked(stage):
    s = stage
    fail = ("manage_task", {"action": "fail", "text": "放弃"}, "fail")
    await s.open("A", end=s.returning("A", then=fail))
    requests = len(s.provider.entered)
    assert (await s.record("failed"))["states"]["P"][0] == "failed"
    await _quiet(s)
    assert (await s.state())[0] == "failed"
    assert len(s.provider.entered) == requests


async def test_cancelled_parent_is_not_asked(stage):
    s = stage
    await s.open("A", end=finish("finish"))
    assert await s.state() == DEFERRED
    async with s.database.immediate_session() as writer:
        parent = await s.parent()
        await manage_work(writer, parent["id"], parent["revision"], "cancel")
    await s.returns("A")
    requests = len(s.provider.entered)
    await _quiet(s)
    assert (await s.record("after_drain"))["states"]["P"][0] == "cancelled"
    assert len(s.provider.entered) == requests


async def test_turn_interrupted_by_someone_else_is_read(stage):
    s = stage
    await s.open("A", end=finish("finish"))
    await s.returns("A", status="interrupted")
    facts = await s.record("interrupted")
    assert facts["states"]["A"][0] == "cancelled", facts
    await _reads_once_and_ends(s, "A")


# --------------------------------------------------------------------------------------- U8


async def test_background_command_completion_buys_no_request(stage):
    s = stage
    tasks = SandboxTaskRepository(s.database)
    request_id, run_id = f"run:{uuid4()}", str(uuid4())

    async def with_command():
        parent = s.provider.results["parent"]["id"]
        (row,) = await s.rows(work, work.c.id == parent)
        source = {
            **json.loads(row["source_json"]),
            "conversation_id": row["conversation_id"],
            "generation": row["generation"],
            "work_id": parent,
        }
        await tasks.prepare(request_id, {"command": "make"}, source, run_id=run_id)
        return finish("finish")

    await s.open(end=with_command)
    assert (await s.record("ended_while_running"))["states"]["P"] == DEFERRED
    receipt = {"run_id": run_id, "status": "succeeded", "pending": False}
    await tasks.receive({"request_id": request_id, "run_id": run_id, "result": receipt})
    await WorkRepository(s.database).route_child_completion(request_id)
    notices = [item for item in await s.mailbox() if item["kind"] == "completion"]
    assert s.check("completion_notices", len(notices)) == 1
    requests = len(s.provider.entered)
    await _quiet(s)
    assert (await s.record("after_drain"))["states"]["P"] == COMPLETED
    assert len(s.provider.entered) == requests


# --------------------------------------------------------------------------------------- U9


async def test_result_racing_the_settlement_is_read_once(stage):
    s = stage
    racing: list[asyncio.Task[Any]] = []

    async def ending():
        await settled(s.bridge)
        await s.know("A")
        racing.append(s.spawn(s.returns("A")))
        return finish("finish")

    await s.open("A", end=ending)
    await asyncio.wait_for(asyncio.gather(*racing), 5)
    await s.record("raced")
    await _reads_once_and_ends(s, "A")


@pytest.mark.parametrize("died", ["before_activation", "inside_activation"])
async def test_restart_between_result_and_settlement_loses_nothing(stage, died):
    s = stage
    await s.open("A", end=finish("finish"))
    await s.returns("A")
    assert (await s.record("result_stored"))["states"]["P"][0] == "queued"
    if died == "inside_activation":
        # What a killed process leaves: a running Work whose lease has run out.
        async with s.database.immediate_session() as writer:
            await writer.execute(
                update(work).where(work.c.id == s.labels["P"]).values(state="running")
            )
    s.assemble()
    await _reads_once_and_ends(s, "A")


async def test_parent_does_not_complete_before_a_settled_result_is_published(stage):
    s = stage
    await _worker_scene(s, finish("w-finish", "A 的结果"), crash=True)
    facts = await s.record("worker_settled_result_unpublished")
    assert facts["states"]["A"][0] == "completed", facts
    assert facts["unread_results"] == [], facts
    s.assemble()
    assert await s.drain("restarted_before_maintenance") == 0
    facts = await s.record("resettled_in_the_gap")
    assert facts["states"]["P"] == DEFERRED, facts
    await SubagentRepository(WorkRepository(s.database)).maintain(None)
    facts = await s.record("maintenance_published")
    assert facts["unread_results"] == ["A"], facts
    assert facts["states"]["P"][0] == "queued", facts
    await _reads_once_and_ends(s, "A")


# -------------------------------------------------------------------------------------- U10


async def test_resumed_delegation_belongs_to_its_resumer(stage):
    s = stage
    await s.open("A", end=finish("finish"))
    await s.returns("A")
    before = await s.mailbox()
    assert [item["child"] for item in before] == ["A"]
    async with accepted_work(s.bridge) as resumer:
        s.labels["W"] = resumer.current["id"]
        resumed = await resumer.tool_outcome(
            "manage_task", {"action": "resume", "id": s.labels["A"], "text": "继续"}, "resume"
        )
        assert resumed.ok, resumed
        await settled(s.bridge)
        waited = await resumer.tool_outcome(
            "wait", {"for": [{"run": s.labels["A"]}]}, "wait-resumed"
        )
        assert waited.ok, waited
        current = await resumer.repository.get(s.labels["W"])
        await resumer.repository.transition(
            resumer.lease, s.labels["W"], current["revision"], "waiting_external"
        )
    requests = len(s.provider.entered)
    assert await s.drain("resumed_by_another") == 0
    facts = await s.record("parent_settled")
    assert facts["states"]["P"] == COMPLETED, facts
    (operation,) = [
        row["id"]
        for row in await s.rows(
            AgentOperationModel.__table__,
            AgentOperationModel.work_id == s.labels["A"],
            AgentOperationModel.action == "prompt",
        )
        if row["id"] != s.ops["A"]
    ]
    s.ops["A"] = operation
    await s.returns("A")
    assert await s.mailbox() == before
    mine = [
        row["source_key"]
        for row in await s.rows(inputs, inputs.c.work_id == s.labels["W"])
        if row["source_key"].startswith("worker-result:")
    ]
    assert s.check("resumer_results", len(mine)) == 1
    assert len(s.provider.entered) == requests


# -------------------------------------------------------------------------------------- U11


async def test_completion_cost_does_not_grow_with_children(stage):
    s = stage
    database = s.database
    repository = WorkRepository(database)
    statements: list[tuple[str, Any]] = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    async def complete(count: int, *, unread: int) -> tuple[str, int, list[tuple[str, Any]]]:
        async with accepted_work(s.bridge) as control:
            parent = control.current["id"]
            ids = [
                await SubagentRepository(repository).start(
                    control.lease,
                    parent,
                    f"{parent}:{index}",
                    {"goal": "x"},
                    admission_enabled=True,
                )
                for index in range(count)
            ]
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(work)
                    .where(work.c.id.in_(ids))
                    .values(state="completed", revision=work.c.revision + 1)
                )
            await SubagentRepository(repository).maintain(None)
            async with database.immediate_session() as writer:
                keep = select(inputs.c.id).where(inputs.c.work_id == parent).limit(unread)
                await writer.execute(
                    update(inputs)
                    .where(inputs.c.work_id == parent, inputs.c.id.not_in(keep))
                    .values(state="consumed")
                )
            current = await repository.get(parent)
            statements.clear()
            settled_row = await repository.transition(
                control.lease, parent, current["revision"], "completed"
            )
            return settled_row["state"], len(statements), list(statements)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        few = await complete(2, unread=0)
        many = await complete(40, unread=0)
        unread = await complete(40, unread=40)
        s.check("statements", {"2": few[1], "40": many[1], "40_unread": unread[1]})
        assert [few[0], many[0], unread[0]] == ["completed", "completed", "queued"]
        assert few[1] == many[1] >= unread[1]
        plans = {}
        async with database.engine.connect() as connection:
            for statement, parameters in (*many[2], *unread[2]):
                if not statement.lstrip().upper().startswith(("SELECT", "WITH")):
                    continue
                rows = await connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, parameters
                )
                plans[" ".join(statement.split())[:160]] = [str(row[-1]) for row in rows]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    s.check("plans", plans)
    # Aliases of the recursive Work tree are read by primary key or parent index too.
    scans = [
        step
        for plan in plans.values()
        for step in plan
        if re.match(r"SCAN (runtime_|child_work|parent_work)", step)
    ]
    assert scans == [], plans
    async with database.read_session() as reader:
        assert await reader.scalar(select(children.c.work_id).limit(1)) is not None


# -------------------------------------------------------------------------------------- U12


async def test_public_speech_of_a_running_delegation_buys_no_request(acp_stage, tmp_path):
    s = acp_stage

    def say(message_id, text):
        content = {"type": "text", "text": text}
        update = {"sessionUpdate": "agent_message_chunk", "messageId": message_id}
        return {"update": {**update, "content": content}}

    def tool(label):
        return {"tool": {"toolCallId": label, "kind": "execute", "title": label}}

    spoken, ended = tmp_path / "spoken", tmp_path / "ended"
    script = [
        {"wait": str(spoken)},
        say("one", "已经查完第一处"),
        say("two", "正在查第二处"),
        tool("check"),
        {"wait": str(ended)},
        {"say": "两处都查完了"},
    ]
    delegation = {
        "goal": json.dumps({"during": script}),
        "executor": {"agent": s.instance},
        "cwd": str(s.project),
    }
    await s.open(middle=(("start_subtask", delegation, "A"),), end=finish("finish"))
    await s.know("A")
    facts = await s.record("ended_while_running")
    assert facts["states"]["P"] == DEFERRED, facts

    async def speech():
        rows = await s.rows(AgentEventModel.__table__, AgentEventModel.operation_id == s.ops["A"])
        text = json.dumps([row["payload_json"] for row in rows])
        return sorted(kind for kind in ("acp_message", "acp_preview") if kind in text)

    assert await speech() == []
    spoken.touch()
    await until(lambda: _is(speech, ["acp_message", "acp_preview"]))
    await _quiet(s)
    facts = await s.record("spoke_while_running")
    assert facts["states"]["P"] == DEFERRED, facts
    assert facts["states"]["A"] == ["waiting_external", "native_executor"], facts
    assert facts["requests"] == 3, facts
    assert await s.mailbox() == []
    s.facts["checks"]["speech_events"] = await speech()

    ended.touch()
    await until(lambda: s.cards("A"))
    assert (await s.record("result_stored"))["unread_results"] == ["A"]
    await _reads_once_and_ends(s, "A")
    assert len(traced(s.trace, "session/prompt")) == 1


async def _is(read, expected) -> bool:
    return await read() == expected


# I5–I6: queued, retrying or reclaimable local work has no current lease.
# Failure: parent completion drops it or waits for a notice that never comes
# when the child is paused, cancelled, starts its own wait, or enters recovery.
# Same-batch dispatch and multiple pending siblings exercise the pre-claim gap.
@pytest.mark.parametrize(
    "case", ["queued", "same_batch", "retry", "expired", "pause", "cancel", "wait", "siblings"]
)
async def test_parent_ends_before_worker_gets_a_slot(stage, case):
    from time import time

    from yuki.runtime.work_recovery_schema import recovery

    s = stage
    spawn = ("start_subtask", {"goal": "检查 A"}, "A")
    ending = finish("finish")
    if case == "same_batch":
        await s.open(end=[spawn, ending])
        (child,) = await s.rows(children)
        s.labels["A"] = child["work_id"]
    else:

        async def end():
            identity = s.provider.results["A"]["id"]
            if case == "expired":
                assert await s.executor.children.acquire(identity)
                async with s.database.immediate_session() as writer:
                    await writer.execute(
                        update(children).where(children.c.work_id == identity).values(lease_until=0)
                    )
            if case == "retry":
                async with s.database.immediate_session() as writer:
                    await writer.execute(
                        recovery.insert().values(
                            work_id=identity,
                            activation_id=str(uuid4()),
                            attempts=1,
                            not_before=time() + 3600,
                            updated=time(),
                        )
                    )
            return ending

        siblings = (("start_subtask", {"goal": "检查 B"}, "B"),) if case == "siblings" else ()
        await s.open(middle=(spawn, *siblings), end=end)
        for label in ("A", "B") if siblings else ("A",):
            s.labels[label] = s.provider.results[label]["id"]
    facts = await s.record("no_worker_slot")
    assert facts["states"]["P"] == DEFERRED, facts
    await _quiet(s)
    if case == "retry":
        async with s.database.immediate_session() as writer:
            await writer.execute(
                update(recovery).where(recovery.c.work_id == s.labels["A"]).values(not_before=0)
            )
    if case in {"cancel", "pause"}:
        (row,) = await s.rows(work, work.c.id == s.labels["A"])
        async with s.database.immediate_session() as writer:
            await manage_work(writer, row["id"], row["revision"], case)
        await _quiet(s)
        facts = await s.record("operator_stopped_worker")
        assert facts["states"]["P"] == COMPLETED, facts
        return
    s.provider.worker_steps = [
        ("wait", {"for": [{"seconds": 3600}]}, "w-wait") if case == "wait" else finish("w-finish")
    ]
    await s.executor.run(s.labels["A"])
    if case == "wait":
        await _quiet(s)
        facts = await s.record("independent_wait")
        assert facts["states"]["P"] == COMPLETED, facts
        return
    if case == "siblings":
        s.provider.worker_steps = [finish("w-finish-b")]
        await s.executor.run(s.labels["B"])
        await _reads_once_and_ends(s, "A", "B")
    else:
        await _reads_once_and_ends(s, "A")


# I8. Three failed original delegations, then one or two successors. Fail if
# a late old fact, generic success, loss of public history or restart drops
# a requirement, substitutes a result version or repeats an external effect.
@pytest.mark.parametrize("handoff", ["all", "partial", "generic", "split", "parent", "redirect"])
async def test_successor_results_preserve_the_original_requirements(stage, handoff):
    from yuki.conversation.canonical_db_models import CanonicalConversationModel
    from yuki.conversation.frozen_fragments import FrozenFragments
    from yuki.conversation.projections import PromptProjectionRepository
    from yuki.runtime.work_activation import current_work_control

    s = stage

    def wait_for(labels):
        async def wait():
            return (
                "wait",
                {"all": True, "for": [{"run": s.provider.results[k]["id"]} for k in labels]},
                "wait-" + labels,
            )

        return wait

    await s.open("A", "B", "C", end=wait_for("ABC"))
    await s.peer.fact(s.ops["A"], "progress", {"text": "artifact-A"})
    if handoff == "parent":
        # C collected data but never checked it. P can verify the original
        # evidence itself once the public conversation has been compacted.
        await s.peer.fact(s.ops["C"], "progress", {"text": "artifact-C"})
    returns = []
    for label in "ABC":
        returns.append(
            await s.peer.fact(
                s.ops[label], "completed", {"status": "failed", "text": f"{label} 缺少额度"}
            )
        )
    assert await s.tick("initial_failures") == 1
    successors = "DE" if handoff == "split" else "D"
    s.provider.steps = [
        (
            "start_subtask",
            {
                "goal": f"{label} 核对 A 的已有产物，接续检查 B 和 C"
                if label == "D"
                else "E 交叉校验 B 并补齐 C",
                "executor": {"agent": s.instance},
                "cwd": f"/{label}",
            },
            label,
        )
        for label in successors
    ] + [wait_for(successors)]
    assert await s.drain("reassign") == len(successors) + 1
    await s.know(*successors)
    await s.record("reassigned")
    s.assemble()
    artifacts = {}
    for label in successors:
        body = {
            "all": "artifact-B artifact-C",
            "partial": "artifact-B",
            "generic": "处理完毕",
            "parent": "artifact-B",
            "redirect": "artifact-B",
            "split": "artifact-B" if label == "D" else "artifact-B-review artifact-C",
        }[handoff]
        artifacts[label] = body
        await s.peer.fact(s.ops[label], "completed", {"status": "completed", "text": body})
    await s.peer.replay(returns[1])
    assert await s.tick("returned") == 1
    await s.record("successor_result")
    if handoff == "redirect":

        async def redirect():
            return (
                "manage_task",
                {
                    "action": "resume",
                    "id": s.labels["P"],
                    "event_id": current_work_control.get().source.trigger_event_id,
                },
                "redirect",
            )

        s.provider.steps = [redirect]
        await s.harness.processor.handle(
            scene._group(s.bridge.env, "取消检查 C", "change"), MemorySender()
        )

    # Compact the real public projection with a deliberately lossy summary.
    parent = await s.parent()
    async with s.database.read_session() as reader:
        conversation = await reader.get(CanonicalConversationModel, parent["conversation_id"])
    projections = PromptProjectionRepository(s.database)
    current = await projections.read(conversation.id)
    publication = await projections.prepare_commit(
        view_key=conversation.id,
        conversation_id=conversation.id,
        generation=conversation.generation,
        expected_source_revision=conversation.prompt_source_revision,
        starts_after_event_id=conversation.starts_after_event_id,
        context_key="handoff",
        fragments=FrozenFragments.load([]),
        expected_epoch=current.epoch_id,
        expected_revision=current.revision,
        rebuild_reason="compact",
        selected_summary_text="在做核查",
        selected_summary_coverage=conversation.last_event_id,
        selected_summary_kind="compact",
        selected_summary_renderer=2,
    )
    async with s.database.immediate_session() as writer:
        await publication(writer)
    s.assemble()
    before = len(s.provider.entered)
    labels = "ABC" + successors
    s.provider.steps = [
        ("get_tasks", {"parent": s.labels["P"], "status": "all"}, "children"),
        ("get_tasks", {"id": s.labels["A"], "view": "timeline"}, "old-trace"),
        *(("get_tasks", {"id": s.labels[k]}, "read-" + k) for k in labels),
    ]
    if handoff == "parent":
        s.provider.steps.append(
            ("get_tasks", {"id": s.labels["C"], "view": "timeline"}, "verify-C")
        )
    s.provider.steps.append(
        finish("settle", "核对 C 的原证据" if handoff == "parent" else "按各项证据结算")
    )
    await s.drain("read_after_compact")
    await s.record("seen")
    assert not s.provider.steps
    requests = s.provider.entered[before:]
    assert requests and GOAL in scene._plain(requests[0])
    if handoff == "redirect":
        assert "取消检查 C" in scene._plain(requests[0])
    listing = s.provider.results["children"]["tasks"]
    evidence = {}
    for label in labels:
        (item,) = [c for c in listing if c["id"] == s.labels[label]]
        assert item["result_ref"]["get_tasks"] == {"id": s.labels[label]}
        revision = item["result_ref"]["revision"]
        actual = await s.rows(
            inputs, inputs.c.source_key == f"worker-result:{s.labels[label]}:{revision}"
        )
        detail = s.provider.results["read-" + label]
        assert len(actual) == 1 and actual[0]["state"] == "consumed"
        assert label in detail["goal"]
        evidence[label] = {"state": detail["result"]["state"], "revision": revision}
        assert evidence[label]["state"] == ("failed" if label in "ABC" else "completed")
        if label in artifacts:
            assert artifacts[label] in str(detail["result"])
            evidence[label]["returned"] = artifacts[label]
    if handoff == "parent":
        assert "artifact-C" in str(s.provider.results["verify-C"]["timeline"])
        assert "artifact-C" in scene._plain(requests[-1])
        evidence["C"]["verified_by"] = "P"
    s.check("read_by_parent", evidence)
    assert "artifact-A" in str(s.provider.results["old-trace"]["timeline"])
    assert sum(item["action"] == "prompt" for item in s.peer.commands) == len(labels)
    s.assemble()
    await _quiet(s)
    assert await s.state() == COMPLETED
