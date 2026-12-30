"""E2E: the owner switches the main model by one sentence and never loses the chat (#955).

One loopback HTTP vendor serves every profile through the production adapters; the owner's
QQ message, the scripted ``yuki("model …")`` call, the profile file, the running router,
the fallback chain and the watchdog are real. Facts go to
``test-results/yuki-model-switch-e2e.json`` without IDs or timings.

Failure cases written before the implementation:

S1  (11) an unknown profile, one without the tools capability, one whose vendor refuses
    tool declarations, answers "no such model" or is down is saved as the main model, or
    the original no longer answers afterwards;
S2  the check sends no tool declaration, or declares other tools than a chat does;
S3  the old main is not the first fallback, an existing fallback is lost or listed twice,
    or the reply does not say from, to, effect and undo;
S4  an old main that cannot follow the new protocol is dropped without saying so;
S5  the profile file changes while the check runs and the change is overwritten;
S6  (12) after the switch the main answers 404, or 400/403 "model does not exist" or "no
    access to this model", and no fallback answers, or the watchdog has nothing to tell
    the owner;
S7  another HTTP 400 reaches the fallback, also one that merely mentions a model;
S8  (13) with every model down ``/ai admin model rollback`` needs a model, or fails;
S9  ``model fallback`` accepts the main model or an unknown name, or pays for checking a
    profile that already was a fallback;
S10 ``model test`` changes anything;
S11 a member switches the model, or the refusal names a profile;
S12 a second rollback cannot return to the state before the first;
S13 a non-chat route silently alters chat or sends an image; a bad profile, a duplicate,
    or a request to bypass the chat check persists; the picture route cannot return to auto;
S14 purpose details are hidden from a member or expose an account; an account's weekly
    limit cannot be changed or removed, or a member changes it;
S15 loss of authority while checking the new model is ignored when saving.

S16 selecting a search connection edits the chat model, loses the old choice or sends
    a request; an unknown destination is saved; changing the model of an existing embedding
    connection discloses or changes the endpoint or is called effective before restart.
S17 a waiting Work wakes on the new route, loses its original fallback or repeats an
    earlier tool after a switch and restart, or ordinary chat inherits the old route.
S18 a removed or edited profile is resurrected from a checkpoint or the change of
    route goes unexplained when the previous provider contract is gone.
S19 an intervening profile or key change redirects a paid test, live edit, switch or
    later fallback probe to a different connection, replay pays for a rejected probe,
    or rotating only the key reorders the saved capability arrays.

Reproduce: ``uv run pytest -q tests/integration/test_yuki_model_switch_e2e.py``.
"""

from __future__ import annotations

import hashlib
import json
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.support.manage_scene import MEMBER, ManageScene, chat_answer, refusal

from yuki.model_runtime.health import model_fallback_facts
from yuki.runtime.work_schema_v1 import work

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "yuki-model-switch-e2e.json"
RESULTS: dict[str, Any] = {}
RESPONSES_PROFILE = (
    '[profiles.wide]\nprovider = "openai"\nprotocol = "responses"\nmodel = "wide-model"\n'
    'base_url = "{base}"\napi_key_env = ""\ntimeout_seconds = 5\nmax_retries = 0\n'
    "default_temperature = 0.7\ndefault_max_output_tokens = 2048\n"
    'capabilities = ["tools", "structured_output"]\n'
)


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_yuki_model_switch_e2e.py",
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
async def scene(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "second", "third")) as current:
        yield current


def _routing(scene: ManageScene) -> tuple[str, list[str]]:
    document = tomllib.loads(scene.profiles.read_text(encoding="utf-8"))
    return document["routes"]["chat_agent"], document.get("fallbacks", {}).get("chat_agent", [])


