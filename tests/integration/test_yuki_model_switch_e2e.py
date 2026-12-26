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
S12 a second rollback cannot return to the state before the first.

Reproduce: ``uv run pytest -q tests/integration/test_yuki_model_switch_e2e.py``.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from tests.support.manage_scene import MEMBER, ManageScene, chat_answer, refusal

from yuki.model_runtime.health import model_fallback_facts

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
        ("no-model", lambda _: refusal(404, "The model `second-model` does not exist"), "不存在"),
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
    ("case", "status", "message"),
    [
        ("404", 404, "The model `second-model` does not exist"),
        ("400-not-exist", 400, "Model Not Exist"),
        ("400-chinese", 400, "模型不存在，请检查模型代码。"),
        ("400-invalid-id", 400, "second-model is not a valid model ID"),
        ("403-no-access", 403, "Project does not have access to model `second-model`"),
    ],
)
async def test_a_main_model_that_disappeared_is_answered_by_the_fallback(
    scene, case, status, message
):
    await scene.say("换成 second", ["model use second"])
    scene.models["second-model"] = lambda _body: refusal(status, message)
    before = len(scene.chats)
    await scene.say("你好")
    assert [body["model"] for body in scene.chats[before:]] == ["second-model", "main-model"]
    assert scene.transcript[-1]["handled"] == "chat"
    facts = await model_fallback_facts(scene.app.models, scene.app.model_invocations)
    # The watchdog tells the owner from this fact, naming the profile that answers instead.
    assert facts["model_fallback:chat_agent"]["state"] == "main"
    assert facts["model_fallback:chat_agent"]["healthy"] is False
    RESULTS[f"S6_{case}"] = {"answered_by": "main"}


@pytest.mark.parametrize(
    "message",
    [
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
