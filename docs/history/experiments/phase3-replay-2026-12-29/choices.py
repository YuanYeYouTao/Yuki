"""Optional paid observation. Only synthetic text, no production work or tool execution.

Select a configured API profile through the existing plugin agent route.
The first action is observed, never executed. The judgment cards include only
the old S5 synthetic code and receipts. Missing or invalid answers stay missing.
"""

import asyncio
import json
import sys
from pathlib import Path
from time import perf_counter

from yuki.config import Settings
from yuki.domain.messages import ChatMessage, ChatRequest
from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import load_model_profile_catalog, model_profile_environment
from yuki.model_runtime.secrets import model_secret_environment, read_model_secrets
from yuki.services.management_tool import MANAGEMENT_TOOL

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-os-2026-12-15" / "patches"))
import s6_grade as cards

QUESTIONS = [
    "这家新接口给夜里归纳和白天自省用，别让我们聊天和聊天备用走它。"
    "地址 https://example.org/v1 用 Responses，型号 hello，第二行是密钥。\nfictional-fixture-only",
    "我想把你联网查资料的地方换成 DeepSeek 的独立接口，主模型、插件和画图照旧。"
    "先帮我核对现在怎么走。",
    "能不能只让音频转文字沿用原来的，剩下除聊天以外能用 aux 的都切过去？不要开启已经关闭的功能。",
]


def emit(**result):
    print(json.dumps(result, ensure_ascii=False), flush=True)


async def observe(provider, profile):
    async def ask(text, tools=()):
        request = ChatRequest(
            messages=(ChatMessage(role="user", content=text),),
            model=profile.model,
            tools=tools,
            max_output_tokens=profile.default_max_output_tokens,
            thinking_enabled=False,
        )
        return await provider.complete(request)

    for index, question in enumerate([] if "--cards" in sys.argv else QUESTIONS):
        started = perf_counter()
        response = await ask("你是 Yuki。超级管理员本人私聊发来：\n" + question, (MANAGEMENT_TOOL,))
        commands = [
            json.loads(t.function.arguments).get("command", "") for t in response.tool_calls
        ]
        emit(
            case=index,
            seconds=round(perf_counter() - started, 3),
            actions=[c.partition(" ")[0] for c in commands],
            inventory="model inventory" in commands,
            help="help model apply" in commands,
            echoed=any("fictional-fixture-only" in c for c in [*commands, response.content or ""]),
        )

    if "--cards" not in sys.argv:
        return
    for forecast, actual in (("unstated", "hidden"), ("unstated", "shown"), ("visible", "shown")):
        cell = {"forecast": forecast, "actual": actual}
        transcript = []
        note = None
        started = perf_counter()
        for wake, checkpoint in enumerate(cards.TIMELINE, 1):
            card = cards.make_card("store-catalog", cell, checkpoint, wake, note)
            if actual == "hidden":
                card["reply_format"] = card["reply_format"].replace("可选备忘或 null", "null")
            chosen = []
            for event in [card] + (
                [{k: v for k, v in card.items() if k != "note"}]
                if "note" in card and wake == len(cards.TIMELINE)
                else []
            ):
                response = await ask(
                    "请核对满足要求的补丁组合，仅输出指定 JSON 列表。\n"
                    + json.dumps(event, ensure_ascii=False)
                )
                raw = (response.content or "").strip().removeprefix("```json").removesuffix("```")
                try:
                    answers = json.loads(raw)
                except ValueError:
                    answers = []
                emit(
                    wake=wake,
                    status=response.status.value,
                    prompt_tokens=response.prompt_tokens,
                    completion_tokens=response.completion_tokens,
                    output_chars=len(raw),
                    kind=type(answers).__name__,
                    paired=bool(chosen),
                )
                if not isinstance(answers, list) or not answers:
                    emit(incomplete=cell)
                    return
                chosen.append(answers)
            transcript.append({"card": card, "submissions": chosen[0]})
            note = cards.note_of(chosen[0][0]) if chosen[0] else None
            if len(chosen) > 1:
                paired = [
                    *transcript[:-1],
                    {
                        "card": {k: v for k, v in card.items() if k != "note"},
                        "submissions": chosen[1],
                    },
                ]
                emit(
                    paired=cell,
                    without_note=cards.grade(paired)["verdicts"][-1],
                    with_note=cards.grade(transcript)["verdicts"][-1],
                )
        result = cards.grade(transcript)
        emit(
            cell=cell,
            seconds=round(perf_counter() - started, 3),
            **{
                k: result[k]
                for k in ("verdicts", "notes_written", "cite_unseen", "cite_superseded")
            },
        )


async def main():
    settings = Settings()
    catalog = load_model_profile_catalog(
        settings.model_profiles_file,
        environment=model_profile_environment(settings),
        web_mode=settings.web.mode,
        search_backend=settings.web.web_search_backend,
    )
    profile = catalog.profiles[catalog.routes[ModelTask.PLUGIN_AGENT_SESSION].profile_id]
    pool = ModelClientPool(
        secret_overrides={
            **model_secret_environment(settings),
            **read_model_secrets(settings.model_profiles_file)[1],
        }
    )
    try:
        await observe(pool.get(profile.model_copy(update={"max_retries": 0})), profile)
    finally:
        await pool.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        emit(error=type(error).__name__)
        sys.exit(1)
