"""Work follow-up S3/S6/S9/S10 through Main, SQLite and a local QQ transport.

Failure matrix before implementation:
* An authorized lookup loses an internal final or explicit finish text, treats
  it as delivery, exposes it to a different speaker/conversation, another
  status, a directory, prompt or next page, or bypasses the result budget.
* A parent waiting for an answer loses the question on child completion.
  A peer quoting their own work obtains someone else's unpublished screenshot,
  or a new execution is started instead of sending the approved copy.
* Two reminders become duplicates or only the last one is updated.
* A user-requested resend repeats a Work or cannot prove delivery. An overwritten
  or missing original is silently replaced with another file of the same name.
* An outbound event can't recover the exact sent file after completion, or an
  invalid attachment slot resolves to a different file.
* A merge or later revision revives completed work, changes the original budget
  or uses the wrong source. The selected sources must survive in the new work.

The provider fixes decisions. Group calls set mentions_bot explicitly. Run with
YUKI_COMPLETION_DIR=test-results/work-completion pytest -q <this file>.
"""

import io
import json
import os
from dataclasses import replace

import pytest
from anyio import Path
from PIL import Image
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_file_copy_e2e import manager_socket, sha
from tests.support.canonical_identity import ensure_person
from tests.support.runtime_execution import make_child_executor
from tests.support.work_deployment import redeploy
from tests.support.workspace_snapshots import snapshot_bytes

from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.domain.messages import SenderIdentity
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_wait_schema import waits
from yuki.social.db_models import SocialOperationModel
from yuki.tool_results.artifacts import ToolArtifactRepository


@pytest.fixture
async def evidence(database, tmp_path, request):
    facts = {"inputs": [], "responses": []}
    yield facts
    tables = (
        ChatEventModel.__table__,
        OrdinaryTurnAdmissionModel.__table__,
        work,
        inputs,
        budgets,
        waits,
        effects,
        SocialOperationModel.__table__,
    )
    facts["persisted"] = {table.name: await scene._rows(database, table) for table in tables}
    directory = Path(os.environ.get("YUKI_COMPLETION_DIR", tmp_path))
    await directory.mkdir(parents=True, exist_ok=True)
    await (directory / f"{request.node.name}.json").write_text(
        json.dumps(facts, default=str, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


class Script:
    def __init__(self, evidence):
        self.evidence = evidence
        self.provider = scene.ScriptedProvider(self.respond)
        self.queue = []
        self.results = {}

    def respond(self, request):
        self.results.update(scene._tool_results(request))
        step = self.queue.pop(0)
        value = step(self.results) if callable(step) else step
        self.evidence["responses"].append({"owner": self.provider.ownership[-1], "response": value})
        if isinstance(value, str):
            return value
        return scene._call(*value)

    async def turn(self, harness, message, *steps):
        self.evidence["inputs"].append(
            {
                "text": message.text,
                "person": message.person_id,
                "key": message.ingress_key,
                "quote": message.reply_to_event_id,
            }
        )
        self.queue.extend(steps)
        result = await harness.processor.handle(message, MemorySender())
        assert result.reason == "chat", result
        assert not self.queue
        self.evidence["tool_results"] = self.results


def start(goal, key):
    return "manage_task", {"action": "start", "goal": goal}, key


def lookup(identity, key, **args):
    return "get_tasks", {"id": identity, **args}, key


@pytest.mark.parametrize("finish", ["internal", "explicit", "empty", "failed", "cancelled"])
async def test_only_authorized_first_page_shows_committed_root_text(
    database, tmp_path, evidence, finish
):
    s = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, s.provider)
    report = "私有结束语，声称已发送，实际没有出站"
    ending = {
        "internal": report,
        "explicit": ("manage_task", {"action": "finish", "result": report}, "finish"),
        "empty": "NO_REPLY",
        "failed": ("manage_task", {"action": "fail", "text": "中断"}, "fail"),
        "cancelled": ("manage_task", {"action": "cancel"}, "cancel"),
    }
    await s.turn(
        harness,
        scene._group(env, "调研", "source"),
        start("调研", "begin"),
        ("set_short_note", {"slot": 1, "text": "过程资料"}, "progress"),
        ("set_short_note", {"slot": 1, "text": "还有资料"}, "more"),
        ending[finish],
    )
    (before,) = await scene._rows(database, work)
    identity = before["id"]
    async with database.immediate_session() as writer:
        peer = await ensure_person(writer, "10002")
    other = replace(
        scene._group(env, "查询", "other"),
        sender=SenderIdentity("10002", nickname="乙"),
        person_id=peer,
    )
    await s.turn(harness, other, lookup(identity, "peer"), "已查")
    await s.turn(harness, scene._private(env, "查询", "dm"), lookup(identity, "dm"), "已查")
    first = len(s.provider.entered)
    await s.turn(
        harness,
        scene._group(env, "查原工作", "same"),
        ("get_tasks", {"status": "done"}, "list"),
        lookup(identity, "own", limit=1),
        lambda r: lookup(identity, "next", cursor=r["own"]["next_cursor"]),
        "已查",
    )
    assert report not in scene._plain(s.provider.entered[first])
    for key in ("peer", "dm", "list", "next"):
        assert report not in str(s.results[key])
        assert "completion_text" not in s.results[key]
    for key in ("peer", "dm"):
        assert s.results[key]["progress_available"] is False
    assert await scene._rows(database, work) == [before]
    assert not await scene._rows(database, SocialOperationModel.__table__)
    own = s.results["own"]
    assert own["status"] == before["state"] and "delivered" not in own
    if finish in {"internal", "explicit"}:
        assert json.loads(before["checkpoint_json"])["sync_result"] == report
        assert own.get("completion_text") == report
    else:
        assert "completion_text" not in own


@pytest.mark.parametrize("field", ["goal", "completion_text"])
async def test_long_completion_remains_readable_within_the_control_budget(
    database, tmp_path, evidence, field
):
    s = Script(evidence)
    budget = 6000
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, s.provider, agent_tool_result_max_characters=budget
    )
    chat._tool_artifacts = ToolArtifactRepository(
        database, tmp_path / "artifacts", retention_seconds=600
    )
    text = "长调研逐项核对。" * 1500 + "原文末尾"
    await s.turn(
        harness,
        scene._private(env, "长调研", "long"),
        start(text if field == "goal" else "长调研", "begin"),
        text if field == "completion_text" else "内部结论",
    )
    identity = s.results["begin"]["id"]
    await s.turn(
        harness, scene._private(env, "查结论", "lookup"), lookup(identity, "detail"), "已查"
    )
    detail = s.results["detail"]
    assert len(json.dumps(detail, ensure_ascii=False)) <= budget
    assert detail.get("truncated") and detail["original_characters"] > len(text)
    args = {"handle": detail["artifact_handle"], "path": [field]}
    pieces = []

    def read(results):
        if f"page{len(pieces)}" in results:
            page = results[f"page{len(pieces)}"]
            pieces.append(page["value"])
            if not page.get("next_cursor"):
                return "已核完"
            assert page["next_cursor"] == str(sum(map(len, pieces)))
            args["cursor"] = page["next_cursor"]
        s.queue.append(read)
        return "read_result", dict(args), f"page{len(pieces)}"

    await s.turn(harness, scene._private(env, "取原文", "pages"), read)
    assert "".join(pieces) == text


