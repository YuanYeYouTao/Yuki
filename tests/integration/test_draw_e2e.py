"""E2E: Yuki draws and edits pictures with a key she already has, and sends them herself.

The actual ``ApplicationContainer`` with a testing Manager; chat and pictures both come from
one loopback vendor. Nothing here reaches a real provider.

Failure cases, written before the code:
  D1  no key can draw (DeepSeek only, a ChatGPT plan only), and she is not told what is missing,
      or a request goes out anyway;
  D2  a reference is missing, unreadable or no picture, and the drawing is paid for anyway;
  D3  a GIF, or a picture whose name says another format, breaks the request;
  D4  a refusal for content is tried again at another provider;
  D5  quota, rate limit, missing model, missing activation and missing verification all read the
      same, or a fallback is asked although the picture may already be drawn;
  D6  the connection drops or the process restarts after sending, and it is drawn a second time,
      or the Work waits for ever;
  D7  an empty or broken picture is reported as drawn;
  D8  the task is cancelled while drawing, and the picture is sent later;
  D9  one tool call delivered twice pays twice;
  D10 one of several pictures fails and the finished ones are lost, or the loss is not said;
  D11 the picture is sent before she has seen it, or she never sees it;
  D12 references reach the provider in another order, without saying what they are, or with
      account numbers, event numbers or paths;
  D13 a drawing that takes minutes holds up other chats, or its picture is lost to the turn;
  D14 a result given as an address is not fetched, or its name follows the declared format;
  D15 her environment is unreachable, and a picture is paid for that cannot be stored;
  D16 the cost is missing from the usage records;
  D17 an explicit ``image_generation`` route is ignored, or a deployment without one fails;
  D18 somebody who is no administrator is refused, or told no after a number of pictures;
  D19 the route cannot be read or saved with the existing model configuration, is not used until
      a restart, or cannot be taken out again.
  D24 a refusal with reported cost or positive token counts (even just a breakdown)
      is bought again on the spare,
      or the failed call loses its actual usage, classification or unknown outcome;
  D25 a switch is missing from usage or the watchdog, a separate call counts as a switch,
      or the recovered head never clears the alert.

  D26 a numeric code defined for another protocol or a dotted suffix causes a second purchase;
  D27 a custom address is replaced before generation or editing, or a selected workspace is lost.

Facts go to ``test-results/draw-e2e/<case>.json`` without IDs or timings.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from tests.integration.test_work_foreground_e2e import _cancel
from tests.support.drawing_scene import (
    BLUE,
    GREEN,
    RED,
    call,
    color_of,
    disconnect,
    drawing_scene,
    drawn,
    failed,
    image_requests,
    picture,
    pictures_in,
    plan_profile,
    profile,
    save,
    tool_result,
    until,
    usage,
)
from tests.support.one_api_vendor import OneApiVendor, chat_answer

from yuki.drawing import service as drawing_service
from yuki.identity.db_models import CanonicalPersonModel
from yuki.model_runtime.health import model_fallback_facts
from yuki.runtime.work_schema_v1 import work
from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel


class Script:
    """The main model: one answer per request that offers it ``draw``, in order."""

    def __init__(self, *steps: Any) -> None:
        self.steps, self.bodies = list(steps), []

    def __call__(self, body: dict[str, Any]) -> Any:
        if not any(item["function"]["name"] == "draw" for item in body.get("tools") or ()):
            return chat_answer("ok")
        self.bodies.append(body)
        step = self.steps.pop(0) if self.steps else chat_answer("done")
        return step(body) if callable(step) else step


def _send_drawn(body: dict[str, Any], drawing: str = "draw-1") -> Any:
    (made,) = tool_result(body, drawing)["images"]
    return call("send", {"text": "画好了", "file": {"path": made["path"]}}, f"send-{drawing}")


async def _works(database) -> list[dict[str, Any]]:
    async with database.read_session() as reader:
        return [dict(row) for row in (await reader.execute(select(work))).mappings()]


async def _runs(database) -> list[dict[str, Any]]:
    async with database.read_session() as reader:
        table = SandboxTaskRunModel.__table__
        return [dict(row) for row in (await reader.execute(select(table))).mappings()]


async def _wakeups(database) -> list[str]:
    async with database.read_session() as reader:
        return list(await reader.scalars(select(SandboxTaskContinuationModel.state)))


def _images_sent(scene: Any) -> int:
    return sum(part["type"] == "image" for part in scene.sent())


async def test_she_draws_looks_and_sends(database, tmp_path, monkeypatch):
    art = picture(BLUE)
    sent_before_seeing = []
    script = Script(
        call("draw", {"prompt": "一片蓝色的海", "aspect": "landscape"}, "draw-1"),
        lambda body: sent_before_seeing.append(list(scene.sent())) or _send_drawn(body),
    )
    with OneApiVendor(
        {"/chat/completions": script, "/images/generations": lambda _body: drawn(art)}
    ) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            await scene.say("画一张海", "ask")
            await until(lambda: scene.sent())
            sent = scene.sent()
            result = tool_result(script.bodies[1], "draw-1")
            stored = scene.file(result["images"][0]["path"]).read_bytes()
        (request,) = image_requests(vendor)
    facts = {
        "request": request["body"],
        "request_path": request["path"],
        "result": {**result, "id": "…", "images": [{**result["images"][0], "path": "…"}]},
        "folder": str(Path(result["images"][0]["path"]).parent),
        "seen": [color_of(item) for item in pictures_in(script.bodies[1])],
        "sent_before_seeing": sent_before_seeing[0],
        "sent": [part["type"] for part in sent],
        "usage": usage(database),
        "wakeups": await _wakeups(database),
    }
    save("draw-look-send", facts)
    assert request["authorization"].endswith("draw-key-synthetic")  # the chat key draws
    assert facts["seen"] == ["blue"] and facts["sent_before_seeing"] == [], facts  # D11
    assert stored == art
    assert "image" in facts["sent"], facts
    assert facts["wakeups"] == ["observed"], facts  # the turn that saw it is not woken again
    assert facts["usage"] == [
        {
            "profile_id": "main",
            "provider": "openai",
            "model": "gpt-image-2.6-flare",
            "success": 1,
            "prompt_tokens": 20,
            "completion_tokens": 100,
            "total_tokens": 120,
            "physical_request_count": 1,
            "unknown_usage_request_count": 0,
            "error_category": None,
        }
    ], facts  # D16


async def test_anybody_in_a_group_draws_as_often_as_they_like(database, tmp_path, monkeypatch):
    rounds = 6
    script = Script(
        *(
            step
            for index in range(rounds)
            for step in (
                call("draw", {"prompt": f"第{index}张"}, f"draw-{index}"),
                lambda body, made=f"draw-{index}": call(
                    "send",
                    {
                        "text": "好了",
                        "file": {"path": tool_result(body, made)["images"][0]["path"]},
                    },
                    f"send-{made}",
                ),
                chat_answer("done"),
            )
        )
    )
    with OneApiVendor(
        {"/chat/completions": script, "/images/generations": lambda _body: drawn(picture(BLUE))}
    ) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            async with database.immediate_session() as writer:
                await writer.execute(update(CanonicalPersonModel).values(is_superuser=False))
            for index in range(rounds):
                await scene.say("画一张", f"ask-{index}", group=True)
                await until(lambda want=index + 1: _images_sent(scene) == want)
        requests = len(image_requests(vendor))
    async with database.read_session() as reader:
        superusers = list(
            await reader.scalars(
                select(CanonicalPersonModel.id).where(CanonicalPersonModel.is_superuser)
            )
        )
    facts = {
        "administrators": len(superusers),
        "asked": rounds,
        "requests": requests,
        "sent": _images_sent(scene),
        "usage_rows": len(usage(database)),
    }
    save("anybody-draws", facts)
    assert facts == {
        "administrators": 0,
        "asked": rounds,
        "requests": rounds,
        "sent": rounds,
        "usage_rows": rounds,
    }  # D18


async def test_editing_with_two_references_in_order(database, tmp_path, monkeypatch):
    """One picture from the chat, one from her files; the second is a GIF named ``.png``."""
    script = Script(
        lambda body: call(
            "draw",
            {
                "prompt": "把第2张图的帽子戴到第1张图的猫头上，其他都不变",
                "references": [
                    {"what": "要改的猫的照片", "event_id": posted, "attachment": 0},
                    {"what": "帽子", "path": "/workspace/hat.png"},
                ],
            },
            "draw-1",
        ),
        _send_drawn,
    )
    with OneApiVendor(
        {"/chat/completions": script, "/images/edits": lambda _body: drawn(picture(BLUE))}
    ) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            posted = await scene.post_picture(picture(RED, size=(3000, 400)))
            scene.file("/workspace/hat.png").write_bytes(picture(GREEN, kind="GIF"))
            await scene.say("把帽子给猫戴上", "ask")
            await until(lambda: scene.sent())
        (request,) = image_requests(vendor)
    body = request["body"]
    references = pictures_in(body)
    facts = {
        "path": request["path"],
        "prompt": body["prompt"],
        "fields": sorted(body),
        "references": [color_of(item) for item in references],
        "jpeg": [item.startswith(b"\xff\xd8\xff") for item in references],
        "seen": [color_of(item) for item in pictures_in(script.bodies[1])][-1],
    }
    save("edit-two-references", facts)
    assert facts["path"] == "/v1/images/edits"
    assert facts["references"] == ["red", "green"] and facts["jpeg"] == [True, True], facts  # D3
    assert facts["prompt"] == (  # D12: numbered, described, and nothing that names an account
        "参考图按顺序：\n第1张：要改的猫的照片\n第2张：帽子\n\n"
        "把第2张图的帽子戴到第1张图的猫头上，其他都不变"
    )
    assert facts["fields"] == ["background", "images", "model", "prompt"], facts
    assert facts["seen"] == "blue", facts


NOBODY = {
    "deepseek_only": lambda url: profile(url, "deepseek"),
    "unknown_relay": lambda url: profile(url, "openai_compatible"),
    "anthropic": lambda url: profile(url, "anthropic", protocol="anthropic_messages"),
    "chatgpt_plan": lambda _url: plan_profile(),
}


@pytest.mark.parametrize("case", list(NOBODY))
async def test_without_a_key_that_draws_she_is_told_what_is_missing(
    case, database, tmp_path, monkeypatch
):
    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(BLUE))}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": NOBODY[case](vendor.base_url)}
        ) as scene:
            result = await scene.draw({"prompt": "一只猫"})
        requests = image_requests(vendor)
    save(f"no-model-{case}", result)
    assert result["ok"] is False and result["error"] == "no_image_model", result  # D1
    assert "OpenAI" in result["message"] and "key" in result["message"], result
    assert requests == []


async def test_a_route_to_the_chatgpt_plan_says_so(database, tmp_path, monkeypatch):
    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(BLUE))}) as vendor:
        profiles = {"main": profile(vendor.base_url), "art": plan_profile()}
        async with drawing_scene(database, tmp_path, monkeypatch, profiles, route=["art"]) as scene:
            result = await scene.draw({"prompt": "一只猫"})
        requests = image_requests(vendor)
    save("no-model-route-to-plan", result)
    # D17: the operator's own route is not silently replaced by the chat key.
    assert result["error"] == "no_image_model" and "image_generation" in result["message"], result
    assert requests == []


ENDINGS = {
    # case: (first answer, error, whether the second provider of the route draws instead)
    "content": (failed(400, "moderation_blocked"), "content_refused", False),
    "quota": (failed(429, "insufficient_quota"), "quota_exhausted", True),
    "rate": (failed(429, "rate_limit_exceeded"), "rate_limited", True),
    "model": (failed(404, "model_not_found"), "model_unavailable", True),
    "verification": (
        failed(403, "", "Your organization must be verified to use the model"),
        "key_rejected",
        True,
    ),
    "overloaded": (failed(503, "server_is_overloaded"), "provider_overloaded", True),
    "key": (failed(401, "invalid_api_key"), "key_rejected", True),
    "request": (failed(400, "invalid_value", "size is not supported"), "request_refused", False),
    "support": (
        failed(500, "server_error", "Contact support with your API key identifier (1008)"),
        "provider_failed",
        False,
    ),
    "foreign_quota": (failed(500, "1008"), "provider_failed", False),
    "foreign_model": (failed(400, "1211"), "request_refused", False),
    "server": (failed(500, "server_error"), "provider_failed", False),
    "gateway_timeout": (failed(504, ""), "draw_outcome_unknown", False),
    "gateway_conflict": (failed(504, "insufficient_quota"), "draw_outcome_unknown", False),
    "disconnected": (disconnect, "draw_outcome_unknown", False),
    "empty": ((200, {"data": []}), "no_image", False),
    "corrupt": (drawn(b"not a picture"), "invalid_image", False),
    "cut_off": (drawn(picture(BLUE, size=(400, 300))[:-200]), "invalid_image", False),
}


@pytest.mark.parametrize("case", list(ENDINGS))
async def test_each_failure_is_explained_and_paid_at_most_once(
    case, database, tmp_path, monkeypatch
):
    answer, error, falls_back = ENDINGS[case]
    with (
        OneApiVendor(
            {"/images/generations": answer if callable(answer) else lambda _body: answer}
        ) as first,
        OneApiVendor({"/images/generations": lambda _body: drawn(picture(GREEN))}) as second,
    ):
        profiles = {
            "main": profile(first.base_url),
            "art": profile(first.base_url, model="first-model"),
            "spare": profile(second.base_url, model="second-model"),
        }
        async with drawing_scene(
            database, tmp_path, monkeypatch, profiles, route=["art", "spare"]
        ) as scene:
            routed = await scene.draw({"prompt": "一只猫"}, "routed")
        asked = [len(image_requests(first)), len(image_requests(second))]
    rows = usage(database)
    facts = {
        "result": {key: value for key, value in routed.items() if key not in {"id", "images"}},
        "asked": asked,
        "usage": [[row["model"], row["success"], row["error_category"]] for row in rows],
    }
    save(f"failure-{case}", facts)
    assert asked == [1, int(falls_back)], facts  # D4 + D5 + D6
    if falls_back:
        assert routed["status"] == "succeeded" and routed["seen"] == ["green"], facts
        assert facts["usage"][1] == ["second-model", 1, None], facts
    else:
        assert routed["ok"] is False and routed["error"] == error, facts
        assert routed["message"] and routed["seen"] == [], facts  # D7
    assert facts["usage"][0][0] == "first-model", facts  # D16 + D17


@pytest.mark.parametrize(
    ("case", "status", "response", "error"),
    [
        ("rate", 429, {"error": {"code": "rate_limit_exceeded"}}, "rate_limited"),
        ("tokens", 503, {"usage": {"input_tokens": 12}}, "provider_overloaded"),
        ("gemini", 429, {"usageMetadata": {"promptTokenCount": 12}}, "rate_limited"),
        ("thinking", 429, {"usageMetadata": {"thoughtsTokenCount": 7}}, "rate_limited"),
        (
            "detail",
            503,
            {"usage": {"input_tokens_details": {"image_tokens": 3}}},
            "provider_overloaded",
        ),
        ("embedded", 200, {"data": [{"error": {"code": "1008"}}]}, "quota_exhausted"),
        ("empty", 200, {"data": []}, "no_image"),
        ("timeout", 504, {}, "draw_outcome_unknown"),
    ],
)
async def test_failed_drawing_keeps_its_usage_without_buying_a_second_picture(
    case, status, response, error, database, tmp_path, monkeypatch
):
    body = dict(response)
    gemini = "usageMetadata" in body
    if "usage" not in body and not gemini:
        body["usage"] = {"cost": 0.012345}
    path = ":generateContent" if gemini else "/images/generations"
    with (
        OneApiVendor({path: lambda _: (status, body)}) as first,
        OneApiVendor({"/images/generations": lambda _: drawn(picture(GREEN))}) as spare,
    ):
        art = (
            profile(first.origin + "/v1beta", "gemini", protocol="gemini")
            if gemini
            else profile(first.base_url, "minimax" if case == "embedded" else "openai")
        )
        profiles = {"art": art, "spare": profile(spare.base_url)}
        async with drawing_scene(
            database, tmp_path, monkeypatch, profiles, route=["art", "spare"]
        ) as scene:
            result = await scene.draw({"prompt": "只画一次"}, "once")
            replay = await scene.draw({"prompt": "只画一次"}, "once")
            summary = await scene.app.management_facts.usage("all")
        asked = [len(image_requests(first)), len(image_requests(spare))]
    rows = usage(database)
    facts = {
        "asked": asked,
        "error": result.get("error"),
        "replayed": result == replay,
        "usage": rows,
        "summary": summary.splitlines()[0],
    }
    save(f"failed-usage-{case}", facts)
    assert asked == [1, 0] and facts["replayed"], facts
    assert result["error"] == error and result["seen"] == [], facts
    (row,) = rows
    assert not row["success"] and row["error_category"] == (
        f"HTTP{status}" if status != 200 else error
    ), facts
    assert row["total_tokens"] is None and row["unknown_usage_request_count"] == 1, facts
    if "cost" in body.get("usage", {}):
        assert "画图费用 0.012345" in summary and "未报费用" not in summary, facts
    else:
        assert "1 次未报费用" in summary, facts
        assert row["prompt_tokens"] == (12 if case in {"tokens", "gemini"} else None), facts


async def test_image_fallback_is_one_switch_and_the_next_call_uses_the_head(
    database, tmp_path, monkeypatch
):
    answers = iter(
        (
            (429, {"error": {"code": "rate_limit_exceeded"}, "usage": {"total_tokens": 0}}),
            drawn(picture(BLUE)),
        )
    )
    states = []
    with (
        OneApiVendor({"/images/generations": lambda _: next(answers)}) as first,
        OneApiVendor({"/images/generations": lambda _: drawn(picture(GREEN))}) as spare,
    ):
        profiles = {"art": profile(first.base_url), "spare": profile(spare.base_url)}
        async with drawing_scene(
            database, tmp_path, monkeypatch, profiles, route=["art", "spare"]
        ) as scene:
            app = scene.app
            for call_id in ("fallback", "head"):
                result = await scene.draw({"prompt": "画一张"}, call_id)
                health = await model_fallback_facts(app.models, app.model_invocations)
                fact = health["model_fallback:image_generation"]
                states.append((result["seen"], fact["state"], fact["healthy"]))
            summary = await app.management_facts.usage("all")
        asked = [len(image_requests(first)), len(image_requests(spare))]
    facts = {"asked": asked, "states": states, "summary": summary.splitlines()[0]}
    save("fallback-usage", facts)
    assert "转到备用 1 次" in facts["summary"], facts
    assert states == [(["green"], "spare", False), (["blue"], "art", True)], facts
    assert asked == [2, 1] and usage(database)[0]["total_tokens"] == 0, facts


async def test_the_chat_key_alone_never_moves_on_to_another_provider(
    database, tmp_path, monkeypatch
):
    """Without a route the other keys were not configured for drawing by anybody."""
    with (
        OneApiVendor({"/images/generations": lambda _body: failed(429, "slow_down")}) as first,
        OneApiVendor({"/images/generations": lambda _body: drawn(picture(GREEN))}) as second,
    ):
        profiles = {"main": profile(first.base_url), "other": profile(second.base_url, "xai")}
        async with drawing_scene(database, tmp_path, monkeypatch, profiles) as scene:
            result = await scene.draw({"prompt": "一只猫"})
        asked = [len(image_requests(first)), len(image_requests(second))]
    save("no-implicit-fallback", {"error": result["error"], "asked": asked})
    assert (result["error"], asked) == ("rate_limited", [1, 0]), result


async def test_the_first_key_that_draws_is_used_when_the_chat_key_cannot(
    database, tmp_path, monkeypatch
):
    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(GREEN))}) as vendor:
        profiles = {
            "main": profile(vendor.base_url, "deepseek"),
            "a": profile(vendor.base_url, "xai"),
            "b": profile(vendor.base_url, "openai"),
        }
        async with drawing_scene(database, tmp_path, monkeypatch, profiles) as scene:
            result = await scene.draw({"prompt": "一只猫"})
        (request,) = image_requests(vendor)
    save("first-key-that-draws", {"model": request["body"]["model"], "seen": result["seen"]})
    assert request["body"]["model"] == "grok-imagine-image-2.0" and result["seen"] == ["green"]


REFERENCES = {
    "missing_file": {"path": "/workspace/none.png"},
    "text_file": {"path": "/workspace/notes.png"},
    "unknown_event": {"event_id": 999999, "attachment": 0},
    "unknown_artifact": {"artifact_id": "00000000-0000-0000-0000-000000000000"},
    "two_sources": {"path": "/workspace/ok.png", "event_id": 1, "attachment": 0},
}


async def test_a_route_saved_with_the_model_configuration_is_used_at_once(
    database, tmp_path, monkeypatch
):
    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(BLUE))}) as vendor:
        async with drawing_scene(
            database,
            tmp_path,
            monkeypatch,
            {"main": profile(vendor.base_url, "deepseek")},
            started=False,
        ) as scene:
            files = scene.app.config_files
            before = await scene.draw({"prompt": "海"}, "before")
            read = await files.read()
            document = read["document"]
            document["profiles"]["pictures"] = profile(vendor.base_url, model="picture-model")
            document["routes"]["image_generation"] = "pictures"
            await files.save(read["revision"], {"document": document})
            routed = await scene.draw({"prompt": "海"}, "routed")
            saved = await files.read()
            del saved["document"]["routes"]["image_generation"]
            del saved["document"]["profiles"]["pictures"]
            await files.save(saved["revision"], {"document": saved["document"]})
            after = await scene.draw({"prompt": "海"}, "after")
        models = [item["body"]["model"] for item in image_requests(vendor)]
    facts = {
        "tasks": read["tasks"],
        "optional_tasks": read["optional_tasks"],
        "before": before["error"],
        "route_read_back": saved["valid"],
        "seen": routed["seen"],
        "models": models,
        "after": after["error"],
    }
    save("route-saved", facts)
    assert "image_generation" not in facts["tasks"], facts
    assert facts["optional_tasks"] == ["image_generation"], facts
    assert facts["before"] == facts["after"] == "no_image_model", facts
    assert facts["seen"] == ["blue"] and models == ["picture-model"], facts  # D19


async def test_a_bad_reference_is_named_before_anything_is_paid(database, tmp_path, monkeypatch):
    facts = {}
    with OneApiVendor({"/images": lambda _body: drawn(picture(BLUE))}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            scene.file("/workspace/ok.png").write_bytes(picture(RED))
            scene.file("/workspace/notes.png").write_text("only words", encoding="utf-8")
            for case, reference in REFERENCES.items():
                facts[case] = await scene.draw(
                    {
                        "prompt": "改一下",
                        "references": [
                            {"what": "原图", "path": "/workspace/ok.png"},
                            {"what": "另一张", **reference},
                        ],
                    },
                    case,
                )
            facts["too_many"] = await scene.draw(
                {
                    "prompt": "改一下",
                    "references": [{"what": "原图", "path": "/workspace/ok.png"}] * 17,
                },
                "too_many",
            )
        requests = image_requests(vendor)
    save("bad-references", facts)
    assert requests == [] and usage(database) == []  # D2
    for case in REFERENCES:
        assert facts[case]["ok"] is False and "第2张参考图" in facts[case]["message"], facts[case]
    assert facts["too_many"]["error"] == "too_many_references", facts


async def test_nothing_is_paid_while_her_environment_is_unreachable(
    database, tmp_path, monkeypatch
):
    with OneApiVendor({"/images": lambda _body: drawn(picture(BLUE))}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            scene.app.sandbox_client.socket = tmp_path / "absent.sock"
            result = await scene.draw({"prompt": "一只猫"})
        requests = image_requests(vendor)
    save("environment-down", result)
    assert result["error"] == "sandbox_unavailable" and requests == [], result  # D15


async def test_the_same_call_twice_pays_once(database, tmp_path, monkeypatch):
    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(BLUE))}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            together = await asyncio.gather(
                *(scene.draw({"prompt": "一只猫"}, "same") for _ in range(3))
            )
            later = await scene.draw({"prompt": "一只猫"}, "same")
            files = sorted(scene.file("/workspace/drawings").iterdir())
        requests = image_requests(vendor)
    facts = {
        "requests": len(requests),
        "files": len(files),
        "results": [item["seen"] for item in (*together, later)],
        "one_run": len({item["id"] for item in (*together, later)}) == 1,
        "usage": len(usage(database)),
    }
    save("same-call-twice", facts)
    assert facts == {  # D9
        "requests": 1,
        "files": 1,
        "results": [["blue"]] * 4,
        "one_run": True,
        "usage": 1,
    }


async def test_a_result_by_address_is_fetched_at_once_and_named_by_its_bytes(
    database, tmp_path, monkeypatch
):
    """The address says PNG, the server says PNG, the bytes are a JPEG."""
    art = picture(GREEN, kind="JPEG")
    with OneApiVendor(
        {"/images/generations": lambda _body: (200, {"data": [{"url": address}]})},
        files={"/files/a.png": art},
    ) as vendor:
        address = vendor.origin + "/files/a.png"
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url, "zhipu")}
        ) as scene:
            result = await scene.draw({"prompt": "一片草地", "format": "png"}, "first")
            stored = scene.file(result["images"][0]["path"]).read_bytes()
            vendor.files.clear()
            gone = await scene.draw({"prompt": "一片草地"}, "second")
    facts = {
        "format": result["images"][0]["format"],
        "suffix": Path(result["images"][0]["path"]).suffix,
        "seen": result["seen"],
        "gone": {**gone, "id": "…", "message": gone["message"].replace(address, "<address>")},
        "usage": [row["success"] for row in usage(database)],
    }
    save("result-by-address", facts)
    assert (facts["format"], facts["suffix"], facts["seen"]) == ("jpeg", ".jpg", ["green"])  # D14
    assert stored == art
    # Drawn and paid: she is told so and keeps the address, and nothing is drawn again.
    assert gone["error"] == "image_download_failed" and "<address>" in facts["gone"]["message"]


async def test_one_failed_picture_keeps_the_others(database, tmp_path, monkeypatch):
    def partly(_body):
        status, payload = drawn(picture(BLUE), b"broken", picture(GREEN))
        payload["data"].append({"error": {"code": "1027", "message": "output blocked"}})
        return status, payload

    with OneApiVendor({"/images/generations": partly}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url, "minimax")}
        ) as scene:
            result = await scene.draw({"prompt": "三联画"})
    facts = {"seen": result["seen"], "kept": len(result["images"]), "message": result["message"]}
    save("partly-drawn", facts)
    assert facts["seen"] == ["blue", "green"] and facts["kept"] == 2, facts  # D10
    assert facts["message"].startswith("另有 2 张"), facts


class Slow:
    """A provider that takes as long as the test wants."""

    def __init__(self, answer: Any) -> None:
        self.answer, self.asked, self.release = answer, threading.Event(), threading.Event()

    def __call__(self, _body: dict[str, Any]) -> Any:
        self.asked.set()
        self.release.wait(30)
        return self.answer


async def test_a_long_drawing_leaves_other_chats_alone(database, tmp_path, monkeypatch):
    monkeypatch.setattr(drawing_service, "FOREGROUND_SECONDS", 0.2)
    slow = Slow(drawn(picture(BLUE)))
    started, read, seen, delivered = {}, {}, [], {}

    def wait_for_drawing(body):
        started.update(tool_result(body, "draw-1"))
        return call("wait", {"for": [{"run": started["id"]}]}, "wait-1")

    def send_picture(body):
        read.update(tool_result(body, "read-1"))
        seen.extend(pictures_in(body))
        return call("send", {"file": {"path": read["images"][0]["path"]}}, "send-1")

    def finish(body):
        delivered.update(tool_result(body, "send-1"))
        return chat_answer("done")

    model = Script(call("draw", {"prompt": "一片海"}, "draw-1"), wait_for_drawing)
    with OneApiVendor({"/chat/completions": model, "/images/generations": slow}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            await scene.say("画一片海", "ask")
            await until(slow.asked.is_set)
            model.steps.append(call("send", {"text": "群里的回答"}, "group-send"))
            await scene.say("群里的问题", "other", group=True)
            await until(lambda: scene.sent())
            meanwhile = [part["type"] for part in scene.sent()]
            (run,) = await _runs(database)
            still_drawing = run["run_id"] == started["id"] and run["completion_json"] is None
            # The run signal can wake Main before the separate completion notification.
            model.steps.extend(
                (call("read_command", {"id": started["id"]}, "read-1"), send_picture, finish)
            )
            slow.release.set()
            await until(lambda: delivered)
            sends = [
                (action, [part["type"] for part in params["message"]])
                for action, params in scene.env.bot.calls
                if action in {"send_private_msg", "send_group_msg"}
            ]
        requests = image_requests(vendor)
    facts = {
        "started": {**started, "id": "…"},
        "other_chat_answered_while_drawing": still_drawing and meanwhile == ["text"],
        "read": {key: value for key, value in read.items() if key not in {"id", "images"}},
        "original_run": read["id"] == started["id"],
        "seen": [color_of(item) for item in seen],
        "platform": sends,
        "delivery": delivered["status"],
        "requests": len(requests),
        "usage": [[row["success"], row["total_tokens"]] for row in usage(database)],
    }
    save("long-drawing", facts)
    assert facts["started"]["status"] == "running", facts
    assert facts["other_chat_answered_while_drawing"], facts  # D13
    assert facts["original_run"] and facts["read"]["status"] == "succeeded", facts
    assert sends == [("send_group_msg", ["text"]), ("send_private_msg", ["image"])], facts
    assert facts["delivery"] == "succeeded", facts
    assert facts["seen"] == ["blue"] and facts["requests"] == 1, facts
    assert facts["usage"] == [[1, 120]], facts  # D16: recorded after the turn that asked


async def test_a_cancelled_task_sends_nothing(database, tmp_path, monkeypatch):
    monkeypatch.setattr(drawing_service, "FOREGROUND_SECONDS", 0.2)
    slow = Slow(drawn(picture(BLUE)))
    script = Script(
        call("draw", {"prompt": "一片海"}, "draw-1"),
        lambda body: call("wait", {"for": [{"run": tool_result(body, "draw-1")["id"]}]}, "wait-1"),
    )
    with OneApiVendor({"/chat/completions": script, "/images/generations": slow}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            await scene.say("画一片海", "ask")
            await until(slow.asked.is_set)
            (row,) = await _works(database)
            await _cancel(database, scene.env, row)
            slow.release.set()
            folder = scene.file("/workspace/drawings")
            await until(lambda: folder.is_dir() and any(folder.iterdir()))
            await asyncio.sleep(2.5)  # one round of the wakeup worker
            stored = len(list(folder.iterdir()))
            sent = scene.sent()
            (row,) = await _works(database)
        requests = len(image_requests(vendor))
    facts = {
        "state": row["state"],
        "sent": sent,
        "stored": stored,
        "requests": requests,
        "model_requests": len(script.bodies),
        "usage": [item["success"] for item in usage(database)],
    }
    save("cancelled-while-drawing", facts)
    assert facts == {  # D8: paid for, so kept and counted, but nobody receives it
        "state": "cancelled",
        "sent": [],
        "stored": 1,
        "requests": 1,
        "model_requests": 2,
        "usage": [1],
    }


async def test_a_restart_in_the_middle_is_unknown_and_never_drawn_again(
    database, tmp_path, monkeypatch
):
    slow = Slow(drawn(picture(BLUE)))
    script = Script(call("draw", {"prompt": "一片海"}, "draw-1"))
    with OneApiVendor({"/chat/completions": script, "/images/generations": slow}) as vendor:
        profiles = {"main": profile(vendor.base_url)}
        async with drawing_scene(database, tmp_path, monkeypatch, profiles) as scene:
            asking = asyncio.create_task(scene.say("画一片海", "ask"))
            await until(slow.asked.is_set)
            env = scene.env
        await asyncio.gather(asking, return_exceptions=True)
        slow.release.set()
        script.steps = [lambda _body: call("send", {"text": "刚才没收到图"}, "send-1")]
        async with drawing_scene(database, tmp_path, monkeypatch, profiles, env=env) as scene:
            await until(lambda: scene.sent())
            (row,) = await _runs(database)
            again = await scene.tool("read_command", {"id": row["run_id"]}, "again")
        requests = len(image_requests(vendor))
    told = str(script.bodies[-1]["messages"][-6:])
    facts = {
        "requests": requests,
        "model_was_told": "draw_outcome_unknown" in told,
        "read_again": {**again, "id": "…"},
        "sent": [part["data"].get("text") for part in scene.sent()],
    }
    save("restart-while-drawing", facts)
    assert facts["requests"] == 1, facts  # D6
    assert facts["model_was_told"], facts
    assert again["error"] == "draw_outcome_unknown" and "可能已经画好" in again["message"], facts


async def test_a_drawing_cannot_be_stopped_and_says_so(database, tmp_path, monkeypatch):
    monkeypatch.setattr(drawing_service, "FOREGROUND_SECONDS", 0.05)
    slow = Slow(drawn(picture(BLUE)))
    with OneApiVendor({"/images/generations": slow}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url)}
        ) as scene:
            running = await scene.draw({"prompt": "一片海"})
            stopped = await scene.tool(
                "control_command", {"id": running["id"], "action": "cancel"}, "stop"
            )
            slow.release.set()
            finished = await scene.tool(
                "read_command", {"id": running["id"], "wait_seconds": 10}, "read"
            )
    facts = {"running": running["status"], "stopped": stopped, "finished": finished["status"]}
    facts["stopped"]["id"] = "…"
    save("cannot-stop", facts)
    assert stopped["ok"] is False and "不能撤回" in stopped["message"], facts
    assert (facts["running"], facts["finished"]) == ("running", "succeeded"), facts


@pytest.mark.parametrize("role", ["vision", "embedding", "asr"])
async def test_auxiliary_key_only_draws_at_its_own_provider(database, tmp_path, monkeypatch, role):
    """D20. The only drawing key is a non-chat one. Don't skip it, move it to an
    unrelated address, use a disabled connection, or send the key to a lookalike."""
    from dataclasses import replace

    from yuki.model_runtime import image_routes

    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(BLUE))}) as vendor:
        preset = next(p for p in image_routes.PROVIDER_PRESETS if p.provider == "openai")
        monkeypatch.setattr(
            image_routes, "PROVIDER_PRESETS", (replace(preset, default_base_url=vendor.base_url),)
        )
        facts = []
        env = None
        for enabled, suffix in ((True, "/different"), (False, ""), (True, "")):
            connection = {
                "enabled": enabled,
                "base_url": vendor.base_url + suffix,
                "model": "auxiliary",
                "api_key_env": "YUKI_TEST_DRAW_KEY",
            }
            if role == "embedding":
                connection["provider"] = "openai_compatible"
            async with drawing_scene(
                database,
                tmp_path,
                monkeypatch,
                {"main": profile("https://chat.invalid/v1", "deepseek")},
                started=False,
                auxiliary={role: connection},
                env=env,
            ) as scene:
                env = scene.env
                result = await scene.draw({"prompt": "海"}, str(len(facts)))
                facts.append(result.get("error") or result["seen"])
    save(f"auxiliary-{role}", {"outcomes": facts})
    assert facts == ["no_image_model", "no_image_model", ["blue"]]
    assert len(image_requests(vendor)) == 1


async def test_drawing_billing_is_only_the_amount_reported(database, tmp_path, monkeypatch):
    """D21. Credits are lost, charged twice, or displayed as zero when unreported."""
    answers = iter((drawn(picture(BLUE), usage={"cost": 0.012345}), drawn(picture(BLUE))))
    with OneApiVendor({"/images/generations": lambda _body: next(answers)}) as vendor:
        async with drawing_scene(
            database, tmp_path, monkeypatch, {"main": profile(vendor.base_url, "openrouter")}
        ) as scene:
            for call in ("one", "one", "two"):
                assert (await scene.draw({"prompt": "海"}, call))["seen"] == ["blue"]
            summary = await scene.app.management_facts.usage("today")
        assert len(image_requests(vendor)) == 2
    save("reported-cost", {"usage": summary})
    assert "0.012345" in summary and "1 次未报费用" in summary


async def test_empty_api_key_does_not_preempt_other_vendors(database, tmp_path, monkeypatch):
    """D22. Auto-detection tries a keyless connection before a usable one."""
    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(BLUE))}) as vendor:
        async with drawing_scene(
            database,
            tmp_path,
            monkeypatch,
            {
                "main": profile(vendor.base_url, "openai", api_key_env=""),
                "other": profile(vendor.base_url, "xai"),
            },
        ) as scene:
            outcome = await scene.draw({"prompt": "天空"})
        (request,) = image_requests(vendor)
    save("configured-only", {"model": request["body"]["model"]})
    assert outcome["seen"] == ["blue"] and request["body"]["model"].startswith("grok-")


async def test_workspace_endpoint_keeps_the_configured_host(database, tmp_path, monkeypatch):
    """D23. A custom Qwen workspace endpoint is skipped or rewritten to the public host."""
    import httpx

    workspace = "fixture.cn-beijing.maas.aliyuncs.com"
    addresses = []
    send = httpx.AsyncClient.send
    with OneApiVendor({"/images/generations": lambda _body: drawn(picture(BLUE))}) as vendor:

        async def loopback(client, request, **kwargs):
            if request.url.host == workspace:
                addresses.append(str(request.url))
                request.url = httpx.URL(vendor.base_url + "/images/generations")
            return await send(client, request, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", loopback)
        base = f"https://{workspace}/compatible-mode/v1"
        async with drawing_scene(
            database,
            tmp_path,
            monkeypatch,
            {"main": profile(base, "openai_compatible")},
            started=False,
        ) as scene:
            result = await scene.draw({"prompt": "天空"})
    save("qwen-workspace", {"addresses": addresses})
    assert result.get("seen") == ["blue"] and addresses == [base + "/images/generations"]


@pytest.mark.parametrize(
    ("label", "address", "provider", "protocol", "edit"),
    [
        ("custom", "/team-a/private/v2", "openai", "anthropic_messages", "edits"),
        ("gateway", "/team-a/private/v2", "openai_compatible", "chat_completions", "edits"),
        (
            "ark",
            "https://ark.cn-beijing.volces.com/api/v3",
            "doubao",
            "chat_completions",
            "generations",
        ),
        (
            "workspace",
            "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "qwen",
            "chat_completions",
            "generations",
        ),
    ],
)
async def test_configured_roots_for_generation_and_edit(
    database, tmp_path, monkeypatch, label, address, provider, protocol, edit
):
    import httpx

    send = httpx.AsyncClient.send
    addresses = []

    def answer(_):
        return drawn(picture(BLUE))

    with OneApiVendor({"/images/generations": answer, "/images/edits": answer}) as vendor:
        base = address if address.startswith("https") else vendor.origin + address

        async def loopback(client, request, **kwargs):
            if "/images/" in request.url.path:
                addresses.append(str(request.url))
                request.url = httpx.URL(vendor.origin + request.url.path)
            return await send(client, request, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", loopback)
        profiles = {
            "main": profile(vendor.base_url, "openai_compatible"),
            "art": profile(base, provider, protocol=protocol, capabilities=[]),
        }
        async with drawing_scene(
            database, tmp_path, monkeypatch, profiles, route=["art"], started=False
        ) as scene:
            scene.file("/workspace/a.png").write_bytes(picture(RED))
            prompt = await scene.draw({"prompt": "雨"}, "generation")
            edited = await scene.draw(
                {"prompt": "雪", "references": [{"what": "原图", "path": "/workspace/a.png"}]},
                "edit",
            )
    save(
        "configured-roots-" + label,
        {"addresses": [a.replace(vendor.origin, "<loopback>") for a in addresses]},
    )
    assert prompt["seen"] == edited["seen"] == ["blue"]
    assert addresses == [base + "/images/generations", base + "/images/" + edit]
