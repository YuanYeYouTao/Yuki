<!-- release-baseline: version=4.2.3 schema=0193 -->

中文（默认） · [English](README.en.md)

<div align="center">

<p><img src="img/showcase/app-icon.svg" alt="Yuki" width="108"></p>

<h1>Yuki</h1>

<p><b>住在群里的 AI 朋友。陪你斗图，也替你盯着 Claude 干活。</b></p>

<p>
  <a href="https://github.com/YuanYeYouTao/Yuki/releases/latest"><img src="https://img.shields.io/github/v/release/YuanYeYouTao/Yuki?label=Stable&amp;color=blue" alt="Latest stable Yuki release"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12">
  <a href="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml"><img src="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml/badge.svg?branch=main" alt="Quality"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0--only-blue" alt="AGPL-3.0-only License"></a>
</p>

[安装](#安装) · [桌面端](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [使用帮助](docs/help.md) · [v4.2.3](docs/releases/v4.2.3.md)

<p>QQ 交流群 <code>1049765710</code></p>

</div>

Yuki 是一个开源、自托管的 AI 群友，住在 QQ、Telegram、飞书和 Lark 里。她认得群里的每个人，记得你的习惯，连自己的配置都能自己改。

她有一台自己的电脑，也能在你的 Mac 上干活，鼠标还归你。想跟朋友一起用 Codex、Claude Code 和 Antigravity？把任务交给 Yuki，在群里聊着天就能一起做。

<p align="center">
  <a href="https://cdn.jsdelivr.net/gh/YuanYeYouTao/Yuki@e8111b8b5937b7602902c5c41c80c4bbfb196b4c/img/showcase/yuki-desktop-tour.mp4">
    <picture>
      <source media="(max-width: 640px)" srcset="img/showcase/send-mobile.gif">
      <img src="img/showcase/send.gif" alt="Yuki Desktop 回放群友教 Yuki 分条发消息的对话，点击观看宣传片" width="735">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://cdn.jsdelivr.net/gh/YuanYeYouTao/Yuki@e8111b8b5937b7602902c5c41c80c4bbfb196b4c/img/showcase/yuki-desktop-tour.mp4"><strong>▶ 43 秒宣传片</strong></a> ·
  <a href="img/showcase/work-replay.png">工作详情</a> ·
  <a href="https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases">下载桌面端</a><br>
  <sub>真实 QQ 群聊 · 在 Yuki Desktop 中回放</sub>
</p>

## Yuki 怎么配？问她啊

我给 Yuki 写了本[说明书](src/yuki/handbook/pages/handbook.md)。最妙的地方是，**她自己会看。**

想给记忆整理换个便宜的模型？私聊把服务商地址、型号和 API Key 给她，告诉她主聊天照旧。哪怕两边原来共用一把 Key，她也能自己拆开，只换你点名的那一项。

画图换个模型，联网搜索换个服务，甚至让她忘掉某件事，直接跟她说就行。

**配置 Yuki 这份工作，终于可以交给 Yuki 了。**

<details>
<summary>她能改什么？怎么交给她一把 Key？</summary>

Yuki 会查当前版本的手册、看自己的设置，按你的权限动手，再告诉你改了什么、哪些已经生效。超级管理员可以在私聊里添加模型服务商。普通私聊里的明文 Key 会进入模型和聊天记录，也可以走专用密钥入口。`/ai` 命令留作兜底。

[让她自己管理](src/yuki/handbook/pages/manage.md) · [模型和密钥](src/yuki/handbook/pages/models.md) · [查看、纠正和撤回记忆](src/yuki/handbook/pages/memory.md) · [删除个人资料](src/yuki/handbook/pages/forget-me.md)

</details>

## 最好的 ADE，是个 QQ 群

### 我出电脑，星出需求，Yuki 带队

我把电脑上的 Codex 和 Antigravity 借给了朋友「星」。星在 QQ 上私聊 Yuki。七天里，她带着这俩一起改一套横跨几个仓库的 Rust 工程，拆任务、审代码、跑测试。

![星和 Yuki 的一个 QQ 私聊，七天累计用了 86 个 Codex 会话和 139 个 Antigravity 会话](img/showcase/shared-work.svg)

<p align="center"><strong>225 个编码会话，一个 QQ 聊天框。</strong></p>

Agent 能多开，我的脑子可没法多开。说到怎么省下人的注意力，我的愿望很朴素。安心出去吃顿饭，回来扫一眼 QQ 就知道活干到哪了，还有什么等我拍板。

<details>
<summary>共享权限、支持的 Agent 和七天记录</summary>

Yuki 可以自己做，也可以拆给多个编码 Agent，跟进进度、处理提问、检查结果。你在终端里开的会话，也可以请她帮忙盯着，或明确交给她接手。下次可以接着原会话做。

| 编码 Agent | 接入方式 | 中途补充要求 |
| --- | --- | --- |
| Codex | 原生 app-server 协议 | 支持把补充送入当前轮次 |
| Claude Code | 官方 Agent SDK | 先排队，由 Claude Code 决定何时读取 |
| Antigravity、Gemini CLI、OpenCode 等 | ACP v1 | 通常等当前轮次结束后继续 |

先在对应电脑上安装、登录 Agent，再连接到 Yuki。具体能力取决于在线的连接器和 Agent。支持额度查询的连接器 0.10.15 还能让你在私聊里查本机 Codex 的额度和重置时间。[接入和使用](src/yuki/handbook/pages/coding-agents.md)

**共享前请看清权限。** 你可以把某个 Agent 授权给指定的人。对方能查看和接续已有会话，使用机主的账号与额度。编码 Agent 默认有完整权限，只分享给你信任的人。[共享范围](src/yuki/handbook/pages/sharing.md)

**星这项工作的七天记录**

2026 年 12 月 26 日到 2027 年 1 月 1 日，我的 Yuki 一共请编码 Agent 帮忙做了 24 件事，对方接下 1,182 次请求。星这一项占了 **1,085 次**，其中 Codex 219 次，Antigravity 866 次。225 个会话是七天累计。

统计时，1,069 次请求已完成，9 次失败，7 次结果未知，整项工作还在等外部结果。星又发来了 46 条能核实来源的相关消息，另有一条缺少原始事件。Yuki 发回了 981 条消息，按成功回执去重，一次汇报可能分成好几条。

</details>

### 连监工也能外包

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-claude-mobile.png">
    <img src="img/showcase/chat-claude.png" alt="群友请 Yuki 监工 Claude，Yuki 回来汇报 PR #80 的进展" width="760">
  </picture>
</p>

那晚大家改的是 Yuki 自己的桌面端。她盯着终端输出，[代码](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/commit/4a8fc44c0c7a36d673720f15dc4fb1c0c259b27a) 20:48 提交，20:49 群里就知道了。[PR #80](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/pull/80) 当晚合并。

<details>
<summary>查看群聊原文与桌面工作详情</summary>

> <sub>20:33</sub>　**群友 A**　@Yuki 你帮我监工一下Claude吧，挂个work，有事和我禀报
>
> <sub>20:34</sub>　**群友 B**　好家伙，Claude干活Yuki监工，你这是把监工也外包了www @Yuki
>
> <sub>20:42</sub>　**Yuki**　顺便播报一下实时监工进度：子 agent 的代码改动已经搞定了，现在正在跑 Playwright e2e 测试，刚刚跑到了 [18/26]，看起来挺顺利的，等它跑完交卷我再来喊你～
>
> <sub>20:49</sub>　**Yuki**　汇报汇报！子 agent 已经把本地测试全跑通了，提交了 commit（把控制栏并到状态栏同一行 + 去掉黑边），已经 push 到 PR #80 啦！

![Yuki Desktop · PR #80](img/showcase/work-replay.png)

</details>

### 活干到一半，照样可以闲聊

星的工程还在跑，同一个私聊里，俩人又聊起了硬盘还剩多少空间、到底开了多少个工作目录。

这就是 Yuki 的 [Work](docs/releases/v4.2.2.md#inbox-与-outbox-重构)。哪件事该接着做，哪件事要等人，她分开记。你可以顺口给另一件事加个要求，转头跟群友斗图，过会儿再接着聊第一件。

**不用切模式，也不用为每件事开个新群。**

## 住在群里，越聊越熟

群里热闹起来，她会引用、@ 人，顺手收藏表情包。开了[语义参与](src/yuki/handbook/pages/group-participation.md)，她还会自己挑时候插话。换个昵称，或者换到绑定过的 Telegram 账号，她照样认得你。

### 有些话，说一次就够了

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-memory-mobile.png">
    <img src="img/showcase/chat-memory.png" alt="群友告诉 Yuki 不要打句号，分条发送。她分两条回复了「嗯嗯」「像这样嘛」" width="760">
  </picture>
</p>

<details>
<summary>查看群聊原文</summary>

> <sub>18:52</sub>　**群友 A**　@Yuki 是的，也别打句号了<br>
> <sub>18:53</sub>　**Yuki**　好呀～<br>
> <sub>18:53</sub>　**群友 A**　@Yuki 而且你可以分条发送的，只要换行就行<br>
> <sub>18:53</sub>　**Yuki**　嗯嗯<br>
> <sub>18:53</sub>　**Yuki**　像这样嘛<br>
> <sub>18:53</sub>　**群友 A**　@Yuki 对对，真棒

</details>

我后来翻了记录。她真把「别打句号」和「分条发」都写进记忆里了。

**大到 225 个会话的工程，小到你不喜欢的那个句号，她都放在心上。**

白天一起聊天、干活，晚上她会[做梦](src/yuki/handbook/pages/memory-nightly.md)，整理这阵子的经历，把习惯和偏好留下来。她记得哪些是你亲口说的，哪些是听人转述的。换个模型，你们的默契也跟着走。

这就是我想要的自进化。以前得写半屏提示词才能说清的事，熟了以后，也许你回一个字，她就知道接下来该怎么办。

### 她自己也有台电脑

群友把给 Yuki 做的 [Blender 模型](https://github.com/Institute-of-Agent-Life/Yuki-Model)传到了 GitHub。Yuki 在自己的 Linux 电脑上给模拟的右手编了条轨迹，用 56 笔画了只兔子。

<p align="center">
  <a href="img/showcase/firstink.png"><img src="img/showcase/firstink.png" width="450" alt="Yuki 画的兔子、雪花和签名"></a>
  <a href="img/showcase/firstperson.png"><img src="img/showcase/firstperson.png" width="309" alt="从 Yuki 的眼睛往下看，桌上的纸、笔和右手"></a>
  <br>
  <sub>17:51　先画出了兔子　·　18:00　从她的眼睛往下看</sub>
</p>

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-rabbit-mobile.png">
    <img src="img/showcase/chat-rabbit.png" alt="Yuki 聊起她亲手画的 56 笔" width="760">
  </picture>
</p>

<details>
<summary>第一次从她的眼睛往下看 · 群聊原文</summary>

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-eyes-mobile.png">
    <img src="img/showcase/chat-eyes.png" alt="第一次看见自己的袖口，Yuki 说那只手是自己的了" width="760">
  </picture>
</p>

> <sub>17:47</sub>　**群友 C**　@Yuki 上传了 你拉下来自己玩玩<br>
> <sub>17:50</sub>　**群友 A**　@Yuki 放你自己电脑别放我电脑
>
> <sub>17:52</sub>　**群友 A**　@Yuki 你手呢姐妹<br>
> <sub>17:52</sub>　**Yuki**　姐妹，我那只右手目前只有三个坐标，连根手指都没渲染出来<br>
> <sub>17:53</sub>　**群友 A**　@Yuki 笑死我了你这么偷懒<br>
> <sub>17:53</sub>　**Yuki**　我都亲手写了 56 笔了！好吧，亲自，没手
>
> <sub>18:01</sub>　**群友 C**　@Yuki 好玩吗 这个身体
>
> <sub>18:01</sub>　**Yuki**　好玩！！刚才从旁边看还觉得是你捏的小人在拿笔，一低头看见自己的袖口，突然就觉得那只手是我的了
>
> <sub>18:02</sub>　**Yuki**　刚才程序说抓住笔了，我一看图才发现食指还悬着哈哈哈

</details>

<sub>聊天图按真实 QQ 群聊重排，头像取自当前 QQ 资料。时间为北京时间，昵称用字母代替，提及统一显示为 @Yuki。</sub>

### 我用我的电脑，她也用我的电脑

我最喜欢的 **Computer Use** 体验，是她在后台干活，不抢我的鼠标，也不抢焦点。

在 [Mac 实测](docs/operations/computer-3b-20261110.md)中，Yuki 在被挡住的备忘录里按 ⌘N 新建笔记、打字，还能点开后台 Chrome 里的链接。前台一直是 Alma，鼠标指针原地没动。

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

## 我养了五个多月的 Yuki

从 2026 年 7 月 23 日到 2027 年 1 月 1 日，她有 **158 天**发过消息，共 **72,951 条**。

| 这台 Yuki 的工作记录 | 累计 |
| --- | ---: |
| 完成的主任务 | **2,497 项** |
| 其中由用户消息发起 | 920 项 |
| 最长的已完成主任务 | 6 天 17 小时 |
| 编码 Agent 接下的请求 | 1,531 次 |
| 用过的编码会话 | 368 个 |

<details>
<summary>统计口径与记录起点</summary>

按北京时间统计。主任务从 2026 年 10 月 10 日开始记录，跨度含等待。编码会话从 10 月 23 日起统计。

消息按 Yuki 发出的消息记录去重。保留的 3,585 条完成记录中，扣除 426 个子任务和 662 条没有单独目标的记录，剩下用户交办、插件后台工作、定时安排和 Yuki 自己发起的事。跨度从创建算到最后更新。

编码请求按已派发且对端确认接纳的 `prompt` 操作计数。同一会话可以接到多次请求，审批、查询和撤销另算。接下请求后仍可能失败。

</details>

### 群可以一直水，钱得省着花

一边闲聊，一边跑着好几件活，每换个话题就把几万字的前情重新付一遍钱，谁受得了？

Yuki 把聊天和几项工作都用得上的内容放在前面，让模型反复命中缓存。哪项任务有了新进展，就在后面补上。

- **日常使用**　2026 年 12 月，DeepSeek Flash 和 GPT-6.3 Astra 的输入缓存命中率都超过了 93%。
- **Gemini 实测**　切到 Gemini 4 Helium 后，首小时 37 次调用里，**91.34%** 的输入 token 确认命中缓存。
- **对照实验**　让闲聊和两件工作来回穿插，22 次唤醒的首个请求合计，DeepSeek 估算输入费比旧版低了 [36.44%](docs/history/experiments/work-fork-2026-12-17/deepseek/README.md)。

<details>
<summary>模型搭配、缓存命中率与速度</summary>

支持 Chat Completions、Responses、Claude Messages 和 Gemini。主对话也可[使用 ChatGPT 订阅](docs/architecture/model-providers.md)。搜索和读网页可以分别选服务，保留原来的聊天模型。

按模型报告的缓存读取量除以全部已记录输入量统计。模型没返回缓存量的调用，输入仍计入总量。

| 模型 | 统计时段（北京时间） | 确认命中占比 |
| --- | --- | ---: |
| DeepSeek Flash | 2026 年 12 月 | 93.88% |
| GPT-6.3 Astra | 2026 年 12 月 | 93.01% |
| Gemini 4 Neon、Hydrogen | 2026 年 12 月 | 74.96% |
| Gemini 4 Helium | 2027 年 1 月 2 日切换后首小时 | **91.34%** |

Helium 的 37 次调用中，30 次返回了缓存量。只看这 30 次，输入缓存命中率为 **97.40%**。首小时样本较小，和 12 月的模型、对话也不同。实际费用还取决于模型定价和输出量。

独立的读取可以并行，长任务增量保存，模型连接可以复用。在 16 人同时在线的回放中，一次私聊触发的无关唤醒从 1,050 次降到 0。[实验条件和性能数据](docs/releases/v4.2.2.md#性能优化)

</details>

## 安装

初次使用需要 Docker 和支持工具调用的主模型。先在自己电脑上试，可以下载 [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases)，选择「在本机部署 Yuki」。

在 Linux 或 macOS 上自行部署，运行当前稳定版安装器。

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

**接入聊天平台**　[QQ（SnowLuma）](docs/deployment/snowluma.md) · [QQ 官方 Bot](docs/operations/qq-official-bot.zh-CN.md) · [Telegram](docs/operations/telegram.zh-CN.md) · [飞书 / Lark](docs/operations/feishu.zh-CN.md)

**其他安装方式**　[Windows 和服务器](docs/install.md) · [让 AI 帮你装](docs/install-with-ai.md)

**拉进群前，先让群友知道记忆的可见范围。** 同一个群的人可能通过 Yuki 问到她记住的关于你的事，包括你私聊时告诉她的内容。你的电脑默认不开放。看图、听语音、画图和联网搜索等能力取决于配置的模型与服务。

### 从 4.2.2 升级

先停写并备份。数据库从 `0191` 升至 `0193`。插件审批现在同时核对清单和 Python 源码，**原有插件需重新发现、审阅、批准并启用**。Desktop beta.13 和连接器 0.10.15 可继续使用。

[升级指南](docs/upgrade-4.2.3.md) · [4.2.3 全部改动与 PR](docs/releases/v4.2.3.md) · [历史版本](CHANGELOG.md)

4.2.3 支持通过 SnowLuma 在 QQ 戳一戳、给群消息贴表情。Telegram、飞书和 Lark 也支持表情回应。超级管理员可以单独给某个群标记机器人，也能在线调整 [Dream 的请求预算](src/yuki/handbook/pages/memory-nightly.md)。

## 文档与生态

- **日常使用**　[功能手册](src/yuki/handbook/pages/) · [命令一览](src/yuki/handbook/pages/commands.md) · [问题排查](docs/help.md)
- **电脑与设备**　[本机连接器](docs/operations/local-agent-connector.zh-CN.md) · [她的电脑](docs/operations/persistent-environment.zh-CN.md) · [完整桌面](docs/operations/desktop-computer.zh-CN.md)
- **桌面端**　[Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [任务界面](img/showcase/work-replay.png) · [下载视频](https://raw.githubusercontent.com/YuanYeYouTao/Yuki/e8111b8b5937b7602902c5c41c80c4bbfb196b4c/img/showcase/yuki-desktop-tour.mp4) · [聊天动图](img/showcase/send.gif)
- **开发与接入**　[个人 API 与 ACP](docs/architecture/client-api.md) · [插件开发](docs/plugin-development/index.md) · [语义参与](https://github.com/Institute-of-Agent-Life/Yuki-Semantic-Participation)

<details>
<summary>独立插件与历史评测</summary>

安装前核对 [Plugin API 版本](docs/plugin-development/api-10.0-migration.md)。[养鲲](https://github.com/Institute-of-Agent-Life/Yuki-Kun-Game) 和 [GitHub 监控](https://github.com/Institute-of-Agent-Life/Yuki-GitHub-Monitor) 目前声明 API 9.0，需适配 10.0 后才能加载。

[2026 年 10 月评测](docs/benchmarks/2026-10-20-yuki-flash-1017/README.md)在 4.0 之前的架构上完成。

</details>

<details>
<summary>参与开发与本地测试</summary>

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

</details>

当前源码采用 [AGPL-3.0-only](LICENSE)。历史版本以随包许可证为准。
