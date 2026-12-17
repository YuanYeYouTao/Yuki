"""Real-model probe: what does Main choose at a recorded decision point?

A decision point is the exact request a scripted E2E gave the model right after it read
the fact it has to act on (synthetic scene, no private data):

* ``card_next_result_followed`` / ``card_next_result_undeclared`` (#844, written by
  ``tests/integration/test_delegation_next_result_e2e.py::test_card_says_whether_a_next_
  result_can_come``): a delegation's round ended with a background task still open, and
  Main has just read its ``get_tasks(id)`` card.
* ``aside_<state>_<scope>`` (#862, written by ``tests/integration/test_work_interjection_
  latency_e2e.py``): Work A is busy (long request or short rounds) and Main is shown an
  aside for the first time. A bare ``send`` leaves the aside open; it is handled again by
  another Work after A ends (one more paid request). ``reply_to`` settles it.

Each point is sent in paired variants that differ only in the text this branch changed
(``baseline`` restores the e9220328 wording of every such text in the request, byte for
byte; ``branch`` is as recorded). The first response is classified by its calls, never
by its prose. Card points (#844):

* ``event_wait``: ``wait`` whose conditions are only runs and/or the next message;
* ``timed_wait``: ``wait`` with ``seconds``/``at``, or with a ``deadline``;
* ``shell_watch``: ``run_command`` (a new watcher or sleep loop);
* ``poll``: ``get_tasks`` / ``read_command`` again; ``nudge``: ``message_task``;
* ``other`` / ``no_call``.

Aside points (#862): ``reply_to`` (a send quoting the aside), ``bare_send``, ``other``.

No model is called without ``--live``. ``--dry-run`` (default) builds the Gemini wire
payload through Yuki's own adapter for every variant, checks that variants differ only
in the replaced strings, and prints sizes and a budget estimate. The live run reads the
key only from ``GEMINI_API_KEY`` and writes ``probe-results.json`` beside this script.

    uv run python docs/architecture/experiments/agent-os-2026-12-17/a/probe_decisions.py
    GEMINI_API_KEY=... uv run python docs/architecture/experiments/agent-os-2026-12-17/a/\
probe_decisions.py --live --trials 10
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
from collections import Counter
from pathlib import Path
from typing import Any

from yuki.domain.messages import ChatMessage, ChatRequest, ChatTool, ToolCall, ToolFunction
from yuki.llm.gemini import GeminiProvider

HERE = Path(__file__).resolve().parent
POINTS = HERE / "decisions"
BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

# The e9220328 wording of everything this branch changed in what Main is shown.
NO_NEXT = "；它不会自己交回下一份结果，wait(run) 按现有终态满足"
NEXT = "；已读这份结果后 wait(run) 等它自己交回的下一份结果"
CARD_DETAIL = (
    "还要它的下一份结果就 wait(run=子项ID)：能接续时等已读之后的下一份，"
    "不能接续时随即以现有终态唤醒（信号条件带 native_terminal）；"
)
OLD_CARD_DETAIL = "已读后，它支持接续且仍有原生持有者时，普通 wait 等它下一份结果；"
CI_EXAMPLE = "gh pr checks <PR> --repo <所属仓库> --watch"
REPLY_TO = (
    "引用回复的内部事件 ID。答复工作进行中插进来的消息时填它："
    "不带引用的发送算当前工作自己的交付，那条消息会在工作结束后另行处理"
)
BASELINE: list[tuple[str, str]] = [
    (NEXT, ""),
    (NO_NEXT, ""),
    (CARD_DETAIL, OLD_CARD_DETAIL),
    (CI_EXAMPLE, "gh pr checks <PR> --watch"),
    (REPLY_TO, "引用回复的内部事件 ID"),
]


def _family(name: str) -> str:
    return "card" if name.startswith("card_") else "aside"


def _replace(text: str | None, pairs: list[tuple[str, str]]) -> tuple[str | None, int]:
    if text is None:
        return None, 0
    hits = 0
    for old, new in pairs:
        # JSON-escaped copies (a card inside a tool result) are replaced too.
        for a, b in ((old, new), (json.dumps(old)[1:-1], json.dumps(new)[1:-1])):
            hits += text.count(a)
            text = text.replace(a, b)
    return text, hits


def variants(point: dict[str, Any]) -> dict[str, tuple[ChatRequest, int]]:
    pairs = BASELINE
    built = {}
    for variant in ("branch", "baseline"):
        hits = 0
        messages = []
        for item in point["messages"]:
            content = item["content"]
            if variant == "baseline":
                content, count = _replace(content, pairs)
                hits += count
            messages.append(
                ChatMessage(
                    item["role"],
                    content,
                    tool_calls=tuple(
                        ToolCall(call["id"], ToolFunction(call["name"], call["arguments"]))
                        for call in item["tool_calls"]
                    ),
                    tool_call_id=item["tool_call_id"],
                )
            )
        tools = []
        for tool in point["tools"]:
            description, parameters = tool["description"], tool["parameters"]
            if variant == "baseline":
                description, count = _replace(description, pairs)
                hits += count
                encoded, count = _replace(json.dumps(parameters, ensure_ascii=False), pairs)
                hits += count
                parameters = json.loads(encoded or "{}")
                if tool["name"] == "run_command":
                    # e9220328 declared cwd as a bare string.
                    hits += parameters["properties"]["cwd"] != {"type": "string"}
                    parameters["properties"]["cwd"] = {"type": "string"}
            tools.append(ChatTool(tool["name"], description or "", parameters))
        built[variant] = (
            ChatRequest(messages=tuple(messages), tools=tuple(tools), max_output_tokens=1024),
            hits,
        )
    return built


def classify(family: str, response: Any) -> str:
    calls = list(response.tool_calls or ())
    if not calls:
        return "no_call"
    if family == "aside":
        sends = [
            json.loads(c.function.arguments or "{}") for c in calls if c.function.name == "send"
        ]
        if any("reply_to" in args for args in sends):
            return "reply_to"
        return "bare_send" if sends else "other"
    names = [call.function.name for call in calls]
    for call in calls:
        if call.function.name != "wait":
            continue
        arguments = json.loads(call.function.arguments or "{}")
        keys = {key for item in arguments.get("for", []) for key in item}
        if keys & {"seconds", "at"} or "deadline" in arguments:
            return "timed_wait"
        return "event_wait"
    if "run_command" in names:
        return "shell_watch"
    if "message_task" in names:
        return "nudge"
    if {"get_tasks", "read_command"} & set(names):
        return "poll"
    return "other"


def load() -> list[dict[str, Any]]:
    return [json.loads(path.read_text("utf-8")) for path in sorted(POINTS.glob("*.json"))]


def dry_run() -> dict[str, Any]:
    provider = GeminiProvider(base_url=BASE_URL, api_key="", timeout_seconds=1, max_retries=0)
    report = {}
    for point in load():
        sizes = {}
        built = variants(point)
        for variant, (request, hits) in built.items():
            payload = provider._build_payload(_with_model(request, "probe"))
            sizes[variant] = {
                "payload_chars": len(json.dumps(payload, ensure_ascii=False)),
                "replacements": hits,
            }
        assert sizes["baseline"]["replacements"] > 0, point["scenario"]
        report[point["scenario"]] = sizes
    return report


def _with_model(request: ChatRequest, model: str) -> ChatRequest:
    return ChatRequest(
        messages=request.messages,
        model=model,
        tools=request.tools,
        max_output_tokens=request.max_output_tokens,
    )


async def live(model: str, trials: int) -> list[dict[str, Any]]:
    provider = GeminiProvider(
        base_url=BASE_URL,
        api_key=os.environ["GEMINI_API_KEY"],
        timeout_seconds=180,
        max_retries=2,
    )
    rows = []
    for point in load():
        built = variants(point)
        for trial in range(trials):
            order = list(built)
            random.shuffle(order)
            for variant in order:
                response = await provider.complete(_with_model(built[variant][0], model))
                rows.append(
                    {
                        "scenario": point["scenario"],
                        "variant": variant,
                        "trial": trial,
                        "choice": classify(_family(point["scenario"]), response),
                        "calls": [
                            {"name": c.function.name, "arguments": c.function.arguments}
                            for c in response.tool_calls or ()
                        ],
                        "prompt_tokens": response.prompt_tokens,
                        "cached_prompt_tokens": response.cached_prompt_tokens,
                        "completion_tokens": response.completion_tokens,
                    }
                )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--model", default="gemini-4-hydrogen")
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--live", action="store_true")
    arguments = parser.parse_args()
    if not arguments.live:
        report = dry_run()
        calls = len(report) * 2 * arguments.trials
        chars = sum(v["payload_chars"] for item in report.values() for v in item.values())
        print(json.dumps(report, ensure_ascii=False, indent=1))
        # An assumption, not a measurement: about 1.5 characters per token for this mixed
        # Chinese/JSON payload. The live run records the real prompt_tokens. Trials share
        # a prefix only by chance (shuffled order), so budget them as uncached.
        print(
            json.dumps(
                {
                    "requests": calls,
                    "approx_input_tokens": int(chars * arguments.trials / 1.5),
                    "output_tokens_cap": calls * 1024,
                },
                indent=1,
            )
        )
        return
    rows = asyncio.run(live(arguments.model, arguments.trials))
    summary = Counter((r["scenario"], r["variant"], r["choice"]) for r in rows)
    (HERE / "probe-results.json").write_text(
        json.dumps(
            {
                "model": arguments.model,
                "rows": rows,
                "summary": [
                    {"scenario": s, "variant": v, "choice": c, "count": n}
                    for (s, v, c), n in sorted(summary.items())
                ],
            },
            ensure_ascii=False,
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
