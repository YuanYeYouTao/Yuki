"""Tabulate the A-group E2E artifacts (no model, no network).

    uv run python docs/architecture/experiments/agent-os-2026-12-17/a/summary.py [results]

``results`` defaults to ``test-results`` of this checkout. Prints Markdown tables for
#862 (``work-interjection-latency``) and #891 (``device-ci-watch``) and writes them to
``summary.md`` beside this script when ``--write`` is given.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def latency(root: Path) -> list[str]:
    lines = [
        "| 场景 | 插话 | A 状态 | 到达→入邮箱 | 到达→执行权 | 到达→看到它的请求 | 该请求模型时间 "
        "| 到达→首条交付 | 由谁的请求看到 | A、B 之外的模型请求 | 各 Work 模型请求 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for path in sorted((root / "work-interjection-latency").glob("*.json")):
        facts = json.loads(path.read_text("utf-8"))
        state, kind, scope, answer = facts["case"].split("-")
        for marker, seg in facts.get("segments", {}).items():
            lines.append(
                f"| {scope}/{answer} | {kind}:{marker} | {state} | {seg['inbox']} "
                f"| {seg['execution_right']} | {seg['to_model_request']} | {seg['model']} "
                f"| {seg['total_to_first_delivery']} | {seg['request_owner']} "
                f"| {facts.get('extra_requests')} | {facts.get('model_requests')} |"
            )
    return lines


def ci_watch(root: Path) -> list[str]:
    lines = [
        "| 来源 | 场景 | 首个结果 | 用时 s | 首个结果含 git 报错 | 交付 tick | 唤醒原因 "
        "| git 错误 | API 查询 | exec 次数 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for label, folder in (
        ("基线 e9220328", root / "baseline-e9220328" / "device-ci-watch"),
        ("本分支", root / "device-ci-watch"),
    ):
        for path in sorted(folder.glob("*.json")):
            facts = json.loads(path.read_text("utf-8"))
            first = facts.get("first_result", {})
            lines.append(
                f"| {label} | {facts['case']} | {first.get('status')} | {first.get('seconds')} "
                f"| {'not a git repository' in (first.get('output') or '')} "
                f"| {[t['at'] for t in facts.get('ticks', []) if t['delivered']]} "
                f"| {facts.get('signal', {}).get('reason')} | {facts.get('git_errors')} "
                f"| {facts.get('api_queries')} | {facts.get('connector_execs')} |"
            )
    return lines


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = Path(args[0]) if args else Path.cwd() / "test-results"
    text = "\n".join(
        [
            "## #862 插话延迟（秒）",
            "",
            *latency(root),
            "",
            "## #891 设备 CI 监看",
            "",
            *ci_watch(root),
        ]
    )
    print(text)
    if "--write" in sys.argv:
        (HERE / "summary.md").write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