async def test_switching_checks_with_the_real_tools_then_saves_and_can_go_back(scene):
    (shown,) = await scene.say("现在用的哪个模型", ["model show"])
    assert shown["main"]["profile"] == "main" and shown["fallbacks"] == []
    (switched,) = await scene.say("换成 second", ["model use second"])
    assert _routing(scene) == ("second", ["main"])
    text = switched["output"]
    assert "main → second" in text and "兜底：main" in text
    assert "撤回：model rollback" in text and "新对话立即生效" in text
    # S2: one check, with exactly the declaration a chat request carries.
    (probe,) = scene.probes
    declared = [tool["function"]["name"] for tool in probe["tools"]]
    assert probe["model"] == "second-model" and "yuki" in declared
    assert declared == [tool["function"]["name"] for tool in scene.chats[0]["tools"]]
    await scene.say("你好")
    assert scene.chats[-1]["model"] == "second-model"

    # S3: the previous fallbacks stay behind the previous main, once.
    await scene.say("再换成 third", ["model use third"])
    assert _routing(scene) == ("third", ["second", "main"])
    await scene.say("还是 second 吧", ["model use second"])
    assert _routing(scene) == ("second", ["third", "main"])

    # S12
    await scene.say("撤回", ["model rollback"])
    assert _routing(scene) == ("third", ["second", "main"])
    await scene.say("撤回刚才的撤回", ["model rollback"])
    assert _routing(scene) == ("second", ["third", "main"])
    RESULTS["S2_S3_S12_switch"] = {"declared_tools": len(declared), "reply": text}
    RESULTS["transcript_switch"] = scene.transcript[:3]


@pytest.mark.parametrize(
    ("case", "answer", "said"),
    [
        ("no-tools", lambda _: refusal(400, "tools are not supported by this model"), "拒绝"),
        ("no-model", lambda _: (404, {"error": {"code": "model_not_found"}}), "不存在"),
        ("down", lambda _: refusal(503, "overloaded"), "不可用"),
        ("bad-key", lambda _: refusal(401, "invalid api key"), "认证"),
    ],
)
async def test_a_failed_check_saves_nothing(scene, case, answer, said):
    before = scene.profiles.read_bytes()
    scene.models["second-model"] = answer
    (refused,) = await scene.say("换成 second", ["model use second"])
    assert refused["ok"] is False and refused["error"] == "model_test_failed"
    assert said in refused["message"] and "没有修改" in refused["message"]
    assert scene.profiles.read_bytes() == before
    await scene.say("你好")
    assert scene.chats[-1]["model"] == "main-model"
    assert len(scene.probes) == 1
    RESULTS[f"S1_{case}"] = {"message": refused["message"]}


async def test_unknown_profiles_and_missing_capability_cost_no_request(database, tmp_path):
    extra = (
        '[profiles.plain]\nprovider = "openai_compatible"\nprotocol = "chat_completions"\n'
        'model = "plain-model"\nbase_url = "http://127.0.0.1:9/v1"\napi_key_env = ""\n'
        "timeout_seconds = 5\nmax_retries = 0\ndefault_temperature = 0.7\n"
        "default_max_output_tokens = 2048\ncapabilities = []\n"
    )
    async with ManageScene(database, tmp_path, names=("main", "second"), extra=extra) as scene:
        unknown, plain, same = await scene.say(
            "换模型", ["model use secnd", "model use plain", "model use main"]
        )
        assert "second" in unknown["message"] and "用法：model use" in unknown["message"]
        assert "工具" in plain["message"]
        assert "已经是主模型" in same["output"]
        assert scene.probes == [] and _routing(scene) == ("main", [])
        RESULTS["S1_unknown"] = {"unknown": unknown["message"], "plain": plain["message"]}


async def test_an_incompatible_old_main_is_named(database, tmp_path):
    def responses(body: dict[str, Any]):
        return 200, {
            "id": "resp-1",
            "status": "completed",
            "model": body["model"],
            "output": [
                {
                    "id": "msg-1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "OK", "annotations": []}],
                }
            ],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }

    async with ManageScene(database, tmp_path, names=("main",)) as scene:
        text = scene.profiles.read_text(encoding="utf-8")
        scene.answers["/responses"] = responses
        scene.profiles.write_text(
            text.replace(
                "[routes]", RESPONSES_PROFILE.format(base=scene.vendor.base_url) + "[routes]"
            ),
            encoding="utf-8",
        )
        (switched,) = await scene.say("换成 wide", ["model use wide"])
        assert _routing(scene) == ("wide", [])
        assert "main" in switched["output"] and "不能兜底" in switched["output"]
        assert "没有兜底" in switched["output"]
        RESULTS["S4_incompatible"] = {"reply": switched["output"]}


