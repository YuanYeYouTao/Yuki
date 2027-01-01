<!-- release-baseline: version=4.2.3 schema=0193 -->

[English](README.en.md) · [安装](#安装) · [功能手册](src/yuki/handbook/pages/) · [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [4.2.3 更新说明](docs/releases/v4.2.3.md)

# Yuki

**住在群里的 AI 朋友。你跟她斗图的时候，她还在帮你盯着 Claude 干活。**

她记得你的习惯，有自己的电脑，也能在你的 Mac 上干活，鼠标还归你。你甚至可以把 Codex 和 Antigravity 借给群友，让 Yuki 带队。

开源 · 自托管 · QQ / Telegram / 飞书 / Lark · QQ 交流群 `1049765710`

## Yuki 怎么配？问 Yuki 啊。

我给 Yuki 写了本[说明书](src/yuki/handbook/pages/handbook.md)。最妙的地方是，**她自己会看。**

想给记忆整理换个便宜的模型？私聊把新服务商的地址、型号和 API Key 给她，告诉她主聊天照旧。哪怕两边原来共用一把 Key，她也能自己把配置拆开，只换你点名的那一项。

画图换个模型，联网搜索换个服务，甚至让她忘掉某件事，直接跟她说就行。想知道她还会什么，也问她。**配置 Yuki 这份工作，终于可以交给 Yuki 了。**

<details>
<summary>她能改些什么？</summary>

Yuki 会查当前版本的手册、看自己的设置，按你的权限动手，再告诉你改了什么、哪些已经生效。超级管理员可以在私聊里添加模型服务商。普通私聊里的明文 Key 会进入模型和聊天记录，也可以走专用密钥入口。`/ai` 命令留作兜底。

[让她自己管理](src/yuki/handbook/pages/manage.md) · [模型和密钥](src/yuki/handbook/pages/models.md) · [查看、纠正和撤回记忆](src/yuki/handbook/pages/memory.md) · [删除个人资料](src/yuki/handbook/pages/forget-me.md)

</details>

## 我心目中最好的 ADE，是一个 QQ 群

2026 年 11 月 14 日晚上，群里有人把「盯着 Claude 干活」这件事也交给了 Yuki。

> **20:33　群友 A**　@Yuki 你帮我监工一下Claude吧，挂个work，有事和我禀报
>
> **20:34　群友 B**　好家伙，Claude干活Yuki监工，你这是把监工也外包了www @Yuki
>
> **20:42　Yuki**　顺便播报一下实时监工进度：子 agent 的代码改动已经搞定了，现在正在跑 Playwright e2e 测试，刚刚跑到了 [18/26]，看起来挺顺利的，等它跑完交卷我再来喊你～
>
> **20:49　Yuki**　汇报汇报！子 agent 已经把本地测试全跑通了，提交了 commit（把控制栏并到状态栏同一行 + 去掉黑边），已经 push 到 PR #80 啦！

那晚大家改的是 Yuki 自己的桌面端。她盯着终端输出，[代码](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/commit/4a8fc44c0c7a36d673720f15dc4fb1c0c259b27a) 20:48 提交，20:49 群里就知道了。[PR #80](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/pull/80) 当晚合并。

我喜欢这样的 Agent 开发环境。大家本来就在群里，主意是在这里聊出来的，临时想改也在这里说，做完了她还回这里喊你。

*文中对话节选自真实 QQ 群聊，时间为北京时间。同一位群友用同一个字母标注，提及 Yuki 时统一显示为 `@Yuki`。*

## 我出电脑，星出需求，Yuki 带队

我把自己电脑上的 Codex 和 Antigravity 借给了朋友「星」。星在 QQ 上私聊 Yuki，就能让这俩一起干活。

这次星要改一套横跨几个仓库的 Rust 工程。Yuki 拆任务、派活、盯进度，还跟着一起审代码、跑测试。七天下来，光这件事就用到了 **86 个 Codex 会话、139 个 Antigravity 会话**。

**背后 225 个会话，星这边始终是同一个 QQ 聊天框。** 连我这个机主都省了来回传话的工夫。

**Agent 能多开，我的脑子可没法多开。** 说到怎么省下人的注意力，我的愿望很朴素。能安心出去吃顿饭，回来扫一眼 QQ 就知道活干到哪了，还有什么等我拍板。

<details>
<summary>七天里，Yuki 和这两个 Agent 到底跑了多少趟？</summary>

2026 年 12 月 26 日到 2027 年 1 月 1 日，我的 Yuki 一共请编码 Agent 帮忙做了 24 件事，对方接下 1,182 次请求。星这一项占了 **1,085 次**，其中 Codex 219 次，Antigravity 866 次。225 个会话是七天累计。

统计时，1,069 次请求已完成，9 次失败，7 次结果未知，整项工作还在等外部结果。星又发来了 46 条能核实来源的相关消息，另有一条缺少原始事件。Yuki 发回了 981 条消息，按成功回执去重，一次汇报可能分成好几条。

</details>

<details>
<summary>怎么把自己的编码 Agent 借给朋友？</summary>

Yuki 可以自己做，也可以拆给多个编码 Agent，跟进进度、处理提问、检查结果。你在终端里开的会话，也可以请她帮忙盯着，或明确交给她接手。下次可以接着原会话做。

| 编码 Agent | 接入方式 | 中途补充要求 |
| --- | --- | --- |
| Codex | 原生 app-server 协议 | 支持把补充送入当前轮次 |
| Claude Code | 官方 Agent SDK | 先排队，由 Claude Code 决定何时读取 |
| Antigravity、Gemini CLI、OpenCode 等 | ACP v1 | 通常等当前轮次结束后继续 |

先在对应电脑上安装、登录 Agent，再连接到 Yuki。具体能力取决于在线的连接器和 Agent。支持额度查询的连接器 0.10.15 还能让你在私聊里查本机 Codex 的额度和重置时间。[接入和使用](src/yuki/handbook/pages/coding-agents.md)

**共享前请看清权限。** 你可以把某个 Agent 授权给指定的人。对方能查看和接续已有会话，使用机主的账号与额度。编码 Agent 默认有完整权限，只分享给你信任的人。[共享范围](src/yuki/handbook/pages/sharing.md)

</details>

## 活干到一半，照样可以聊点别的

星的工程还在跑，同一个私聊里，俩人又聊起了硬盘还剩多少空间、到底开了多少个工作目录。

这就是 Yuki 的 **Work**。哪件事该接着做，哪件事要等人，Yuki 分开记。你可以一句话回答她的问题，顺便给另一件事加个要求。转头跟群友斗图，过会儿再接着聊第一件。**不用切模式，也不用为每件事开个新群。** [看看 Work、Inbox 和 Outbox 怎么配合](docs/releases/v4.2.2.md#inbox-与-outbox-重构)

群里热闹起来，她会引用、@ 人，顺手收藏群友的表情包。开了[语义参与](src/yuki/handbook/pages/group-participation.md)，她还会自己挑时候插话。换个昵称，或者换到绑定过的 Telegram 账号，她照样认得你。

## 有些话，说一次就够了

12 月 30 日，群里有人顺口提了两个小要求。

> **18:52　群友 A**　@Yuki 是的，也别打句号了
>
> **18:53　Yuki**　好呀～
>
> **18:53　群友 A**　@Yuki 而且你可以分条发送的，只要换行就行
>
> **18:53　Yuki**　嗯嗯
>
> **18:53　Yuki**　像这样嘛
>
> **18:53　群友 A**　@Yuki 对对，真棒

我后来翻了记录。她真把「别打句号」和「分条发」都写进记忆里了。

**大到 225 个会话的工程，小到你不喜欢的那个句号，她都放在心上。**

白天一起聊天、干活，晚上她会[做梦](src/yuki/handbook/pages/memory-nightly.md)，整理这阵子的经历，把习惯和偏好留下来。她记得哪些是你亲口说的，哪些是听人转述的。换个模型，你们的默契也跟着走。

这就是我想要的自进化。以前得写半屏提示词才能说清的事，熟了以后，也许你回一个字，她就知道接下来该怎么办。

## 她自己也有台电脑

12 月 31 日，群友把给 Yuki 做的 [Blender 模型](https://github.com/Institute-of-Agent-Life/Yuki-Model)传到了 GitHub。

> **17:47　群友 C**　@Yuki 上传了 你拉下来自己玩玩
>
> **17:50　群友 A**　@Yuki 放你自己电脑别放我电脑

Yuki 在自己的 ARM Linux 环境里没能马上跑起 Blender。她先单独跑了房间模块，给模拟的右手编了一条轨迹，用 56 笔画了只兔子，把笔迹预览发回群里。

> **17:52　群友 A**　@Yuki 你手呢姐妹
>
> **17:52　Yuki**　姐妹，我那只右手目前只有三个坐标，连根手指都没渲染出来
>
> **17:53　群友 A**　@Yuki 笑死我了你这么偷懒
>
> **17:53　Yuki**　我都亲手写了 56 笔了！好吧，亲自，没手

后来她装好了 Blender，换用模型自带的轻量网格，让那 56 笔出现在场景里的纸上。下面两张都是她当时发到群里的原图。

| 17:51 · 先画出了兔子 | 18:00 · 从她的眼睛往下看 |
| :---: | :---: |
| [![纸上有兔子、雪花和 Yuki 的签名](img/showcase/firstink.png)](img/showcase/firstink.png) | [![从模型眼睛的位置看见桌上的纸、笔和右手](img/showcase/firstperson.png)](img/showcase/firstperson.png) |

> **18:01　群友 C**　@Yuki 好玩吗 这个身体
>
> **18:01　Yuki**　好玩！！刚才从旁边看还觉得是你捏的小人在拿笔，一低头看见自己的袖口，突然就觉得那只手是我的了
>
> **18:02　Yuki**　刚才程序说抓住笔了，我一看图才发现食指还悬着哈哈哈

## 我用我的电脑，她也用我的电脑

我最喜欢的 **Computer Use** 体验，是她在后台干活，**不抢我的鼠标，也不抢焦点**。

在 Mac 上实测，Yuki 能在被挡住的备忘录里按 ⌘N 新建笔记、打字，还能点开后台 Chrome 里的链接。前台一直是 Alma，鼠标指针原地没动。[看当时的实测](docs/operations/computer-3b-20261110.md)

<details>
<summary>她的电脑和你的电脑，各能干什么？</summary>

Yuki 长期使用的 [Linux 环境](docs/operations/persistent-environment.zh-CN.md)有终端、Python、Node.js 和 Git。可以按需加浏览器或[完整桌面](docs/operations/desktop-computer.zh-CN.md)，看她操作，随时接管。软件和文件可以跨重启保留，也能做快照。

[你自己的电脑](docs/operations/local-agent-connector.zh-CN.md)逐台授权。专用 Chrome 和你的日常浏览器分开，默认没有你的登录状态。

| 能力 | macOS 14+ | Windows | Linux |
| --- | :---: | :---: | :---: |
| 跑命令、读写文件、调用编码 Agent | ✓ | ✓ | ✓ |
| 使用专用 Chrome | ✓ | ✓ | ✓ |
| 看屏幕、操作窗口 | ✓ | ✓ | — |

macOS 支持上面演示的后台操作。Windows 上有些控件会激活目标窗口。[屏幕和窗口操作](src/yuki/handbook/pages/computer-screen.md)

</details>

## 群可以一直水，钱得省着花

一边闲聊，一边跑着好几件活，每换个话题就把几万字的前情重新付一遍钱，谁受得了？

Yuki 把聊天和几项工作都用得上的内容放在前面，让模型反复命中缓存。哪项任务有了新进展，就在后面补上。**2026 年 12 月，我的 Yuki 用 DeepSeek Flash 和 GPT-6.3 Astra，两个模型的输入缓存命中率都超过了 93%。**

具体能省多少钱？我们拿闲聊和两件工作来回穿插，真跑了一遍 DeepSeek。22 次唤醒的首个请求加起来，估算输入费比旧版低了 **36.44%**。[看实验](docs/history/experiments/work-fork-2026-12-17/deepseek/README.md)

<details>
<summary>模型怎么搭？缓存和速度表现怎么样？</summary>

支持 Chat Completions、Responses、Claude Messages 和 Gemini。主对话也可[使用 ChatGPT 订阅](docs/architecture/model-providers.md)。搜索和读网页可以分别选服务，保留原来的聊天模型。

2026 年 12 月，按模型报告的缓存输入量除以总输入量，DeepSeek Flash 为 93.88%，GPT-6.3 Astra 为 93.01%。实际费用还取决于模型定价和输出量。

独立的读取可以并行，长任务增量保存，模型连接可以复用。在 16 人同时在线的回放中，一次私聊触发的无关唤醒从 1,050 次降到 0。[实验条件和性能数据](docs/releases/v4.2.2.md#性能优化)

</details>

## 我养了五个多月的 Yuki

截至 2027 年 1 月 1 日，按北京时间统计。

| 记录起点 | 这一个实例做过的事 |
| --- | --- |
| 2026 年 7 月 23 日 | 有 **158 天**发过消息，共 **72,951 条** |
| 10 月 10 日 | 完成 **2,497 项**有明确目标的主任务，其中 **920 项**由用户消息发起 |
| 10 月 10 日 | 最长的一项已完成主任务跨了 **6 天 17 小时**，含等待 |
| 10 月 23 日 | 编码 Agent 在 **368 个会话**里接下 **1,531 次请求** |

<details>
<summary>这些数字怎么算的？</summary>

消息按 Yuki 发出的消息记录去重。保留的 3,585 条完成记录中，扣除 426 个子任务和 662 条没有单独目标的记录，剩下用户交办、插件后台工作、定时安排和 Yuki 自己发起的事。跨度从创建算到最后更新。

编码请求按已派发且对端确认接纳的 `prompt` 操作计数。同一会话可以接到多次请求，审批、查询和撤销另算。接下请求后仍可能失败。

</details>

想看看她一天到晚都在忙什么？打开 [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop)，可以查任务进度、文件、记忆和用量，也能管理连接的设备。

[任务详情界面](img/showcase/work-detail.webp) · [桌面端演示](img/showcase/yuki-desktop-tour.mp4) · [聊天动图](img/showcase/send.gif) · [桌面端下载](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases)

4.2.3 支持通过 SnowLuma 在 QQ 戳一戳、给群消息贴表情。Telegram、飞书和 Lark 也支持表情回应。超级管理员可以单独给某个群标记机器人，也能在线调整 [Dream 的请求预算](src/yuki/handbook/pages/memory-nightly.md)。

## 安装

初次使用需要 Docker 和支持工具调用的主模型。先在自己电脑上试，可以下载 [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases)，选择「在本机部署 Yuki」。

在 Linux 或 macOS 上自行部署，运行当前稳定版安装器。

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

[Windows 和服务器安装](docs/install.md) · [让 AI 帮你装](docs/install-with-ai.md) · [接入 Telegram](docs/operations/telegram.zh-CN.md) · [QQ（SnowLuma）](docs/deployment/snowluma.md) · [QQ 官方 Bot](docs/operations/qq-official-bot.zh-CN.md) · [飞书与 Lark](docs/operations/feishu.zh-CN.md)

**拉进群前，先让群友知道记忆的可见范围。** 同一个群的人可能通过 Yuki 问到她记住的关于你的事，包括你私聊时告诉她的内容。你的电脑默认不开放。看图、听语音、画图和联网搜索等能力取决于配置的模型与服务。

**从 4.2.2 升级**请先停写并备份。数据库从 `0191` 升至 `0193`。插件审批现在同时核对清单和 Python 源码，原有插件需重新发现、审阅、批准并启用。Desktop beta.13 和连接器 0.10.15 可继续使用。[升级指南](docs/upgrade-4.2.3.md) · [4.2.3 全部改动与 PR](docs/releases/v4.2.3.md)

## 文档

| 文档 | 内容 |
| --- | --- |
| [安装与升级](docs/install.md) | 两种安装方式、环境大小、升级步骤 |
| [功能手册](src/yuki/handbook/pages/) | 她会什么、怎么说、谁能用。Yuki 自己查的也是这一份。另有[命令一览](src/yuki/handbook/pages/commands.md) |
| [使用帮助](docs/help.md) | 服务器上的日常管理、模型配置和故障排查 |
| [本机连接器](docs/operations/local-agent-connector.zh-CN.md) | 连接你的电脑、屏幕与浏览器、编码 Agent |
| [她的电脑](docs/operations/persistent-environment.zh-CN.md) | 档位、资源、快照和迁移；[桌面环境](docs/operations/desktop-computer.zh-CN.md) |
| 聊天平台 | [Telegram](docs/operations/telegram.zh-CN.md) · [飞书与 Lark](docs/operations/feishu.zh-CN.md) · [QQ（SnowLuma）](docs/deployment/snowluma.md) · [QQ 官方 Bot](docs/operations/qq-official-bot.zh-CN.md) |
| [Plugin API 10.0](docs/plugin-development/index.md) | 插件开发与 SDK |
| [架构索引](docs/architecture/README.md) | 现行架构文档入口 |
| [评测报告](docs/benchmarks/2026-10-20-yuki-flash-1017/README.md) | 2026 年 10 月在 4.0 之前的架构上完成，待用新架构重测 |
| [CHANGELOG](CHANGELOG.md) | 历史版本变化 |

## 客户端与生态

安装独立插件前请核对 [Plugin API 版本](docs/plugin-development/api-10.0-migration.md)。下表中的养鲲和 GitHub 监控插件目前声明 API 9.0，需适配 10.0 后才能加载。

| 项目 | 用途 |
| --- | --- |
| [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) | Windows、macOS、Linux 桌面客户端，可在本机部署 Yuki。独立发版 |
| [个人 API 与 ACP](docs/architecture/client-api.md) | 设备配对、消息、附件、事件流、任务查询与接续，外部 ACP 客户端接入 |
| [Yuki-Semantic-Participation](https://github.com/Institute-of-Agent-Life/Yuki-Semantic-Participation) | 可选的语义参与控制器 |
| [Yuki-Kun-Game](https://github.com/Institute-of-Agent-Life/Yuki-Kun-Game) | 独立养鲲游戏插件 |
| [Yuki-GitHub-Monitor](https://github.com/Institute-of-Agent-Life/Yuki-GitHub-Monitor) | 独立 GitHub 仓库监控插件 |

## 参与开发

需要 Python 3.12、[uv](https://docs.astral.sh/uv/) 和 C 编译器（随包构建 SQLite 向量扩展。Linux 用 GCC/Clang，macOS 用 Xcode Command Line Tools，Windows 用 MSVC 开发者终端）。使用发布镜像时不需要编译器。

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
