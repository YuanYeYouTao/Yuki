"""Argparse command and interactive flow for guided Docker deployment."""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import tomlkit

from yuki import __version__
from yuki.admin.config_files import ConfigFileError, read_model_bundle
from yuki.admin.platform_files import empty_platform, load_platforms
from yuki.config import Settings
from yuki.deployment_setup.connection_check import ConnectionFacts
from yuki.deployment_setup.service import (
    EnvironmentDocument,
    PlatformChange,
    SetupConfiguration,
    SetupPaths,
    SetupValidationError,
    apply_pending_plugins,
    build_model_profiles,
    check_main_model,
    commit_configuration,
    compose_profiles_with_features,
    disable_snowluma,
    enable_snowluma,
    initialize_soul,
    load_plugin_setup_states,
    main_protocol,
    main_provider_for,
    migrate_platform_credentials,
    model_profiles_use_flash,
    prepare_operator_configuration,
    prepare_platforms,
    require_migrated_model_profiles,
    save_platforms,
    selected_gateway_providers,
    snowluma_environment,
    validate_configuration,
    verify_health,
)
from yuki.deployment_setup.terminal import BackRequested, QuitRequested, TerminalUI
from yuki.http_environment import load_http_environment
from yuki.model_runtime.provider_presets import (
    PROVIDER_PRESETS,
    ProviderPreset,
    provider_presets,
)
from yuki.plugin_host.discovery import PluginDiscovery
from yuki.web.models import WebMode
from yuki_plugin_sdk.api import PLUGIN_API_VERSION

_SECTIONS = (
    "basic",
    "flash",
    "embedding",
    "web",
    "vision",
    "plugin",
    "automation",
    "gateway",
)
_PERSISTENT_DIRECTORIES = (
    "data",
    "workspace",
    "social-transfer",
    "data/setup",
    "config",
    "character",
    "webui-config",
    "plugins",
    "snowluma-data",
    "snowluma-qq-config",
    "snowluma-qq-data",
    "snowluma-extra-accounts",
)


@dataclass(slots=True)
class _SetupDraft:
    environment: dict[str, str]
    protocol: str
    flash_enabled: bool
    pending_plugins: dict[str, str] | None = None
    initial: bool = False
    platforms: dict[str, PlatformChange] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _WizardPage:
    section: str
    title: str


def add_setup_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    setup = subparsers.add_parser("setup", help="交互配置版本化 Docker 部署")
    setup.add_argument(
        "setup_action",
        nargs="?",
        choices=(
            "configure",
            "validate",
            "apply-pending",
            "verify",
            "environment-check",
            "desktop-configure",
            "desktop-pair",
            "provider-presets",
            "platforms-migrate",
            "snowluma",
        ),
        default="configure",
    )
    setup.add_argument("--deployment-root", type=Path, default=Path.cwd())
    setup.add_argument("--no-color", action="store_true")
    setup.add_argument("--health-url", default="http://127.0.0.1:8080/healthz")
    setup.add_argument("--timeout", type=float, default=180.0)
    setup.add_argument("--json", action="store_true", help="以 JSON 匯出 Provider 預設")
    setup.add_argument("--image", default="", help="snowluma：自备的 SnowLuma 镜像")
    setup.add_argument(
        "--disable",
        action="store_true",
        help="snowluma：从 .env 停用附带 SnowLuma（保留登录数据与凭据）",
    )
    setup.add_argument(
        "--network", action="store_true", help="environment-check：从沙箱内经实际代理访问外网"
    )
    setup.add_argument(
        "--url", default="", help="environment-check --network：目标 URL，默认 Debian 软件源"
    )


