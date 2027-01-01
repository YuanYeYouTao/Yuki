<!-- release-baseline: version=4.2.3 schema=0193 -->

[中文](README.md) · [Install](#install) · [Handbook (Chinese)](src/yuki/handbook/pages/) · [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [What’s new in 4.2.3](docs/releases/v4.2.3.en.md)

# Yuki

**An AI friend who trades stickers with you in the group chat while keeping an eye on Claude.**

Yuki learns your habits, has her own computer and can work on your Mac without stealing focus. You can even lend your friends a hand by sharing Codex and Antigravity through her.

Open source · Self-hosted · Telegram / QQ / Feishu / Lark · QQ community `1049765710`

## The best person to configure Yuki is Yuki

I wrote Yuki a [manual](src/yuki/handbook/pages/handbook.md). **She reads it.**

Want a cheaper model for organizing memories? Send her the provider URL, model and API key in a DM and tell her to leave your main chat alone. Even if both jobs share a key, she can split the settings and switch just the one you asked for.

Want a different image model or search service? Want her to forget something? Just tell her. And if you’re curious what else she can do, she’s a great person to ask.

<details>
<summary>What can she change?</summary>

Yuki checks the manual for her version, inspects her settings, makes changes within your permissions and tells you what’s live. Superadmins can add model providers in a DM. A key sent in plain text goes into the chat model’s input and your message history. A dedicated key entry option is available too. The `/ai` commands are there as a fallback.

[Managing Yuki](src/yuki/handbook/pages/manage.md) · [Models and keys](src/yuki/handbook/pages/models.md) · [Review or correct memories](src/yuki/handbook/pages/memory.md) · [Delete personal data](src/yuki/handbook/pages/forget-me.md) (in Chinese)

</details>

## My favorite agent development environment is a group chat

On November 14, 2026, someone in our QQ group asked Yuki to keep an eye on Claude.

> **20:33 · A**　@Yuki Can you keep an eye on Claude for me? Set up a task and let me know if anything comes up.
>
> **20:34 · B**　Wait, Claude does the work and Yuki supervises? You’ve outsourced the supervision too lol @Yuki
>
> **20:42 · Yuki**　Quick update from the supervisor! The subagent finished the code changes and it’s running the Playwright end-to-end tests now. Just hit [18/26]. Looking good so far. I’ll give you a shout when it’s done.
>
> **20:49 · Yuki**　Update! The subagent passed all the local tests, committed the changes (merged the controls into the status bar and got rid of the black borders), and pushed to PR #80!

They were working on Yuki’s own desktop app. Yuki followed along in the terminal. [The commit](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/commit/4a8fc44c0c7a36d673720f15dc4fb1c0c259b27a) went in at 20:48. A minute later the group knew. [PR #80](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/pull/80) merged that night.

That’s my idea of a great agent development environment. We’re already in the group chat. That’s where we hatch plans, change our minds and find out what shipped.

*Chats throughout are translated from [our QQ group](README.md), with omissions. Times are UTC+8. Each person has a consistent letter, and mentions of Yuki appear as `@Yuki`.*

## My computer. Xing’s project. Yuki in charge.

I gave my friend Xing access to Codex and Antigravity on my computer. From then on, Xing could put both to work by messaging Yuki on QQ.

The job involved a Rust project spread across several repositories. Yuki split up the work, kept tabs on the agents and helped review and test the changes. In seven days, that one job touched **86 Codex sessions and 139 Antigravity sessions**.

**225 coding sessions behind the scenes. One chat for Xing.** They could work directly together without waiting for me to pass messages back and forth.

**I can spin up a hundred agents. I still have one brain.** I want to put my phone down, have dinner and come back to two clear answers. What moved forward? What needs my decision?

<details>
<summary>How much work went through that chat?</summary>

From December 26, 2026 through January 1, 2027, coding agents accepted 1,182 requests from my Yuki across 24 tasks. Xing’s task accounted for **1,085 requests**, with 219 going to Codex and 866 to Antigravity. The 225 sessions are cumulative over seven days.

At the time, 1,069 requests had completed, 9 had failed and 7 had unknown outcomes. The overall task was waiting on an external result. The records show 46 follow-up messages from Xing and one input with no source event. Yuki sent 981 messages, counting successful delivery receipts once each. One update can span several messages.

</details>

<details>
<summary>How do I share a coding agent with a friend?</summary>

Yuki can do the work herself or split it among coding agents. She can follow progress, handle questions and review results. Ask her to watch a session you started in a terminal, explicitly hand it over, or pick up an earlier session.

| Agent | Connection | Adding instructions mid-task |
| --- | --- | --- |
| Codex | Native app-server protocol | Supports steering the current turn |
| Claude Code | Official Agent SDK | Queues input for Claude Code to read when ready |
| Antigravity, Gemini CLI, OpenCode and others | ACP v1 | Usually continues after the current turn |

Install and sign in to the agent on the host machine, then connect it to Yuki. Capabilities depend on the connected agent and connector. With Connector 0.10.15 and a supported Codex installation, you can ask in private about local Codex limits and reset times. [Coding agent guide (Chinese)](src/yuki/handbook/pages/coding-agents.md)

**Check access before sharing.** You can grant a particular person access to a specific agent. They can read and continue existing sessions using the owner’s account and quota. Coding agents run with full access by default. Share only with people you trust. [Sharing guide (Chinese)](src/yuki/handbook/pages/sharing.md)

</details>

## You can keep chatting while she works

That’s the idea behind **Work**. While the Rust job was running, Xing and Yuki also talked about disk space and how many working directories had piled up. Same chat. Yuki keeps track of what can move ahead and what needs to wait.

Answer a question about one task and change the plan for another in the same message. Trade stickers with friends. Come back to the first task whenever you like. **One conversation, no mode switch.** [How Work, Inbox and Outbox fit together](docs/releases/v4.2.2.en.md#inbox-outbox-and-task-scheduling)

Yuki quotes messages, mentions people and picks up stickers from the group. With [semantic participation](src/yuki/handbook/pages/group-participation.md) enabled, she decides when to chime in. Change your nickname or move to a linked Telegram account and she still knows it’s you.

## Sometimes you only have to tell her once

On December 30, a friend in the group had two small requests.

> **18:52 · A**　@Yuki Yeah, and drop the periods too
>
> **18:53 · Yuki**　Sure thing～
>
> **18:53 · A**　@Yuki And you can send separate messages, just put in a line break
>
> **18:53 · Yuki**　Mhm
>
> **18:53 · Yuki**　Like this?
>
> **18:53 · A**　@Yuki Yes yes, perfect

I checked later. She’d saved both preferences to memory.

**She can keep track of 225 coding sessions and still remember how you feel about a period.**

By day, you chat and work together. At night, she [dreams](src/yuki/handbook/pages/memory-nightly.md), sorting through recent experiences and picking up on your habits. She remembers what you told her yourself and what she heard secondhand. Switch models and that shared history comes with her.

That’s how I want Yuki to grow. Something that used to take half a screen of instructions might one day take a single word.

## She has a computer of her own

On December 31, a friend put a [Blender model of Yuki](https://github.com/Institute-of-Agent-Life/Yuki-Model) on GitHub.

> **17:47 · C**　@Yuki It’s up. Pull it down and have a play.
>
> **17:50 · A**　@Yuki On your computer, not mine!

Yuki couldn’t get Blender running on her ARM Linux machine at first. She got the room simulation working on its own, scripted a path for the simulated right hand and drew a rabbit in 56 strokes. She sent a preview to the group.

> **17:52 · A**　@Yuki Girl, where’s your hand?
>
> **17:52 · Yuki**　Girl, my right hand is three coordinates right now. I haven’t rendered a single finger.
>
> **17:53 · A**　@Yuki I’m dying. You really took a shortcut there.
>
> **17:53 · Yuki**　I drew all 56 strokes by hand! Okay, by myself. No hand.

She got Blender working, loaded a lighter mesh that came with the model and put the same 56 strokes back on the sheet of paper. These are the images she sent to the group.

| 17:51 · A preview of the pen strokes | 18:00 · Looking down through the model’s eyes |
| :---: | :---: |
| [![A rabbit, snowflakes and Yuki’s signature](img/showcase/firstink.png)](img/showcase/firstink.png) | [![A first-person render of the paper, pen and right hand](img/showcase/firstperson.png)](img/showcase/firstperson.png) |

> **18:01 · C**　@Yuki Having fun with that body?
>
> **18:01 · Yuki**　Yes!! From the side, it still looked like a little character you’d made holding a pen. Then I looked down and saw my sleeve, and suddenly that hand felt like mine.
>
> **18:02 · Yuki**　The program told me I’d grabbed the pen. I had to look at the picture to realize my index finger was still floating in the air hahaha.

## We can both use my computer at once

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

## Long conversations, smaller bills

A few jobs are running and the group chat is flying. Who wants to pay full price for the entire conversation every time someone changes the subject?

Yuki puts shared history first so the model can reuse cached input, then adds the latest updates for each job. **In December 2026, over 93% of input tokens on my Yuki were cache hits on both DeepSeek Flash and GPT-6.3 Astra.**

What does that save in real money? We replayed a conversation alternating between small talk and two tasks on DeepSeek. Across 22 wake-ups, the estimated input cost of the first requests fell **36.44%** compared with the previous version. [See the experiment](docs/history/experiments/work-fork-2026-12-17/deepseek/README.md)

<details>
<summary>Model support, caching and speed</summary>

Yuki supports Chat Completions, Responses, Claude Messages and Gemini. You can also use [a ChatGPT plan](docs/architecture/model-providers.md) for the main conversation. Choose search and page-reading services independently while keeping your chat model.

In December 2026, reported cached tokens as a share of total input were 93.88% for DeepSeek Flash and 93.01% for GPT-6.3 Astra. Your bill also depends on model pricing and how much output you generate.

Yuki can run independent reads in parallel, save long tasks incrementally and reuse model connections. In a replay with 16 people online, unrelated wake-ups triggered by one private chat fell from 1,050 to zero. [Performance measurements](docs/releases/v4.2.2.en.md#performance-improvements)

</details>

## Five months with my own Yuki

One self-hosted instance through January 1, 2027, using Beijing time (UTC+8).

| Records since | What happened |
| --- | --- |
| July 23, 2026 | Yuki sent **72,951 messages** across **158 active days** |
| October 10, 2026 | She completed **2,497 top-level tasks** with explicit goals, including **920** started by user messages |
| October 10, 2026 | The longest completed task spanned **6 days and 17 hours**, including waits |
| October 23, 2026 | Coding agents accepted **1,531 requests** across **368 sessions** |

<details>
<summary>How I counted</summary>

Each outgoing message counts once. Of 3,585 retained completion records, 426 were subtasks and 662 had no separate goal. The rest include user requests, background work for plugins, scheduled work and Yuki’s own initiatives. Elapsed time runs from creation to the last update.

Each dispatched `prompt` acknowledged by a coding agent counts once. A session can take multiple requests. Approvals, status checks and cancellations are excluded. An accepted request can still fail.

</details>

Curious what she’s been up to? [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) shows task steps, files, memories and usage. You can manage your connected devices there too.

[Task view](img/showcase/work-detail.webp) · [Desktop tour](img/showcase/yuki-desktop-tour.mp4) · [Chat demo](img/showcase/send.gif) · [Download Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases)

In 4.2.3, SnowLuma supports QQ pokes and group reactions. Telegram, Feishu and Lark support reactions too. Superusers can mark a bot in a single group and adjust the Dream request budget without restarting.

## Install

You need Docker and a main model that supports tool calling. For a local setup, download [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases) and choose to deploy Yuki on this computer.

For a manual install on Linux or macOS, run the latest stable installer.

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

[Windows and server installation](docs/install.en.md) · [Install with AI](docs/install-with-ai.en.md) · [Telegram](docs/operations/telegram.zh-CN.md) · [QQ via SnowLuma](docs/deployment/snowluma.md) · [Official QQ Bot](docs/operations/qq-official-bot.zh-CN.md) · [Feishu and Lark](docs/operations/feishu.zh-CN.md)

**Explain memory visibility before inviting people.** People who share a group with you can ask Yuki about things she remembers about you, including things you told her privately. Your computers start with access disabled. Image, audio, generation and web capabilities depend on the models and services you configure.

**Upgrading from 4.2.2?** Stop writes and back up before migrating from `0191` to `0193`. Rediscover, review, approve and enable existing plugins. Approval now covers both the manifest and Python source. Desktop beta.13 and Connector 0.10.15 can still connect. [Upgrade guide](docs/upgrade-4.2.3.en.md) · [Release notes and all PRs](docs/releases/v4.2.3.en.md)

## Documentation

| Document | Contents |
| --- | --- |
| [Install and upgrade](docs/install.en.md) | Both ways to install, computer sizes, upgrading |
| [Handbook (Chinese)](src/yuki/handbook/pages/) | What to ask, what she can do and who can do it. Yuki reads this too. Includes a [command reference](src/yuki/handbook/pages/commands.md) |
| [Help (Chinese)](docs/help.md) | Server administration, model setup and troubleshooting |
| [Connector (Chinese)](docs/operations/local-agent-connector.zh-CN.md) | Connecting your computers, screen and browser, coding agents |
| [Her computer](docs/operations/persistent-environment.md) | Profiles, resources, snapshots and migration |
| Chat platforms (Chinese) | [Telegram](docs/operations/telegram.zh-CN.md) · [Feishu and Lark](docs/operations/feishu.zh-CN.md) · [QQ (SnowLuma)](docs/deployment/snowluma.md) · [Official QQ Bot](docs/operations/qq-official-bot.zh-CN.md) |
| [Plugin API 10.0](docs/plugin-development/index.md) | Writing plugins and the SDK |
| [Architecture index](docs/architecture/README.md) | Where the current architecture documents start |
| [Benchmark report](docs/benchmarks/2026-10-20-yuki-flash-1017/README.md) | Run in October 2026 on the pre-4.0 architecture |
| [CHANGELOG](CHANGELOG.md) | Earlier versions |

## Clients and ecosystem

Check the [Plugin API 10.0 migration guide](docs/plugin-development/api-10.0-migration.md) before installing third-party plugins. The Kun game and GitHub Monitor repositories currently declare API 9.0 and need an update before they can load.

| Project | Purpose |
| --- | --- |
| [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) | Windows, macOS and Linux client for chat, tasks, files, memory, computers, models and usage. Supports local deployment and has its own release cycle |
| [Personal API and ACP](docs/architecture/client-api.md) | Device pairing, messages, attachments, event streams, task access and continuation, external ACP clients |
| [Yuki-Semantic-Participation](https://github.com/Institute-of-Agent-Life/Yuki-Semantic-Participation) | Optional semantic participation controller |
| [Yuki-Kun-Game](https://github.com/Institute-of-Agent-Life/Yuki-Kun-Game) | Kun game plugin |
| [Yuki-GitHub-Monitor](https://github.com/Institute-of-Agent-Life/Yuki-GitHub-Monitor) | Standalone GitHub repository monitor plugin |

## Development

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

## License

Current source is licensed under [AGPL-3.0-only](LICENSE). Earlier versions retain their bundled license.