async def test_two_schedules_are_updated_by_their_own_records(database, tmp_path, evidence):
    s = Script(evidence)
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, s.provider)
    repository, _, _ = await scene._automation(env, chat, settings, database)
    schedules = {
        name: {
            "name": name,
            "goal": name + "提醒",
            "trigger": {"type": "daily", "hour": hour, "minute": 0},
        }
        for name, hour in (("早", 8), ("晚", 20))
    }
    for name, text in (("早", "做个安排"), ("晚", "再加晚间提醒")):
        await s.turn(
            harness,
            scene._private(env, text, name),
            ("manage_schedule", {"action": "create", **schedules[name]}, name),
            "已安排",
        )

    def update(name, results):
        (entry,) = [record for record in results["list"]["schedules"] if record["name"] == name]
        spec = schedules[name] | {"goal": name + "提醒并鼓励"}
        return "manage_schedule", {"action": "update", "id": entry["id"], **spec}, "edit" + name

    await s.turn(
        harness,
        scene._private(env, "别忘了鼓励", "edit"),
        ("get_schedules", {}, "list"),
        lambda r: update("晚", r),
        lambda r: update("早", r),
        ("get_schedules", {}, "after"),
        "均已更新",
    )
    assert len(s.results["after"]["schedules"]) == 2
    for name in schedules:
        original = s.results[name]
        current = await repository.get(original["id"])
        assert s.results["edit" + name]["id"] == original["id"]
        assert current.version_id != original["version_id"]
        assert current.script["goal"] == name + "提醒并鼓励"


