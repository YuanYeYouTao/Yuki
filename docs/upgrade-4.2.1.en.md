# Upgrade Yuki from 4.2.0 to 4.2.1

<!-- release-baseline: version=4.2.1 schema=0187 -->

[中文](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/upgrade-4.2.1.md) · [Release notes and PR list](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/releases/v4.2.1.en.md) · [Downloads](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.1)

These commands apply to Docker Compose deployments managed by the release installer. To upgrade from **4.2.0**, run the **4.2.1 installer** in the original directory. For a Desktop-managed deployment, check for updates in a compatible Desktop version and retain the original project, templates and Manager. Desktop can set its own `YUKI_LOCAL_IMAGE`, so skip the installer commands below. For a new installation, see the [README](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/README.en.md). For earlier releases, first review the [4.2.0 upgrade guide](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/upgrade-4.2.0.en.md) and its prerequisites.

## 1. Review permissions, costs and downtime

| Component | 4.2.0 | 4.2.1 |
| --- | --- | --- |
| Bot and Manager | 4.2.0 | Update both to `ghcr.io/yuanyeyoutao/yuki:4.2.1` |
| Database | `0181` | The Bot applies six migrations through `0187` at startup |
| Client API | Revision 19 | Revision 20 adds `/client/v1/computer-access` and 21 adds endpoints under `/client/v1/updates` |
| Local connector | 0.10.11 | 0.10.14, still on device protocol 5 |
| Plugin API | 9.0 | 10.0 requires plugin updates and fresh approval |

**Shared files.** If you used a development build with receive-only access, review existing `receive_files` grants and the owner's `~/Yuki-Received` before updating. Each grant now also lets the recipient read and retrieve **every file in that folder, including files placed there by others**. Move private files out or revoke the grant first. Turning off Full Access on the computer blocks both directions. Revocation leaves previously received copies in place. The file grant excludes other directories, commands and the screen.

