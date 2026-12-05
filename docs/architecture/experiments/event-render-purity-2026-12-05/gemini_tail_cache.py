"""Cross-turn Gemini implicit cache: pure trigger plus turn tail versus the prepared form.

Builds request pairs through Yuki's real Gemini adapter (``GeminiProvider._build_payload``,
which merges adjacent user Contents) for two shapes of the same conversation:

* ``pure`` (this PR): turn k ends with ``[..., Y(model), N(pure) + tail]``; turn k+1 is
  ``[..., Y, N(pure), R(model), M(pure) + tail']`` -- the turn material (quoted body,
  attachment index) rides only in the tail after the trigger and is never frozen;
* ``prepared`` (before): turn k ends with ``[..., Y, N(prepared)]``; turn k+1 is
  ``[..., Y, N(prepared), R, M(prepared)]``.

Each trial uses a fresh run id, so no trial can reuse another's cache. For every shape it
sends turn k, an in-turn follow-up 5 s later and turn k+1 20 s later, and prints prompt
and cached token counts. Criterion (task book section 6): the next-turn hit of ``pure`` is
not below ``prepared``. Shape order is shuffled per trial.

``padded`` and ``longer_next`` are length controls: the pure turn k, with the next request
made longer by the bytes the prepared trigger adds (on the trigger's line, or on the new
message). The 2026-12-05 run (``results.json``) found the next-turn hit follows the next
request's length, not where the turn material sits.

Usage, from the repository root:

    uv run python docs/architecture/experiments/event-render-purity-2026-12-05/\
gemini_tail_cache.py --dry-run
    GEMINI_API_KEY=... uv run python docs/architecture/experiments/\
event-render-purity-2026-12-05/gemini_tail_cache.py --trials 3

``--dry-run`` makes no network call and needs no key: it builds the same wire payloads and
prints, per shape and turn, the Content count and how many leading Contents the next turn
shares byte for byte with turn k. A live run reads the key only from the
``GEMINI_API_KEY`` environment variable inside this process and never prints it; results
go to ``results.json`` next to this script.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import uuid
from pathlib import Path
from typing import Any

from yuki.domain.messages import ChatMessage, ChatRequest
from yuki.llm.gemini import GeminiProvider

HERE = Path(__file__).parent
BASE_URL = "https://generativelanguage.googleapis.com/v1beta/"
WORDS = (
    "alpha beta gamma delta river mountain cloud paper lamp window garden bridge signal "
    "orbit maple copper silver violet harbor lantern meadow"
).split()


def _conversation(run: str) -> tuple[ChatMessage, list[ChatMessage], Any]:
    rng = random.Random(run)

    def line(index: int, sender: str = "m") -> str:
        words = " ".join(rng.choice(WORDS) for _ in range(70))
        return (
            f"[12:{index % 60:02d}｜{sender}{index % 3}|person:{run}-{index % 3}]\n#{index}>{words}"
        )

    system = ChatMessage(
        "system", f"run {run}. " + " ".join(rng.choice(WORDS) for _ in range(4000))
    )
    history = [
        ChatMessage("assistant" if index % 6 == 5 else "user", line(index)) for index in range(150)
    ]
    return system, history, line


def _shapes(run: str) -> dict[str, tuple[list[ChatMessage], list[ChatMessage]]]:
    system, history, line = _conversation(run)
    yuki = ChatMessage("assistant", f"[12:58｜Yuki|presence:{run}]\n#899>earlier reply {run}")
    trigger = line(900).replace("#900>", "#900|回复:#120>")
    quote = f"[回复的消息]\n{line(120)}"
    index = (
        '[本轮附件索引]\n[{"source":"current","event_id":900,"attachment":0,"kind":"file",'
        f'"filename":"report-{run}.csv","cache_status":"cached"}}]'
    )
    tail = f"#900>{quote}\n{index}"
    reply = ChatMessage("assistant", f"[12:59｜Yuki|presence:{run}]\n#901>reply {run}")
    following = line(902)
    following_tail = "#902>[本轮附件索引]\n[]"
    runtime_k = ChatMessage("user", '<runtime_context>{"current_time":"t0"}</runtime_context>')
    runtime_next = ChatMessage("user", '<runtime_context>{"current_time":"t1"}</runtime_context>')
    prefix = [system, *history, yuki]
    pure_k = [*prefix, runtime_k, ChatMessage("user", f"{trigger}\n\n{tail}")]
    pure_next = [
        *prefix,
        ChatMessage("user", trigger),
        reply,
        runtime_next,
        ChatMessage("user", f"{following}\n\n{following_tail}"),
    ]
    prepared_trigger = trigger.replace("#900|回复:#120>", f"#900|回复:#120>{quote}\n{index}\n\n")
    prepared_k = [*prefix, runtime_k, ChatMessage("user", prepared_trigger)]
    prepared_next = [
        *prefix,
        ChatMessage("user", prepared_trigger),
        reply,
        runtime_next,
        ChatMessage("user", following),
    ]
    # Length controls: keep the pure turn k and only make the next request longer by the
    # bytes the prepared trigger adds, either on the trigger's line or on the new message.
    extra = len(prepared_trigger) - len(trigger)
    filler = ("lamp " * (extra // 5 + 1))[:extra]
    padded_next = [*pure_next]
    padded_next[-4] = ChatMessage("user", f"{trigger}\n{filler}")
    longer_next = [*pure_next[:-1], ChatMessage("user", f"{pure_next[-1].content}\n{filler}")]
    return {
        "pure": (pure_k, pure_next),
        "prepared": (prepared_k, prepared_next),
        "padded": (pure_k, padded_next),
        "longer_next": (pure_k, longer_next),
    }


def _request(model: str, messages: list[ChatMessage]) -> ChatRequest:
    return ChatRequest(messages=tuple(messages), model=model, max_output_tokens=16)


def _provider(api_key: str) -> GeminiProvider:
    return GeminiProvider(base_url=BASE_URL, api_key=api_key, timeout_seconds=180, max_retries=2)


async def _call(provider: GeminiProvider, request: ChatRequest) -> tuple[int | None, int]:
    response = await provider.complete(request)
    return response.prompt_tokens, response.cached_prompt_tokens or 0


async def _live(model: str, trials: int, shapes: list[str]) -> list[dict[str, Any]]:
    provider = _provider(os.environ["GEMINI_API_KEY"])
    results = []
    for trial in range(trials):
        for shape in random.sample(shapes, len(shapes)):
            run = uuid.uuid4().hex[:8]
            turn_k, turn_next = _shapes(run)[shape]
            first = await _call(provider, _request(model, turn_k))
            await asyncio.sleep(5)
            receipt = [ChatMessage("assistant", "ok"), ChatMessage("user", "receipt " + run)]
            in_turn = await _call(provider, _request(model, [*turn_k, *receipt]))
            await asyncio.sleep(20)
            following = await _call(provider, _request(model, turn_next))
            row = {
                "trial": trial,
                "shape": shape,
                "first": first,
                "in_turn": in_turn,
                "next_turn": following,
            }
            print(json.dumps(row), flush=True)
            results.append(row)
    return results


def _dry_run(model: str) -> dict[str, Any]:
    provider = _provider("")
    shapes = _shapes("dryrun00")
    return {
        shape: {
            "turn_k": provider._build_payload(_request(model, turn_k)),
            "next_turn": provider._build_payload(_request(model, turn_next)),
        }
        for shape, (turn_k, turn_next) in shapes.items()
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--model", default="gemini-4-hydrogen")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--shapes", default="prepared,pure,padded,longer_next")
    parser.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args()
    if arguments.dry_run:
        for shape, pair in _dry_run(arguments.model).items():
            first, following = pair["turn_k"]["contents"], pair["next_turn"]["contents"]
            shared = next(
                (
                    index
                    for index, (a, b) in enumerate(zip(first, following, strict=False))
                    if a != b
                ),
                min(len(first), len(following)),
            )
            print(shape, "turn_k", len(first), "next_turn", len(following), "shared", shared)
        return
    results = asyncio.run(_live(arguments.model, arguments.trials, arguments.shapes.split(",")))
    HERE.joinpath("results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
