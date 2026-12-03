"""Cross-turn Gemini implicit cache: merged user run, per-line user Contents, model lines.

Usage: ``python gemini_cache_boundary.py <trials>``; reads the AI Studio key from
``~/.config/yuki-secrets/google-ai-studio-api-key.txt``. Every trial uses a fresh run id,
so no trial can reuse another's cache. Prints prompt and cached token counts for the
first request, an in-turn follow-up 5 s later, and the next turn 20 s later.
"""

import random
import sys
import time
import uuid
from pathlib import Path

import httpx

KEY = Path.home().joinpath(".config/yuki-secrets/google-ai-studio-api-key.txt").read_text()
URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent"
WORDS = (
    "alpha beta gamma delta river mountain cloud paper lamp window garden bridge signal "
    "orbit maple copper silver violet harbor lantern meadow"
).split()


def build(run, rng):
    def line(i):
        words = " ".join(rng.choice(WORDS) for _ in range(70))
        return f"[12:{i % 60:02d}｜m{i % 3}|person:{run}-{i % 3}]\n#{i}>{words}"

    system = f"run {run}. " + " ".join(rng.choice(WORDS) for _ in range(4000))
    history = [("model" if i % 6 == 5 else "user", line(i)) for i in range(150)]
    return system, history, line


def wire(items, mode):
    """merged: all user, adjacent merged; separate: all user, one Content each;
    interleaved: model lines kept, adjacent user merged."""
    out = []
    for role, text in items:
        actual = role if mode == "interleaved" else "user"
        if mode != "separate" and out and out[-1]["role"] == actual == "user":
            out[-1]["parts"].append({"text": text})
        else:
            out.append({"role": actual, "parts": [{"text": text}]})
    return out


def call(system, contents):
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"maxOutputTokens": 16, "thinkingConfig": {"thinkingLevel": "low"}},
    }
    for _ in range(3):
        try:
            response = httpx.post(
                URL, json=body, headers={"x-goog-api-key": KEY.strip()}, timeout=180
            )
            response.raise_for_status()
            break
        except (httpx.TimeoutException, httpx.HTTPStatusError) as error:
            print("retry", type(error).__name__, flush=True)
            time.sleep(10)
    usage = response.json()["usageMetadata"]
    return usage.get("promptTokenCount"), usage.get("cachedContentTokenCount", 0)


def runtime(label):
    return ("user", f'<runtime_context>{{"current_time":"{label}"}}</runtime_context>')


for trial in range(int(sys.argv[1])):
    for mode in ("merged", "separate", "interleaved"):
        run = uuid.uuid4().hex[:8]
        system, history, line = build(run, random.Random(run))
        first_turn = [*history, runtime("t0"), ("user", line(900))]
        first = call(system, wire(first_turn, mode))
        time.sleep(5)
        receipt = [
            {"role": "model", "parts": [{"text": "ok"}]},
            {"role": "user", "parts": [{"text": "receipt " + run}]},
        ]
        in_turn = call(system, [*wire(first_turn, mode), *receipt])
        time.sleep(20)
        next_turn = [
            *history,
            ("user", line(900)),
            ("model", "reply " + run),
            ("user", line(902)),
            runtime("t1"),
            ("user", line(901)),
        ]
        following = call(system, wire(next_turn, mode))
        print(trial, mode, "first", first, "in-turn", in_turn, "next-turn", following, flush=True)
