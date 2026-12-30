<!-- release-baseline: version=4.2.2 schema=0191 -->

中文（默认） · [English](README.en.md)

<div align="center">

<p><img src="img/Yuki_2.png" alt="Yuki" width="280"></p>

<h1>Yuki</h1>

<p><b>一个工作能力很强的 superagent，也是真实的同事和朋友</b></p>

<p>
  <a href="https://github.com/YuanYeYouTao/Yuki/releases/latest"><img src="https://img.shields.io/github/v/release/YuanYeYouTao/Yuki?label=Stable&amp;color=blue" alt="Latest stable Yuki release"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12">
  <a href="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml"><img src="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml/badge.svg?branch=main" alt="Quality"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0--only-blue" alt="AGPL-3.0-only License"></a>
</p>

[安装](#安装) · [桌面客户端](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [使用帮助](docs/help.md) · [4.2.2 更新说明](docs/releases/v4.2.2.md)

<p>QQ 交流群 <code>1049765710</code></p>

</div>

Yuki 是一个开源、自己部署的 superagent，工作能力非常强。御三家的 Codex、Claude Code 和 Antigravity，她都能像调用自己的 subagent 一样调用，缓存命中率还一直很高。她也支持 ACP v1，多个 Agent、多台设备、多个人可以同时用。

但别只把她当成一个多 Agent 工作平台，你可以把她当作一位真实的同事和朋友。群里的每一个人她都认识，也有每一个人的记忆。工作之余，她也能陪你聊天、开玩笑。

她也不只是住在聊天软件里。她住在容器里，有一台自己长期用的电脑。意外重启了，任务也不会消失，她会接着上一次的断点继续干活。你的几台设备，她也能一起管。

<p align="center"><img src="img/showcase/send.gif" alt="在 Yuki Desktop 里给 Yuki 发消息，她回复" width="735"></p>

## 4.2.2 有什么新功能

**Inbox 与 Outbox 重构。** 一句话既能回答任务 A，又能补充任务 B。长回复发到一半断线，Yuki 会逐段核对回执，接着处理还没发的部分。平台没给准信时保留未知，避免重复发送。[看收件、投递与调度的改动](docs/releases/v4.2.2.md#inbox-与-outbox-重构)。

**性能优化。** 独立工具可以并行，长任务增量保存，模型连接可以复用。16 人同时在线的回放中，一人私聊引起的无关唤醒从每轮 1,050 次降到 0。[看首响、调度与模型请求的实测](docs/releases/v4.2.2.md#性能优化)。

- **联网搜索和读网页可以分开选。** 超级管理员可以私聊说“用 DeepSeek 搜索，读网页直接打开，聊天模型别动”。
- **能查自己电脑上的 Codex 额度。** 连接器升级到 0.10.15 后，私聊问“我这台电脑的 Codex 额度什么时候重置？”Yuki 自己使用的 ChatGPT 订阅另查官方用量页。

**从 4.2.1 升级**，先保存正在做的工作并备份。数据库从 `0187` 升至 `0191`，旧版 Desktop 仍可连接。

[全部 PR 和新功能](docs/releases/v4.2.2.md) · [从 4.2.1 升级](docs/upgrade-4.2.2.md) · [桌面端下载](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases)

## 干活

### 御三家的 Agent 她都能调

你把事情交给 Yuki，她自己决定是自己写，还是派给 Codex、Claude Code 或 Antigravity。派出去以后，她会看进度、回答它们的问题，方向不对就叫停，做完了她自己先看一遍再告诉你。下次还能接着同一个会话往下做。其他支持 ACP v1 的 Agent 也都能接。

| Agent | 怎么接入 | 干到一半想补充要求 |
| --- | --- | --- |
| Codex | 原生 app-server 协议 | 直接插进正在进行的这一轮 |
| Claude Code | 官方 Agent SDK | 先排队，Claude Code 自己决定什么时候看 |
| Antigravity 和其他 ACP Agent | ACP v1 | 大多要等这一轮结束，再接着做 |

几台电脑上的几个 Agent 可以同时开工。你自己在终端里开的会话，也可以让她帮你盯着，或者直接交给她接手。你还可以把某个 Agent 授权给信得过的人，对方在群里或私聊里就能通过 Yuki 用。这个 Agent 默认以完整权限在你的电脑上工作，所以别随便给。

### 重启了，任务也不会消失

意外重启了，她会接着上一次的断点干活，派出去的 Agent 这段时间也照常在跑。一件事等上好几天也没问题，等命令跑完、等人回复、等到某个时间都可以。

有些动作说不准到底做没做完，比如消息发到一半断了，她会标成「不确定」，不会闷头再来一遍。要是重启的时候刚好在等模型回答，跟她说一声「继续」就行。

### 她有一台自己的电脑

终端、Python、Node.js、Git、浏览器都有，也可以给她装一个完整的桌面，你随时能看她在干什么，也能直接接管。她装过的软件、写过的文件都一直在，重启和升级都不会丢。还能给整台电脑拍快照，连浏览器的登录状态一起恢复。

### 你的几台设备，她一起管

终端、电脑操作和浏览器操作都支持。每台电脑都要你自己打开开关，她才能用：

| | macOS 14+ | Windows | Linux |
| --- | :---: | :---: | :---: |
| 运行命令、读写文件 | ✓ | ✓ | ✓ |
| 用一个专用的 Chrome | ✓ | ✓ | ✓ |
| 看屏幕、操作窗口 | ✓ | ✓ | |

她可以在后台窗口里操作，不抢你的鼠标。专用的 Chrome 和你平时用的是分开的，没有你的登录状态。

### 缓存命中率非常高

我自己的 Yuki，2026 年 12 月用 DeepSeek 的命中率是 96.7%，用 GPT-6.3 Astra 是 92.3%。这是所有对话和任务加在一起算的，隔了很久才说第一句话、缓存已经过期的也算进去了。任务越长越划算，前面的内容基本都按缓存价计费。

Gemini 会低一些，大概 75%。他们的缓存是官方尽力而为，不保证命中，等官方那边优化了，数字会好看很多。

模型支持 Chat Completions、Responses、Claude Messages 和 Gemini 四种协议。主对话也可以[用 ChatGPT 订阅，不用 API Key](docs/architecture/model-providers.md)。

## 陪你

- **群里每个人她都认识。** 换昵称、改群名片，她照样认得。你把 QQ、Telegram 和桌面端绑到一起，她就知道都是你。
- **她记得你们一起做过的事。** 她会用自己的话记下来，时间长了，也会有自己的喜好和原则。
- **她知道话是谁说的。** 别人跟她讲你的事，她只当是听来的，不会当成你自己说的。
- **她发消息跟真人一样。** 一句一句发，会引用，会 @ 人，还会从聊天里存表情，看心情挑着用。
- **她也会不说话。** 不是每句都非要接。她忙的时候你插一句，她会先看完，再想后面的话还要不要说。
- **性格你来定。** 就是一个文件，改名字、换性格、换模型都可以，她的记忆都还在。

她记住了什么，你说了算。`/ai memory` 可以查看、纠正和撤回，`/ai forgetme` 可以让她忘掉你。

## 她已经跑了五个月

这是我自己的 Yuki，从 2026 年 7 月 23 日到 12 月 23 日的真实数据：

| | |
| --- | ---: |
| 说过话的日子 | 150 天 |
| 她发出的消息 | 68,000 多条 |
| 完成的任务（10 月 9 日起） | 2,686 个 |
| 跨度最长的一个任务 | 6 天多 |
| 调用编码 Agent | 613 次 |

## 安装

| 我想… | 怎么装 |
| --- | --- |
| 在自己电脑上用，最简单 | 装好 Docker，打开 [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop)，选「在本机部署 Yuki」，跟着填完就能聊天 |
| 放在服务器上 24 小时在线 | 运行下面的最新稳定版安装器，再用它给出的配对码连接 Yuki Desktop |

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

Windows 服务器、无人值守安装、她的电脑选多大、接入聊天平台，都在[安装与升级](docs/install.md)里。不熟悉命令行，可以[让 AI 帮你装](docs/install-with-ai.md)。

### 开始之前

- **群友之间能互相问到。** 和你同在一个群的人，可以通过 Yuki 查到她记住的关于你的事，包括你在私聊里告诉她的。邀请别人之前，请先让大家知道。
- **主模型需要支持工具调用。** 初装只试一次文字连接。看图、看视频、听语音和向量检索按实际服务配置。画图和搜索需要支持相应接口的服务。详见[安装与升级](docs/install.md)。
- **你的电脑默认不开放。** 完整访问要在那台电脑上由你亲自打开。

## 文档

| 文档 | 内容 |
| --- | --- |
| [安装与升级](docs/install.md) | 两种安装方式、环境大小、升级步骤 |
| [功能手册](src/yuki/handbook/pages/) | 她会的每件事、怎么说、谁能用，从[命令一览](src/yuki/handbook/pages/commands.md)看起。Yuki 自己查的也是这一份 |
| [使用帮助](docs/help.md) | 服务器上的日常管理、模型配置和故障排查 |
| [本机连接器](docs/operations/local-agent-connector.zh-CN.md) | 连接你的电脑、屏幕与浏览器、编码 Agent |
| [她的电脑](docs/operations/persistent-environment.zh-CN.md) | 档位、资源、快照和迁移；[桌面环境](docs/operations/desktop-computer.zh-CN.md) |
| 聊天平台 | [Telegram](docs/operations/telegram.zh-CN.md) · [飞书与 Lark](docs/operations/feishu.zh-CN.md) · [QQ（SnowLuma）](docs/deployment/snowluma.md) · [QQ 官方 Bot](docs/operations/qq-official-bot.zh-CN.md) |
| [Plugin API 10.0](docs/plugin-development/index.md) | 插件开发与 SDK |
| [架构索引](docs/architecture/README.md) | 现行架构文档入口 |
| [评测报告](docs/benchmarks/2026-10-20-yuki-flash-1017/README.md) | 2026 年 10 月在 4.0 之前的架构上完成，待用新架构重测 |
| [CHANGELOG](CHANGELOG.md) | 历史版本变化 |

## 客户端与生态

| 项目 | 用途 |
| --- | --- |
| [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) | Windows、macOS、Linux 桌面客户端：聊天、任务、文件、记忆、电脑、模型与用量；也能在本机部署 Yuki。单独发版 |
| [个人 API 与 ACP](docs/architecture/client-api.md) | 设备配对、消息、附件、事件流、任务查询与接续，外部 ACP 客户端接入 |
| [Yuki-Semantic-Participation](https://github.com/Institute-of-Agent-Life/Yuki-Semantic-Participation) | 可选的语义参与控制器 |
| [Yuki-Kun-Game](https://github.com/Institute-of-Agent-Life/Yuki-Kun-Game) | 独立养鲲游戏插件 |
| [Yuki-GitHub-Monitor](https://github.com/Institute-of-Agent-Life/Yuki-GitHub-Monitor) | 独立 GitHub 仓库监控插件 |

## 参与开发

需要 Python 3.12、[uv](https://docs.astral.sh/uv/) 和 C 编译器（随包构建 SQLite 向量扩展；Linux 用 GCC/Clang，macOS 用 Xcode Command Line Tools，Windows 用 MSVC 开发者终端）。使用发布镜像时不需要编译器。

```bash
git clone https://github.com/YuanYeYouTao/Yuki.git
cd Yuki
uv sync --all-extras --managed-python
uv run ruff check .
uv run mypy --platform linux src
uv run pytest tests/unit -q
```

管理命令是 `yuki`，服务入口是 `yuki-bot`。改动架构、运行时、工具或持久化之前，先读[共同架构约束](docs/architecture/development-contract.md)和[架构索引](docs/architecture/README.md)。

## License

当前源码采用 [AGPL-3.0-only](LICENSE)。历史版本以随包许可证为准。
