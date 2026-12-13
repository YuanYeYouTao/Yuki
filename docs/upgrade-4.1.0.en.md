# Upgrade Yuki from 4.0.2 to 4.1.0

<!-- release-baseline: version=4.1.0 schema=0174 -->

[中文](upgrade-4.1.0.md) · [Release notes](releases/v4.1.0.en.md) · [Downloads](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.1.0)

These instructions cover Docker Compose installations on 4.0.2. For a new installation, follow the [README](../README.en.md). For 3.9 or an older host Manager, first follow the [4.0 migration guide](upgrade-4.0.2.en.md). For a Desktop-managed deployment, use its existing data directory and Compose files. Keep a single Manager for that environment.

## Check compatibility and back up

1. Run `docker compose ps` and `docker compose config --images` in the existing installation. Record the project, overrides, mounts, volumes and image digests. Check the database revision with the read-only command below. Version 4.0.2 uses `0156`. If a development build already uses a schema newer than `0174` or a different migration branch, keep a compatible reader.
2. Save unfinished work. An environment missing new mounts may be snapshotted and rebuilt once. Running commands can be interrupted and recorded as `environment_restored`. They will not be replayed automatically. Allow space for images, indexes and snapshots.
3. Stop processes writing the deployment data and take a consistent backup. Include the database, WAL and SHM files, Compose files, `.env`, configuration, `webui-config/`, character, plugins, workspace, transferred files, platform data, external mounts and named volumes. A sandbox snapshot covers only its root filesystem and HOME.
4. Keep custom edits in Compose overrides. Check for old image pins and shell environment overrides. Bot and Manager should both use `ghcr.io/yuanyeyoutao/yuki:4.1.0`. Remove custom Code Mode build targets and retired `CODE_MODE_*` options. Plugin API remains 9.0. Client API revision is now 15.

```sh
docker compose exec -T bot python -c "from yuki.config import Settings
import sqlite3
p = Settings().sqlite_path.resolve()
print(p)
with sqlite3.connect(p.as_uri() + '?mode=ro', uri=True) as db:
    print(db.execute('SELECT version_num FROM alembic_version').fetchall())"
```

## Prepare platform settings

The installer runs `yuki setup platforms-migrate` before starting the new Bot. Check that old Telegram and Feishu or Lark credentials are available to the migration in the existing `.env` or Compose environment. Keep the Lark domain if applicable. The new files are `webui-config/platforms.toml` and `webui-config/platforms.secrets.json`. If either already exists, the automatic import preserves the existing settings. Check missing values in Desktop platform settings. Ensure the directory is writable. Remove obsolete copies of credentials only after checking the connections.

If you use the bundled SnowLuma service, supply a working `SNOWLUMA_IMAGE` in `.env` before upgrading. Keep existing login data, credentials and Compose profiles. The official QQ bot integration can be configured separately.

## Run the new installer in the existing directory

Use the following commands on Linux or macOS.

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.1.0/install.sh -o install-4.1.0.sh &&
sh install-4.1.0.sh --dir "$PWD" --version 4.1.0
```

On Windows, run these commands in PowerShell.

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.1.0/install.ps1 -OutFile install-4.1.0.ps1 -ErrorAction Stop
powershell -File .\install-4.1.0.ps1 -InstallDir (Get-Location).Path -Version 4.1.0
```

Startup runs 18 migrations to `0174`. Allow time for index creation. Existing conversations can rebuild their public context from the original events on the first request. Leave existing sessions and pending receipts in place.

## Update local connectors and verify

Device protocol 5 cannot pair with protocol 4. Update Desktop-managed connectors through a compatible Desktop release. For a standalone connector, run the following in the existing Python 3.12 environment with Git installed.

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.1.0#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

Keep the existing device configuration and journal. Restart the connector and check that the service actually uses the updated binary. This release includes connector 0.10.3 in its source tree.

```sh
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "import json, urllib.request
with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5) as r:
    h = json.load(r)
    print({k: h.get(k) for k in ('status', 'version', 'database')})"
docker compose exec -T --user 10001:10001 bot yuki setup environment-check
```

Substitute the configured runtime UID and GID if customized. Expect `status=ok`, `database=ok` and `version=4.1.0`. Repeat the database check and verify the original path and revision `0174`. Check active platforms, devices, workspace files and task receipts. If startup is slow, inspect the Bot and Manager logs before retrying.

## Recovery

Keep the upgraded database and new receipts intact. Prefer a forward fix with a compatible reader. If a rollback is necessary, stop writers and restore the consistent pre-upgrade snapshot with matching configuration, images and connector versions in an isolated location. Reconcile any activity since the backup before switching back. Avoid downgrading a live database, manually stamping a revision or repeating operations with unknown outcomes.