def run_setup_command(args: argparse.Namespace) -> int:  # noqa: C901, PLR0912
    if args.setup_action == "provider-presets":
        if args.json:
            print(json.dumps(provider_presets(), ensure_ascii=False))
        else:
            for preset in PROVIDER_PRESETS:
                print(f"{preset.display_name}\t{preset.protocol}\t{preset.default_base_url}")
        return 0
    paths = SetupPaths(Path(args.deployment_root).resolve())
    ui = TerminalUI(no_color=bool(args.no_color))
    try:
        load_http_environment(paths.env)
        action = str(args.setup_action)
        if action == "platforms-migrate":
            ui.line(json.dumps(migrate_platform_credentials(paths), ensure_ascii=False))
            return 0
        if action == "snowluma":
            if getattr(args, "disable", False):
                disable_snowluma(paths)
                ui.success("已在 .env 停用附带 SnowLuma；QQ 登录数据与凭据已保留")
            else:
                enable_snowluma(paths, str(args.image))
                ui.success("已在 .env 启用 SnowLuma；docker compose up -d bot snowluma 后生效")
            return 0
        if action in {"desktop-configure", "desktop-pair"}:
            from yuki.deployment_setup.desktop import (
                DesktopConfiguration,
                DesktopPairing,
                configure,
                pair,
                read_input,
                write_result,
            )

            with _working_directory(paths.root):
                if action == "desktop-configure":
                    result = configure(
                        paths, DesktopConfiguration.model_validate_json(read_input())
                    )
                else:
                    result = asyncio.run(pair(DesktopPairing.model_validate_json(read_input())))
            write_result(result)
            return 0
        if action == "environment-check":
            from yuki.sandbox.deployment_check import check_environment, check_network

            with _working_directory(paths.root):
                settings = Settings()
            if args.network:
                checked = asyncio.run(check_network(settings.sandbox_socket, str(args.url)))
                ui.line(json.dumps(checked, ensure_ascii=False))
                return 0 if checked.get("stage") == "ok" else 1
            result = asyncio.run(
                check_environment(
                    settings.sandbox_socket,
                    settings.workspace_directory,
                    expected_uid=int(os.environ.get("YUKI_RUNTIME_UID") or 10001),
                )
            )
            ui.line(json.dumps(result, ensure_ascii=False))
            return 0 if result["ok"] else 1
        if action == "configure":
            with _working_directory(paths.root):
                return _configure(paths, ui)
        if action == "validate":
            with _working_directory(paths.root):
                configuration, _document = _load_current_configuration(paths)
                validate_configuration(paths, configuration)
            ui.success("配置通过本地严格验证；未发起任何计费 API 请求")
            return 0
        if action == "apply-pending":
            with _working_directory(paths.root):
                changed = asyncio.run(apply_pending_plugins(paths, Settings()))
            if changed:
                paths.restart_required.parent.mkdir(parents=True, exist_ok=True)
                paths.restart_required.write_text("plugin-selection-changed\n", encoding="utf-8")
                ui.success(f"已应用 {changed} 个插件的批准与启用状态")
            else:
                ui.disabled("没有待应用的插件配置")
            return 0
        health = verify_health(str(args.health_url), timeout_seconds=float(args.timeout))
        if health.get("version") != __version__ or health.get("database") != "ok":
            raise SetupValidationError("Bot 版本或数据库健康状态与当前部署不一致")
        configuration, _document = _load_current_configuration(paths)
        _render_health(
            ui,
            health,
            flash_enabled=model_profiles_use_flash(paths.model_profiles),
            environment=configuration.environment,
        )
        return 0
    except (QuitRequested, KeyboardInterrupt, EOFError):
        ui.disabled("用户退出，未写入任何配置")
        return 2
    except BackRequested:
        ui.warning("当前页面已经是向导起点")
        return 2
    except (SetupValidationError, OSError, ValueError) as exc:
        ui.error(str(exc) or "Setup 执行失败")
        return 1


def _configure(paths: SetupPaths, ui: TerminalUI) -> int:
    ui.title(f"Yuki {__version__} Guided Setup")
    ui.step(1, 1, "检查部署目录")
    if not paths.root.is_dir():
        raise SetupValidationError("部署目录不存在")
    if not paths.env_example.is_file():
        raise SetupValidationError("部署目录不是完整的 Yuki Release 部署包")
    if not os.access(paths.root, os.W_OK):
        raise SetupValidationError("部署目录不可写")
    require_migrated_model_profiles(paths)
    ui.success("部署目录可写，配置模板存在")

    document = EnvironmentDocument.load(paths)
    environment = document.values()
    initial = not paths.env.is_file()
    draft = _SetupDraft(
        environment=environment,
        protocol=main_protocol(paths.model_profiles, environment),
        flash_enabled=model_profiles_use_flash(paths.model_profiles),
        initial=initial,
    )
    draft.environment["YUKI_VERSION"] = __version__
    draft.environment["MODEL_PROFILES_FILE"] = "webui-config/model_profiles.toml"
    draft.environment["SOUL_FILE"] = "character/SOUL.md"

    forced_sections: set[str] = set()

    if not initial:
        try:
            _require_base_configuration(draft.environment)
        except SetupValidationError:
            ui.warning("现有基础配置不完整，已自动加入“基础配置”修复页面")
            forced_sections.add("basic")

    while True:
        sections: tuple[str, ...]
        if initial:
            sections = _SECTIONS
        else:
            sections = _select_sections(ui, draft)
            sections = tuple(
                section for section in _SECTIONS if section in set(sections).union(forced_sections)
            )
            if not sections:
                ui.disabled("未选择任何配置区块，未写入配置")
                return 2
        result, draft = _run_page_state_machine(
            paths=paths,
            ui=ui,
            document=document,
            draft=draft,
            sections=sections,
            initial=initial,
        )
        if result is None:
            continue
        return result