async def test_a_file_changed_during_the_check_is_kept(scene):
    def edited(_body):
        text = scene.profiles.read_text(encoding="utf-8")
        scene.profiles.write_text(text + "\n# edited elsewhere\n", encoding="utf-8")
        return chat_answer("OK")

    scene.models["second-model"] = edited
    (refused,) = await scene.say("换成 second", ["model use second"])
    assert refused["error"] == "version_conflict"
    assert scene.profiles.read_text(encoding="utf-8").endswith("# edited elsewhere\n")
    assert _routing(scene) == ("main", [])
    RESULTS["S5_changed_meanwhile"] = {"message": refused["message"]}


@pytest.mark.parametrize(
    ("command", "target", "key_only", "expected_probes"),
    [
        ("model test second", "second", False, []),
        ("model test second", "second", True, []),
        ("model use second", "second", False, []),
        ("model fallback second third", "third", False, ["second-model"]),
        ("model edit main model next-model", "main", False, []),
    ],
)
async def test_probe_uses_the_original_bundle_revision(
    scene, monkeypatch, command, target, key_only, expected_probes
):
    from yuki.capabilities.invocation import current_invocation

    management = scene.app.command_service.management
    files = management.commands.models._operations.files
    if key_only:
        initial = await files.read()
        initial["document"]["profiles"][target]["api_key_env"] = "TEST_ONLY"
        # Same capabilities in opposite orders. A key-only save must preserve both
        # arrays, regardless of this process's hash seed.
        initial["document"]["profiles"][target]["capabilities"].reverse()
        await files.save(
            initial["revision"],
            {"document": initial["document"], "api_keys": {"TEST_ONLY": "synthetic-a"}},
        )
    snapshot = await files.read()
    original = scene.profiles.read_bytes()
    read = files.model_connection
    revisions = []

    async def change_before_read(profile_id, *args, **kwargs):
        if profile_id == target and not revisions:
            spec = {"document": snapshot["document"]}
            if key_only:
                spec["api_keys"] = {"TEST_ONLY": "synthetic-b"}
            else:
                spec["document"]["profiles"][target]["model"] = "swapped-id"
            revisions.append(await files.save(snapshot["revision"], spec))
        return await read(profile_id, *args, **kwargs)

    execute = management.execute
    calls = []

    async def recorded(name, arguments, runtime):
        calls.append((name, arguments, runtime, current_invocation.get()))
        return await execute(name, arguments, runtime)

    monkeypatch.setattr(files, "model_connection", change_before_read)
    monkeypatch.setattr(management, "execute", recorded)
    (refused,) = await scene.say("检查一下模型", [command])
    assert [p["model"] for p in scene.probes] == expected_probes
    assert refused["error"] == "version_conflict"
    name, arguments, runtime, context = calls[0]
    token = current_invocation.set(context)
    try:
        replayed = await execute(name, arguments, runtime)
    finally:
        current_invocation.reset(token)
    assert replayed.error_code == "version_conflict"
    assert [p["model"] for p in scene.probes] == expected_probes
    assert (await files.read())["revision"] == revisions[0] != snapshot["revision"]
    assert (scene.profiles.read_bytes() == original) is key_only
    assert _routing(scene) == ("main", [])
    RESULTS[f"S19_{command}_{'key' if key_only else 'profile'}"] = {
        "error": refused["error"],
        "replay": replayed.error_code,
        "probes": expected_probes,
        "profile_file_unchanged": scene.profiles.read_bytes() == original,
    }


