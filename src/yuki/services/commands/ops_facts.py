"""Read-only management projections. No requests to models, no prompt or response bodies."""

from __future__ import annotations

import asyncio
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import httpx
from packaging.version import Version
from sqlalchemy import func, select

from yuki import __version__
from yuki.client_api.db_models import ClientDeviceModel
from yuki.gateway.health import platform_health
from yuki.llm.failure_words import category_words
from yuki.model_runtime.db_models import ModelInvocationModel as Call
from yuki.model_runtime.models import ModelCapability, ModelTask
from yuki.model_runtime.plan_usage import plan_usage
from yuki.persistence.models import AdminOperationEventModel as Audit
from yuki.persistence.models import AutomationRunModel as Run
from yuki.runtime.work_schema_v1 import work
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.results import PAGE, Caller

if TYPE_CHECKING:
    from yuki.container import ApplicationContainer


@dataclass(slots=True)
class Totals:
    calls: int = 0
    failed: int = 0
    moved: int = 0
    prompt: int = 0
    output: int = 0
    paired: int = 0
    cached: int = 0
    unknown: int = 0
    drawing_cost: dict[str, Decimal] = field(default_factory=dict)
    unpriced: int = 0

    def include(self, call: Call, moved: bool) -> None:
        self.calls += 1
        if call.task == ModelTask.IMAGE_GENERATION and call.physical_request_count:
            if call.reported_cost is None:
                self.unpriced += 1
            else:
                before = self.drawing_cost.get(call.provider, Decimal(0))
                self.drawing_cost[call.provider] = before + Decimal(str(call.reported_cost))
        self.failed += not call.success
        self.moved += moved
        self.prompt += call.prompt_tokens or 0
        self.output += call.completion_tokens or 0
        self.unknown += call.total_tokens is None or bool(call.unknown_usage_request_count)
        if call.prompt_tokens is not None and call.cached_prompt_tokens is not None:
            self.paired += call.prompt_tokens
            self.cached += call.cached_prompt_tokens

    def line(self) -> str:
        cache = f"{self.cached / self.paired:.1%}".replace(".0%", "%") if self.paired else "未知"
        return (
            f"请求 {self.calls} 次，失败 {self.failed} 次，转到备用 {self.moved} 次，"
            f"输入 {self.prompt}，输出 {self.output}，缓存命中 {cache}"
            + (f"，{self.unknown} 次用量不全" if self.unknown else "")
            + "".join(
                f"，{provider} 画图费用 {value:f}（供应商计费单位）"
                for provider, value in self.drawing_cost.items()
            )
            + (f"，画图 {self.unpriced} 次未报费用" if self.unpriced else "")
        )


def page_number(word: str) -> int:
    if not word.isdecimal() or not 0 < int(word) < 2**63 // PAGE:
        raise UsageProblem("页码从 1 开始。")
    return int(word)


def paged(lines: list[str], command: str, page: int) -> list[str]:
    start = PAGE * (page - 1)
    result = lines[start : start + PAGE]
    if start + PAGE < len(lines):
        result.append(f"下一页：{command} {page + 1}")
    return result


