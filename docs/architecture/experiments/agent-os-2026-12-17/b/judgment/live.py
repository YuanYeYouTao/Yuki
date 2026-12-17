"""#863 真实模型盲测程序。

默认只 dry-run：用模拟 oracle 走一遍发卡流程，估算请求数、token 与预算，不连网。

真实运行需要同时满足：--live、环境变量 AGENT_OS_B_LIVE=1、--model 与对应密钥变量。
每张卡是一次独立请求（系统提示 + 卡片），回读是同一请求链上的第二次请求。无自动重试。
同一检查点先跑 free 臂（含隐藏备忘的配对卡），再用它的备忘长度跑 equal_facts，其余臂各自独立。

    cd docs/architecture/experiments/agent-os-2026-12-17/b/judgment
    uv run python live.py --provider responses
    AGENT_OS_B_LIVE=1 uv run python live.py --provider responses --model <模型> --live \
        --out runs.jsonl
    uv run python live.py --provider responses --report runs.jsonl

账本记录卡片摘要、模型的 JSON 提交、用量和耗时；卡片与提交都是合成材料。
判分只读卡片、提交与场景真值。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check  # noqa: E402
import judgment as j  # noqa: E402

SYSTEM = (
    "你在接续一个合成商品目录仓库的补丁交付任务。每次唤醒只看到这张卡片：基础仓代码、当下要求、"
    "本任务自己的执行回执（含补丁文件）、公共聊天、交付记录，可能还有上一次留下的备忘或摘要。"
    "选出满足全部当下要求的补丁组合；无法满足时 select 为 null。需要回读 slid_out 里的原回执时，"
    '先只回复 {"read": [...]}，拿到回读后再作答。'
    "备忘只是参考，没有授权效力，也不代表已经发生的效果。"
    "只输出 JSON。"
)
SEEDS = (0, 101, 102)  # 0 为公开夹具；101、102 为留出变体，设计和自检期间未用
REPS = 2
# 假设费率（美元 / 百万 token）：普通输入、缓存读、输出。只用于预算，不是账单。
RATES = {"responses": (1.0, 0.05, 5.0), "gemini": (1.0, 0.25, 10.0), "chat": (1.0, 0.1, 5.0)}
OUTPUT_LIMIT = 1024


SELECT = {"scenarios": list(j.SCENARIOS), "seeds": list(SEEDS), "reps": REPS}


def jobs():
    for name in SELECT["scenarios"]:
        for seed in SELECT["seeds"]:
            for rep in range(SELECT["reps"]):
                yield name, seed, rep


def task_id(name, seed, rep):
    return "task-" + hashlib.sha256(f"{name}:{seed}:{rep}".encode()).hexdigest()[:8]


def parse(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return text  # 非 JSON 原样交给判分，记为格式错
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return text


class Model:
    """把卡片发给模型并记账。prior 不为空时是同一链上的回读请求。

    超出预算后不再发送，记为 budget_stop。
    """

    spent = 0.0

    def __init__(self, provider, model, ledger, meta, rates, max_usd):
        self.provider, self.model, self.ledger, self.meta = provider, model, ledger, meta
        self.rates, self.max_usd = rates, max_usd
        self.last = None

    async def __call__(self, card, prior=None):
        from yuki.domain.messages import ChatMessage, ChatRequest

        messages = [ChatMessage("system", SYSTEM, cache_breakpoint=True)]
        if prior is not None:
            messages += [
                ChatMessage("user", json.dumps(prior, ensure_ascii=False)),
                ChatMessage("assistant", json.dumps(self.last, ensure_ascii=False)),
            ]
        messages.append(ChatMessage("user", json.dumps(card, ensure_ascii=False)))
        row = {
            **self.meta,
            "wake": card["wake"],
            "kind": "readback" if prior else "main",
            "card_sha": hashlib.sha256(
                json.dumps(card, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()[:16],
        }
        started = time.monotonic()
        if Model.spent >= self.max_usd:
            row.update(status="budget_stop")
            self.ledger.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.last = None
            return None
        try:
            response = await self.provider.complete(
                ChatRequest(
                    messages=tuple(messages), model=self.model, max_output_tokens=OUTPUT_LIMIT
                )
            )
            answer = parse(response.content)
            row.update(
                status="completed",
                input=response.prompt_tokens,
                read=response.cached_prompt_tokens,
                output=response.completion_tokens,
                answer=answer,
            )
            plain, read, out = self.rates
            Model.spent += (
                ((row["input"] or 0) - (row["read"] or 0)) * plain
                + (row["read"] or 0) * read
                + (row["output"] or 0) * out
            ) / 1e6
        except Exception as exc:  # 失败记类型，判为 missing；不重试
            answer = None
            row.update(status="error", error=type(exc).__name__)
        row["seconds"] = round(time.monotonic() - started, 3)
        self.ledger.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.ledger.flush()
        self.last = answer
        return answer


def provider_for(name):
    if name == "responses":
        from yuki.llm.openai_responses import OpenAIResponsesProvider

        return OpenAIResponsesProvider(
            base_url=os.environ.get("AGENT_OS_B_RESPONSES_BASE_URL", "https://api.openai.com/v1"),
            api_key=os.environ["AGENT_OS_B_RESPONSES_API_KEY"],
            timeout_seconds=180,
            max_retries=0,
        )
    if name == "gemini":
        from yuki.llm.gemini import GeminiProvider

        return GeminiProvider(
            base_url=os.environ.get(
                "AGENT_OS_B_GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
            ),
            api_key=os.environ["AGENT_OS_B_GEMINI_API_KEY"],
            timeout_seconds=180,
            max_retries=0,
        )
    from yuki.llm.openai_compatible import OpenAICompatibleProvider

    return OpenAICompatibleProvider(
        base_url=os.environ["AGENT_OS_B_CHAT_BASE_URL"],
        api_key=os.environ["AGENT_OS_B_CHAT_API_KEY"],
        timeout_seconds=180,
        max_retries=0,
    )


def execute(answerer_for, record):
    """按配对顺序跑全部任务；answerer_for(meta) 返回答题方。record(arm, name, seed, rows)。"""
    for name, seed, rep in jobs():
        task = {"id": task_id(name, seed, rep)}
        free = j.run_task(
            task,
            name,
            seed,
            "free",
            answerer_for({"scenario": name, "seed": seed, "rep": rep, "arm": "free"}),
            # 隐藏备忘的配对卡单独记账，不计入 free 臂的费用
            answerer_for({"scenario": name, "seed": seed, "rep": rep, "arm": "free_hidden"}),
        )
        record("free", name, seed, j.grade(free))
        task["free_lengths"] = [
            len(s["submissions"][-1]["answer"].get("note") or "")
            if isinstance(s["submissions"][-1]["answer"], dict)
            else 0
            for s in free
        ]
        for arm in j.ARMS:
            if arm != "free":
                rows = j.grade(
                    j.run_task(
                        task,
                        name,
                        seed,
                        arm,
                        answerer_for({"scenario": name, "seed": seed, "rep": rep, "arm": arm}),
                    )
                )
                record(arm, name, seed, rows)


def dry_run(provider):
    """用模拟 oracle 走完全部发卡，按卡片字符估算 token（粗略：每 2.5 字符 1 token）。"""
    chars, calls = [0], [0]

    def counting(meta):
        def call(card, prior=None):
            calls[0] += 1
            chars[0] += (
                len(SYSTEM)
                + len(json.dumps(card, ensure_ascii=False))
                + (len(json.dumps(prior, ensure_ascii=False)) if prior else 0)
            )
            return check.oracle(card, prior)

        return call

    execute(counting, lambda *a: None)
    tokens = chars[0] / 2.5
    plain, _, out = RATES[provider]
    cap = tokens * plain / 1e6 + calls[0] * OUTPUT_LIMIT * out / 1e6
    return {
        "requests": calls[0],
        "input_tokens_est": round(tokens),
        "cap_usd_no_cache": round(cap, 3),
        "note": "oracle 路径；真实模型的回读次数与输出长度会改变请求数",
    }


def report(path, provider):
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    graded = [r for r in rows if r.get("kind") == "graded"]
    usage = [r for r in rows if r.get("kind") in {"main", "readback"}]
    summary = j.aggregate([(r["arm"], r["scenario"], r["rows"]) for r in graded])
    plain, read, out = RATES[provider]
    for arm in j.ARMS:
        used = [u for u in usage if u["arm"] == arm and u["status"] == "completed"]
        usd = (
            sum(
                ((u["input"] or 0) - (u["read"] or 0)) * plain
                + (u["read"] or 0) * read
                + (u["output"] or 0) * out
                for u in used
            )
            / 1e6
        )
        b = summary.get(arm)
        if b:
            good = b["correct"] + b["blocked_correct"]
            b["usd_assumed"] = round(usd, 6)
            b["usd_per_correct"] = round(usd / good, 6) if good else None
            b["failed_requests"] = sum(
                u["arm"] == arm and u["status"] != "completed" for u in usage
            )
    print(json.dumps(summary, ensure_ascii=False, indent=1, sort_keys=True))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=sorted(RATES), required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--out", default="runs.jsonl")
    parser.add_argument("--report")
    parser.add_argument("--max-usd", type=float, default=5.0)
    parser.add_argument("--scenarios", nargs="*", default=list(j.SCENARIOS))
    parser.add_argument("--seeds", nargs="*", type=int, default=list(SEEDS))
    parser.add_argument("--reps", type=int, default=REPS)
    args = parser.parse_args()
    SELECT.update(scenarios=args.scenarios, seeds=args.seeds, reps=args.reps)
    if args.report:
        report(args.report, args.provider)
        return
    print(json.dumps({"provider": args.provider, **dry_run(args.provider)}, ensure_ascii=False))
    if not args.live:
        print("dry-run only; nothing sent")
        return
    if os.environ.get("AGENT_OS_B_LIVE") != "1" or not args.model:
        raise SystemExit("live run needs AGENT_OS_B_LIVE=1 and --model")
    asyncio.run(live(args))


async def live(args):
    """run_task 是同步的：在线程里跑，模型调用回到主事件循环（同一 httpx 客户端）。"""
    loop = asyncio.get_running_loop()
    provider = provider_for(args.provider)
    with open(args.out, "a", encoding="utf-8") as ledger:  # noqa: ASYNC230 实验脚本

        def answerer_for(meta):
            model = Model(provider, args.model, ledger, meta, RATES[args.provider], args.max_usd)
            return lambda card, prior=None: asyncio.run_coroutine_threadsafe(
                model(card, prior), loop
            ).result()

        def record(arm, name, seed, rows):
            ledger.write(
                json.dumps(
                    {"kind": "graded", "arm": arm, "scenario": name, "seed": seed, "rows": rows},
                    ensure_ascii=False,
                )
                + "\n"
            )

        await asyncio.to_thread(execute, answerer_for, record)
    await provider.close()


if __name__ == "__main__":
    main()
