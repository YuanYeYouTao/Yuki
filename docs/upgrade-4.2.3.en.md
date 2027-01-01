# Upgrade Yuki from 4.2.2 to 4.2.3

<!-- release-baseline: version=4.2.3 schema=0193 -->

[中文](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/upgrade-4.2.3.md) · [Release notes and PR list](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/releases/v4.2.3.en.md) · [Downloads](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.3)

**If you use plugins, record their approved permissions and enabled state before stopping the Bot.** When 4.2.3 first discovers a plugin approved under the old rules, it clears the old approval and disables the plugin. Review, approve and enable it again even if its files have stayed the same. Skip section 4 if you do not use plugins.

**Back up first and upgrade through the original installation channel.** SQLite advances from `0191` to `0193`. The 4.2.2 image cannot use the upgraded database. For earlier versions, first read the [4.2.2 upgrade guide](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/upgrade-4.2.2.en.md).

## 1. Choose the upgrade path

- **Docker Compose deployments managed by the release installer** can follow the steps below in the original deployment directory. Standard deployments update both Bot and Manager to `ghcr.io/yuanyeyoutao/yuki:4.2.3`.
- **Local or SSH deployments managed by Desktop** use the original connection. Record the current state and back up as described in section 2. If you stopped services for the backup, start the old deployment through its original channel and reconnect before checking for updates in Desktop. Confirm that the target is 4.2.3, apply it and skip section 3. The `docker compose` examples below assume a release installer deployment. Keep the Desktop project name, templates, mounts and settings such as `YUKI_LOCAL_IMAGE`. For URL-only connections, the server administrator handles upgrades.
- **Development images and custom deployments** should check the actual commit, database path and schema revision. An instance already at `0193` on the same migration chain can keep its database. For a newer database or another migration branch, retain a build that can read it.

| Component | Upgrade impact |
| --- | --- |
| Desktop | Client API revision 23 advances to 24. Desktop `1.0.0-beta.13` can still connect. Showing waits for group settings and native interactions in direct messages requires a client that supports these fields |
| Local connector | The connector stays at `0.10.15` and the device protocol stays at 5. Existing protocol 5 connectors need no reinstall or new pairing for this upgrade |
| Plugins | Plugin API stays at 10.0. Approval now covers both the manifest and Python source. Configuration, key-value data and historical receipts remain under the original plugin ID |

## 2. Record the current state and back up

Check that the original directory contains `docker-compose.yml`, `.env.example` and the active `.env`. Keep the existing Compose project name and all override files. If you normally use multiple `-f` arguments, set `COMPOSE_FILE` to preserve their order. The installer uses `--remove-orphans`, which can remove custom services omitted from the same project. Check shell overrides for `YUKI_VERSION` and images.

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

**While 4.2.2 is still running**, run `yuki plugin list` from the existing management terminal. Record each plugin’s `plugin_id`, `version`, `enabled` and `approved_permissions`. This example uses the operator configured by the setup wizard in the container. For custom deployments, use the existing management credentials and keep secrets out of terminal output.

```sh
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin list'
```

1. Record the original database path, revision and images. Record the IDs of active tasks, unconfirmed deliveries and external operations. Allow disk space for new images, the database copy and index builds.
2. Run `docker compose stop bot manager` to stop writes. If backing up the bundled QQ service, also run `docker compose stop snowluma`. The persistent environment may keep running. Pause writes to HOME and any external mounts included in the backup.
3. Keep one consistent, restorable copy outside the deployment directory. Back up all of `data/` and check for the original SQLite file, any WAL and SHM files and the adjacent `work-protocol/` directory. Include media and attachments, `.env`, Compose files, `webui-config/`, `config/`, `character/`, `plugins/`, `workspace/`, `social-transfer/`, platform data, named volumes and custom mounts. Restrict access to the backup. A persistent environment snapshot covers only its root filesystem and HOME. Save Bot data and Manager state separately.

## 3. Run the release installer in place

Linux or macOS

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.3/install.sh -o install-4.2.3.sh &&
sh install-4.2.3.sh --dir "$PWD" --version 4.2.3
```

Windows PowerShell

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.3/install.ps1 -OutFile install-4.2.3.ps1 -ErrorAction Stop
powershell -File .\install-4.2.3.ps1 -InstallDir (Get-Location).Path -Version 4.2.3
```

The installer checks the downloaded bundle against `SHA256SUMS`, updates release files and `YUKI_VERSION` in `.env`, starts the services and waits for the Bot and work environment to be ready. At startup, the Bot runs `yuki init-db` to apply outstanding migrations to the original database.

