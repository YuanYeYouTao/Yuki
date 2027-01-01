# 安装与升级

[English](install.en.md) · [返回首页](../README.md)

## 安装方式

先选一种方式：

| 我想… | 怎么装 |
| --- | --- |
| 在自己电脑上用，最简单 | 装 Docker，再用 [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) 的「在本机部署 Yuki」 |
| 放在服务器上 24 小时在线，接 QQ、飞书或 Telegram | 在服务器上运行安装器，再用它给出的绑定码连接 Yuki Desktop |

不熟悉命令行，也可以[让 AI 帮你装](#让-ai-帮你安装)。

### 方式一：在自己电脑上

1. 安装 Docker：macOS 用 [Docker Desktop](https://docs.docker.com/desktop/)、[OrbStack](https://orbstack.dev/) 或 [Colima](https://github.com/abiosoft/colima)；Windows 用 Docker Desktop（WSL 2）；Linux 用 Docker Engine。
2. 下载并打开 [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop)，选「在本机部署 Yuki」。
3. 选一个存放数据的目录，填 Yuki 的名字、你的名字和模型服务（可从「服務預設」里选），再选「Yuki 的電腦」的大小，点「開始部署」。

部署完成后桌面端会自动连上，直接开始对话。

### 方式二：在服务器上

服务器只需要 Docker 和 Compose 插件（Linux 容器，amd64 或 arm64）。

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

Windows 用 PowerShell：

```powershell
Invoke-WebRequest https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.ps1 -OutFile install.ps1
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

安装器会依次问你：Yuki 的名字、你的名字、模型连接（以及要接哪些聊天平台，QQ 默认不装）、Yuki 的电脑要多大。然后它启动全部服务，等环境就绪，最后显示：

```text
Connect Yuki Desktop (https://github.com/Institute-of-Agent-Life/Yuki-Desktop):
  Pairing code: XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
  No public address (CLIENT_PUBLIC_URL) is set, ...
  One-time, valid for 24 hours; a new one: sh deploy/pair.sh
```

服务器在 `.env` 配置了其他电脑可达的地址 `CLIENT_PUBLIC_URL` 时，这里给出完整的 `yuki://pair?server=…&code=…` 链接，在装有 Yuki Desktop 的电脑上打开或粘贴即可连上。没有公共地址时只给出配对码：在 Yuki Desktop 用「部署到我的服务器 / 通过 SSH 连接」连到这台服务器，并使用这个码。连上后你就是这个 Yuki 的管理员。配对码一次性、24 小时内有效，过期了在部署目录运行 `sh deploy/pair.sh` 再取一个。

Yuki 只在服务器本机的 `127.0.0.1:8080` 上监听，不暴露到公网。从自己的电脑连接服务器，推荐用 [Tailscale](operations/tailscale-connection.zh-CN.md)；有域名也可以配 [HTTPS](operations/desktop-local-deployment.zh-CN.md)。

### Yuki 的电脑选多大

| 大小 | 内容 | 内存约 |
| --- | --- | --- |
| `lite` | 终端和文件 | 512 MiB |
| `headless` | 再加一个无头浏览器 | 1 GiB |
| `desktop` | 再加一个可观看、可接管的桌面 | 3 GiB |

安装器按机器内存给出推荐，你可以改选。之后要换，改部署目录 `.env` 里的 `YUKI_SANDBOX_PROFILE`，再执行 `docker compose up -d`；换大会在原环境里补装软件，已有文件都保留。Docker 已注册 gVisor（`runsc`，带 `--overlay2=none`）时用它隔离，否则用默认的 `runc`。

无人值守安装（适合脚本或 AI 代为执行）：

```sh
sh install.sh --yes --profile lite --owner-name "你的名字" --answers model.json
```

`model.json` 写模型连接：`{"protocol": "chat_completions", "base_url": "...", "api_key": "...", "model": "..."}`，`protocol` 取 `chat_completions`、`responses`、`anthropic_messages` 或 `gemini`。装完删除这个文件。

使用 `responses` 或 `chat_completions` 时，省略 `provider` 会采用通用 OpenAI 兼容适配器。若使用 DeepSeek 专用接口，在 `model.json` 中加上 `"provider": "deepseek"`。

初装会发送一次可能计费的纯文字请求。主模型要支持工具调用，向导声明 `tools`，不测试调用效果。看图和直接看视频可按服务支持情况在 `model.json` 中加入 `"capabilities": ["image_input", "video_input"]`。语音和向量检索需另行配置。

### 让 AI 帮你安装

把[安装提示词](install-with-ai.md)整段复制给能操作终端的 AI 助手（如 Claude Code、Codex），它会检查环境、带你装 Docker、运行安装器并核对结果。密钥由你自己在终端里输入，不要贴进对话。

### 装好之后

- **人格**：编辑部署目录里的 `character/SOUL.md`。
- **聊天平台**：Telegram 见[接入说明](operations/telegram.zh-CN.md)，飞书和 Lark 见[接入说明](operations/feishu.zh-CN.md)，凭据在 Yuki Desktop「设置 → 平台」中填写。QQ 不默认安装；需要时自备 [SnowLuma](deployment/snowluma.md) 镜像，在部署目录运行 `sh deploy/snowluma.sh <镜像>`，再在 Desktop 的电脑窗口扫码登录。
- **连接你自己的电脑**：在 Yuki Desktop 的「設定 → 這台電腦」里连接，见[本机连接器](operations/local-agent-connector.zh-CN.md)。

## 升级

从 4.2.2 升级，请按 [4.2.3 升级指南](upgrade-4.2.3.md) 停写并备份，再在原目录运行 4.2.3 安装器。数据库从 `0191` 升到 `0193`。**使用插件的管理员需要重新发现、审阅、批准并启用插件**，即使插件本身没有改过。

从 4.2.1 升级还请查看 [4.2.2 升级指南](upgrade-4.2.2.md) 对原投递记录的说明。保留新投递依据的数据库不能直接降回 `0187`。

从 4.2.0 升级还请按 [4.2.1 升级指南](upgrade-4.2.1.md) 核对插件权限与电脑文件共享范围。从 4.1.0 升级请一并阅读 [4.2.0 升级指南](upgrade-4.2.0.md)。从 4.0.2 升级还要处理平台配置和设备协议，请先看 [4.1 升级指南](upgrade-4.1.0.md)。3.9.0 及更早的部署先按 [4.0 升级指南](upgrade-4.0.2.md)处理旧数据和宿主 Manager。

### 旧向导生成的模型配置

升级会保留 `webui-config/model_profiles.toml` 里已有的供应商和搜索绑定。先备份，再按实际服务核对以下设置。

- **Flash。** 3.5.3 至 4.2.0 的向导给 Flash 写入了 `function_tool`，却未声明 `tools`。这类配置仍能启动，但自省和 Dream 会在发请求前失败。查看 `[routes]` 中 `memory_self_reflection`、`memory_dream` 指向的档案和 `[fallbacks]` 中的备用。若 `[profiles.background_tasks]` 专供这两项使用，且主备都能以普通文本返回 JSON，将该段的 `structured_output_mode` 改为 `"text_json"`，保留原协议和主备顺序。继续使用 `function_tool` 需要主备都支持并声明 `tools`。新建 Flash 沿用主模型协议，使用 `text_json`。
- **Responses。** 3.5.3 至 4.2.0 的向导在未指定供应商时使用 DeepSeek。旧档案中的 `provider = "deepseek"` 仍会省略 `tool_choice`。确认连接实际使用通用 Responses 网关后，可只改该档案的 `provider` 为 `"openai_compatible"`。
- **搜索。** 4.0.0 至 4.2.0 的向导会把派生的搜索连接写入文件。已有档案的 `search_connection` 优先于全局选择。若要当前聊天模型恢复自动选择，超级管理员可私聊发送 `/ai admin model route search auto`。保留其他用途仍在使用的连接。

在部署目录用目标版本离线检查主备顺序和能力要求。以下命令不调用模型，第二条会严格检查旧档案中的能力缺项。

```sh
docker compose run --rm --no-deps --entrypoint yuki bot model routes
docker compose run --rm --no-deps --entrypoint yuki -v "$PWD:/deploy:ro" bot setup validate --deployment-root /deploy
```

源码部署可运行 `yuki model routes` 和 `yuki setup validate`。启动后由超级管理员私聊发送 `/ai admin model inventory`，核对实际加载的连接、搜索绑定和 `missing_capabilities`。修复后，自省和 Dream 应从缺项中消失，调用效果以各自的执行结果为准。