@pytest.mark.parametrize(
    ("case", "status", "message"),
    [
        ("404", 404, "model_not_found"),
        ("400", 400, "1211"),
        ("403-no-access", 403, "Project does not have access to model `second-model`"),
    ],
)
async def test_a_main_model_that_disappeared_is_answered_by_the_fallback(
    scene, case, status, message
):
    await scene.say("换成 second", ["model use second"])
    scene.models["second-model"] = lambda _body: (status, {"error": {"code": message}})
    before = len(scene.chats)
    await scene.say("你好")
    assert [body["model"] for body in scene.chats[before:]] == ["second-model", "main-model"]
    assert scene.transcript[-1]["handled"] == "chat"
    # The watchdog reads persisted calls. Wait for the asynchronous diagnostic batch.
    await scene.app.model_invocations.writer.drain()
    facts = await model_fallback_facts(scene.app.models, scene.app.model_invocations)
    # The watchdog tells the owner from this fact, naming the profile that answers instead.
    assert facts["model_fallback:chat_agent"]["state"] == "main"
    assert facts["model_fallback:chat_agent"]["healthy"] is False
    RESULTS[f"S6_{case}"] = {"answered_by": "main"}


@pytest.mark.parametrize(
    "message",
    [
        "模型输入中引用的附件不存在",
        "You have access to the model, but input must be a string",
        "This model does not support image input",
        "messages: text content blocks must be non-empty",
        "tool_choice is not supported for this model",
        "Invalid file: the file for this model request was not found in storage",
    ],
)
async def test_other_bad_requests_do_not_reach_the_fallback(scene, message):
    await scene.say("换成 second", ["model use second"])
    scene.models["second-model"] = lambda _body: refusal(400, message)
    before = len(scene.chats)
    await scene.say("你好")
    assert {body["model"] for body in scene.chats[before:]} == {"second-model"}
    RESULTS.setdefault("S7_other_400", []).append(message)


async def test_typed_rollback_works_while_every_model_is_down(scene):
    await scene.say("换成 second", ["model use second"])
    for name in ("main-model", "second-model", "third-model"):
        scene.models[name] = lambda _body: refusal(503, "down")
    requests = len(scene.vendor.requests)
    reply = await scene.admin("model rollback")
    assert "second → main" in reply and _routing(scene) == ("main", [])
    assert len(scene.vendor.requests) == requests
    refused = await scene.admin("model use third")
    assert "没有修改" in refused and _routing(scene) == ("main", [])
    RESULTS["S8_all_down"] = {"reply": reply}


async def test_fallback_order_and_connection_check(scene):
    (checked,) = await scene.say("third 能用吗", ["model test third"])
    assert "可用" in checked["output"] and _routing(scene) == ("main", [])
    probes = len(scene.probes)
    wrong_main, unknown, empty = await scene.say(
        "改兜底", ["model fallback main", "model fallback fourth", "model fallback"]
    )
    assert "主模型" in wrong_main["message"] and "third" in unknown["message"]
    assert "用法：model fallback" in empty["message"]
    assert len(scene.probes) == probes and _routing(scene) == ("main", [])
    (added,) = await scene.say("兜底用 second", ["model fallback second"])
    assert "无 → second" in added["output"] and _routing(scene) == ("main", ["second"])
    assert len(scene.probes) == probes + 1
    # S9: only the newly added profile is checked.
    await scene.say("third 排第一", ["model fallback third second"])
    assert _routing(scene) == ("main", ["third", "second"])
    assert [body["model"] for body in scene.probes[probes:]] == ["second-model", "third-model"]
    RESULTS["S9_S10_fallback"] = {"reply": added["output"], "test": "可用"}


async def test_a_member_cannot_switch(scene):
    before = scene.profiles.read_bytes()
    (refused,) = await scene.say("换成 second", ["model use second"], user=MEMBER)
    assert refused["error"] == "superuser_required" and "main" not in refused["message"]
    assert scene.profiles.read_bytes() == before and scene.probes == []
    RESULTS["S11_member"] = {"message": refused["message"]}