class ManagementFacts:
    def __init__(self, app: ApplicationContainer) -> None:
        self.app = app
        self.zone = ZoneInfo(app.settings.default_timezone)

    async def show(self, caller: Caller, action: str, argument: str) -> str:
        if argument:
            raise UsageProblem()
        return await self.features() if action == "features" else await self.status()

    async def status(self) -> str:
        app = self.app
        platforms = await platform_health(
            app.database, app.gateway_providers, app.gateway_registry, app.gateway_health_sources
        )
        connected = "、".join(
            f"{name} {'在线' if p.connected else '离线' if p.enabled else '未开启'}"
            for name, p in platforms.items()
        )
        catalog = app.models.router.catalog
        route = catalog.routes[ModelTask.CHAT_AGENT]
        head = route.profile_id
        current = f"{head}（{catalog.public_model(head)}）"
        since = datetime.now(UTC) - timedelta(days=1)
        async with app.database.read_session() as reader:
            pending = await app.runtime_config.pending_restart_entries(session=reader)
            counts = dict(
                (await reader.execute(select(work.c.state, func.count()).group_by(work.c.state)))
                .tuples()
                .all()
            )
            failures = (
                await reader.execute(
                    select(Call.error_category, func.count())
                    .where(Call.created_at >= since, Call.success.is_(False))
                    .group_by(Call.error_category)
                    .order_by(func.count().desc())
                )
            ).all()
            # A pre-switch answer says nothing about the newly selected route.
            switched = await reader.scalar(
                select(Audit.created_at)
                .where(
                    Audit.target_type == "model",
                    Audit.target_id == ModelTask.CHAT_AGENT,
                    Audit.success.is_(True),
                )
                .order_by(Audit.id.desc())
                .limit(1)
            )
            successful = select(Call).where(
                Call.task == ModelTask.CHAT_AGENT, Call.success.is_(True)
            )
            if switched is not None:
                successful = successful.where(Call.created_at >= switched)
            latest = await reader.scalar(
                successful.order_by(Call.created_at.desc(), Call.id.desc()).limit(1)
            )
            if latest and latest.profile_id in route.fallback_profile_ids:
                current += f"，最近由备用 {latest.profile_id}（{latest.model}）回答"
                if latest.request_chain_id:
                    previous = await reader.scalar(
                        select(Call)
                        .where(
                            Call.task == ModelTask.CHAT_AGENT,
                            Call.id < latest.id,
                            Call.runtime_turn_id == latest.runtime_turn_id,
                            Call.request_chain_id == latest.request_chain_id,
                        )
                        .order_by(Call.id.desc())
                        .limit(1)
                    )
                    if previous and not previous.success:
                        why = category_words(previous.error_category or "失败")
                        current += f"（{previous.profile_id} {why}）"
        if route.fallback_profile_ids:
            current += "。备用顺序：" + " → ".join(route.fallback_profile_ids)
        waiting = sum(counts.get(state, 0) for state in ("waiting_user", "waiting_external"))
        disk = await asyncio.to_thread(shutil.disk_usage, app.settings.data_directory)
        alerts = app.watchdog.status()
        errors = "、".join(f"{category_words(kind or '未分类')} {n} 次" for kind, n in failures)
        return "\n".join(
            (
                f"版本：Yuki {__version__}",
                f"平台：{connected}",
                f"聊天模型：{current}",
                f"任务：{counts.get('queued', 0)} 件排队，"
                f"{counts.get('running', 0)} 件在跑，{waiting} 件在等",
                f"最近的错误（24 小时，模型）：{errors or '无记录'}",
                f"看门狗告警：{alerts['open_issues']} 项"
                + ("（未运行）" if not alerts["running"] else ""),
                f"有 {len(pending)} 项设置待重启。数据盘磁盘剩余 {disk.free / 2**30:.1f} GiB",
            )
        )

    async def features(self) -> str:
        app = self.app
        catalog = app.models.router.catalog
        caps = app.models.capabilities(ModelTask.CHAT_AGENT)
        head = app.models.configured(ModelTask.CHAT_AGENT)
        backups = catalog.routes[ModelTask.CHAT_AGENT].fallback_profile_ids
        drawing = app.models.image_route().connections
        async with app.database.read_session() as session:
            devices = await session.scalars(
                select(ClientDeviceModel.id).where(
                    ClientDeviceModel.revoked_at.is_(None), ClientDeviceModel.purpose == "connector"
                )
            )
            online = any(app.external_agents.connections.online(key) for key in devices)
        lines = ["按当前配置和连接检查，未向供应商试发请求。"]

        def feature(name: str, available: bool, yes: str, no: str) -> None:
            lines.append(f"✓ {name}：{yes}" if available else f"× {name}：{no}")

        feature("聊天", head, "主模型已配置", "补上主模型的密钥")
        feature("备用模型", bool(backups), " → ".join(backups), "没有配置备用顺序")
        images = head and ModelCapability.IMAGE_INPUT in caps
        if not images and app.media.provider.provider_name != "main_model":
            lines.append("△ 看图：主模型不接收图片，另接视觉模型分析图片")
        else:
            feature("看图", images, "主模型接收图片", "选支持图片的模型或配置独立视觉连接")
        feature(
            "看视频",
            head and ModelCapability.VIDEO_INPUT in caps,
            "主模型接收视频",
            "主模型不接收原视频，需抽帧看图",
        )
        feature(
            "语音识别",
            bool(app.asr.health()["configured"]),
            "已接入语音服务",
            "启用语音识别并配置语音连接",
        )
        feature(
            "语义记忆",
            app.memory_embeddings.provider is not None and app.settings.memory_semantic_enabled,
            "向量检索已配置",
            "开启语义检索并配置向量模型",
        )
        if drawing and not drawing[0].api_key:
            lines.append("△ 画图：已指定未填写密钥的连接，是否可用取决于服务商")
        else:
            feature(
                "画图",
                bool(drawing),
                "已配置画图连接",
                "添加能画图的 API 密钥，订阅不支持画图",
            )
        feature(
            "联网搜索",
            app.settings.web_configured,
            app.settings.web.mode.value,
            "开启联网搜索并选好搜索连接",
        )
        feature("连接电脑", online, "有电脑在线", "安装并连接本机连接器")
        feature("定时任务", app.automation.enabled, "允许创建定时任务", "在配置中启用定时任务")
        return "\n".join(lines)

    async def report(self, caller: Caller, action: str, argument: str) -> str:
        match argument.split():
            case []:
                return await self.usage("7d")
            case [period]:
                return await self.usage(period)
            case [period, number]:
                return await self.usage(period, page_number(number))
            case _:
                raise UsageProblem()

    async def usage(self, period: str, page: int = 1) -> str:
        now = datetime.now(UTC)
        start = now.astimezone(self.zone).replace(hour=0, minute=0, second=0, microsecond=0)
        starts = {
            "today": start,
            "24h": now - timedelta(days=1),
            "7d": start - timedelta(days=6),
            "30d": start - timedelta(days=29),
            "all": None,
        }
        if period not in starts:
            raise UsageProblem()
        query = select(Call).where(Call.created_at < now)
        if (since := starts[period]) is not None:
            query = query.where(Call.created_at >= since.astimezone(UTC))
        groups: dict[tuple[date, str, str], Totals] = defaultdict(Totals)
        total = Totals()
        # Each row describes one route hop. A retry on the same profile is not a switch.
        async with self.app.database.read_session() as session:
            rows = await session.stream_scalars(
                query.order_by(Call.request_chain_id, Call.task, Call.id).execution_options(
                    yield_per=500
                )
            )
            prev = None
            async for call in rows:
                moved = bool(
                    prev
                    and not prev.success
                    and call.request_chain_id
                    and prev.request_chain_id == call.request_chain_id
                    and prev.task == call.task
                    # A drawing's chain is its one durable run, even across separate spans.
                    and (
                        call.task == ModelTask.IMAGE_GENERATION
                        or prev.runtime_turn_id == call.runtime_turn_id
                    )
                    and prev.profile_id != call.profile_id
                )
                day = call.created_at.replace(tzinfo=UTC).astimezone(self.zone).date()
                groups[(day, call.profile_id, call.model)].include(call, moved)
                total.include(call, moved)
                prev = call
        lines = [f"{period}（{self.zone}），有记录的用量：{total.line()}"]
        catalog = self.app.models.router.catalog
        for label in catalog.oauth_accounts:
            plan = await plan_usage(catalog, self.app.model_invocations, label)
            lines.append(
                f"ChatGPT 订阅本周记账 {plan.credits:.1f}，"
                f"上限 {plan.limit if plan.limit is not None else '未设置'}，"
                f"{plan.unreported_calls} 次未报告"
            )
        lines.extend(
            paged(
                [
                    f"{day:%m-%d} {profile}（{model}） {stats.line()}"
                    for (day, profile, model), stats in sorted(groups.items(), reverse=True)
                ],
                f"usage {period}",
                page,
            )
        )
        return "\n".join(lines)

    async def logs(self, caller: Caller, action: str, argument: str) -> str:
        parts = argument.split()
        hours = parts[0] if parts else "24"
        if (
            len(parts) > 2
            or not hours.isdecimal()
            or not 0 < int(hours) <= datetime.now(UTC).toordinal() * 24 - 24
        ):
            raise UsageProblem()
        page = page_number(parts[1]) if len(parts) > 1 else 1
        since = datetime.now(UTC) - timedelta(hours=int(hours))
        limit = page * PAGE + 1
        entries: list[tuple[datetime, str]] = []
        async with self.app.database.read_session() as session:
            model_rows = await session.execute(
                select(Call.created_at, Call.id, Call.profile_id, Call.error_category)
                .where(Call.created_at >= since, Call.success.is_(False))
                .order_by(Call.created_at.desc())
                .limit(limit)
            )
            entries.extend(
                (at, f"模型 {profile} #{ident} {category_words(error or '失败')}")
                for at, ident, profile, error in model_rows
            )
            for table, label, condition in (
                (Run, "定时任务", Run.status.in_(("failed", "uncertain", "blocked"))),
                (
                    Audit,
                    "管理操作",
                    Audit.success.is_(False) & (Audit.error_category != "in_progress"),
                ),
            ):
                rows = await session.execute(
                    select(table.created_at, table.id, table.error_category)
                    .where(table.created_at >= since, condition)
                    .order_by(table.created_at.desc())
                    .limit(limit)
                )
                entries.extend(
                    (at, f"{label} #{ident} {error or '失败'}") for at, ident, error in rows
                )
            failed = await session.execute(
                select(work.c.updated, work.c.id)
                .where(work.c.updated >= since.timestamp(), work.c.state == "failed")
                .order_by(work.c.updated.desc())
                .limit(limit)
            )
            entries.extend(
                (datetime.fromtimestamp(at, UTC).replace(tzinfo=None), f"任务 {ident} 失败")
                for at, ident in failed
            )
        lines = [
            f"{at.replace(tzinfo=UTC).astimezone(self.zone):%m-%d %H:%M:%S} {text}"
            for at, text in sorted(entries, reverse=True)
        ]
        watchdog = self.app.watchdog.status()
        header = f"看门狗最近检查错误：{watchdog['last_error_category'] or '无记录'}"
        return "\n".join([header, *(paged(lines, f"logs {hours}", page) or ["没有错误记录。"])])


async def update(caller: Caller, action: str, argument: str) -> str:
    if argument:
        raise UsageProblem()
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                "https://api.github.com/repos/YuanYeYouTao/Yuki/releases/latest"
            )
            response.raise_for_status()
            tag = response.json()["tag_name"]
            newer = Version(tag) > Version(__version__)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise CommandRefused("update_unavailable", "未能查询 GitHub 的最新正式版。") from exc
    status = "有新版本" if newer else "没有新版本"
    return f"当前 {__version__}，最新正式版 {tag}，{status}。没有安装或重启。"