def _run_page_state_machine(
    *,
    paths: SetupPaths,
    ui: TerminalUI,
    document: EnvironmentDocument,
    draft: _SetupDraft,
    sections: tuple[str, ...],
    initial: bool,
) -> tuple[int | None, _SetupDraft]:
    titles = {
        "basic": "基础配置与主模型",
        "flash": "辅助任务模型",
        "embedding": "Embedding",
        "web": "Web 搜索",
        "vision": "Vision",
        "plugin": "Plugin",
        "automation": "Automation",
        "gateway": "聊天平台",
    }
    handlers = {
        "basic": _page_basic,
        "flash": _page_flash,
        "embedding": _page_embedding,
        "web": _page_web,
        "vision": _page_vision,
        "plugin": _page_plugin,
        "automation": _page_automation,
        "gateway": _page_gateway,
    }
    pages = tuple(_WizardPage(section, titles[section]) for section in sections)
    session_entry = copy.deepcopy(draft)
    page_index = 0
    total = len(pages) + 1
    entry_snapshots: dict[int, _SetupDraft] = {}
    while True:
        entry_snapshots.setdefault(page_index, copy.deepcopy(draft))
        try:
            if page_index < len(pages):
                page = pages[page_index]
                ui.step(page_index + 1, total, page.title)
                ui.navigation_hint()
                handlers[page.section](paths, ui, draft)
                entry_snapshots.pop(page_index, None)
                page_index += 1
                continue
            ui.step(total, total, "验证、摘要与确认")
            ui.navigation_hint()
            result = _review_and_commit(
                paths=paths,
                ui=ui,
                document=document,
                draft=draft,
                sections=sections,
                initial=initial,
            )
            return result, draft
        except BackRequested:
            draft = entry_snapshots.pop(page_index)
            if page_index == 0:
                if initial:
                    ui.warning("当前已经是第一个配置页面")
                    continue
                return None, session_entry
            page_index -= 1
            entry_snapshots.pop(page_index, None)
        except SetupValidationError as exc:
            ui.error(str(exc) or "当前页面配置无效")
            if page_index >= len(pages):
                if pages:
                    page_index = len(pages) - 1
                    entry_snapshots.pop(page_index, None)
                else:
                    raise
            ui.warning("本页没有通过验证，尚未保存；接下来会重新显示本页。")
            ui.warning(
                "可以修正后重试，或输入 :back 返回、输入 :quit 退出；"
                "两个命令都必须带开头的英文冒号“:”。"
            )


def _preset_choices() -> dict[str, ProviderPreset]:
    """The same list Yuki Desktop shows, each under a name that can also be typed."""
    choices: dict[str, ProviderPreset] = {}
    for preset in PROVIDER_PRESETS:
        name = preset.provider
        if name in choices:
            name = f"{name}/{preset.protocol}"
        number = 2
        while name in choices:
            name = f"{preset.provider}/{number}"
            number += 1
        choices[name] = preset
    return choices