| Migration | Data changes |
| --- | --- |
| [0192](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/migrations/versions/0192_group_bot_mark.py) | Adds `bot_marked` and `bot_revision` to `account_space_profiles`. Existing records start unmarked at revision 1. A manual bot mark applies only to that account in that group and preserves the original Person association |
| [0193](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/migrations/versions/0193_pairing_transport.py) | Adds a nullable `ingress_fingerprint` to `control_command_receipts` with a unique index on non-null values to detect duplicate pairing deliveries. Existing receipts keep a null fingerprint because their transport origin is unknown |

## 4. Reapprove the plugins you need

**In a direct message**, a superuser can send `/ai admin plugin discover` and then `/ai admin plugin show <pluginID>`. Check the version, digest and permissions. Review the actual source in the deployment directory, then follow the [plugin handbook](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/src/yuki/handbook/pages/plugins.md) to approve, enable and verify each plugin. To specify the exact revision you reviewed or approve an empty permission set, use the terminal commands below.

**From a management terminal**, use an operator with permission to read and manage plugins. The example below runs in the Bot container and uses the [Hello plugin](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/plugin-development/quickstart.md). Substitute the actual directory, ID and permissions. From a separate management terminal, use the 4.2.3 CLI, configure `ADMIN_API_URL` and `YUKI_CONTROL_CREDENTIAL`, and validate the same source tree as the deployment.

```sh
docker compose exec bot sh
```

Continue inside the container.

```sh
export YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN"
yuki plugin discover
yuki plugin validate plugins/com.example.hello
yuki plugin inspect com.example.hello
```

1. Review the [manifest and source code](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/plugin-development/manifest.md). The digest also covers sibling modules, Python helpers in subdirectories and Python tests. Check that the current `validate` and `inspect` outputs agree on `manifest_hash` and that `manifest_hash_matches` is true. Plugins with a manifest-only approval enter `pending_approval`. For `invalid`, check the mount, manifest and source before running discovery again.
2. Compare the pre-upgrade permissions with the current `requested_permissions`. Pass one `--permission` for each grant you approve. Omitting this option approves an empty permission set. This example grants only command registration. Replace `INSPECT_REVISION` with the numeric `revision` from `inspect`.

```sh
yuki plugin approve com.example.hello --revision INSPECT_REVISION --permission command.register
```

3. After approval succeeds, enable only the plugins you want running. Replace `APPROVED_REVISION` with the new `revision` from the approval receipt. Check that `approval_valid`, `enabled` and `running` are all true, then verify the actual permissions and configuration. If the revision conflicts, repeat discovery and review the changes.

```sh
yuki plugin enable com.example.hello --revision APPROVED_REVISION
yuki plugin inspect com.example.hello
exit
```

If a pending wizard selection contains only plugin names, or the source changed after selection, select the current versions again. The wizard grants all requested permissions to selected plugins and disables unselected ones. Use the commands above for narrower grants. For plugins that declare tools, run `docker compose restart bot` in the original project after approval and activation so the main session picks up the tool declarations. Check plugin status again. Keep the directory read-only and disable plugins before updating them. Plugins run in the Bot process and can read files or load code dynamically outside the approved snapshot.

## 5. Verify services and tasks

Replace `10001:10001` with the configured `YUKI_RUNTIME_UID:YUKI_RUNTIME_GID`.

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

- Check the active Bot and Manager images. Expect `status=ok`, `version=4.2.3` and `database=ok`. HTTP 200 can also carry `degraded`. Repeat the database query in section 2 and confirm the original path and revision `0193`.
- Check platform connections, Desktop, paired devices, attachments, workspace files and plugins. For a standalone connector, run `yuki-agent-connector --version` in the existing environment. Keep its pairing, device configuration and local journal.
- Send a new test message and check its receipt and appearance in the client. Reconcile the original Work, execution and delivery receipts from before shutdown. A successful reconnect does not prove that every message arrived during recovery. Accepted tasks resume under their original IDs. Users may need to restart an interrupted ordinary conversation.

## 6. Troubleshooting and recovery

If startup times out or health checks fail, run `docker compose logs --tail 100 bot manager` and inspect migrations, mounts and the runtime environment. Keep a single Bot writer per database. Never skip migrations with `alembic stamp`. If a management command has an unknown outcome, run `yuki admin operation <original-request-id>` as the original operator. Check external operations and delivery receipts before deciding whether to retry.

**Prefer repairing the upgraded database in place.** Downgrading drops the group account marks and revisions from 0192 along with the pairing fingerprints and deduplication index from 0193. Keep the volumes and receipts intact and avoid starting 4.2.2 on the upgraded database.

If restoration is unavoidable, stop new dispatches and writes and preserve the current state. In isolation, restore the pre-upgrade database, plugin source, configuration, files, volumes and matching images from the same point in time. Reconcile subsequent messages, tasks, permissions, pairing, plugin approvals, files and delivery receipts before reconnecting. Restoring the database cannot undo messages already sent, charges or external actions.
