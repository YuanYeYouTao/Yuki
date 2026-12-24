# Persistent Yuki environment

[中文](persistent-environment.zh-CN.md)

Yuki shares one Linux environment, `/home/yuki` and `/workspace` across people and groups. Ordinary persistent files do not expire. `short_state` remains a separate expiring hint area. Directories, files and full logs are not automatically added to context. The Bot's `./workspace:/app/workspace` stores artifacts/short state; terminal files live under `workspace/` in the Docker volume `yuki-sandbox-home`, exposed as `/workspace` inside the environment, which is the same directory as `/home/yuki/workspace`; file tools accept both. Sending freezes an immutable delivery snapshot from an ordinary file; inbound attachments copy directly from the shared cache to the working directory.

Temporary media from every conversation shares `/inputs/media-cache`, a read-only mount of the same Bot-owned cache, not another copy in the 2 GiB home. Bot remains its sole writer and expiry/cleanup owner; expired media is deleted by the original cleaner, while ordinary working files, collected stickers and immutable artifacts do not expire with it. Main may read it from the terminal or copy originals into `/workspace` or a sticker folder for unrestricted editing, read selected media with `workspace_inspect`, or send it with `send(path="/inputs/media-cache/...")`. The Host reuses the original safe FD bridge and does not follow model-written links to host files. The user explicitly authorized this global shared view; terminal reads are not limited to the current Conversation.

## Runtime and tools

The Compose service `manager` owns the long-lived container `yuki-environment`, labeled `io.yuki.sandbox=persistent-v1` and with its owning Compose project in `io.yuki.sandbox.project`. Manager runs the same image and version as the Bot, controls Docker through the mounted docker.sock, and sets the environment firewall from the host network; the Bot reaches it only through `manager.sock`. OpenSandbox execd is pinned to `441042c288a3eacbe93b36236a9baf6f6254ad4d`; the image retains its Apache license. Terminals and services share execd PTY and the original Supervisor. There is no second package executor or sudo approval system.

Commands run as root **inside the environment**, with `HOME=/home/yuki`. Bash, Python, Node.js, Git, curl, jq, rg, archive and compilation tools are preinstalled. Shell commands, apt, pip/npm and ordinary environment file operations use the terminal directly. The pip user base, npm prefix and caches retain the original home. Environment root does not expose host Docker control, Bot databases or credentials.

All profiles include `poppler-utils`. Run `pdftotext -enc UTF-8 input.pdf -` in the terminal to extract a PDF's text layer. Image-only scans need separate OCR. On upgrade, Manager installs and records the missing profile packages before installing the PDF tools separately. If the PDF installation fails, the new desktop or browser mode remains available. See `environment_status.programs` for the failure details.

The [model tools](../../src/yuki/sandbox/environment_tools.py) expose the command ID as `id`. The Host maps it to `run_id` for Manager. `terminal_exec`, `terminal_read` and `terminal_control` are internal names.

| Model call | Behavior |
| --- | --- |
| `run_command(command, tty?)` | Starts one command. If it is still running after about five seconds, keep the returned `id`. Set `tty=true` for an interactive terminal. |
| `read_command(id, cursor?, wait_seconds?)` | Reads progress, status and exit code. Pass back the returned `next_cursor` unchanged. `wait_seconds` only affects how long the reader waits. |
| `control_command(id, action, text?)` | `input` writes `text` verbatim, including any newline. `interrupt` sends an interrupt, `cancel` stops the command and `close` closes the terminal. Files already written remain. |

For commands in Yuki's environment and on the person's own computer (`device`), the Host uses `on_finish` to decide how to settle the owning Work. The choice does not enter the Manager or Connector protocol, and an offline computer gets its `close` once it reconnects. Ordinary commands default to `wait` for process exit. Interactive commands default to `keep` and can still be controlled by ID. `close` requires an owning Work and requests closure after that Work completes. An explicit `wait(for=[{"run": id}])` still waits for the execution. Work completion alone does not prove a successful exit.