def _page_basic(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    del paths
    environment = draft.environment
    if not draft.initial:
        ui.info("模型连接与任务路由请编辑模型配置文件，再通过 admin model apply 应用。")
        return
    presets = _preset_choices()
    existing = environment.get("LLM_PROVIDER", "openai")
    chosen = ui.choose(
        "主模型服务",
        tuple((name, preset.display_name) for name, preset in presets.items()),
        default=existing if existing in presets else "openai",
    )
    selected = presets[chosen]
    draft.protocol = selected.protocol
    environment["LLM_PROVIDER"] = selected.provider
    ui.info("主模型需支持 Function Calling。新建配置时会声明主模型使用工具。")
    ui.info("写入前会发一次可能计费的纯文字请求。其他能力可在模型管理里配置。")
    base_url = _real_value(environment.get("LLM_BASE_URL", ""))
    environment["LLM_BASE_URL"] = ui.ask(
        "主模型 Base URL",
        default=(
            base_url if base_url and existing == selected.provider else selected.default_base_url
        ),
        required=True,
    )
    environment["LLM_API_KEY"] = _ask_required_secret(
        ui,
        "主模型 API Key",
        environment.get("LLM_API_KEY", ""),
    )
    environment["LLM_MODEL"] = ui.ask(
        "主模型名称",
        default=_real_value(environment.get("LLM_MODEL", "")),
        required=True,
    )
    _require_base_configuration(environment)


def _page_flash(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    del paths
    environment = draft.environment
    ui.info("辅助任务模型沿用主模型协议，用于自省和 Dream，需要能用文本返回 JSON。")
    draft.flash_enabled = ui.confirm("启用辅助任务模型？", default=draft.flash_enabled)
    if not draft.flash_enabled:
        return
    reuse = ui.confirm("复用主模型 Base URL 和 API Key？", default=True)
    environment["LLM_FLASH_BASE_URL"] = (
        environment["LLM_BASE_URL"]
        if reuse
        else ui.ask(
            "Flash Base URL",
            default=_real_value(environment.get("LLM_FLASH_BASE_URL", "")),
            required=True,
        )
    )
    environment["LLM_FLASH_API_KEY"] = (
        environment["LLM_API_KEY"]
        if reuse
        else _ask_required_secret(
            ui,
            "Flash API Key",
            environment.get("LLM_FLASH_API_KEY", ""),
        )
    )
    environment["LLM_FLASH_MODEL"] = ui.ask(
        "辅助任务模型名",
        default=_real_value(environment.get("LLM_FLASH_MODEL", "")),
        required=True,
    )
    _require_http_url("Flash Base URL", environment["LLM_FLASH_BASE_URL"])


def _page_embedding(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    del paths
    environment = draft.environment
    ui.info("配置 Embedding 后可以按意思检索记忆。")
    ui.info("跳过时按文字检索，夜间整理和人物画像照常。")
    enabled = ui.confirm(
        "单独配置 Embedding？",
        # The template's switch is on without a key; only a saved deployment chose it.
        default=not draft.initial
        and _as_bool(environment.get("MEMORY_EMBEDDING_ENABLED", "false")),
    )
    environment["MEMORY_EMBEDDING_ENABLED"] = _bool_text(enabled)
    if not enabled:
        return
    environment["MEMORY_EMBEDDING_BASE_URL"] = ui.ask(
        "Embedding Base URL",
        default=_real_value(environment.get("MEMORY_EMBEDDING_BASE_URL", ""))
        or "https://dashscope.aliyuncs.com/api/v1",
        required=True,
    )
    environment["MEMORY_EMBEDDING_MODEL"] = ui.ask(
        "Embedding 模型",
        default=_real_value(environment.get("MEMORY_EMBEDDING_MODEL", ""))
        or "qwen3.7-text-embedding",
        required=True,
    )
    environment["MEMORY_EMBEDDING_API_KEY"] = _ask_required_secret(
        ui,
        "Embedding API Key",
        environment.get("MEMORY_EMBEDDING_API_KEY", ""),
    )
    _require_http_url("Embedding Base URL", environment["MEMORY_EMBEDDING_BASE_URL"])


def _page_web(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    environment = draft.environment
    saved = (
        tomllib.loads(paths.model_profiles.read_text()) if paths.model_profiles.is_file() else {}
    )
    connection = saved.get("search", {})
    ui.info(
        "模型搜索另发模型请求，网页由 Yuki 直读。外部接口可能按请求收费。"
        "搜索词和要读的网址分别发给所选服务。已指定的模型搜索连接优先。"
    )
    web_choices = [
        ("disabled", "关闭"),
        ("native", "模型搜索与网页读取（无需其他密钥）"),
        ("tavily", "Tavily Search / Extract"),
        ("deepseek", "DeepSeek 独立 Search / Fetch"),
    ]
    current = connection.get("mode", environment.get("WEB_MODE", "")).casefold()
    backend = saved.get("search_backend", environment.get("WEB_SEARCH_BACKEND"))
    if current in ("native", "tavily") and backend in ("deepseek", "tavily"):
        current = backend
    if current == "both":
        web_choices.append(("both", "保留模型与外部搜索"))
    if not current:
        current = (
            ("native" if _as_bool(environment["WEB_ENABLED"]) else "disabled")
            if "WEB_ENABLED" in environment
            else "native"
        )
    if current not in {item[0] for item in web_choices}:
        current = "disabled"
    web_mode = ui.choose("Web 搜索方式", tuple(web_choices), default=current)
    environment["WEB_MODE"] = "native" if web_mode == "deepseek" else web_mode
    environment["WEB_ENABLED"] = _bool_text(web_mode != "disabled")
    if web_mode == "native":
        environment["WEB_SEARCH_BACKEND"] = "model"
    credentials = {
        "tavily": ("TAVILY_API_KEY", "Tavily API Key"),
        "deepseek": ("DEEPSEEK_SEARCH_API_KEY", "DeepSeek 独立搜索 API Key"),
    }
    if web_mode in credentials:
        environment["WEB_SEARCH_BACKEND"] = web_mode
        alias, label = credentials[web_mode]
        selected = connection.get(f"{web_mode}_api_key_env")
        if selected and selected != alias:
            ui.info("沿用已保存的独立密钥引用。可在模型连接设置中更换。")
        else:
            environment[alias] = _ask_required_secret(ui, label, environment.get(alias, ""))


def _page_vision(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    del paths
    environment = draft.environment
    ui.info("按模型配置中的 image_input 判断是否把图片交给主模型。独立识图可供插件和表情识别使用。")
    enabled = ui.confirm(
        "单独配置 Vision？",
        default=_as_bool(environment.get("VISION_ENABLED", "false")),
    )
    environment["VISION_ENABLED"] = _bool_text(enabled)
    if not enabled:
        return
    environment["VISION_BASE_URL"] = ui.ask(
        "Vision Base URL",
        default=_real_value(environment.get("VISION_BASE_URL", "")),
        required=True,
    )
    environment["VISION_API_KEY"] = _ask_required_secret(
        ui,
        "Vision API Key",
        environment.get("VISION_API_KEY", ""),
    )
    environment["VISION_MODEL"] = ui.ask(
        "Vision 模型名",
        default=_real_value(environment.get("VISION_MODEL", "")),
        required=True,
    )
    _require_http_url("Vision Base URL", environment["VISION_BASE_URL"])


def _page_plugin(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    environment = draft.environment
    ui.info("插件是本地可信代码；必须逐个查看权限并批准。")
    enabled = ui.confirm(
        "启用 Plugin 系统？",
        default=_as_bool(environment.get("PLUGIN_SYSTEM_ENABLED", "false")),
    )
    environment["PLUGIN_SYSTEM_ENABLED"] = _bool_text(enabled)
    if enabled:
        draft.pending_plugins = _select_plugins(
            ui, paths, environment, initial=not paths.env.is_file()
        )
    else:
        draft.pending_plugins = None if not paths.env.is_file() else {}


def _page_automation(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    del paths
    environment = draft.environment
    ui.info("Automation 支持提醒和周期任务，不会自动创建任务。")
    enabled = ui.confirm(
        "启用 Automation？",
        default=_as_bool(environment.get("AUTOMATION_ENABLED", "true")),
    )
    environment["AUTOMATION_ENABLED"] = _bool_text(enabled)
    if not enabled:
        return
    timezone = ui.ask(
        "默认 IANA 时区",
        default=environment.get("DEFAULT_TIMEZONE", "Asia/Shanghai"),
        required=True,
    )
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SetupValidationError("默认时区不是有效的 IANA 时区") from exc
    environment["DEFAULT_TIMEZONE"] = timezone


def _page_gateway(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:
    environment = draft.environment
    current = selected_gateway_providers(environment)
    enabled = ui.confirm(
        "启用附带的 SnowLuma QQ Gateway（需自备镜像）？",
        default=not draft.initial and "snowluma" in current,
    )
    if enabled:
        ui.info("SnowLuma 上游已停止维护，Yuki 不提供镜像；请填写你自己能拉取的镜像。")
        image = ui.ask(
            "SnowLuma 镜像",
            default="" if draft.initial else _real_value(environment.get("SNOWLUMA_IMAGE", "")),
            required=True,
        )
        environment.update(snowluma_environment(environment, image))
        ui.info("SnowLuma 启动后，在 Yuki Desktop 的电脑窗口选择「QQ 登入」扫码登录。")
        ui.info("同一 QQ 已连接其他 Provider 时，新连接会被 Yuki 拒绝。")
    else:
        environment["COMPOSE_PROFILES"] = compose_profiles_with_features(environment, gateways=())
        if environment.get("SNOWLUMA_VNC_HOST") == "snowluma":
            environment["SNOWLUMA_VNC_HOST"] = ""
    _page_platform_credentials(paths, ui, draft)


def _page_platform_credentials(paths: SetupPaths, ui: TerminalUI, draft: _SetupDraft) -> None:  # noqa: C901
    try:
        saved = load_platforms(paths.platforms)
    except ConfigFileError as exc:
        raise SetupValidationError("webui-config/platforms.toml 无法读取") from exc

    def current(platform: str) -> Any:
        return saved.platforms.get(platform) or empty_platform(platform)

    def secret(label: str, config: Any, name: str) -> dict[str, str]:
        value = ui.ask_secret(label, configured=name in config.secrets)
        if not value and name not in config.secrets:
            raise SetupValidationError(f"{label} 未填写")
        return {name: value} if value else {}

    ui.info("以下平台凭据保存在 webui-config/platforms.toml 与私有 secrets 文件，不写入 .env。")
    ui.info("每项都可跳过，之后在 Yuki Desktop「设置 → 平台」填写。")
    changes: dict[str, PlatformChange] = {}
    telegram = current("telegram")
    if ui.confirm("启用 Telegram Bot？", default=telegram.enabled):
        changes["telegram"] = PlatformChange(
            True, {}, secret("Telegram Bot Token（BotFather 提供）", telegram, "bot_token")
        )
    elif telegram.enabled:
        changes["telegram"] = PlatformChange(False, {}, {})
    selected = next((name for name in ("feishu", "lark") if current(name).enabled), "skip")
    selected = ui.choose(
        "飞书 / Lark 企业自建应用机器人：",
        (
            ("skip", "跳过"),
            ("feishu", "飞书（open.feishu.cn）"),
            ("lark", "Lark（open.larksuite.com）"),
        ),
        default=selected,
    )
    for platform, label in (("feishu", "飞书"), ("lark", "Lark")):
        config = current(platform)
        if platform == selected:
            app_id = ui.ask(
                f"{label} App ID", default=str(config.settings["app_id"]), required=True
            )
            changes[platform] = PlatformChange(
                True, {"app_id": app_id}, secret(f"{label} App Secret", config, "app_secret")
            )
        elif config.enabled:
            changes[platform] = PlatformChange(False, {}, {})
    official = current("qq_official")
    if ui.confirm("启用 QQ 官方 Bot？", default=official.enabled):
        app_id = ui.ask(
            "QQ 官方 Bot AppID", default=str(official.settings["app_id"]), required=True
        )
        secrets_ = secret("QQ 官方 Bot AppSecret", official, "app_secret")
        sandbox = ui.confirm(
            "QQ 官方 Bot 使用沙箱环境？", default=bool(official.settings["sandbox"])
        )
        changes["qq_official"] = PlatformChange(
            True, {"app_id": app_id, "sandbox": sandbox}, secrets_
        )
    elif official.enabled:
        changes["qq_official"] = PlatformChange(False, {}, {})
    draft.platforms = changes


def _review_and_commit(  # noqa: C901, PLR0912
    *,
    paths: SetupPaths,
    ui: TerminalUI,
    document: EnvironmentDocument,
    draft: _SetupDraft,
    sections: tuple[str, ...],
    initial: bool,
) -> int:
    draft.environment["SOUL_FILE"] = "character/SOUL.md"
    try:
        saved_profiles, model_revision = read_model_bundle(paths.model_profiles)
    except ConfigFileError as exc:
        raise SetupValidationError(f"无法读取模型配置（{exc.category}）") from exc
    write_model_profiles = True
    facts = None
    if initial or saved_profiles is None:
        ui.info("正在向主模型发送一次纯文字请求，可能计费……")
        facts = check_main_model(
            draft.environment,
            protocol=draft.protocol,
            provider=main_provider_for(draft.protocol, draft.environment.get("LLM_PROVIDER")),
        )
        profiles = build_model_profiles(
            main_protocol=draft.protocol,
            flash_enabled=draft.flash_enabled,
            main_provider=draft.environment.get("LLM_PROVIDER"),
            environment=draft.environment,
            web_mode=WebMode(draft.environment.get("WEB_MODE", "native")),
            search_backend=draft.environment.get("WEB_SEARCH_BACKEND", "model"),
        )
    else:
        write_model_profiles = False
        try:
            profiles = saved_profiles.decode("utf-8")
        except UnicodeError as exc:
            raise SetupValidationError(
                "现有部署缺少模型档案，请返回区块选择并选择 basic 或 flash"
            ) from exc
        if "web" in sections:
            document_payload = tomllib.loads(profiles)
            mode = draft.environment["WEB_MODE"]
            if mode in {"native", "tavily"}:
                backend = draft.environment["WEB_SEARCH_BACKEND"]
                document_payload["search_backend"] = backend
                if backend == "deepseek":
                    search = document_payload.setdefault(
                        "search", {"tavily_api_key_env": "TAVILY_API_KEY"}
                    )
                    if not search.get("deepseek_api_key_env"):
                        search["deepseek_api_key_env"] = "DEEPSEEK_SEARCH_API_KEY"
                elif backend == "tavily" and "search" in document_payload:
                    if not document_payload["search"].get("tavily_api_key_env"):
                        document_payload["search"]["tavily_api_key_env"] = "TAVILY_API_KEY"
            if "mode" in document_payload.get("search", {}):
                document_payload["search"]["mode"] = mode
            profiles = tomlkit.dumps(document_payload)
            write_model_profiles = True
    platforms = prepare_platforms(paths, draft.platforms)
    operator_policy = prepare_operator_configuration(paths, draft.environment)
    operator_file = Path(draft.environment["CONTROL_OPERATORS_FILE"])
    if not operator_file.is_absolute():
        operator_file = paths.root / operator_file
    operator_document = operator_policy or (
        operator_file.read_text(encoding="utf-8") if operator_file.is_file() else ""
    )
    operator_declarations = tomllib.loads(operator_document).get("operators", ())
    token_envs = tuple(
        item["token_env"] for item in operator_declarations if item.get("enabled", True)
    )
    configuration = SetupConfiguration(
        environment=draft.environment,
        model_profiles=profiles,
        pending_plugins=draft.pending_plugins,
        write_model_profiles=write_model_profiles,
        operator_policy=operator_policy,
        model_revision=model_revision,
    )
    soul_source = paths.soul if paths.soul.exists() else paths.soul_template
    settings = validate_configuration(
        paths,
        replace(
            configuration,
            environment={**configuration.environment, "SOUL_FILE": str(soul_source)},
        ),
    )
    ui.success("Settings、模型路由和本地配置合同有效")
    if facts is None:
        ui.info("主模型连接没有改动，本次没有发起任何计费请求")
    else:
        _render_facts(ui, facts)
    ui.info("人格原件：character/SOUL.md；已存在则保留，缺失时在确认后从 config/SOUL.md 初始化。")
    _render_summary(
        ui,
        draft.environment,
        draft.protocol,
        draft.flash_enabled,
        pending_plugins=draft.pending_plugins,
    )
    enabled_platforms = [name for name, item in platforms[1].platforms.items() if item.enabled]
    ui.line("其他聊天平台：" + (", ".join(sorted(enabled_platforms)) or "未启用"))
    if not ui.confirm("确认写入以上配置？", default=False):
        ui.disabled("用户取消，未写入任何配置")
        return 2
    for relative in _PERSISTENT_DIRECTORIES:
        (paths.root / relative).mkdir(parents=True, exist_ok=True)
    initialize_soul(paths)
    backup = commit_configuration(paths, document, configuration, settings)
    if backup is not None:
        ui.info(f"原配置已备份到 {backup.relative_to(paths.root)}")
    save_platforms(paths, platforms)
    ui.success("配置写入完成")
    ui.info("新部署先显式初始化角色和数据库（将角色名称替换为自己的名称）：")
    ui.info('docker compose run --rm --entrypoint yuki bot init-db --character-name "角色名称"')
    ui.info("普通启动和重复迁移不重命名已有角色；再启动 Bot，operator 入口使用现有 HTTP 服务。")
    ui.info("operator policy：" + draft.environment["CONTROL_OPERATORS_FILE"])
    if operator_policy is not None:
        ui.info("凭据保存在 .env 的 YUKI_CONTROL_OPERATOR_TOKEN；向导不显示凭据。")
    else:
        ui.info("已保留现有 operator policy 和凭据。")
    for token_env in token_envs:
        ui.info(f"operator 服务端凭据引用：{token_env}；管理 CLI 使用同一值的环境引用。")
    if len(token_envs) == 1:
        credential = f'YUKI_CONTROL_CREDENTIAL="${{{token_envs[0]}}}"'
        ui.info(
            f"容器内运行管理 CLI：docker compose exec bot sh -c '{credential} yuki admin health'"
        )
    ui.info("依次运行 admin person create --display-name 名称、admin person show <Person ID>，")
    ui.info("再运行 admin person superuser grant <Person ID> --revision <当前 revision>。")
    ui.info("通过 admin client pair --person <Person ID> 配对 App/ACP；管理不需要 QQ 账号。")
    if draft.pending_plugins is not None:
        if len(token_envs) == 1:
            ui.info(
                "Bot 完成迁移后应用插件选择：docker compose exec bot sh -c "
                f"'{credential} yuki setup apply-pending'"
            )
        else:
            ui.info(
                "将 YUKI_CONTROL_CREDENTIAL 设为上述有 control.plugin.mutate 权限的 operator "
                "token_env 对应值，再运行 docker compose exec bot yuki setup apply-pending。"
            )
    ui.warning("路径文件工具和终端还需要 Linux 宿主的持久环境 Manager，默认 Compose 不安装它。")
    ui.info("按 docs/operations/persistent-environment.md 准备宿主依赖并连接当前部署目录。")
    ui.info(
        "启动后检查沙箱：docker compose exec --user 10001:10001 bot yuki setup environment-check"
    )
    return 0


def _render_facts(ui: TerminalUI, facts: ConnectionFacts) -> None:
    if facts.answered:
        ui.success("主模型已返回文字")
    else:
        reason = f"（{type(facts.problem).__name__}）" if facts.problem else ""
        ui.warning(f"未收到主模型的文字回复{reason}，仍可保存配置。")
    used = str(facts.total_tokens) if facts.total_tokens is not None else "未知"
    ui.line(f"本次总用量（token）：{used}")
    ui.line("主会话声明使用工具。本次未验证工具、图片、视频、向量检索和语音。")


def _select_sections(ui: TerminalUI, draft: _SetupDraft) -> tuple[str, ...]:
    ui.title("选择要修改的配置区块")
    ui.info("检测到现有部署；默认不修改任何区块。")
    ui.navigation_hint()
    labels = {
        "basic": "基础配置与主模型（已配置）",
        "flash": f"辅助任务模型（{'开启' if draft.flash_enabled else '关闭'}）",
        "embedding": _feature_label(
            "Embedding", _as_bool(draft.environment.get("MEMORY_EMBEDDING_ENABLED", "false"))
        ),
        "web": f"Web（{draft.environment.get('WEB_MODE', 'disabled')}）",
        "vision": _feature_label(
            "Vision", _as_bool(draft.environment.get("VISION_ENABLED", "false"))
        ),
        "plugin": _feature_label(
            "Plugin", _as_bool(draft.environment.get("PLUGIN_SYSTEM_ENABLED", "false"))
        ),
        "automation": _feature_label(
            "Automation", _as_bool(draft.environment.get("AUTOMATION_ENABLED", "true"))
        ),
        "gateway": "聊天平台（QQ："
        + (", ".join(selected_gateway_providers(draft.environment)) or "未选择附带网关")
        + "；Telegram、飞书/Lark、QQ 官方 Bot）",
    }
    return ui.choose_many(
        "配置区块：",
        tuple((section, labels[section]) for section in _SECTIONS if section != "flash"),
    )


def _feature_label(name: str, enabled: bool) -> str:
    return f"{name}（{'开启' if enabled else '关闭'}）"


def _require_http_url(label: str, value: str) -> None:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SetupValidationError(f"{label} 必须是绝对 HTTP(S) 地址")


def _select_plugins(
    ui: TerminalUI,
    paths: SetupPaths,
    environment: dict[str, str],
    *,
    initial: bool,
) -> dict[str, str]:
    discovery = PluginDiscovery(
        paths.root / "plugins",
        yuki_version=__version__,
        plugin_api=PLUGIN_API_VERSION,
    )
    selected: dict[str, str] = {}
    found = discovery.discover()
    valid = tuple(item.manifest for item in found if item.manifest is not None)
    invalid = tuple(item for item in found if item.manifest is None)
    for item in invalid:
        ui.warning(f"跳过无效插件目录：{item.record.directory.name}")
    if not valid:
        ui.disabled("没有发现可批准的插件")
        return {}
    states = (
        {}
        if initial
        else asyncio.run(
            load_plugin_setup_states(
                paths,
                database_url=environment.get("DATABASE_URL", "sqlite+aiosqlite:///./data/yuki.db"),
            )
        )
    )
    for manifest in valid:
        requested = tuple(sorted(item.value for item in manifest.permissions))
        permissions = ", ".join(requested) or "无额外权限"
        state = states.get(manifest.id)
        approved_matches = bool(
            state is not None
            and state.enabled
            and state.manifest_hash == manifest.manifest_hash
            and (
                state.approved_permissions is None
                or tuple(sorted(state.approved_permissions)) == requested
            )
        )
        ui.line(f"插件：{manifest.name} {manifest.version} ({manifest.id})")
        ui.line(f"  代码与清单版本：{manifest.manifest_hash}")
        ui.line(f"  请求权限：{permissions}")
        status = "关闭"
        if state is not None and state.enabled:
            status = "待应用" if state.approved_permissions is None else "已批准并启用"
        ui.line(f"  当前状态：{status}")
        if state is not None and state.enabled and not approved_matches:
            ui.warning("插件代码、清单或获批权限已变化，请重新审阅后批准。")
        action = ui.choose(
            "  本次处理",
            (
                ("keep", "保持当前状态"),
                ("enable", "批准当前代码、清单和权限并启用"),
                ("disable", "关闭"),
            ),
            default="keep",
        )
        if action == "enable" or (action == "keep" and approved_matches):
            selected[manifest.id] = manifest.manifest_hash
    return selected


def _load_current_configuration(
    paths: SetupPaths,
) -> tuple[SetupConfiguration, EnvironmentDocument]:
    require_migrated_model_profiles(paths)
    document = EnvironmentDocument.load(paths)
    environment = document.values()
    if not paths.env.is_file():
        raise SetupValidationError("尚未生成 .env，请先运行 yuki setup")
    configured_model_file = environment.get("MODEL_PROFILES_FILE", "")
    if configured_model_file not in {
        "webui-config/model_profiles.toml",
        str(paths.model_profiles.resolve()),
    }:
        raise SetupValidationError(
            ".env 的 MODEL_PROFILES_FILE 仍指向旧路径；先改为 webui-config/model_profiles.toml。"
        )
    try:
        profiles = paths.model_profiles.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise SetupValidationError("无法读取 webui-config/model_profiles.toml") from exc
    return (
        SetupConfiguration(
            environment=environment,
            model_profiles=profiles,
            pending_plugins=None,
        ),
        document,
    )


def _render_summary(
    ui: TerminalUI,
    environment: dict[str, str],
    protocol: str,
    flash_enabled: bool,
    *,
    pending_plugins: dict[str, str] | None,
) -> None:
    ui.line("管理入口：operator CLI；超级管理员资格保存在 Person")
    ui.line(f"主模型协议：{protocol}")
    ui.line(f"主模型：{environment['LLM_MODEL']}")
    ui.line("主模型 API Key：已配置")
    if flash_enabled:
        ui.line(f"辅助任务模型：{environment.get('LLM_FLASH_MODEL', '未配置')}")
        ui.line("辅助任务模型 API Key：已配置")
    if _as_bool(environment.get("MEMORY_EMBEDDING_ENABLED", "false")):
        ui.line(f"Embedding 模型：{environment.get('MEMORY_EMBEDDING_MODEL', '未配置')}")
        ui.line("Embedding API Key：已配置")
    if environment.get("WEB_MODE", "disabled") != "disabled":
        ui.line("联网搜索后端 " + environment.get("WEB_SEARCH_BACKEND", "model"))
    if _as_bool(environment.get("VISION_ENABLED", "false")):
        ui.line(f"Vision 模型：{environment.get('VISION_MODEL', '未配置')}")
        ui.line("Vision API Key：已配置")
    states = {
        "Flash": flash_enabled,
        "Embedding": _as_bool(environment.get("MEMORY_EMBEDDING_ENABLED", "false")),
        "Web": environment.get("WEB_MODE", "disabled") != "disabled",
        "Vision": _as_bool(environment.get("VISION_ENABLED", "false")),
        "Plugin": _as_bool(environment.get("PLUGIN_SYSTEM_ENABLED", "false")),
        "Automation": _as_bool(environment.get("AUTOMATION_ENABLED", "true")),
    }
    for name, enabled in states.items():
        (ui.success if enabled else ui.disabled)(f"{name}：{'开启' if enabled else '关闭'}")
    ui.line(f"Web 模式：{environment.get('WEB_MODE', 'disabled')}")
    if pending_plugins is not None:
        ui.line("Plugin 待应用：" + (", ".join(pending_plugins) if pending_plugins else "全部关闭"))
    if states["Automation"]:
        ui.line(f"默认时区：{environment.get('DEFAULT_TIMEZONE', '未配置')}")
    ui.line(
        "QQ Gateway：" + (", ".join(selected_gateway_providers(environment)) or "未选择附带网关")
    )


def _render_health(
    ui: TerminalUI,
    health: dict[str, Any],
    *,
    flash_enabled: bool,
    environment: dict[str, str],
) -> None:
    ui.title("Yuki 部署状态")
    ui.success(f"Yuki 版本：{health.get('version', 'unknown')}")
    ui.success(f"Bot 状态：{health.get('status', 'unknown')}")
    ui.success(f"数据库：{health.get('database', 'unknown')}")
    enabled: list[str] = ["Flash"] if flash_enabled else []
    for key, label in (
        ("memory_embedding_enabled", "Embedding"),
        ("web_configured", "Web"),
        ("vision_configured", "Vision"),
        ("plugin_system_enabled", "Plugin"),
        ("automation_enabled", "Automation"),
    ):
        if bool(health.get(key)):
            enabled.append(label)
    ui.info("已启用功能：" + (", ".join(enabled) if enabled else "仅基础功能"))
    providers = selected_gateway_providers(environment)
    if "snowluma" in providers:
        webui_port = environment.get("SNOWLUMA_WEBUI_HOST_PORT", "5099")
        ui.info(f"SnowLuma WebUI：http://127.0.0.1:{webui_port}")
        ui.info("QQ 登录扫码：在 Yuki Desktop 的电脑窗口选择「QQ 登入」。")


def _ask_required_secret(ui: TerminalUI, label: str, existing: str) -> str:
    configured = bool(_real_value(existing))
    value = ui.ask_secret(label, configured=configured)
    if value:
        return value
    if configured:
        return existing
    raise SetupValidationError(
        f"{label} 未填写。本地验证失败：启用此功能必须提供凭据；"
        "向导不会联网判断 API Key 是否真实有效"
    )


def _require_base_configuration(environment: dict[str, str]) -> None:
    required = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
    missing = [key for key in required if not _real_value(environment.get(key, ""))]
    if missing:
        raise SetupValidationError("基础配置不完整：" + ", ".join(missing))
    parsed = urlsplit(environment["LLM_BASE_URL"])
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SetupValidationError("主模型 Base URL 必须是绝对 HTTP(S) 地址")


def _real_value(value: str) -> str:
    normalized = value.strip()
    return "" if normalized.casefold().startswith("replace-with-") else normalized


def _as_bool(value: str) -> bool:
    return value.strip().casefold() in {"1", "true", "yes", "on"}


def _bool_text(value: bool) -> str:
    return "true" if value else "false"


@contextmanager
def _working_directory(path: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)
