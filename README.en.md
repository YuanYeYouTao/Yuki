<!-- release-baseline: version=4.2.2 schema=0191 -->

[中文](README.md) · English

<div align="center">

<p><img src="img/Yuki_2.png" alt="Yuki" width="280"></p>

<h1>Yuki</h1>

<p><b>A superagent that gets work done, and a real colleague and friend</b></p>

<p>
  <a href="https://github.com/YuanYeYouTao/Yuki/releases/latest"><img src="https://img.shields.io/github/v/release/YuanYeYouTao/Yuki?label=Stable&amp;color=blue" alt="Latest stable Yuki release"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12">
  <a href="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml"><img src="https://github.com/YuanYeYouTao/Yuki/actions/workflows/quality.yml/badge.svg?branch=main" alt="Quality"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0--only-blue" alt="AGPL-3.0-only License"></a>
</p>

[Install](#install) · [Desktop client](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) · [Help (Chinese)](docs/help.md) · [What's new in 4.2.2](docs/releases/v4.2.2.en.md)

<p>QQ group <code>1049765710</code></p>

</div>

Yuki is an open-source superagent you host yourself, and she is very good at getting work done. She can call Codex, Claude Code and Antigravity the way she calls her own subagents, and keep the cache hit rate high while she does it. She speaks ACP v1 too, so many agents, many devices and many people can use her at the same time.

But don't treat her as just another multi-agent platform. Treat her as a real colleague and a friend. She knows every person in the group and has memories of each of them. When the work is done, she will chat and joke with you.

She doesn't only live in a chat app, either. She lives in a container and has a computer of her own that she keeps using. If something restarts unexpectedly, her tasks don't disappear; she picks up from the last checkpoint and carries on. She can look after your devices as well.

<p align="center"><img src="img/showcase/send.gif" alt="Sending Yuki a message in Yuki Desktop, and her reply" width="735"></p>

## What’s new in 4.2.2

**Inbox and Outbox.** A single message can answer one task and correct another. Each part of a reply has its own delivery receipt. After an interruption, Yuki can resume unsent parts while keeping uncertain outcomes for verification. [See how task routing and delivery work](docs/releases/v4.2.2.en.md#inbox-outbox-and-task-scheduling).

**Performance.** Independent reads can run concurrently. Yuki saves changes incrementally and reuses model connections. In a 16-person test, a private task triggered zero unrelated wake-ups, down from 1,050. [Measurements and limitations](docs/releases/v4.2.2.en.md#performance-improvements).

- **Search and read pages separately.** Ask Yuki to use DeepSeek for search and read linked pages directly, keeping your chat model.
- **Check Codex usage on your computer.** With Connector 0.10.15, ask in private when your local Codex allowance resets. Yuki’s own ChatGPT plan has a separate usage page.

**Upgrading from 4.2.1?** Save running work and back up before migrating the database from `0187` to `0191`. Older Desktop clients can still connect.

[All PRs and new features](docs/releases/v4.2.2.en.md) · [Upgrade from 4.2.1](docs/upgrade-4.2.2.en.md) · [Desktop downloads](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/releases)

## Work

### She can call all the big coding agents

Give Yuki a job and she decides whether to do it herself or hand it to Codex, Claude Code or Antigravity. After that she follows the progress, answers their questions, and stops them if they head the wrong way. When they finish, she reads the result before she tells you. Next time she can continue in the same session. Any other agent that speaks ACP v1 works too.

| Agent | How it connects | Adding something halfway |
| --- | --- | --- |
| Codex | Native app-server protocol | Goes straight into the running turn |
| Claude Code | Official Agent SDK | Queued; Claude Code decides when to read it |
| Antigravity and other ACP agents | ACP v1 | Usually waits for the turn to end, then continues |

Several agents on several computers can work at once. She can keep an eye on a session you started in your own terminal, or take it over. You can also let someone you trust use one of your agents through Yuki, in a group or a private chat. That agent works on your computer with full access by default, so don't hand it out lightly.

### Restarts don't lose her tasks

After an unexpected restart she carries on from the last checkpoint, and the agents she sent out keep running in the meantime. A task can wait for days: for a command to finish, for someone to reply, or for a certain time.

Sometimes it is impossible to tell whether something was finished, for example when the connection dropped while a message was going out. She marks it as uncertain and does not blindly do it again. If the restart hit while she was waiting for the model, just tell her to continue.

### She has a computer of her own

It has a terminal, Python, Node.js, Git and a browser. You can give her a full desktop too, watch what she is doing at any time, and take over. The software she installed and the files she wrote stay there through restarts and upgrades. You can also take a snapshot of the whole computer and restore it, browser logins included.

### She looks after your devices

Terminal, computer use and browser use are all supported. She can use a computer only after you switch it on there yourself:

| | macOS 14+ | Windows | Linux |
| --- | :---: | :---: | :---: |
| Run commands, read and write files | ✓ | ✓ | ✓ |
| Use a dedicated Chrome | ✓ | ✓ | ✓ |
| See the screen and operate windows | ✓ | ✓ | |

She can work in a background window without taking your mouse. The dedicated Chrome is separate from the one you use and does not have your logins.

### The cache hit rate is very high

On my own Yuki in December 2026, it was 96.7% with DeepSeek and 92.3% with GPT-6.3 Astra. That counts every chat and every task together, including the first message after a long silence, when the cache has already expired. The longer a task runs, the more it pays off, because nearly everything before is billed at the cached price.

Gemini is lower, about 75%. Their cache is best effort and hits are not guaranteed. Once Google improves it, the number will look a lot better.

Models can use Chat Completions, Responses, Claude Messages or Gemini. The main chat can also run on [a ChatGPT plan, without an API key](docs/architecture/model-providers.md).

## Company

- **She knows everyone in the group.** A new nickname or group card does not fool her. Link your QQ, Telegram and desktop app, and she knows they are all you.
- **She remembers what you did together.** She writes it down in her own words, and over time she gets likes and principles of her own.
- **She knows who said what.** If someone tells her something about you, she keeps it as hearsay, not as something you said.
- **She texts like a person.** One short message after another, with quotes and mentions. She saves stickers from the chat and picks one to fit her mood.
- **She can also say nothing.** Not every line needs an answer. If you cut in while she is busy, she reads it first and then decides whether the rest still needs saying.
- **Her personality is up to you.** It is one file. Change her name, her character or the model, and she keeps her memories.

You decide what she remembers. `/ai memory` shows, corrects and withdraws entries, and `/ai forgetme` makes her forget you.

## She has been running for five months

Real numbers from my own Yuki, 23 July to 23 December 2026:

| | |
| --- | ---: |
| Days on which she spoke | 150 |
| Messages she sent | over 68,000 |
| Tasks completed (since 9 October) | 2,686 |
| Longest span of one task | over 6 days |
| Calls to coding agents | 613 |

## Install

| I want to… | How |
| --- | --- |
| Use her on my own computer, the easy way | Install Docker, open [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop), choose to deploy Yuki on this computer, and follow the steps |
| Keep her online around the clock on a server | Run the latest stable installer below, then connect Yuki Desktop with the pairing code it prints |

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

Windows servers, unattended installs, the size of her computer and chat platforms are covered in [Install and upgrade](docs/install.en.md). Not at home on the command line? [Let an AI assistant install her](docs/install-with-ai.en.md).

### Before you start

- **People in a group can ask about each other.** Anyone who shares a group with you can learn through Yuki what she remembers about you, including things you told her in private. Let people know before you invite them.
- **The primary model needs tool calling.** Setup tests a text request. Image and video input, transcription and vector search depend on the configured services. Drawing and search require suitable APIs. See [Install and upgrade](docs/install.en.md).
- **Your computers are closed by default.** You switch on full access yourself, on that computer.

## Documentation

| Document | Contents |
| --- | --- |
| [Install and upgrade](docs/install.en.md) | Both ways to install, computer sizes, upgrading |
| [Handbook (Chinese)](src/yuki/handbook/pages/) | Everything she can do, how to ask and who may, starting with the [commands](src/yuki/handbook/pages/commands.md). Yuki reads the same pages about herself |
| [Help (Chinese)](docs/help.md) | Daily care on the server, model setup and troubleshooting |
| [Connector (Chinese)](docs/operations/local-agent-connector.zh-CN.md) | Connecting your computers, screen and browser, coding agents |
| [Her computer](docs/operations/persistent-environment.md) | Sizes, resources, snapshots and migration |
| Chat platforms (Chinese) | [Telegram](docs/operations/telegram.zh-CN.md) · [Feishu and Lark](docs/operations/feishu.zh-CN.md) · [QQ (SnowLuma)](docs/deployment/snowluma.md) · [Official QQ Bot](docs/operations/qq-official-bot.zh-CN.md) |
| [Plugin API 10.0](docs/plugin-development/index.md) | Writing plugins and the SDK |
| [Architecture index](docs/architecture/README.md) | Where the current architecture documents start |
| [Benchmark report](docs/benchmarks/2026-10-20-yuki-flash-1017/README.md) | Run in October 2026 on the architecture before 4.0; to be repeated on the current one |
| [CHANGELOG](CHANGELOG.md) | Earlier versions |

## Clients and ecosystem

| Project | Purpose |
| --- | --- |
| [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) | Desktop client for Windows, macOS and Linux: chat, tasks, files, memory, computers, models and usage; it can also deploy Yuki locally. Released separately |
| [Personal API and ACP](docs/architecture/client-api.md) | Device pairing, messages, attachments, event streams, task access and continuation, external ACP clients |
| [Yuki-Semantic-Participation](https://github.com/Institute-of-Agent-Life/Yuki-Semantic-Participation) | Optional semantic participation controller |
| [Yuki-Kun-Game](https://github.com/Institute-of-Agent-Life/Yuki-Kun-Game) | Standalone Kun game plugin |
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
