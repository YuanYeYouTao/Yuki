# Upgrade Yuki from 4.2.1 to 4.2.2

<!-- release-baseline: version=4.2.2 schema=0191 -->

[中文](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/upgrade-4.2.2.md) · [Release notes and PR list](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/releases/v4.2.2.en.md) · [Downloads](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.2)

**Back up first, then upgrade through the original installation channel.** Version 4.2.2 migrates SQLite from `0187` to `0191`. The 4.2.1 image cannot start on the upgraded database. For earlier versions, first review the plugin, model and environment changes in the [4.2.1 upgrade guide](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/upgrade-4.2.1.en.md).

- **Docker Compose deployments managed by the release installer** can follow the steps below in the original deployment directory.
- **Local or SSH deployments managed by Desktop** can check for updates in the original Desktop connection. Keep the existing project, templates, mounts and image settings. Skip the installer commands below to avoid overwriting Desktop settings such as `YUKI_LOCAL_IMAGE`. For URL-only connections, the server administrator handles upgrades.
- **Development images and custom deployments** should check the actual commit, database revision and mounts first. An instance already at `0191` on the same migration chain can keep its database. For a newer revision or another migration branch, retain a build that can read it.

## 1. What changes

| Component | Upgrade impact |
| --- | --- |
| Bot and Manager | Standard deployments update both services to `ghcr.io/yuanyeyoutao/yuki:4.2.2`. The workspace and persistent environment remain in place |
| Messages and tasks | Eligible unsent parts can resume after a disconnect. Confirmed parts and parts with unknown outcomes are never resent automatically. Pre-upgrade plans gain no new authority to send |
| Desktop | Client API revision 21 advances to 23, adding original request receipts, per-part delivery status and Work summaries in chat. Older clients can keep using existing endpoints. New views require a compatible client |
| Local connector | 0.10.14 → 0.10.15. The device protocol stays at 5. Existing protocol 5 connectors can reconnect. Reading local Codex usage windows requires an instance that advertises `rate_limits` |
| Plugins and search | Plugin API stays at 10.0. Existing model, search and page-reading choices are retained. Optional [DeepSeek Search or Fetch](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/deepseek-search-bridge.md#外部搜索和读页) requires a separately configured key. Either service can incur charges |

## 2. Check the deployment and back up

Confirm the original directory contains `docker-compose.yml`, `.env.example` and the active `.env`. Keep the original Compose project name and all override files. If you normally use multiple `-f` arguments, set `COMPOSE_FILE` to preserve their order. The installer starts Compose with `--remove-orphans`, which can remove custom services omitted from the same project. Check shell overrides for `YUKI_VERSION` and image names. Record the active database path and revision.

```sh
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "from yuki.config import Settings
import sqlite3
p = Settings().sqlite_path.resolve()
print(p)
with sqlite3.connect(p.as_uri() + '?mode=ro', uri=True) as db:
    print(db.execute('SELECT version_num FROM alembic_version').fetchall())"
```

1. Record the original IDs of active tasks, unconfirmed deliveries and external operations. Allow disk space for the new images, database copy and index builds.
2. Stop writes from the old Bot. For a full backup, run `docker compose stop bot manager`. If copying data from the bundled QQ service, also run `docker compose stop snowluma`. The persistent environment may keep running, so pause writes to HOME and any external mounts included in the backup.
3. Save one consistent, restorable copy outside the deployment directory. Back up all of `data/` and verify that the original SQLite file, any WAL and SHM files and the adjacent `work-protocol/` directory are included. Also save media and attachments, `.env`, Compose files, `webui-config/`, `config/`, `character/`, `plugins/`, `workspace/`, `social-transfer/`, platform data, named volumes and custom mounts. Record the corresponding images and restrict access to secrets and backups. An environment snapshot covers only its root filesystem and HOME. Back up Bot data and Manager state separately.

## 3. Run the installer in place

Linux or macOS

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.2/install.sh -o install-4.2.2.sh &&
sh install-4.2.2.sh --dir "$PWD" --version 4.2.2
```

Windows PowerShell

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.2/install.ps1 -OutFile install-4.2.2.ps1 -ErrorAction Stop
powershell -File .\install-4.2.2.ps1 -InstallDir (Get-Location).Path -Version 4.2.2
```

The installer checks the deployment bundle against `SHA256SUMS`, updates the release files and `YUKI_VERSION` in `.env`, starts the services and waits for readiness. The Bot runs `yuki init-db` at startup to apply any outstanding migrations to the original database.

| Migration | Data changes |
| --- | --- |
| `0188` | Adds the parent operation, dispatch source and next part to delivery receipts, plus indexes for pending and in-flight dispatches. Existing records receive no dispatch authority |
| `0189` | Stores the client request ID on new inbound receipts. Older requests can be traced through existing completion receipts. A missing link returns `not_found` and leaves the delivery outcome unresolved |
| `0190` | Indexes root tasks by original actor, state and Work ID |
| `0191` | Adds indexes for active Bot accounts and tasks with a goal |

## 4. Verify the running deployment

Replace `10001:10001` below with the configured `YUKI_RUNTIME_UID:YUKI_RUNTIME_GID`.

```sh
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "import json, urllib.request
with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5) as r:
    h = json.load(r)
    print({k: h.get(k) for k in ('status', 'version', 'database')})"
docker compose exec -T --user 10001:10001 bot yuki setup environment-check
docker compose exec -T --user 10001:10001 bot yuki model routes
```

Check both service images and expect `status=ok`, `version=4.2.2` and `database=ok`. HTTP 200 can also carry `degraded`. Repeat the database query in section 2 and confirm the original path and revision `0191`. Check platform connections, existing tasks, attachments and workspace files. Use a new test message to verify its receipt and appearance in the client.

**You can update the connector separately.** Use Desktop for the bundled connector. For a standalone installation, use Git in the original Python 3.12 environment and keep pairing, device configuration and the local journal. Let important local commands finish before restarting the original connector, then check that the device is online.

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.2.2#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

The computer owner can privately send `/ai admin agent` to find the instance ID, then `/ai admin agent limits <instanceID>` to check its Codex usage windows. This reads only the data reported by the native instance. It cannot retrieve the account balance for a chat subscription.

## 5. Troubleshooting and recovery

If startup times out or health checks fail, inspect migrations and the runtime environment with `docker compose logs --tail 100 bot manager`. Keep a single Bot writer on the database. Never skip migrations with `alembic stamp`.

**Stop new dispatches and check the original receipts first.** [Migration 0188](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/migrations/versions/0188_social_dispatch.py) refuses a downgrade to `0187` while any `social_operation_receipts.dispatch_source_json` value is non-null. Preserve outstanding evidence and repair the upgraded database in place. Do not clear the field, repeat operations with unknown outcomes or overwrite new messages and permissions with an older database.

If restoration is unavoidable, stop writes and preserve the current state first. Restore the pre-upgrade database, configuration, files, volumes and matching images from the same point in time in isolation. Reconcile subsequent messages, permissions, tasks, files and delivery receipts before reconnecting. Restoring the database cannot undo sent messages, charges or external actions.