**Shared agents.** Review `/client/v1/agent-shares` separately. Neither grant implies the other. A person using an agent may use accounts signed in on that computer. New sessions default to full access when scope is omitted. Resumed sessions default to the previous scope. Native resource approvals remain with the owner. See the [two types of grants](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/architecture/client-api.md#让别人和我的电脑互传文件) in Chinese.

**Groups and plugins.** Only an enabled semantic controller can propose spontaneous group replies. Local scoring is gone even when the controller is off or observation fails. Direct mentions and name disambiguation still work. Record plugin IDs, configuration, approved permissions and enabled states. The host rejects old manifests before import and marks installed copies `invalid`. Follow the [Plugin API 10.0 migration guide](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/plugin-development/api-10.0-migration.md) to remove scoring hooks, permissions and declined-event subscriptions. Keep each ID, update `plugin_api = "10.0"` and `yuki_requires`, and check trusted packages with `yuki plugin validate <path>` and `yuki plugin test <path>` on 4.2.1. Approve them again in section 5.

**Memory and costs.**

- Hourly extraction and historical rebuilds have been retired. Self-reflection writes new episodes. Dream first distills lasting memories from them and then consolidates similar memories. Both stages share the per-run budgets. `MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN` and `MEMORY_DREAM_MAX_CLUSTERS_PER_RUN` each default to 48, up from 24. Output repair retries consume the same call budget. Final steps such as profiles and directories can cost extra. An explicit 24 in `.env` still applies. Turning off `MEMORY_DREAM_ENABLED` also stops nightly distillation.
- **What the embedding provider receives.** The default [embedding template](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/architecture/memory-v2-embedding.md) is now v2. Numbers such as amounts, dates and order IDs are retained in documents and queries. To keep v1 masking of 5 to 20 consecutive digits, set `document_template_version = 1` in the existing `[embedding]` section. If that section is absent, use `MEMORY_EMBEDDING_DOCUMENT_TEMPLATE_VERSION=1`. Decide before the first start or offline migration. Changing templates queues new embeddings and can incur charges. Previous vectors and memories are preserved.
- Without an explicit `image_generation` route, drawing can use an existing eligible connection. Anyone who can chat with Yuki can request paid images. Check `/ai admin model image`. The default `VISION_MAX_FRAMES_PER_TURN` rises from 16 to 32, preserving explicit values. Notifying the requester of an unexpected task failure usually costs two extra model requests. The first request in each conversation rebuilds its prompt cache once.

**Work environment.** On the first start after 4.2.0, Manager takes a snapshot and rebuilds the environment container once to mount `/workspace` as a real directory. Workspace files and installed software survive. Move anything you need out of `/tmp` first, as the rebuild clears it. Running environment commands are interrupted without automatic replay. Let important commands finish and allow disk space for the snapshot.

## 2. Record the current version and back up

Keep the Compose project name, mounts and full file order. If you use several `-f` arguments, set `COMPOSE_FILE` to the same files. The installer uses `--remove-orphans` and may remove custom services omitted from this project. Move customizations into overrides. Check shell overrides for `YUKI_VERSION` and image names. Replace `10001:10001` below with the configured `YUKI_RUNTIME_UID:YUKI_RUNTIME_GID`.

Check the active database before stopping the Bot. If a development build has already advanced past `0187` or uses a different migration branch, keep a version that can read it.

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

1. Export historical rebuild plans, proposals or reviews you still need. To preserve software installed in the environment container, let important commands finish, then take a snapshot through Desktop or ask Yuki to take one. Check for `ready`. The default retention is one snapshot, so the upgrade may rotate it out.
2. Run `docker compose stop bot manager`. For bundled QQ, also run `docker compose stop snowluma`. The environment container continues to run. Pause any remaining writes to HOME, the database and external mounts.
3. Save a consistent copy outside the deployment directory. Include the original database under `data/` with its WAL and SHM, `.env`, Compose files and overrides, `webui-config/` including model TOML and secret files, `config/`, `character/`, `plugins/`, `workspace/`, `social-transfer/`, platform data, external mounts, named volumes and matching images. For an environment snapshot, include the `yuki-environment-snapshot:<id>` image, the HOME copy and `<id>.complete` marker in `yuki-sandbox-snapshots`, and Manager state. Restrict access and verify you can restore the copy. An environment snapshot covers the environment's root filesystem and HOME only. It excludes the Bot database and Manager records.

## 3. Check older model profiles

The installer preserves `webui-config/model_profiles.toml`. Check these [older setup wizard settings](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/install.en.md#profiles-created-by-older-installers).

- **Flash memory profiles.** Older setups may select `function_tool` without declaring `tools`. Chat can start, but self-reflection or Dream will fail before sending a request. Check the primary and fallbacks for `memory_self_reflection` and `memory_dream`. For `function_tool`, all must support and declare `tools`. For `json_schema`, all need `structured_output`. If a dedicated profile and its fallbacks all return JSON as plain text, you can use `structured_output_mode = "text_json"`. Check other users of a shared profile first.
- **Responses.** An older wizard may have written `provider = "deepseek"`, which omits `tool_choice`. Change this to `provider = "openai_compatible"` only after confirming the endpoint is a generic Responses gateway.
- **Search.** A saved `search_connection` takes precedence over the global setting. After upgrading, a superuser can send `/ai admin model route search auto` privately to restore automatic selection for the current chat model. Keep connections needed by other tasks.

**Offline migration for legacy sources only.** If transcription borrowed the chat connection, or if you still rely on legacy chat settings or separate connections in the environment, run `yuki admin model migrate-legacy` for the [one-time migration](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/upgrade-model-config-20261031.md) after stopping and backing up, before the new Bot starts. The runtime no longer selects transcription by chat model name. Change only `YUKI_VERSION` in the original `.env` to `4.2.1` and keep all old settings available. Confirm the first command shows the **4.2.1** Bot image before continuing.

```sh
docker compose config --images
docker compose pull bot
docker compose run --rm --no-deps -T --user 10001:10001 --entrypoint yuki bot admin model migrate-legacy
```

The command preserves existing connection sections, including explicit off settings. It writes the configuration and retires migrated overrides. Verify exit code 0, `ok=true`, `revision`, `migrated` and `migrated_profiles` before removing the old variables listed in `consumed_env_fields` from their sources. If `partial=true`, the file may already have been written. Compare the saved revision, files and previous overrides before resolving the remaining steps.

## 4. Upgrade in place

Linux or macOS

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.1/install.sh -o install-4.2.1.sh &&
sh install-4.2.1.sh --dir "$PWD" --version 4.2.1
```

Windows PowerShell

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.1/install.ps1 -OutFile install-4.2.1.ps1 -ErrorAction Stop
powershell -File .\install-4.2.1.ps1 -InstallDir (Get-Location).Path -Version 4.2.1
```

The installer verifies the downloaded deployment bundle against `SHA256SUMS`, updates release files and `YUKI_VERSION` in `.env`, starts the services and waits for readiness. The Bot runs `yuki init-db` on startup.

| Migration | Effect on existing data |
| --- | --- |
| `0182` | Drops the old extraction queue, rebuild tables and `memory.rebuild_*` overrides. Chat records and existing memories remain. The new queue starts empty and skips pre-upgrade episodes. The loader ignores `memory_extraction` routes and drops them on the next save |
| `0183` | Creates per-person device grants without copying agent grants |
| `0184` | Adds skill, version, installation and published directory tables, a memory write-time index, and the original route head and provider-reported cost on model calls |
| `0185` | Records the subscription account and estimated credits on new calls. Past calls are left as recorded |
| `0186` | Changes `legacy` controllers to `off`, keeping the master and semantic switches, accepted runs and receipts. Removes obsolete overrides for scoring threshold, batch size and presence window |
| `0187` | Stores update offers from paired installers, selected operations and their results. The migration grants no device permission to install updates. |

## 5. Verify the deployment, restore plugins and update connectors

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

- Check both images and expect `status=ok`, `version=4.2.1` and `database=ok`. Repeat the database command in section 2 and confirm the original path and revision `0187`. Check platforms, Desktop, workspace files and one authorized test message.
- As a superuser, send `/ai admin model inventory` privately. Review route order, `missing_capabilities`, `matches_loaded` and the separate `semantic_matches_loaded`. Profile or route changes alone can apply to new requests immediately. Changes to embeddings, standalone vision, transcription, independent search or their active keys defer the entire batch until restart. For `apply_mode=restart`, run `docker compose restart bot`. After changing `.env` or Compose, use `docker compose up -d --no-deps --force-recreate bot` instead. Check the loaded settings again. Existing tasks retain their original route order.
- Verify actual runs and the embedding queue with `/ai admin memory self-reflection status`, `/ai admin memory dream list` and `/ai admin memory embedding status`. Saving alone does not test these services. Plain text in a private message enters model context and chat history. For hidden key input use `/ai secret` in private chat, then recall the original platform message.

For a strict local configuration check on the Docker host, run the following from the deployment directory. It flags missing model capabilities even when chat starts and makes no paid API calls.

```sh
docker compose run --rm --no-deps -T --entrypoint yuki --volume "${PWD}:/deploy:ro" bot setup validate --deployment-root /deploy
```

**Plugins.** Replace independently installed packages in their original directories. These examples assume a suitably authorized operator configured in the container. Substitute your actual plugin ID. Discover and inspect first. Even a change to the manifest version alone changes its hash and puts it in `pending_approval`.

```sh
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin discover'
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin inspect com.example.hello'
```

After reviewing the code and permissions, specify one `--permission` per approved permission. This example approves command registration only. After enabling, verify configuration, private storage and running status. Check background service grants separately.

```sh
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin approve com.example.hello --permission command.register'
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin enable com.example.hello'
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin inspect com.example.hello'
```

**Local connectors.** Older protocol 5 connectors still connect. Sending files to the computer requires 0.10.12, retrieval requires 0.10.13 and 0.10.14 waits for a native Claude result even when an observed session goes idle. Update Desktop-managed connectors through a compatible Desktop version. For standalone installations, use Git in the original Python 3.12 environment.

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.2.1#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

Keep pairing, device configuration and the local journal. Let local commands finish, restart the original connector, and verify version 0.10.14 and device availability.

Use your existing installer for the initial upgrade. On compatible Desktop builds, opt in per connection in Settings → Connections to check and select updates in private chat. Superusers can upgrade local and SSH deployments managed by Desktop. URL-only connections require a host administrator. After a disconnect, check the original request before attempting another installation.

## 6. Troubleshooting and recovery

If startup times out or reports `degraded`, check `docker compose logs --tail 100 bot manager` and inspect migration, snapshot and environment progress. Keep a single Bot writer on the database.

Prefer repairing the current installation while retaining its data and receipts. Downgrading cannot recover rows deleted by `0182`. An enabled master switch with the controller off can also block downgrade from `0186`. Never skip migrations with `alembic stamp` or start 4.2.0 against the upgraded database. If restoration is necessary, stop writes and save the current state. Restore the pre-upgrade database, configuration, plugins, mounts, volumes and matching images from the same point in time in isolation. Reconcile later messages, files, tasks and delivery receipts before reconnecting. Restoration cannot undo sent messages, charges or external actions. Look up the original receipts for any uncertain outcomes.