async def test_route_edits_only_one_purpose_and_never_buys_a_picture(scene):
    before = _routing(scene)
    changed, drawing, current = await scene.say(
        "设置梦和画图",
        [
            "model route memory_dream second third",
            "model route image_generation third second",
            "model show",
        ],
    )
    assert changed["change"]["from"] == ["main"]
    assert drawing["change"]["to"] == ["third", "second"]
    assert current["routes"]["memory_dream"] == ["second", "third"]
    assert current["routes"]["image_generation"] == ["third", "second"]
    assert _routing(scene) == before and not scene.probes
    saved = scene.profiles.read_bytes()
    for line in (
        "model route chat_agent third",
        "model route memory_self_reflection missing",
        "model route plugin_agent_session third third",
        "model route image_generation third missing",
    ):
        (refused,) = await scene.say("改一下", [line])
        assert refused["ok"] is False, (line, refused)
        assert scene.profiles.read_bytes() == saved
    (auto,) = await scene.say("恢复自动", ["model route image_generation auto"])
    assert auto["change"]["to"] == ["auto"]
    assert "image_generation" not in tomllib.loads(scene.profiles.read_text())["routes"]
    assert not scene.probes
    RESULTS["S13_routes"] = {"dream": changed["change"], "automatic": auto["change"]}


async def test_plan_limit_is_private_to_edit_and_usage_is_public(database, tmp_path):
    extra = "[oauth_accounts.personal_plan]\nweekly_credit_limit = 800.0\n"
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        listed, shown, usage, refused = await scene.say(
            "哪几个模型，订阅用了多少",
            ["model list", "model show", "model plan", "model limit personal_plan 100"],
            user=MEMBER,
            group=True,
        )
        assert "main-model" in str(listed)
        assert {
            "chat_agent",
            "memory_self_reflection",
            "memory_dream",
            "plugin_agent_session",
        } <= set(shown["routes"])
        assert {"embedding", "vision", "asr", "search"} <= set(shown["connections"])
        assert "personal_plan" not in str([listed, shown, usage])
        assert usage["accounts"][0]["limit"] == 800
        assert refused["error"] == "superuser_required"
        lowered, removed, check = await scene.say(
            "调整上限",
            ["model limit personal_plan 100", "model limit personal_plan none", "model plan"],
        )
        assert lowered["change"]["from"] == 800 and lowered["change"]["to"] == 100
        assert removed["change"]["from"] == 100
        assert check["accounts"][0]["limit"] is None
        assert check["accounts"][0]["account"] == "personal_plan"
        RESULTS["S14_plan"] = {"public": sorted(usage["accounts"][0]), "restored": True}


async def test_role_lost_while_the_model_test_was_running(scene, monkeypatch):
    operations = scene.app.command_service.management.commands.operations.model
    check = operations.check_chat

    async def revoke(*args):
        result = await check(*args)
        await scene.set_owner(False)
        return result

    monkeypatch.setattr(operations, "check_chat", revoke)
    (refused,) = await scene.say("换成 second", ["model use second"])
    assert refused["error"] == "capability_denied"
    assert _routing(scene) == ("main", [])
    RESULTS["S15_revoked"] = True


async def test_search_and_embedding_use_their_existing_connections(database, tmp_path):
    extra = RESPONSES_PROFILE.format(base="http://127.0.0.1:1") + (
        '[embedding]\nprovider = "openai_compatible"\nbase_url = "http://127.0.0.1:1"\n'
        'api_key_env = ""\nmodel = "smaller"\n'
    )
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        before = scene.profiles.read_bytes()
        refused, absent = await scene.say(
            "换一下", ["model route search missing", "model route vision missing"]
        )
        assert refused["ok"] is absent["ok"] is False
        assert scene.profiles.read_bytes() == before
        selected, current = await scene.say("改联网搜索", ["model route search wide", "model show"])
        assert selected["change"]["to"] == "wide"
        assert current["connections"]["search"]["profile"] == "wide"
        assert current["main"]["profile"] == "main"
        back, restored = await scene.say("撤销", [selected["change"]["undo"], "model show"])
        assert back["change"]["to"] == selected["change"]["from"]
        assert selected["change"]["from"] == "auto"
        assert restored["connections"]["search"]["profile"] == "main_search"
        assert "main_search" not in scene.profiles.read_text()
        edited, live = await scene.say("换向量模型", ["model route embedding larger", "model show"])
        assert "重启" not in edited["change"]["effective"]
        assert live["connections"]["embedding"] == "larger"
        saved = tomllib.loads(scene.profiles.read_text())
        assert saved["embedding"]["model"] == "larger"
        assert saved["embedding"]["base_url"] == "http://127.0.0.1:1"
        assert "127.0.0.1" not in str([selected, current, edited, live])
        assert not scene.probes
        RESULTS["S16_search_vector"] = {"search": selected["change"], "embedding": edited["change"]}