async def test_merge_and_revise_only_selected_originals(database, tmp_path, evidence):
    s = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, s.provider)
    reports = {"甲": "调查结果 17", "乙": "调查结果 23"}
    for name, report in reports.items():
        await s.turn(harness, scene._private(env, name, name), start(name, name), report)
    originals = await scene._rows(database, work)
    original_budget = await scene._rows(database, budgets)
    for names in ("乙甲", "甲", "乙"):
        goal = ("合并" if len(names) > 1 else "修订") + names
        sources = [s.results[name]["id"] for name in names]

        def deliver(results, selected=names):
            report = "、".join(
                results["read" + name].get("completion_text", "查不到") for name in selected
            )
            return "send", {"text": report}, "deliver" + selected

        await s.turn(
            harness,
            scene._private(env, goal, goal),
            *(
                lookup(identity, "read" + name)
                for name, identity in zip(names, sources, strict=True)
            ),
            start(goal + " 来源 " + " ".join(sources), goal),
            deliver,
            "完成",
        )
        (created,) = await scene._rows(database, work, work.c.id == s.results[goal]["id"])
        assert created["parent_work_id"] is None and created["state"] == "completed"
        assert created["goal"] == goal + " 来源 " + " ".join(sources)
        delivered = s.results["deliver" + names]
        assert delivered["status"] == "succeeded"
        async with database.read_session() as reader:
            event = await reader.get(ChatEventModel, delivered["event_id"])
        assert event.content == "、".join(reports[name] for name in names)
    roots = await scene._rows(database, work)
    current_budget = await scene._rows(database, budgets)
    assert len(roots) == 5 and all(row in roots for row in originals)
    assert all(row in current_budget for row in original_budget)


def screenshot(env, color):
    image = io.BytesIO()
    Image.new("RGB", (3, 2), color=color).save(image, format="PNG")
    return snapshot_bytes(env.store, "screen.png", image.getvalue())


@pytest.mark.parametrize("unavailable", [False, True])
async def test_resend_uses_exact_snapshot_and_revision_has_a_new_owner(
    database, tmp_path, evidence, unavailable
):
    s = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, s.provider)
    original = screenshot(env, "red")
    identity = original["artifact_id"]
    send = {"file": {"artifact_id": identity}}
    await s.turn(
        harness,
        scene._private(env, "给我原版", "create"),
        start("原图", "open"),
        ("send", send, "original"),
        "结束",
    )
    (root,) = await scene._rows(database, work)
    assert s.results["original"]["status"] == "succeeded"
    if unavailable:
        # Simulate unavailable original bytes, not a claim that Work archival
        # automatically deletes published Workspace snapshots.
        (blob,) = env.store.root.glob("*.blob")
        blob.unlink()
        env.store.cleanup()
    newer = screenshot(env, "green")
    evidence.update(original=original, replacement=newer)
    await s.turn(
        harness,
        scene._private(env, "只把原版再发给我一次", "again"),
        ("send", send, "again"),
        lambda r: "已发送" if r["again"].get("status") == "succeeded" else "原图不可用",
    )
    assert await scene._rows(database, work) == [root]
    receipts = await scene._rows(database, SocialOperationModel.__table__)
    sent = [
        row for row in receipts if row["action"] == "send_message" and row["status"] == "succeeded"
    ]
    if unavailable:
        assert len(sent) == 1 and s.results["again"].get("status") != "succeeded"
        assert evidence["responses"][-1]["response"] == "原图不可用"
        return
    assert len(sent) == 2 and len({row["event_id"] for row in sent}) == 2
    assert s.results["again"]["artifact_id"] == identity != newer["artifact_id"]
    assert env.store.read_bytes(identity)[0]["sha256"] == original["sha256"]
    await s.turn(
        harness,
        scene._private(env, "按原版改一版", "edit"),
        lookup(root["id"], "verify"),
        start("修订原图 " + identity, "revision"),
        "修订完成",
    )
    assert identity in str(s.results["verify"]["steps"])
    roots = await scene._rows(database, work)
    assert len(roots) == 2 and root in roots
    revision = next(row for row in roots if row != root)
    assert revision["goal"] == "修订原图 " + identity
    assert revision["parent_work_id"] is None and revision["state"] == "completed"


