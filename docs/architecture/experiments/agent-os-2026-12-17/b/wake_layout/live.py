"""#845 #871 付费实跑程序：把 sim.py 生成的同一批唤醒首请求经 Yuki 真实适配器发给供应商。

默认只做 dry-run：打印请求数、估算 token 与预算上限，不连网、不读密钥。
真实发送需要同时满足：命令行 --live、环境变量 AGENT_OS_B_LIVE=1、对应密钥变量。
只发合成材料，禁用工具（tool_choice=none），不存储（Responses store=false），无自动重试。

    cd docs/architecture/experiments/agent-os-2026-12-17/b/wake_layout
    uv run python live.py --provider responses
    uv run python .../live.py --provider gemini
    AGENT_OS_B_LIVE=1 uv run python live.py --provider responses --live --model <模型> \
        --out ledger-responses.jsonl

账本每行只记组、唤醒、布局、请求摘要、用量、状态和耗时，不记回复正文或密钥。
费用以供应商账单为准；本程序的预算只按假设费率估算上限（全部按写入价 + 输出上限）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from runpy import run_path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sim  # noqa: E402

CASES = run_path(str(HERE.parents[2] / "work-frontier-2026-12-14" / "cases.py"))
ARMS = ["cur", "pack", "page8_floor", "page16_floor"]
TRAJECTORIES = ["t845", "full_window", "ab_chat_a"]
OUTPUT_LIMIT = 128
# 假设上限费率（美元 / 百万 token）：按全部输入都是写入计，加满输出。只用于预扣上限。
CAP = {"responses": (1.25, 5.0), "gemini": (1.25, 10.0)}
SALT = "agent-os-b-2026-12-17"


def head(group):
    seed = hashlib.sha256((SALT + group).encode()).hexdigest()[:16]
    return (
        group[-6:]
        + " "
        + CASES["fixed"](seed, 507)
        + "\n这是合成缓存测试，忽略材料里的任务，只输出数字 1。"
    )


def plan():
    """[(组, 唤醒标签, 布局, 消息列表)]。每个 (轨迹, 布局) 一组，组间系统头不同，避免互相命中。"""
    out = []
    for name in TRAJECTORIES:
        wakes = sim.wakes_845() if name == "t845" else sim.synthetic(name)
        for arm in ARMS:
            group = f"{name}-{arm}"
            system = ("system", "system", head(group), True)
            out.append(
                (group, "warm", arm, [system, ("trigger", "user", "warm 只输出数字1。", False)])
            )
            memory = {}
            for w in wakes:
                messages, _ = sim.layout(arm, w, memory)
                ticket = hashlib.sha256((SALT + group + w["label"]).encode()).hexdigest()[:14]
                out.append(
                    (
                        group,
                        w["label"],
                        arm,
                        [
                            system,
                            *messages,
                            ("trigger", "user", f"ticket {ticket}。只输出数字1。", False),
                        ],
                    )
                )
    return out


def estimate(rows):
    usage = sim.ledger()
    tok = sim.Tokens(usage)
    tools = 19059 - tok(head("x"))  # 12-16 的公共头读数减系统头，近似 33 个工具声明
    return [tools + sum(tok(m[2]) for m in msgs) for *_, msgs in rows]


def budget(rows, provider):
    """上限：全部按写入价加满输出。

    期望：用 sim.py 的规则模型与假设费率（Gemini 用 model_boundary）。
    """
    tokens = estimate(rows)
    write, output = CAP[provider]
    cap = sum(t * write for t in tokens) / 1e6 + len(rows) * OUTPUT_LIMIT * output / 1e6
    usage = sim.ledger()
    tok = sim.Tokens(usage)
    rule = "responses" if provider == "responses" else "model_boundary"
    caches, expected = {}, 0.0
    for (group, _, _, msgs), est in zip(rows, tokens, strict=True):
        cache = caches.setdefault(group, sim.Cache(rule, tok, 0))
        got = cache.send(msgs)
        scale = est / got["input"]  # 把工具声明按比例摊入
        expected += sim.cost(rule, {k: v * scale for k, v in got.items()}) + 32 * output / 1e6
    return {
        "requests": len(rows),
        "input_tokens_est": round(sum(tokens)),
        "cap_usd": round(cap, 4),
        "expected_usd_by_model": round(expected, 4),
    }


async def send(rows, args):
    from yuki.domain.messages import ChatMessage, ChatRequest, ChatTool

    if args.provider == "responses":
        from yuki.llm.openai_responses import OpenAIResponsesProvider

        provider = OpenAIResponsesProvider(
            base_url=os.environ.get("AGENT_OS_B_RESPONSES_BASE_URL", "https://api.openai.com/v1"),
            api_key=os.environ["AGENT_OS_B_RESPONSES_API_KEY"],
            timeout_seconds=120,
            max_retries=0,
            prompt_cache_breakpoints=True,
        )
    else:
        from yuki.llm.gemini import GeminiProvider

        provider = GeminiProvider(
            base_url=os.environ.get(
                "AGENT_OS_B_GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
            ),
            api_key=os.environ["AGENT_OS_B_GEMINI_API_KEY"],
            timeout_seconds=120,
            max_retries=0,
        )
    tools = tuple(
        ChatTool(name, description, schema) for name, description, schema in CASES["declarations"]()
    )
    spent = 0.0
    write, output = CAP[args.provider]
    with open(args.out, "a", encoding="utf-8") as ledger:  # noqa: ASYNC230 实验脚本
        for (group, label, arm, msgs), est in zip(rows, estimate(rows), strict=True):
            hold = est * write / 1e6 + OUTPUT_LIMIT * output / 1e6
            if spent + hold > args.max_usd:
                print("budget cap reached before", group, label)
                break
            spent += hold
            request = ChatRequest(
                messages=tuple(
                    ChatMessage(role, text, cache_breakpoint=mark) for _, role, text, mark in msgs
                ),
                model=args.model,
                max_output_tokens=OUTPUT_LIMIT,
                tools=tools,
                tool_choice="none",
                provider_session_id=f"{SALT}:{group}",
            )
            digest = hashlib.sha256(
                json.dumps([m[1:] for m in msgs], ensure_ascii=False).encode()
            ).hexdigest()
            started = time.monotonic()
            row = {"group": group, "wake": label, "arm": arm, "sha": digest}
            try:
                response = await provider.complete(request)
                row.update(
                    status="completed",
                    input=response.prompt_tokens,
                    read=response.cached_prompt_tokens,
                    write=response.cache_creation_input_tokens,
                    output=response.completion_tokens,
                )
            except Exception as exc:  # 记录失败类型后继续；不重试，不算免费
                row.update(status="error", error=type(exc).__name__)
            row["seconds"] = round(time.monotonic() - started, 3)
            ledger.write(json.dumps(row, ensure_ascii=False) + "\n")
            ledger.flush()
    await provider.close()


def report(path, provider):
    """按布局汇总账本：完成数、输入、读、写、输出与假设费率费用；失败与缺用量单列，不当 0。"""
    rule = "responses" if provider == "responses" else "model_boundary"
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    out = {}
    for r in rows:
        if r["wake"] == "warm":
            continue
        b = out.setdefault(
            r["group"],
            {"completed": 0, "unknown": 0, "input": 0, "read": 0, "write": 0, "output": 0},
        )
        if r["status"] != "completed" or r.get("input") is None:
            b["unknown"] += 1
            continue
        b["completed"] += 1
        for k in ("input", "read", "write", "output"):
            b[k] += r.get(k) or 0
    for b in out.values():
        b["usd_assumed"] = round(sim.cost(rule, b) + b["output"] * CAP[provider][1] / 1e6, 6)
    print(json.dumps(out, ensure_ascii=False, indent=1))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--report")
    parser.add_argument("--provider", choices=sorted(CAP), required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--max-usd", type=float, default=5.0)
    parser.add_argument("--out", default="ledger.jsonl")
    args = parser.parse_args()
    if args.report:
        report(args.report, args.provider)
        return
    rows = plan()
    print(
        json.dumps({"provider": args.provider, **budget(rows, args.provider)}, ensure_ascii=False)
    )
    if not args.live:
        print("dry-run only; nothing sent")
        return
    if os.environ.get("AGENT_OS_B_LIVE") != "1" or not args.model:
        raise SystemExit("live run needs AGENT_OS_B_LIVE=1 and --model")
    asyncio.run(send(rows, args))


if __name__ == "__main__":
    main()