@pytest.mark.parametrize("case", ["hot", "restart", "missing", "edited"])
async def test_waiting_work_keeps_its_model_order(database, tmp_path, case, caplog):
    """A different chat switches the head and clears the fallbacks before the timer fires."""
    async with ManageScene(
        database,
        tmp_path,
        names=("main", "second", "third"),
        overrides={"runtime_work_enabled": True},
    ) as scene:
        await scene.admin("model fallback third")
        assert _routing(scene) == ("main", ["third"])
        await scene.say(
            "先确认收到，一小时后再继续",
            [("manage_task", {"action": "start", "goal": "定时提醒"})],
            [("send", {"text": "收到"})],
            [("wait", {"for": [{"seconds": 3600}]})],
            user=MEMBER,
        )
        async with database.read_session() as reader:
            original = (await reader.execute(select(work))).one()
        assert original.state == "waiting_external"
        assert sum("收到" in str(args.get("message")) for _, args in scene.bot.calls) == 1
        await scene.admin("model use second")
        await scene.admin("model fallback none")
        assert _routing(scene) == ("second", [])
        if case != "hot":
            await scene.close()
            document = scene.profiles.read_text()
            if case == "missing":
                scene.profiles.write_text(document.replace("[profiles.third]", "[profiles.other]"))
            elif case == "edited":
                scene.profiles.write_text(document.replace("main-model", "another-model"))
            await scene.start()
        await scene.say("在吗")
        assert scene.chats[-1]["model"] == "second-model"
        before = len(scene.chats)
        posted = len(scene.bot.calls)
        scene.models["main-model"] = lambda _: (404, {"error": {"code": "model_not_found"}})
        scene.batches = [[("manage_task", {"action": "finish"})]]
        assert await scene.app.work_scheduler._waits.deliver_due(time.time() + 7200) == 1
        await scene.app.work_scheduler.drain_once()
        order = [req["model"] for req in scene.chats[before:]]
        if case in {"missing", "edited"}:
            assert order == ["second-model"]
            assert "work_model_route_changed" in caplog.text and case in caplog.text
        else:
            assert order == ["main-model", "third-model"]
        assert not any("收到" in str(args.get("message")) for _, args in scene.bot.calls[posted:])
        async with database.read_session() as reader:
            final = (await reader.execute(select(work).where(work.c.id == original.id))).one()
        assert final.state == "completed" and final.model_requests > original.model_requests
        await scene.say("接下来呢")
        assert scene.chats[-1]["model"] == "second-model"
        RESULTS[f"S17_S18_{case}"] = {"work": order, "new_chat": "second-model"}


@pytest.mark.parametrize("target", ["main", "second"])
async def test_editing_a_live_chat_model_probes_candidate_before_save(scene, target):
    """An in-place ID edit must not bypass the chat route check, even for a fallback."""
    await scene.admin("model fallback second")
    scene.probes.clear()
    before = scene.profiles.read_bytes()
    scene.models["broken"] = lambda _: refusal(400, "tools are not supported")
    (failed,) = await scene.say("换成不可用型号", [f"model edit {target} model broken"])
    assert failed["error"] == "model_test_failed"
    assert scene.profiles.read_bytes() == before

    (saved,) = await scene.say("换个可用型号", [f"model edit {target} model available"])
    assert saved["change"]["to"] == "available"
    assert _routing(scene) == ("main", ["second"])
    assert [p["model"] for p in scene.probes] == ["broken", "available"]
    assert all(p["tools"] == scene.chats[0]["tools"] for p in scene.probes)
    assert "available" in await scene.admin("model show")
    await scene.admin("undo")
    assert "available" not in await scene.admin("model list")
    assert len(scene.probes) == 2
    RESULTS[f"edit_{target}"] = {"attempts": ["rejected", "accepted"], "undo_without_probe": True}