@pytest.mark.skipif(os.name != "posix", reason="Manager safe FDs require POSIX")
@pytest.mark.parametrize("unavailable", [False, True])
async def test_copy_sent_file_by_event_after_work_completion(
    database, tmp_path, evidence, unavailable
):
    s = Script(evidence)
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, s.provider)
    workspace = env.service.workspace_service
    chat._tools.workspace_service = workspace
    async with manager_socket(tmp_path, env.store, env.store.root / "media-cache") as (
        manager,
        socket,
    ):
        workspace.sandbox.socket = socket
        folder = manager.files.root
        paper = folder / "paper.md"
        original, revised = b"# First draft\n", b"# Final draft\n"
        send = {"file": {"path": paper.name}}
        paper.write_bytes(original)
        await s.turn(
            harness,
            scene._private(env, "发一下论文初稿", "draft"),
            start("交付初稿", "open"),
            ("send", send, "draft"),
            "结束",
        )
        (root,) = await scene._rows(database, work)
        assert root["state"] == "completed"
        receipt = s.results["draft"]
        assert receipt["status"] == "succeeded", receipt
        if unavailable:
            (blob,) = env.store.root.glob("*.blob")
            blob.unlink()
            env.store.cleanup()
        paper.write_bytes(revised)
        await s.turn(
            harness,
            scene._private(env, "再发一下改好的版本", "revision"),
            ("send", send, "revision"),
            "结束",
        )
        newer = s.results["revision"]
        assert newer["status"] == "succeeded", newer
        assert newer["artifact_id"] != receipt["artifact_id"]
        source = {"event_id": receipt["event_id"], "attachment": 0}
        await s.turn(
            harness,
            scene._private(env, "把初稿和新版分别复制出来", "recover"),
            ("copy_file", {**source, "destination": "first.md"}, "first"),
            ("copy_file", {**source, "attachment": 1, "destination": "bad.md"}, "bad"),
            ("copy_file", {"artifact_id": newer["artifact_id"], "destination": "new.md"}, "new"),
            "结束",
        )
        first = folder / "first.md"
        evidence["copies"] = {
            "original_sha256": sha(original),
            "revised_sha256": sha(revised),
            "copied_sha256": sha(first.read_bytes()) if first.exists() else None,
        }
        assert root in await scene._rows(database, work)
        assert (folder / "new.md").read_bytes() == revised
        assert not (folder / "bad.md").exists()
        assert s.results["bad"]["error"] == "attachment_not_found"
        if unavailable:
            assert not first.exists()
            assert s.results["first"].get("error")
        else:
            assert first.exists(), s.results["first"]
            assert first.read_bytes() == original
            assert s.results["first"]["version"] == sha(original)


async def test_peer_can_send_own_screenshot_while_unrelated_parent_still_waits(
    database, tmp_path, evidence
):
    s = Script(evidence)
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, s.provider)
    redeploy(chat, subagents_enabled=True)
    async with database.immediate_session() as writer:
        peer = await ensure_person(writer, "10002")

    def peer_message(text, key):
        return replace(
            scene._group(env, text, key),
            sender=SenderIdentity("10002", nickname="乙"),
            person_id=peer,
        )

    own = screenshot(env, "green")["artifact_id"]
    candidate = screenshot(env, "red")["artifact_id"]
    await s.turn(
        harness,
        peer_message("我的截图，先保存", "peer-source"),
        start("乙的截图", "save"),
        own,
    )
    source = await scene._event_id(database, "peer-source")
    await s.turn(
        harness,
        scene._group(env, "生成候选等我确认", "parent"),
        start("甲的任务", "open"),
        ("start_subtask", {"goal": "生成候选截图"}, "child"),
        ("send", {"text": "要哪种样式？"}, "question"),
        lambda r: ("wait", {"for": [{"question_event_id": r["question"]["event_id"]}]}, "wait"),
    )
    parent = s.results["open"]["id"]
    child = s.results["child"]["id"]
    (before,) = await scene._rows(database, waits)
    s.queue.append(("manage_task", {"action": "finish", "result": candidate}, "finish"))
    executor = make_child_executor(
        WorkRepository(database),
        chat=chat,
        config=chat._runtime_config,
        runner=chat.runtime.runner,
        load_tools=chat.runtime.runner.main_contract.definitions,
        router=env.router,
    )
    assert await executor.run(child) is None
    await s.turn(
        harness,
        scene._group(env, "候选做好了吗", "progress"),
        lookup(child, "allowed"),
        "已查",
    )
    assert candidate in str(s.results["allowed"]["result"])
    assert "completion_text" not in s.results["allowed"]
    await s.turn(
        harness,
        replace(
            peer_message("把结果截图发一下", "peer-request"),
            reply_to_event_id=source,
            reply_to_message_id="peer-source",
        ),
        ("get_tasks", {"parent": parent, "status": "all"}, "children"),
        lookup(child, "denied"),
        lookup(s.results["save"]["id"], "own"),
        lambda r: ("send", {"file": {"artifact_id": r["own"].get("completion_text", "")}}, "share"),
        "已核对",
    )
    assert "result_ref" not in s.results["children"]["tasks"][0]
    assert s.results["denied"]["progress_available"] is False
    assert "result" not in s.results["denied"] and candidate not in str(s.results["denied"])
    assert await scene._rows(database, waits) == [before]
    assert before["work_id"] == parent and before["status"] == "active"
    assert len(await scene._rows(database, work)) == 3
    assert s.results["share"].get("artifact_id") == own
    assert s.results["share"]["status"] == "succeeded"
