# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

项目级硬约束在 AGENTS.md（删除优先、禁止防御性编程、无必要禁止硬编码和正则、身份/授权/回执规则、测试方式），必须遵守：

@AGENTS.md

## 常用命令

需要 Python 3.12、uv 和 C 编译器（Vec1 SQLite 扩展随包由 `hatch_build.py` / `scripts/build_vec1.py` 构建）。

```bash
uv sync --all-extras --managed-python      # 安装依赖（含 dev）
uv run ruff check .                        # lint（line-length 100）
uv run mypy --platform linux src           # strict mypy，包为 yuki 与 yuki_plugin_sdk
uv run pytest tests/unit -q                                 # 与 CI 一致的单元套件
uv run pytest tests/integration -q                          # 集成套件
uv run pytest tests/unit/test_xxx.py::test_name -q         # 单个测试
uv run yuki init-db                        # alembic upgrade head（迁移在 migrations/versions）
uv run yuki --help                         # 管理 CLI：plugin / model / runtime / memory 等
uv run yuki-bot                            # 启动服务（NoneBot2 + FastAPI）
```

- pytest 使用 `asyncio_mode = "auto"`，`pythonpath` 已含 `src` 与 `packages/yuki-agent-connector/src`。
- `qwen_embedding_integration` 标记需要真实 DashScope API。
- 有头桌面测试（`test_computer_*` 等）在 CI 里跑在 `deploy/sandbox/Dockerfile.environment-desktop` 镜像中，需要 `YUKI_TEST_CHROMIUM`。
- 部分测试需要 `ffmpeg`/`ffprobe`。
- 在隔离的真实实例上做端到端验证（独立端口与 SQLite、模型 stub、证据存于 `test-results/verify-yuki/`）：见 `.claude/skills/verify-yuki/SKILL.md`。
- `packages/yuki-agent-connector` 是独立发布的本机连接器，有自己的 `uv.lock`，在该目录下单独 `uv sync` / `ruff` / `mypy src` / `pytest`。

## 代码入口

按 AGENTS.md 的[架构原语](docs/architecture/development-contract.md#架构原语)和[模块索引](docs/architecture/README.md)定位合同。以下路径相对 `src/yuki/`，仓库根路径以 `./` 开头。

- 启动与装配在 `main.py`、`container.py`、`cli.py` 和 `./scripts/start.sh`。
- 接入在 `adapters/onebot/`、`gateway/providers/`、`client_api/`、`acp_adapter/`。本机 Agent 走 `external_agents/` 和 `./packages/yuki-agent-connector/`。
- 主循环在 `agent_core/loop.py`，提示在 `prompting/`，工具在 `capabilities/`、`executor/`，协议和用途配置在 `llm/`、`model_runtime/`。
- 业务事实见 `identity/`、`conversation/`、`runtime/`、`memory/`、`tool_results/`。SQLite 入口在 `persistence/database.py`，迁移在 `./migrations/versions/`。
- 环境在 `workspace/`、`sandbox/`。插件在 `plugin_host/`、`./src/yuki_plugin_sdk/`，示例见 `./examples/plugins/` 和 `./plugins/`。

## 交付约定

- 删除功能时一并核对装配、配置（`.env.example`、`config/`）、提示、文档、测试与 CI（`.github/workflows/quality.yml`）。
- 汇报时区分本地修改、验证、提交、推送、合并和上线。
- 提交和 PR 不添加 Claude 共同作者或 "Generated with Claude Code" 署名。
