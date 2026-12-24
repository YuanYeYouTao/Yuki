# Upgrade Yuki from 4.1.0 to 4.2.0

<!-- release-baseline: version=4.2.0 schema=0181 -->

[中文](upgrade-4.2.0.md) · [Release notes](releases/v4.2.0.en.md) · [Downloads](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.0)

These instructions cover Docker Compose installations on 4.1.0. For a new installation, follow the [README](../README.en.md). From 4.0.2, also read the [4.1 upgrade guide](upgrade-4.1.0.en.md) for platform settings, the SnowLuma image and the device protocol. For 3.9 or older, start with the [4.0 migration guide](upgrade-4.0.2.en.md). For a Desktop-managed deployment, keep its existing data directory and Compose files.

## Check what affects you

- **Images.** Bot and Manager both use `ghcr.io/yuanyeyoutao/yuki:4.2.0` and must be updated together. Check custom image overrides.
- **Database.** Startup runs 7 migrations from `0174` to `0181`. If a development build already uses a newer schema or another migration branch, keep a version that can read it.
- **Scheduled tasks and subtasks.** `AUTOMATION_ENABLED` and `SUBAGENTS_ENABLED` now default to on. The 4.1.0 template wrote `false` into `.env`, and the installer keeps your values. Change them to `true` to turn the features on.
- **Dream without embeddings.** It used to fail every time and now runs: once soon after the upgrade, then daily at `MEMORY_DREAM_SCHEDULE_HOUR`. Merging takes at most `MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN` (24) model requests per run, plus a few for profiles and indexes. Set `MEMORY_DREAM_ENABLED=false` to keep it off.
- **Dream output limit.** The default rises from 4096 to 16384. If `.env` says `MEMORY_DREAM_MAX_OUTPUT_TOKENS=4096`, change it to `16384`.
- **Pictures and video.** If the main model can see pictures, it also describes stickers and serves plugins, at the same number of requests. Native video stays off until you add `video_input` to the profile's `capabilities`. Do not add it to a ChatGPT plan profile.
- **Clients.** The Client API is at revision 19. `/client/v1/stream` covers running root tasks only. The Plugin API stays at 9.0.
- **SnowLuma.** Compose creates the new volume `snowluma-runtime`. The container is limited to 4 GB unless you set `SNOWLUMA_MEMORY_LIMIT` (`0` removes the limit). Automatic restarts are off by default. Review custom overrides of this service.
- **Cache.** The system prompt and tool descriptions changed, so the first request of each conversation rebuilds its cache once.

## Back up

Wait for running commands and tasks to finish. Record the Compose project, overrides, mounts and images. Stop the writers with `docker compose stop bot manager`, and `snowluma` if you use it. Take a consistent copy of the database with its WAL and SHM files, Compose files, `.env`, configuration, `webui-config/`, character, plugins, workspace, transferred files, platform data, external mounts and named volumes. A sandbox snapshot covers only its own root filesystem and HOME.

```sh
docker compose exec -T bot python -c "from yuki.config import Settings
import sqlite3
p = Settings().sqlite_path.resolve()
print(p)
with sqlite3.connect(p.as_uri() + '?mode=ro', uri=True) as db:
    print(db.execute('SELECT version_num FROM alembic_version').fetchall())"
```

Run this check before stopping the Bot. Version 4.1.0 uses `0174`.

## Run the new installer in the existing directory

Linux or macOS:

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.0/install.sh -o install-4.2.0.sh &&
sh install-4.2.0.sh --dir "$PWD" --version 4.2.0
```

Windows PowerShell:

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.0/install.ps1 -OutFile install-4.2.0.ps1 -ErrorAction Stop
powershell -File .\install-4.2.0.ps1 -InstallDir (Get-Location).Path -Version 4.2.0
```

## Update local connectors and verify

Protocol 5 connectors from 4.1.0 keep working. To get the new abilities, update through a compatible Desktop release. For a standalone connector, run this in its Python 3.12 environment with Git installed.

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.2.0#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

Keep the device configuration and journal, then restart the connector. Check the deployment:

```sh
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "import json, urllib.request
with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5) as r:
    h = json.load(r)
    print({k: h.get(k) for k in ('status', 'version', 'database')})"
docker compose exec -T --user 10001:10001 bot yuki setup environment-check
```

Substitute the configured runtime UID and GID if customized. Expect `status=ok`, `database=ok` and `version=4.2.0`. Repeat the database check and expect revision `0181`. Check that your platforms, Desktop and devices are online.

## Use a ChatGPT plan (optional)

Sign in under Settings → Models in a Yuki Desktop version that offers it, or run:

```sh
docker compose exec bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki admin model oauth login'
```

The command prints an address. After signing in, paste back the `127.0.0.1` address where the browser stopped; that page is not expected to load. Then name the `oauth_account` in the profile you want to use and set a fallback model. See [model providers (Chinese)](architecture/model-providers.md).

## Recovery

A 4.1.0 image cannot take over a 4.2.0 database, and a database that holds agent grants cannot be downgraded below `0180`. Prefer a forward fix. If a rollback is necessary, stop writers, save the current state, and restore the pre-upgrade snapshot with matching configuration and images in an isolated location. Reconcile any activity since the backup before switching back. Do not stamp a revision by hand or repeat operations whose outcome is unknown.