There is no default execution deadline. Explicit `timeout_seconds=0` also disables the timer; a positive value sets the requested deadline without a software maximum. Canceling a read cancels observation only, not the command. Empty output is not completion, and a nonzero exit does not undo earlier file writes. Cursor reads identify lost output after log rotation.

Bot task intents, completions, permission callbacks and continuations share the main Database writer.
They commit under the original request/run before acknowledgement; completion and parent Work input
settle atomically. File preparation, JSON encoding and remote waits stay outside that writer. Manager
keeps its own SQLite owner for jobs.sqlite3 and does not join the Bot's main writer queue. Canceling
observation or restarting Bot does not cancel the original Manager execution or resubmit an existing
request.

New Python, Node and system-package work uses the terminal. `run_python`, `environment_packages`, `get_code_run`, `cancel_code_run` and `terminal_write` no longer accept new calls. Original Python/APT runs remain readable by their original IDs with their original completion acknowledgements. An upgrade never dispatches an old unstarted APT intent or replays an installation with an unknown outcome. New package budgets and dpkg collection are retired; restore points of the whole computer are described under [Whole-computer snapshots](#whole-computer-snapshots-and-restore).

The Manager RPC `environment_service` (for operator-registered system services such as `sandbox-dns` under runsc; the model tool is retired) retains register/start/stop/delete/status/logs and real recovery across environment starts, using the original `restart` policy. Stop disables recovery first. Service and consecutive-failure counts are not capped. Updating a registration preserves its current original run; the next real start uses the new content.

Use the terminal to read, edit, search, move or delete files. Use `view_file` for images and video, `copy_file` for byte copies and `send(file={"path":"/workspace/report.pdf"})` to freeze and deliver a file. See [media sources and devices](../architecture/chat-media-workspace.md). Sticker collection and attachment saving stream directly from the read-only cache into their final files, without permanent intermediary snapshots. Conversation attachment promotion, private tool artifacts and actual media bridges remain; the terminal can read temporary media originals through the shared read-only mount, while private Bot artifact indexes are not mounted. Later file edits do not change a published version.

The artifact manifest uses separate SQLite. File preparation, SHA256 and fsync happen outside the writer; short transactions verify actual revision/immutability and commit metadata. Reads safely open the original FD before releasing SQLite and verifying content. Publication errors discard only private pending files. Renamed blobs survive uncertain commits until the original GC checks actual references. Ordinary publication has no heuristic 200 MiB, 512 MiB or object-count gate. Actual model-media and platform-transfer limits still apply.

### External agents are separate from the environment

The external_agent tool has left the environment tools and the Manager's new-task path. Native agents on the user's computer connect to the ExternalAgent service through a separate connector; the server/workspace no longer launches Codex, Claude or ACP subprocesses. Terminals, files and environment services retain their original Manager path, independent of device connectivity.

When upgrading, remove `--acp-config` from the original Manager ExecStart and `YUKI_MANAGER_ACP_CONFIG` from the deployment environment. New environments do not install the ACP SDK, mount acp_peer.py, or install vendor adapters that stand in for the user's computer. Updating source does not automatically delete or recreate existing rootFS files, user installations or processes.

Original server ACP request/run/peer/permission/cursor/completion receipts remain readable. The legacy reader observes original activities, answers original permissions, precisely cancels them and settles actual completions. It cannot admit another peer or prompt. Unknown outcomes remain unknown; Work is not bulk-reset and paid operations are not resubmitted. Obsolete mounts may remain until actual container recreation; removing one mount does not require interrupting all terminals. Archiving Yuki work does not delete native sessions, user logins or vendor history.

## Her computer: snapshots, autostart and rhythm

The environment is Yuki's own computer: she arranges, installs and changes it, and when it breaks it returns to one point in time as a whole. Design and acceptance: [task book](../history/2026-11/Yuki自己的电脑任务书-2026-11-14.md) (Chinese).

### Whole-computer snapshots and restore

A snapshot is the whole computer: the container rootFS (`docker commit`) and the HOME volume, saved inside one `docker pause` as one point in time. HOME excludes `inputs/media-cache/` (another volume) and Chromium's `Cache`, `Code Cache` and `GPUCache`. Bot memory, conversations, its database and delivered artifacts, the Manager state, run records and the code volume are not included and never roll back; neither does anything already done on websites.

- The rootFS is the image `yuki-environment-snapshot:<id>` (labels `io.yuki.snapshot`, `io.yuki.sandbox.project`); HOME is copied with `rsync -aHAX --numeric-ids --delete --link-dest` into `<id>/` on the external volume `yuki-sandbox-snapshots`, hard-linking unchanged files. That volume is mounted **only into the Manager**; nothing inside the environment can create, delete or restore a snapshot.
- Records are `environment_snapshots` (unique `request_id`) and `environment_restores` in the Manager's `jobs.sqlite3`. The same request key answers the original record or its progress; one snapshot or restore runs at a time and another request gets `snapshot_in_progress`/`restore_in_progress` with the original request ID.
- Sources: Yuki's `computer(action="snapshot"|"restore")`, the person's Desktop (Client API `POST /computer/snapshots`, `/computer/restore`) and the Manager's daily check. They run in the Manager worker: screen actions wait, new terminal runs queue and are dispatched afterwards. Running commands freeze during the pause; an explicit `timeout_seconds` counts wall time.
- HOME is copied once while the computer runs; inside the pause only the difference is synced again, so the pause is mostly `docker commit`. A copy gets its completion marker `<id>.complete` only after it is renamed into place; an incomplete copy is never restored. The operator's `YUKI_SANDBOX_RESOLV_CONF` file is neither snapshotted nor rolled back.
- The oldest snapshot is rotated only after a new one is ready, keeping `YUKI_SANDBOX_SNAPSHOT_KEEP` (default one, at least one; the snapshot `checkpoint_image` points at is never rotated): it is marked `rotated` in the same transaction (no restore is accepted from then on) before its marker, copy and tag are removed. A failed snapshot (for example a full disk) removes its own parts and no older snapshot. Docker refuses to remove the image the running container is based on; that tag is cleaned after the next recreation.
- Daily: once the newest snapshot (and the last check) is `YUKI_SANDBOX_SNAPSHOT_INTERVAL_HOURS` old, HOME (Manager side) and the rootFS (inside the environment, skipping every mount point) are checked for entries with a newer ctime. Only a change takes a snapshot; otherwise only the check time is recorded. It waits while the person holds control. Without any snapshot it counts as changed, so an upgraded Manager takes the first one once ready.
- Restore is accepted when its record is written. Before the container is touched the snapshot must still be `ready`, its HOME copy complete and its image present; otherwise the restore fails and the computer is left alone. Then the container is stopped and removed, the snapshot's HOME is written back with `rsync --delete` (media and Chromium caches untouched), and the original `recover()` creates the environment from the snapshot image; `apply_programs()` adds what the current profile needs. Started runs of the old generation end `failed`, `interrupted`, `environment_restored` (with `snapshot_id`) and their completions reach the original Work; nothing is replayed. A Manager that ends mid-restore converges on the same snapshot and never starts the environment before HOME is written back; if writing HOME back itself fails, the restore ends `failed` (`restore_home_partly_written`) and the environment is created on the snapshot's rootFS so it can be restored again. A restore is `done` only once the container really was created again, and a transient `docker inspect` error is never taken as a missing container. A manually removed snapshot image is reported as `snapshot_image_missing` and the environment is left alone.
- `checkpoint_image` always points at the newest snapshot: a lost container is rebuilt from it with the current HOME, and `environment_status.recreated_from` names the snapshot.
- A Manager that ends during the pause unpauses on recovery, marks the snapshot `failed` (`interrupted`) and removes its `.partial` directory and tag.

`environment_status` (`get_environment`) lists the snapshots (state, source, note, sizes, pause seconds, the one rotated out), the kept count, snapshot volume usage, the last restore and `recreated_from`.

### Environment autostart

`/etc/rc.local` (rootFS, kept in snapshots) runs exactly once per environment generation: the Manager submits one Supervisor service run keyed `autostart:<generation>`; output goes to `/var/log/rc.local.log` with the real exit code as the last line, and processes started with `&` stay with docker-init. A Manager restart does not run it again; an environment restart (runsc OOM, restore, VM restart) does.

### Rhythm: idle sleep

The screen layer (`desktop`: Xvnc, her session, Chromium and driver; `headless`: headless Chromium and driver) stops after `YUKI_SANDBOX_DISPLAY_IDLE_MINUTES` idle minutes (default 30, `0` never), with receipt key `idle:<desktop service run_id>` and the tabs open at that time. In use means: any `computer`/`browser` call on her environment, any open display stream (Desktop drops streams while its window is hidden), the person holding control, and every wake. Terminal commands do not count and keep running; a script driving the browser from the terminal (CDP or `yuki-computer`) does not count either, so raise or disable the idle minutes for long scripts. The count is held in Manager memory only. The next `computer`/`browser` call wakes the display and driver; only a new `browser.open` starts Chromium and restores its tabs. Closing Chromium leaves it closed and does not affect the desktop or its idle timer. Old-tab requests return `browser_closed` until an explicit open; afterwards old IDs return `tab_not_found` with the current list. Yuki can also `computer(action="sleep"|"wake")`; `lite` answers `browser_unavailable`.

## Recovery, resources and network

The Manager persists the original request, launch intent and execd session identity before dispatch. After disconnect it checks the native exit record, otherwise reattaches to the original session. The durable `started` marker prevents another execution. A stopped PTY, handshake timeout or missing legacy APT heartbeat does not prove failure from age. Uncertain submission is queried by its original request, never blindly resubmitted. The Bot persists completion before acknowledging the outbox. Lost acknowledgements or repeated reads do not launch commands or reset budgets.

Container ID and start time form the generation. Bot/Manager restarts retain the original container and processes. Real environment recreation records interrupted ordinary jobs while registered services follow their policy. Docker restart policy is `no`; the Manager starts the container after its own checks. Upgrading the Manager does not silently delete or recreate the environment.

Resources get initial values from the profile (see below), and each can be overridden individually in `.env`. These are deployment resources, not admission scores; capacity, process and OOM outcomes reflect actual OS/Docker facts. Under runc, exceeding memory ends only the offending process; under runsc (gVisor), the whole environment exits and is handled as a real generation interruption. Each task retains two 4 MiB log segments. Completed logs and acknowledged runtime files older than seven days are reclaimed independently of retained SQLite execution/completion receipts.

HOME, run records, Manager state, code files, snapshots and the media cache are Docker named volumes with no separate size limit; they share the disk with Docker and Bot data. `environment_status.storage` reports the capacity and free space of that shared disk (`shared_disk: true`). An environment that fills the disk makes Bot database writes fail, and the actual error is reported.

The environment joins the `yuki-sandbox-egress` bridge (`yuki-egress0`, IPv6 disabled), which Manager creates when missing. Manager sets rules in the iptables backend Docker uses (the one containing the DOCKER-USER chain): the environment cannot initiate access to the host, private, link-local and other non-public IPv4 destinations; normal public TCP/UDP, including SSH, is available without port allowlists; only replies to Manager's own execd connections are admitted. If Docker uses the nftables firewall backend (no DOCKER-USER), Manager reports `network_guard_unsupported` and does not create the environment; if Manager is not on the host network (for example rootless Docker), it reports `network_guard_missing`. Docker sockets, Bot configuration/databases, QQ credentials and private artifact indexes are not mounted into the environment.

**Proxy.** `YUKI_SANDBOX_PROXY` in `.env` (for example `http://<address>:<port>`, credentials allowed) sets `HTTP_PROXY`/`HTTPS_PROXY` (and lowercase) for programs in the environment. It is unset by default; empty disables it; apply with `docker compose up -d`. The Bot's own proxy is not reused.

- **Allowed**: on every start Manager resolves the proxy (IPv4, on the host network; port 80 for http when omitted) and the `YUKI-PROXY` chain admits TCP to exactly those `address:port` pairs, jumped to from `INPUT` and `DOCKER-USER` ahead of both drops. The proxy may be on the host (bridge gateway or a host address), on the LAN, or on the Colima/Docker Desktop host gateway; every other host and private port stays dropped and the proxy never needs a public port. It must listen on an interface the environment can reach. An unresolvable name leaves Manager ready and reports `proxy.firewall_error=proxy_unresolved`.
- **Applied**: the variables are set only when the environment is created. After a change, `environment_status.proxy.configured` (`.env`) and `.environment` (the running environment) differ and `recreate_required` lists `proxy`. Take a whole-computer snapshot and restore it to recreate with the current setting: HOME, installed software and receipts are kept; dispatched runs end as `environment_restored` and are not replayed. Restores, environment-file rebuilds and rebuilds after a lost container also use the current setting. Running processes keep their variables.
- **Check**: `docker compose exec --user 10001:10001 bot yuki setup environment-check --network [--url URL]` has Manager run one `curl` inside the environment with its own variables (default `https://deb.debian.org/`); the result is returned and kept in `proxy.check`. `stage` is `ok`, `proxy_unresolved`, `proxy_unreachable` (including a firewall drop), `proxy_refused` (for example 407), `proxy_upstream_failed` (5xx from the proxy), `remote_failed` (tunnel up, TLS or target failed), `dns_failed`, `direct_failed` or `proxy_failed`, with curl's exit code, error text, `http_connect`, `http_code` and the connected address. Only https targets separate the proxy and target legs. A not-ready environment answers `environment_unavailable`. Proxy URLs in status, logs and checks carry no credentials.
- **Coverage**: programs that read the standard variables use it (curl, wget, apt, pip, npm, git over https, common Python HTTP libraries, Chromium); programs that open TCP/UDP themselves (ssh, database clients, DNS) do not and go directly to public addresses under the rules above. `NO_PROXY` keeps the image default localhost, 127.0.0.1, ::1.

On a Docker user-defined bridge, gVisor cannot reach Docker's DNS at `127.0.0.11`. Under runsc, write reachable DNS servers into a file in HOME (for example `.config/resolv.conf`, `/home/yuki/.config/resolv.conf` inside the environment) and set `YUKI_SANDBOX_RESOLV_CONF=.config/resolv.conf`; Manager mounts it at `/etc/resolv.conf` when creating the environment. runc uses Docker's DNS directly. When the host goes through a fake-ip proxy (such as a Clash/mihomo TUN), public DNS answers fake addresses in `198.18.0.0/15`, which the firewall drops as non-public; then let the environment use a resolver that returns real addresses (for example a local DNS service inside the environment). See the [gVisor DNS guidance](https://gvisor.dev/docs/user_guide/faq/#dns-doesnt-work-on-a-docker-user-defined-bridge-network-including-docker-compose).

Main entries, automation and subagents use fixed capability contracts. Environment root does not extend person/send/delegation/plugin-domain authorization.

## Installation, profiles and upgrade

### Installation

`install.sh` (`install.ps1` on Windows) does everything in one step: downloads and verifies the release bundle, configures the character and model on first run, selects the profile, determines the runtime, creates the data volumes (`deploy/sandbox/prepare.sh`), pulls images, runs `docker compose up -d`, then runs `yuki setup environment-check` as the Bot's user until the environment is ready. The host needs only Docker and Compose; no systemd unit, venv, loop disk or sync script is installed.

```sh
sh install.sh --dir ~/yuki                       # interactive
sh install.sh --dir ~/yuki --yes --profile lite --answers model.json   # non-interactive
```

`model.json` takes the same configuration input as Desktop: `{"protocol", "base_url", "api_key", "model"}`. Running it again in the same directory upgrades: release files are replaced, while `.env`, data and `docker-compose.override.yml` (put custom changes there) are kept. The volumes are external, so `docker compose down -v` does not delete them. One Docker host runs one Yuki sandbox: a Manager from another Compose project that finds an environment it does not own reports `environment_name_in_use` and does not take it over.

### Profiles

| Setting | `lite` | `headless` | `desktop` |
| --- | --- | --- | --- |
| Environment image | `yuki-environment:<version>` | `yuki-environment:<version>-desktop` | `yuki-environment:<version>-desktop` |
| Browser | None | Headless Chromium | Chromium + Xvnc desktop |
| Memory / additional swap | 512 / 128 MiB | 1024 / 256 MiB | 3072 / 512 MiB |
| CPU / processes | 1 / 256 | 1.5 / 1024 | 2 / 2048 |
| /tmp / /dev/shm | 128 / 64 MiB | 256 / 128 MiB | 512 / 256 MiB |

The installer recommends a profile from the memory Docker reports (below 2 GiB `lite`, 2–4 GiB `headless`, more `desktop`); the user chooses and nothing is blocked. Desktop local deployments default to `desktop`. The `computer` and `browser` tools are declared under all three profiles: under `lite` they return `browser_unavailable`, and under `headless` `computer` returns `display_unavailable`. `environment_status` reports the profile, mode, runtime, installation result and actual limits.

To change profile, edit `YUKI_SANDBOX_PROFILE` in `.env` and run `docker compose up -d`. Moving up, Manager installs the required Debian packages on the original rootFS (the result is written to `programs`; on failure the original installation is kept and retried on the next start). Moving down changes only mode and resources; installed software and browser data are kept. A running desktop service restarts as a new run in the new mode. Memory, swap, CPU and process limits take effect immediately through `docker update`; if Docker refuses, its message is written verbatim to `limits_update_error`. /tmp and /dev/shm take effect only on explicit recreation; pending items are listed in `recreate_required`.

The runtime `YUKI_SANDBOX_RUNTIME` is written at first install as `runsc` or `runc`, depending on whether Docker has registered runsc with `--overlay2=none`, and is kept afterwards; it never switches implicitly from gVisor to runc. If runsc is configured but Docker lacks it, Manager reports `gvisor_unavailable`; if runsc lacks `--overlay2=none`, it reports `gvisor_overlay_unsupported` (otherwise installs inside the environment would not reach the Docker layer and checkpoints would lose software).

Manager installs only packages absent from its provisioning record. Installers run one at a time inside the environment and replace the record atomically after each successful batch. If Manager restarts during an installation, the next installer waits for the previous one to finish before checking for missing packages. Chromium that Yuki has uninstalled stays uninstalled. Desktop capability does not depend on Chromium. Browser actions check for its executable.

### `/workspace` and `/tmp`

`/workspace` is a real directory: the `workspace/` subpath of the HOME volume mounted a second time, so commands that do not follow symlinks, such as `find /workspace`, list its files. It and `/home/yuki/workspace` are two mount points of the same files: `mv` between them copies and deletes, and hard links across them are not possible. `/inputs` and `/work` are still symlinks into HOME.

Older images and snapshots have a symlink at `/workspace` in their rootFS, and the runtime puts the mount on its target. After starting a container, and before any command is dispatched, Manager checks the mount point; if it is not `/workspace`, Manager removes the symlink and restarts the container once. This also applies to restoring an old snapshot. The files are in the HOME volume and are not affected.

`/tmp` is a tmpfs whose scripts and programs can be executed; it is empty after the container is recreated.

### Code files

Yuki's own programs inside the environment (Supervisor, sticker index, desktop services, browser driver, `yuki-computer` and so on; see `persistent.ENVIRONMENT_FILES`) are not in the environment image. On every start Manager writes this version's files into the `yuki-sandbox-code` volume, and the environment mounts each file read-only at its original path. Rewriting in place keeps the inode, so the running environment and old rootFS checkpoints both get current code with each Bot upgrade, without recreation. Docker sets mounts only when a container is created: when a release adds one (`persistent.ENVIRONMENT_MOUNTS`, which includes `/workspace`), Manager takes a snapshot at its next start and recreates the container from it once. HOME and installed software are kept; running commands end as `environment_restored` and are not replayed. If the snapshot fails, the old container keeps running and `recreate_required` lists `environment_files`.

### State and recovery

The execd token and execution receipts live in `jobs.sqlite3` in `yuki-sandbox-state`. If the state volume is lost while the environment still exists, Manager reports `manager_state_missing` and neither generates a new token nor takes over. Each run's `spec.json` and `state` directory live in the environment-writable `/var/lib/yuki-runtime` volume; like the other runtime files, Manager creates them through checked directory FDs that follow no symlink at any level, and writes `spec.json` to a temporary file renamed into place, so a link or hard link the environment planted is never written through. A run whose directory is a symlink is recorded `failed` before dispatch. Reclaiming completed `output-*.log` walks the same checked FDs and skips run or `state` entries that are links or not directories, so it never stats or unlinks a file outside the volume. If Manager recovery fails, it exits with the reason in its log and `restart: unless-stopped` retries; the Bot keeps running and terminal tools report the environment as unavailable.

### Migrating from the host Manager

Old deployments (systemd, loop-mounted ext4, host venv) migrate once, explicitly, with `deploy/sandbox/migrate-host-manager.sh`; the installer refuses when it detects an old environment and points to it. Run the script as root on the Docker host. It confirms there are no active executions, stops and disables the host Manager, `docker commit`s the original environment rootFS as a private checkpoint (if runsc lacks `--overlay2=none`, it first exports the upper layer as in the [Mac migration record](mac-arm64-migration-20261107.md)), copies HOME, run records, the media cache and `jobs.sqlite3` into the matching volumes and points them at that checkpoint, removes the old Squid, internal bridge and related firewall rules, and writes the original configuration into `.env`. The original loop images, databases and container (renamed `yuki-environment-retired`) are kept as they are; after `docker compose up -d` and checking terminals, files, services and network, delete them with `--cleanup`.

Checkpoint images may contain the original execd secret. Keep them as private backups; do not push them publicly.

### Retiring media snapshots

Old intermediary snapshots are retired with the [offline script](../../scripts/retire_media_snapshots.py), auditing a complete stopped copy. By default it only lists candidates; `--apply` retires only snapshots confirmed unreferenced whose ordinary file still holds the same bytes.

## Focused acceptance

- `scripts/sandbox_compose_e2e.py` (CI `sandbox-compose`): installs `lite` with the real installer, calls Manager as the Bot's user, and verifies the terminal, offline Chinese PDF text extraction, public reachability with host and private networks unreachable, the `lite` browser being unavailable, Manager restart keeping the environment and original executions, and `down -v` keeping data; it then switches to `headless`, installs the browser on the original environment and opens a page. Artifact: `test-results/sandbox-compose/steps.json`.
- In the same CI job (runc and runsc), `scripts/sandbox_snapshot_e2e.py` checks `rc.local`, snapshots, restore, retries, rotation, rebuild, the daily check, Chromium data restored with HOME, idle sleep and wake and her session's autostart on `lite`, `headless` and a third `desktop` stage. It also checks that `/workspace` is a real directory on first start, after restoring an old snapshot and after upgrading an old container, that both paths reach the same file, that scripts and compiled programs run from `/tmp`, and that a command the upgrade interrupts has a receipt; artifacts `snapshots-<profile>.json` and `desktop/` screenshots.
- `tests/unit/test_sandbox_profiles.py`: lost state volume, project ownership, runtime checks, profile-change installation and failure, immediate limits and recreation-required items.
- `tests/unit/test_terminal_environment.py`: Manager SQLite, legacy APT non-replay, original rootFS selection, volume mounts, firewall rules and backend selection, no Manager write through a run directory or `spec.json` replaced by a link, and isolated native Supervisor PTY/input/files/background work/explicit timeout.
- Headed desktop: see `tests/integration/test_computer_browser_e2e.py` (CI `desktop-headed`).

These are not production rollout or vendor-execution acceptance.
