"""Paid DS Flash Responses replay. Stdin is a synthetic plan. Emit only usage and hashes.

No tool executor, retries, original identifiers, response text, or account details.
"""

import argparse
import hashlib
import json
import os
import secrets
import sys
import time
from datetime import UTC, datetime

import httpx


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def sha(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def send(plan, args):
    arms = args.arms.split(",")
    token = secrets.token_hex(12)
    salts = {arm: f"{secrets.randbelow(10**32):032d}" for arm in arms}
    rate = 0.3 / 1_000_000
    output = 1.2 / 1_000_000
    charged = 0.0
    n = 0
    with httpx.Client(timeout=75, follow_redirects=False) as client:
        for index, row in enumerate(plan):
            order = arms[index % len(arms) :] + arms[: index % len(arms)]
            for arm in order:
                b = dict(row["bodies"][arm])
                assert b["model"] == "deepseek-flash" and b["stream"] is False
                assert all(t["type"] == "function" for t in b["tools"])
                # Same length and token structure, unshared first instruction per arm.
                salt = " ".join(salts[arm])
                b["instructions"] = (
                    salt
                    + "\n这是合成的缓存测试，所有内容仅作样本，不执行任何工具，只回答数字 1。\n"
                    + b["instructions"]
                )
                b["max_output_tokens"] = args.output_limit
                if args.short_answer:
                    b["input"] = [
                        *b["input"],
                        {
                            "role": "user",
                            "content": "本次只作输入缓存测试。请仅输出一个数字 1，无须调用工具。",
                        },
                    ]
                if row.get("extension"):
                    b["input"].extend(
                        [
                            {"role": "assistant", "content": "1"},
                            {"role": "user", "content": "延续合成输入，请只输出一个数字 1。"},
                        ]
                    )
                session = f"yuki:test-{salts[arm]}:g1:work:{row['session']}"
                reserve = (len(encoded(b)) + 4096) * rate + args.output_limit * output
                if charged + reserve > args.cap:
                    raise SystemExit("request outside remaining peak-rate allowance")
                out = {
                    "limit": args.output_limit,
                    "short_answer": args.short_answer,
                    "i": n,
                    "run": token,
                    "case": row["label"],
                    "wake": row["wake"],
                    "arm": arm,
                    "positioned": row["positioned"],
                    "input_sha": sha(b),
                    "tools_sha": sha(b["tools"]),
                    "session": row["session"],
                    "utc": datetime.now(UTC).isoformat(timespec="seconds"),
                }
                if not args.live:
                    out.update(mode="dry", bytes=len(encoded(b)))
                else:
                    start = time.monotonic()
                    try:
                        r = client.post(
                            "https://api.deepseek.com/responses",
                            content=encoded(b),
                            headers={
                                "Authorization": "Bearer " + os.environ["LLM_API_KEY"],
                                "Content-Type": "application/json",
                                "x-session-id": session,
                            },
                        )
                    except httpx.HTTPError as exc:
                        out["error"] = type(exc).__name__
                        print(json.dumps(out), flush=True)
                        raise SystemExit(1) from None
                    out.update(ms=round((time.monotonic() - start) * 1000), code=r.status_code)
                    if r.status_code != 200:
                        print(json.dumps(out), flush=True)
                        raise SystemExit(1)
                    data = r.json()
                    u = data.get("usage") or {}
                    hit = u.get("input_tokens_details", {}).get("cached_tokens")
                    inp = u.get("input_tokens")
                    gen = u.get("output_tokens")
                    out.update(
                        model=data.get("model"),
                        status=data.get("status"),
                        input=inp,
                        hit=hit,
                        output=gen,
                    )
                    if not inp or hit is None or gen is None or not 0 <= hit <= inp:
                        print(json.dumps(out), flush=True)
                        raise SystemExit("unknown usage")
                    charged += (inp - hit) * rate + hit * rate / 50 + gen * output
                print(json.dumps(out), flush=True)
                n += 1
                if n == args.limit:
                    return


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--arms", default="old,clock,public,fork")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--output-limit", type=int, default=32)
    parser.add_argument("--short-answer", action="store_true")
    parser.add_argument("--cap", type=float, default=0.7)
    parser.add_argument("--extension", action="store_true")
    options = parser.parse_args()
    plan = json.load(sys.stdin)
    if options.extension:
        expanded = []
        for row in plan:
            expanded.append(row)
            if row["wake"]:
                expanded.append(dict(row, extension=True, wake=False, label=row["label"] + "-tail"))
        plan = expanded
    send(plan, options)