async def test_profile_receipt_replay_and_undo_keep_the_original_target(scene, monkeypatch):
    """Replaying add returns its receipt. A stale undo cannot erase a later profile edit."""
    from yuki.capabilities.invocation import current_invocation

    management = scene.app.command_service.management
    execute = management.execute
    calls = []

    async def recorded(name, arguments, runtime):
        calls.append((name, arguments, runtime, current_invocation.get()))
        return await execute(name, arguments, runtime)

    monkeypatch.setattr(management, "execute", recorded)
    (created,) = await scene.say("先加模型", ["model add extra second new-model"])
    assert created["success"]
    row = next(
        row for row in await scene.audits() if row.target_id == "model_profiles" and row.success
    )
    name, arguments, runtime, context = calls[0]
    token = current_invocation.set(context)
    try:
        replayed = await execute(name, arguments, runtime)
    finally:
        current_invocation.reset(token)
    assert str(created["revision"]) in str(replayed)
    assert [r.id for r in await scene.audits() if r.target_id == row.target_id and r.success] == [
        row.id
    ]
    assert [r.audit_id for r in await scene.receipts() if r.status == "succeeded"] == [row.id]
    await scene.admin("model edit extra default_temperature 0.4")
    (stale,) = await scene.say("撤回之前新增", [f"undo {row.id}"])
    assert stale["error"] == "version_conflict"
    saved = tomllib.loads(scene.profiles.read_text())
    assert saved["profiles"]["extra"]["default_temperature"] == 0.4
    await scene.admin("undo")
    assert (
        tomllib.loads(scene.profiles.read_text())["profiles"]["extra"]["default_temperature"] == 0.7
    )
    await scene.admin("model add spare second another")
    await scene.admin("undo")
    assert "spare" not in tomllib.loads(scene.profiles.read_text())["profiles"]
    RESULTS["profile_replay"] = {"writes": 1, "stale_undo": stale["error"], "undo_add": True}


async def test_undo_restores_environment_indirection_without_rendering_it(
    database, tmp_path, monkeypatch
):
    """A missing field is distinct from a literal default and an environment reference."""
    monkeypatch.setenv("SYNTHETIC_PRIVATE_LEVEL", "xhigh")
    extra = 'reasoning_effort_env = "SYNTHETIC_PRIVATE_LEVEL"\n'
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        await scene.admin("model effort low")
        assert "reasoning_effort_env" not in scene.profiles.read_text()
        answer = await scene.admin("undo")
        assert "SYNTHETIC_PRIVATE_LEVEL" not in answer and "xhigh" not in answer
        current = tomllib.loads(scene.profiles.read_text())["profiles"]["main"]
        assert current["reasoning_effort_env"] == "SYNTHETIC_PRIVATE_LEVEL"
        assert "reasoning_effort" not in current
        await scene.say("再来")
        assert scene.chats[-1]["reasoning_effort"] == "xhigh"
        RESULTS["undo_env"] = {"source_restored": True}


async def test_model_environment_marker_is_not_a_model_identity(database, tmp_path, monkeypatch):
    """An ID matching the public source marker still needs the real chat probe."""
    monkeypatch.setenv("PRIVATE_CHAT_MODEL", "sensitive-name")
    extra = 'model_env = "PRIVATE_CHAT_MODEL"\n'
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        before = scene.profiles.read_bytes()
        assert "sensitive-name" not in await scene.admin("model show")
        scene.models["env"] = lambda _: refusal(400, "tools are not supported")
        (failed,) = await scene.say("改型号", ["model edit main model env"])
        assert failed["error"] == "model_test_failed"
        assert scene.probes[-1]["model"] == "env"
        assert scene.profiles.read_bytes() == before
        await scene.admin("model effort high")
        assert "main reasoning_effort" in await scene.admin("changes model")
        RESULTS["model_env"] = {"redacted": True, "candidate_rejected": True}
