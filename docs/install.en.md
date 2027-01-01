# Install and upgrade

[中文](install.md) · [Back to the README](../README.en.md)

## Ways to install

Pick one:

| I want to… | How |
| --- | --- |
| Use it on my own computer — the simplest way | Install Docker, then “Deploy Yuki on This Computer” in [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) |
| Run it on a server around the clock, with QQ, Feishu or Telegram | Run the installer on the server, then connect Yuki Desktop with the binding code it prints |

Not comfortable with the command line? [Let an AI assistant install it](#let-an-ai-assistant-install-it).

### On your own computer

1. Install Docker: on macOS [Docker Desktop](https://docs.docker.com/desktop/), [OrbStack](https://orbstack.dev/) or [Colima](https://github.com/abiosoft/colima); on Windows Docker Desktop (WSL 2); on Linux Docker Engine.
2. Download and open [Yuki Desktop](https://github.com/Institute-of-Agent-Life/Yuki-Desktop) and choose “Deploy Yuki on This Computer”.
3. Choose a data directory, enter Yuki's name, your name and a model service (or pick one from the presets), choose the size of Yuki's computer, and start.

When it finishes, Yuki Desktop connects by itself and you can start talking.

### On a server

The server needs Docker with the Compose plugin only (Linux containers, amd64 or arm64).

```sh
curl -fsSLO https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.sh
sh install.sh
```

On Windows, in PowerShell:

```powershell
Invoke-WebRequest https://github.com/YuanYeYouTao/Yuki/releases/latest/download/install.ps1 -OutFile install.ps1
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

The installer asks for Yuki's name, your name, the model connection (and which chat platforms to use; QQ is not installed by default) and the size of Yuki's computer. It starts everything, waits until the environment is ready, and ends with:

```text
Connect Yuki Desktop (https://github.com/Institute-of-Agent-Life/Yuki-Desktop):
  Pairing code: XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
  No public address (CLIENT_PUBLIC_URL) is set, ...
  One-time, valid for 24 hours; a new one: sh deploy/pair.sh
```

When the server's `.env` sets `CLIENT_PUBLIC_URL` to an address other computers can reach, this shows a full `yuki://pair?server=…&code=…` link: open or paste it on the computer with Yuki Desktop. Without a public address only the pairing code is shown: in Yuki Desktop, reach this server with "部署到我的服务器 / 通过 SSH 连接" (Deploy to my server / Connect over SSH) and use the code. Once connected you are this Yuki's administrator. The code is one-time and valid for 24 hours; run `sh deploy/pair.sh` in the deployment directory for a new one.

Yuki listens on the server's own `127.0.0.1:8080` only, never on the public internet. To reach a server from your computer, [Tailscale](operations/tailscale-connection.zh-CN.md) is the easiest; with a domain you can also set up [HTTPS](operations/desktop-local-deployment.zh-CN.md).

### How big Yuki's computer is

| Size | What it has | Memory, roughly |
| --- | --- | --- |
| `lite` | Terminal and files | 512 MiB |
| `headless` | Plus a headless browser | 1 GiB |
| `desktop` | Plus a desktop you can watch and take over | 3 GiB |

The installer recommends a size from the machine's memory; you can choose another. To change it later, edit `YUKI_SANDBOX_PROFILE` in the deployment's `.env` and run `docker compose up -d`; a larger size installs what it needs into the existing environment and keeps all files. If Docker has gVisor (`runsc` with `--overlay2=none`) the environment uses it, otherwise the default `runc`.

Unattended install (for scripts, or an AI assistant running it for you):

```sh
sh install.sh --yes --profile lite --owner-name "Your name" --answers model.json
```

`model.json` holds the model connection: `{"protocol": "chat_completions", "base_url": "...", "api_key": "...", "model": "..."}`, where `protocol` is `chat_completions`, `responses`, `anthropic_messages` or `gemini`. Delete the file afterwards.

### Let an AI assistant install it

Copy the [installation prompt](install-with-ai.en.md) into an AI assistant that can use a terminal (such as Claude Code or Codex). It checks the machine, helps you install Docker, runs the installer and verifies the result. Type secrets into the terminal yourself; never paste them into the chat.

### After installing

- **Personality**: edit `character/SOUL.md` in the deployment directory.
- **Chat platforms**: see the [Telegram guide](operations/telegram.zh-CN.md) and the [Feishu and Lark guide](operations/feishu.zh-CN.md); enter their credentials in Yuki Desktop under Settings → Platforms. QQ is not installed by default; to use it, bring your own [SnowLuma](deployment/snowluma.md) image, run `sh deploy/snowluma.sh <image>` in the deployment directory, and scan the login code in Yuki Desktop's computer window.
- **Your own computer**: connect it in Yuki Desktop under "設定 → 這台電腦", see the [local connector](operations/local-agent-connector.zh-CN.md).

## Upgrade

Upgrading from 4.2.2? Follow the [4.2.3 upgrade guide](upgrade-4.2.3.en.md) to stop writes and make a consistent backup. Run the 4.2.3 installer in the existing directory. The database advances from `0191` to `0193`. **Administrators must rediscover, review, approve and enable existing plugins**, even if their files have not changed.

From 4.2.1, also check the [4.2.2 upgrade guide](upgrade-4.2.2.en.md) for changes to delivery records. A downgrade to `0187` is blocked while records retain the new dispatch data.

From 4.2.0, also review plugin permissions and file sharing in the [4.2.1 upgrade guide](upgrade-4.2.1.en.md). From 4.1.0, also read the [4.2.0 upgrade guide](upgrade-4.2.0.en.md). Coming from 4.0.2, also read the [4.1 upgrade guide](upgrade-4.1.0.en.md) for platform settings and the device protocol. For 3.9.0 or older, start with the [4.0 upgrade guide](upgrade-4.0.2.en.md).

### Profiles created by older installers

Check the saved routes and fallbacks in `webui-config/model_profiles.toml` before upgrading. Keep a backup. The installer preserves explicit settings.

- From 3.5.3 through 4.2.0 the wizard could select `function_tool` for a Flash memory profile without declaring `tools`. Chat can still start. Check `missing_capabilities` in `/ai admin model inventory`. Affected memory requests fail before dispatch. If every connection in the chain supports returning JSON as text, edit that profile's `structured_output_mode` to `"text_json"`. Otherwise use connections with the actual required capabilities.
- Earlier installers defaulted Responses to DeepSeek. New custom Responses connections default to `openai_compatible`. Change a saved `provider` only after checking the actual endpoint.
- From 4.0.0 through 4.2.0 the wizard persisted automatic search choices. A profile's saved `search_connection` overrides the global setting. Use `/ai admin model route search auto` to clear that override on the current chat profile.

Run `yuki model routes` to check the selected profiles offline. Verify self-reflection and Dream separately after startup.
