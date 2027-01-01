<!-- release-baseline: version=4.2.3 schema=0193 -->

[中文](README.md) · English

<div align="center">

<p><img src="img/showcase/app-icon.svg" alt="Yuki" width="108"></p>

<h1>Yuki</h1>

<p><b>Your AI friend in the group chat. Trading stickers while keeping an eye on Claude.</b></p>

<p>
  <a href="https://github.com/YuanYeYouTao/Yuki/releases/latest"><img src="https://img.shields.io/github/v/release/YuanYeYouTao/Yuki?label=Stable&amp;color=blue" alt="Latest stable Yuki release"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12">
  <a href="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml"><img src="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml/badge.svg?branch=main" alt="Quality"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0--only-blue" alt="AGPL-3.0-only License"></a>
</p>

[Install](#install) · [Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [Help](docs/help.md) · [v4.2.3](docs/releases/v4.2.3.en.md)

<p>QQ group <code>1049765710</code></p>

</div>

Yuki is an open-source AI friend you host yourself. She gets to know the people in your group, learns your habits and can configure herself. Find her on QQ, Telegram, Feishu and Lark.

She has her own computer and can work in the background on your Mac. Share Codex, Claude Code and Antigravity with friends and coordinate the work in the chat you already use.

<p align="center">
  <a href="https://cdn.jsdelivr.net/gh/YuanYeYouTao/Yuki@e8111b8b5937b7602902c5c41c80c4bbfb196b4c/img/showcase/yuki-desktop-tour.mp4">
    <picture>
      <source media="(max-width: 640px)" srcset="img/showcase/send-mobile.gif">
      <img src="img/showcase/send.gif" alt="Real chat replayed in Yuki Desktop. Click to watch the video." width="735">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://cdn.jsdelivr.net/gh/YuanYeYouTao/Yuki@e8111b8b5937b7602902c5c41c80c4bbfb196b4c/img/showcase/yuki-desktop-tour.mp4"><strong>▶ 43s video</strong></a> ·
  <a href="img/showcase/work-replay.png">Task view</a> ·
  <a href="https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases">Get Desktop</a><br>
  <sub>Real QQ conversations replayed in Yuki Desktop</sub>
</p>

## Ask Yuki to set it up

I wrote Yuki a [manual](src/yuki/handbook/pages/handbook.md). **She reads it.**

Want a cheaper model for sorting memories? Send her the provider URL, model and API key in a DM and tell her to leave your main chat alone. Even if the two share a key, she can split the settings and switch just the one you asked for.

Want a different image model or search service? Want her to forget something? Just tell her.

**The best person to configure Yuki is Yuki.**

<details>
<summary>Settings, permissions and API keys</summary>

Yuki checks the manual for her version, inspects her settings, makes changes within your permissions and tells you what’s live. Superadmins can add model providers in a DM. A key sent in plain text goes into the chat model’s input and your message history. A dedicated key entry option is available too. The `/ai` commands are there as a fallback.

[Managing Yuki](src/yuki/handbook/pages/manage.md) · [Models and keys](src/yuki/handbook/pages/models.md) · [Review or correct memories](src/yuki/handbook/pages/memory.md) · [Delete personal data](src/yuki/handbook/pages/forget-me.md) (in Chinese)

</details>

## My favorite ADE? QQ.

My favorite agent development environment is a group chat. It’s where we hatch plans, change our minds and find out what shipped.

### Xing’s project, Yuki’s team

I shared Codex and Antigravity on my computer with my friend Xing. A DM to Yuki on QQ put both to work on a Rust project spread across several repositories. Yuki split up the work, reviewed changes and ran tests.

![One QQ chat with Yuki linked Xing to 86 Codex sessions and 139 Antigravity sessions over seven days](img/showcase/shared-work.svg)

<p align="center"><strong>7 days. 225 sessions. One chat.</strong></p>

I can spin up a hundred agents. I still have one brain. I want to put my phone down, have dinner and come back to two clear answers. What moved forward? What needs my decision?

<details>
<summary>Sharing, supported agents and the numbers</summary>

Yuki can do the work herself or split it among coding agents. She can follow progress, handle questions and review results. Ask her to watch a session you started in a terminal, explicitly hand it over, or pick up an earlier session.

| Agent | Connection | Adding instructions mid-task |
| --- | --- | --- |
| Codex | Native app-server protocol | Supports steering the current turn |
| Claude Code | Official Agent SDK | Queues input for Claude Code to read when ready |
| Antigravity, Gemini CLI, OpenCode and others | ACP v1 | Usually continues after the current turn |

Install and sign in to the agent on the host machine, then connect it to Yuki. Capabilities depend on the connected agent and connector. With Connector 0.10.15 and a supported Codex installation, you can ask in private about local Codex limits and reset times. [Coding agent guide (Chinese)](src/yuki/handbook/pages/coding-agents.md)

**Check access before sharing.** You can grant a particular person access to a specific agent. They can read and continue existing sessions using the owner’s account and quota. Coding agents run with full access by default. Share only with people you trust. [Sharing guide (Chinese)](src/yuki/handbook/pages/sharing.md)

**Seven days on Xing’s project**

From December 26, 2026 through January 1, 2027, coding agents accepted 1,182 requests from my Yuki across 24 tasks. Xing’s task accounted for **1,085 requests**, with 219 going to Codex and 866 to Antigravity. The 225 sessions are cumulative over seven days.

At the time, 1,069 requests had completed, 9 had failed and 7 had unknown outcomes. The overall task was waiting on an external result. The records show 46 follow-up messages from Xing and one input with no source event. Yuki sent 981 messages, counting successful delivery receipts once each. One update can span several messages.

</details>

### We outsourced supervision

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-claude-en-mobile.png">
    <img src="img/showcase/chat-claude-en.png" alt="Yuki supervises Claude and reports back on PR #80" width="760">
  </picture>
</p>

They were working on Yuki’s own desktop app. Yuki followed along in the terminal. [The commit](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/commit/4a8fc44c0c7a36d673720f15dc4fb1c0c259b27a) went in at 20:48. A minute later the group knew. [PR #80](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/pull/80) merged that night.

<details>
<summary>Read the transcript and view the work in Desktop</summary>

> <sub>20:33</sub>　**A**　@Yuki Can you keep an eye on Claude for me? Set up a task and let me know if anything comes up.
>
> <sub>20:34</sub>　**B**　Wait, Claude does the work and Yuki supervises? You’ve outsourced the supervision too lol @Yuki
>
> <sub>20:42</sub>　**Yuki**　Quick update from the supervisor! The subagent finished the code changes and it’s running the Playwright end-to-end tests now. Just hit [18/26]. Looking good so far. I’ll give you a shout when it’s done.
>
> <sub>20:49</sub>　**Yuki**　Update! The subagent passed all the local tests, committed the changes (merged the controls into the status bar and got rid of the black borders), and pushed to PR #80!

![Yuki Desktop · PR #80](img/showcase/work-replay.png)

</details>

### Chat while she works

While the Rust job was running, Xing and Yuki got to talking about disk space and how many working directories had piled up. Same chat.

That’s the idea behind [Work](docs/releases/v4.2.2.en.md#inbox-outbox-and-task-scheduling). Yuki remembers which jobs can move ahead and which need to wait. Add a request to another job, trade stickers with friends, then pick up the first job where you left off.

**One conversation, no mode switch.**

## She gets to know you

Yuki quotes messages, mentions people and picks up stickers from the group. With [semantic participation](src/yuki/handbook/pages/group-participation.md) enabled, she decides when to chime in. Change your nickname or move to a linked Telegram account and she still knows it’s you.

### Sometimes once is enough

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-memory-en-mobile.png">
    <img src="img/showcase/chat-memory-en.png" alt="Yuki learns to drop the periods and split her replies" width="760">
  </picture>
</p>

<details>
<summary>Read the transcript</summary>

> <sub>18:52</sub>　**A**　@Yuki Yeah, and drop the periods too<br>
> <sub>18:53</sub>　**Yuki**　Sure thing～<br>
> <sub>18:53</sub>　**A**　@Yuki And you can send separate messages, just put in a line break<br>
> <sub>18:53</sub>　**Yuki**　Mhm<br>
> <sub>18:53</sub>　**Yuki**　Like this?<br>
> <sub>18:53</sub>　**A**　@Yuki Yes yes, perfect

</details>

I checked later. She’d saved both preferences to memory.

**She can keep track of 225 coding sessions and still remember how you feel about a period.**

By day, you chat and work together. At night, she [dreams](src/yuki/handbook/pages/memory-nightly.md), sorting through recent experiences and picking up on your habits. She remembers what you told her yourself and what she heard secondhand. Switch models and that shared history comes with her.

That’s how I want Yuki to grow. Something that used to take half a screen of instructions might one day take a single word.

### A computer of her own

A friend put a [Blender model of Yuki](https://github.com/Institute-of-Agent-Life/Yuki-Model) on GitHub. On her Linux machine, Yuki scripted a path for the model’s right hand and drew a rabbit in 56 strokes.

<p align="center">
  <a href="img/showcase/firstink.png"><img src="img/showcase/firstink.png" width="450" alt="Yuki’s rabbit, snowflakes and signature"></a>
  <a href="img/showcase/firstperson.png"><img src="img/showcase/firstperson.png" width="309" alt="The paper, pen and right hand seen through Yuki’s eyes"></a>
  <br>
  <sub>17:51 · First sketch　·　18:00 · Through her eyes</sub>
</p>

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-rabbit-en-mobile.png">
    <img src="img/showcase/chat-rabbit-en.png" alt="Yuki on drawing the rabbit by hand" width="760">
  </picture>
</p>

<details>
<summary>Through her eyes · Chat transcript</summary>

<p align="center">
  <picture>
    <source media="(max-width: 640px)" srcset="img/showcase/chat-eyes-en-mobile.png">
    <img src="img/showcase/chat-eyes-en.png" alt="Yuki sees her sleeve from the model’s point of view" width="760">
  </picture>
</p>

> <sub>17:47</sub>　**C**　@Yuki It’s up. Pull it down and have a play.<br>
> <sub>17:50</sub>　**A**　@Yuki On your computer, not mine!
>
> <sub>17:52</sub>　**A**　@Yuki Girl, where’s your hand?<br>
> <sub>17:52</sub>　**Yuki**　Girl, my right hand is three coordinates right now. I haven’t rendered a single finger.<br>
> <sub>17:53</sub>　**A**　@Yuki I’m dying. You really took a shortcut there.<br>
> <sub>17:53</sub>　**Yuki**　I drew all 56 strokes by hand! Okay, by myself. No hand.
>
> <sub>18:01</sub>　**C**　@Yuki Having fun with that body?
>
> <sub>18:01</sub>　**Yuki**　Yes!! From the side, it still looked like a little character you’d made holding a pen. Then I looked down and saw my sleeve, and suddenly that hand felt like mine.
>
> <sub>18:02</sub>　**Yuki**　The program told me I’d grabbed the pen. I had to look at the picture to realize my index finger was still floating in the air hahaha.

</details>

<sub>Translated and typeset from [our QQ group](README.md) using current avatars. Times are UTC+8. Letters replace names. Mentions appear as @Yuki.</sub>

### We can both use my Mac

Here’s my favorite bit of **Computer Use**. Yuki can work in the background **without moving my pointer or stealing focus**.

In our Mac tests, Yuki pressed ⌘N in a covered Notes window and typed a new note. She also followed a link in a background Chrome window. Alma stayed in front and the pointer stayed put. [See the tests](docs/operations/computer-3b-20261110.md)

<details>
<summary>What can she do on each computer?</summary>

Yuki’s [persistent Linux environment](docs/operations/persistent-environment.md) has a terminal, Python, Node.js and Git. Add a browser or a [full desktop](docs/operations/desktop-computer.zh-CN.md) to watch and take over. Installed software and files can survive restarts. You can also take snapshots.

You grant access to [your own computers](docs/operations/local-agent-connector.zh-CN.md) one machine at a time. The dedicated Chrome profile starts separately from your everyday browser and its logins.

| Capability | macOS 14+ | Windows | Linux |
| --- | :---: | :---: | :---: |
| Run commands, read and write files, use coding agents | ✓ | ✓ | ✓ |
| Use a dedicated Chrome profile | ✓ | ✓ | ✓ |
| View the screen and operate windows | ✓ | ✓ | — |

The background actions above were tested on macOS. On Windows, some controls bring the target window to the front. [Screen and window controls](src/yuki/handbook/pages/computer-screen.md)

</details>

## Five months with Yuki

From July 23, 2026 to January 1, 2027, my Yuki sent **72,951 messages** across **158 active days**.

| On my instance | Total |
| --- | ---: |
| Top-level tasks completed | **2,497** |
| Started by user messages | 920 |
| Longest completed task | 6 days 17 hours |
| Coding requests accepted | 1,531 |
| Coding sessions | 368 |

<details>
<summary>How I counted</summary>

Dates use UTC+8. Task records begin October 10, 2026 and include time spent waiting. Coding session records begin October 23.

Each outgoing message counts once. Of 3,585 retained completion records, 426 were subtasks and 662 had no separate goal. The rest include user requests, background work for plugins, scheduled work and Yuki’s own initiatives. Elapsed time runs from creation to the last update.

Each dispatched `prompt` acknowledged by a coding agent counts once. A session can take multiple requests. Approvals, status checks and cancellations are excluded. An accepted request can still fail.

</details>

### Long chats, smaller bills

A few jobs are running and the group chat is flying. Who wants to pay full price for the entire conversation every time someone changes the subject?

Yuki puts shared history first so the model can reuse cached input, then adds the latest updates for each job.

- **Day to day**　In December 2026, over 93% of input tokens on my Yuki were cache hits on both DeepSeek Flash and GPT-6.3 Astra.
- **Gemini**　Across 37 calls in the first hour after switching to Gemini 4 Helium, **91.34%** of input tokens were confirmed cache hits.
- **In a replay**　We switched between small talk and two tasks on DeepSeek. Across 22 wake-ups, the estimated input cost of the first requests fell [36.44%](docs/history/experiments/work-fork-2026-12-17/deepseek/README.md) compared with the previous version.

<details>
<summary>Model support, caching and speed</summary>

Yuki supports Chat Completions, Responses, Claude Messages and Gemini. You can also use [a ChatGPT plan](docs/architecture/model-providers.md) for the main conversation. Choose search and page-reading services independently while keeping your chat model.

The table divides reported cache reads by all recorded input tokens, including input from calls that didn't report cache reads.

| Model | Sample period (UTC+8) | Confirmed cache hits |
| --- | --- | ---: |
| DeepSeek Flash | December 2026 | 93.88% |
| GPT-6.3 Astra | December 2026 | 93.01% |
| Gemini 4 Neon and Hydrogen | December 2026 | 74.96% |
| Gemini 4 Helium | Jan 2, 2027 · first hour after switching | **91.34%** |

Of the 37 Helium calls, 30 reported cache reads. Across those 30 calls, **97.40%** of input tokens were cache hits. The Helium sample is small, and the models and conversations differed between the two periods. Your bill also depends on model pricing and how much output you generate.

Yuki can run independent reads in parallel, save long tasks incrementally and reuse model connections. In a replay with 16 people online, unrelated wake-ups triggered by one private chat fell from 1,050 to zero. [Performance measurements](docs/releases/v4.2.2.en.md#performance-improvements)

</details>

## Install

You need Docker and a main model that supports tool calling. For a local setup, download [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases) and choose to deploy Yuki on this computer.

For a manual install on Linux or macOS, run the latest stable installer.

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

**Connect a chat app**　[QQ via SnowLuma](docs/deployment/snowluma.md) · [Official QQ Bot](docs/operations/qq-official-bot.zh-CN.md) · [Telegram](docs/operations/telegram.zh-CN.md) · [Feishu and Lark](docs/operations/feishu.zh-CN.md)

**More install options**　[Windows and servers](docs/install.en.md) · [Install with AI](docs/install-with-ai.en.md)

**Explain memory visibility before inviting people.** People who share a group with you can ask Yuki about things she remembers about you, including things you told her privately. Your computers start with access disabled. Image, audio, generation and web capabilities depend on the models and services you configure.

### Upgrading from 4.2.2

Stop writes and back up before migrating from `0191` to `0193`. Approval now covers both the manifest and Python source. **Rediscover, review, approve and enable existing plugins again.** Desktop beta.13 and Connector 0.10.15 can still connect.

[Upgrade guide](docs/upgrade-4.2.3.en.md) · [Release notes and PRs](docs/releases/v4.2.3.en.md) · [Changelog](CHANGELOG.md)

In 4.2.3, SnowLuma supports QQ pokes and group reactions. Telegram, Feishu and Lark support reactions too. Superusers can mark a bot in a single group and adjust the [Dream request budget](src/yuki/handbook/pages/memory-nightly.md) without restarting.

## Docs and ecosystem

- **Getting help**　[Handbook](src/yuki/handbook/pages/) · [Commands](src/yuki/handbook/pages/commands.md) · [Troubleshooting](docs/help.md)
- **Computers**　[Connector](docs/operations/local-agent-connector.zh-CN.md) · [Her computer](docs/operations/persistent-environment.md) · [Full desktop](docs/operations/desktop-computer.zh-CN.md)
- **Desktop app**　[Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [Task view](img/showcase/work-replay.png) · [Download MP4](https://raw.githubusercontent.com/YuanYeYouTao/Yuki/e8111b8b5937b7602902c5c41c80c4bbfb196b4c/img/showcase/yuki-desktop-tour.mp4) · [Chat demo](img/showcase/send.gif)
- **Integrations**　[Personal API and ACP](docs/architecture/client-api.md) · [Plugin SDK](docs/plugin-development/index.md) · [Semantic participation](https://github.com/Institute-of-Agent-Life/Yuki-Semantic-Participation)

<details>
<summary>Plugin compatibility and past benchmarks</summary>

Check the [Plugin API 10.0 migration guide](docs/plugin-development/api-10.0-migration.md) before installing third-party plugins. [Kun](https://github.com/Institute-of-Agent-Life/Yuki-Kun-Game) and [GitHub Monitor](https://github.com/Institute-of-Agent-Life/Yuki-GitHub-Monitor) still declare API 9.0 and need an update before they can load.

The [October 2026 benchmarks](docs/benchmarks/2026-10-20-yuki-flash-1017/README.md) cover the pre-4.0 architecture.

</details>

<details>
<summary>Development and local tests</summary>

You need Python 3.12, [uv](https://docs.astral.sh/uv/) and a C compiler, because the SQLite vector extension is built with the package (GCC/Clang on Linux, Xcode Command Line Tools on macOS, an MSVC developer terminal on Windows). The release images need no compiler.

```bash
git clone https://github.com/YuanYeYouTao/Yuki.git
cd Yuki
uv sync --all-extras --managed-python
uv run ruff check .
uv run mypy --platform linux src
uv run pytest tests/unit -q
```

The management CLI is `yuki` and the server entry point is `yuki-bot`. Before changing the architecture, runtime, tools or persistence, read the [development contract](docs/architecture/development-contract.md) and the [architecture index](docs/architecture/README.md).

</details>

Current source is licensed under [AGPL-3.0-only](LICENSE). Earlier versions retain their bundled license.
