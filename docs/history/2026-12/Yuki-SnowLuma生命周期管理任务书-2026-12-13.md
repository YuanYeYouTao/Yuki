# SnowLuma 生命周期管理任务书（2026-12-13，独立复审修订版 v2）

基线：
- `Yuki`：`origin/main` `6536550a`，独立 worktree `/Users/yuanyeyoutao/Developer/personal/Yuki-snowluma-lifecycle`（分支 `feat/snowluma-lifecycle`）
- `Yuki-Desktop`：`origin/main` `4f14263`，独立 worktree `/Users/yuanyeyoutao/Developer/personal/Yuki-Desktop-snowluma-lifecycle`（分支 `feat/snowluma-lifecycle`）
- 隔离约束：不动 `Yuki-Desktop-update-restart`（并行更新器工作）、不动线上服务与真实容器账号数据、不外发消息、不弹出桌面窗口抢焦点（全部无头隔离测试）、不合并、不发布。

---

## 0. 独立任务书复审修订摘要（v1 → v2）

经独立审查者对照两仓源码、测试与 `development-contract.md` 审查，修订以下 12 项关键问题：
- **C1（提权/TOCTOU）**：废弃把可执行脚本写入 `./snowluma-data`（`/root/start.sh` 会对其执行 `chown -R snowluma`）；改用 Compose 命名卷 `snowluma-runtime: {}`（与现有 `sandbox-run: {}` 同模式），`bot` 侧（含 `docker-compose.yml` 与 `docker-compose.local.yml`）读写挂载 `/run/yuki-snowluma-runtime` 原子写出，`snowluma` 侧以 **`:ro`** 只读挂载到 `/usr/local/lib/yuki-snowluma:ro`。
- **C2（隐私重放 `/ai forgetme`）**：重连补拉预去重优先查询 `canonical_event_receipts`（仅有 receipt 而无 keeper `chat_events` 行即代表已处理/已被隐私删除，静默跳过不触发 `receipt_conflict`），并显式跳过 `CommandName.FORGETME` 与高危控制命令重放。
- **H1（首次启用 `/healthz` 降级与停用后误报）**：`src/yuki/health.py` 将 `item.owner["healthy"]` 改为 `item.owner["healthy"] is not False`（与 Watchdog 语义一致，未扫码前 `healthy=None` 不导致 `yuki setup verify` 失败）；停用 SnowLuma 后（`COMPOSE_PROFILES` 无 `snowluma`、无 `SNOWLUMA_VNC_HOST` 且无历史断连）上报 `enabled=False, running=False, healthy=None`。
- **H2（单快照与直接 Registry 兼容）**：`OneBotConnectionMonitor` 仅在配置了 `onebot_access_token` 或 `SNOWLUMA_VNC_HOST` 时注册为 `gateway_health_sources["qq"]`，以 `GatewayConnectionRegistry` 活跃句柄为事实源叠加心跳/状态（不另开 SQLite 宽查询），并支持多账号聚合（任一活跃账号 offline/stalled/stale 即标 `healthy=False`）。
- **H3（subreaper 关闭宽限 < `supervisord` 10s）**：`qq_supervise.py` 收到 `SIGTERM` 后改为最多等待 **6s** → 对全后代子树发 `SIGKILL` → 最多 **2s** 回收 → 清理本 `HOME` 的 `Singleton*` → 退出 0（总计 ≤ 8s < `stopwaitsecs=10`）；明确全后代 `/proc/<pid>/stat` `(pid, ppid)` 递归遍历、启动前处理同 `HOME` 残余孤儿主进程、且仅清理属于本包装器子树死 PID 的 `mojo.<pid>.*.sock`。
- **H4（`disable` 顺序修复）**：先在 `snowluma` 仍属于当前 Compose profile 时优雅 `stop` 并 `rm -f snowluma`，**再**执行 `yuki setup snowluma --disable` 更新 `.env`，最后 `docker compose up -d --no-deps bot`。
- **H5（补拉字段与模型修正）**：使用 `ChatEventModel.occurred_at`（非不存在的 `created_at`）；使用 `OneBotSender(bot, event)`（非缺少 `.bot` 的 `OneBotRouteSender`）；群筛选使用 `CanonicalSpaceModel.enabled` + `SpaceBindingModel.status == "active"` + `SpaceBindingIngestRouteModel(ingest_presence_id == presence_id, paused == False)`，私聊筛选 `IdentityBindingModel.status == "active"` 且当前根 `CanonicalPersonModel.enabled == True`。
- **H6（`event_type` 竞态与 generation 边界）**：补拉保留历史载荷原有 `sub_type`（缺失才默认 `"normal"`/`"friend"`）；预去重按 `(ingress_account_id, transport_namespace, ingress_key)`（不限 `event_type`）及 `ChatEventModel.native_message_id` 双重核对；连接后等待 2s 让在途实时事件落定再补拉；通过 `CanonicalConversationModel.last_generation_change_event_id` / `starts_after_event_id` 查 `ChatEventModel.occurred_at` 得 `/ai new` 边界。
- **M1（Compose 环境变量与无代理探测）**：在 `docker-compose.yml` 的 `snowluma.environment` 显式透传 `SNOWLUMA_MEMORY_SOFT_LIMIT_MIB`、`SNOWLUMA_RESTART_*`；Bot 静默状态 URL 直接从 `/app/data/config/onebot.json` 中 `yuki` 客户端 `url` 推导；`healthcheck.py` 与 `lifecycle_watchdog.py` 禁用环境代理（`ProxyHandler({})`）；`x11vnc` 崩溃恢复复用首次观测到的 `/proc/<pid>/cmdline` 参数，且 `supervisorctl` 显式带 `-c /etc/supervisord.conf`。
- **M2（僵尸 WS 句柄绑定与鉴权）**：将确切 `websocket` 对象绑定到确切 `bot` 句柄（关闭前校验 `adapter.bots.get(self_id) is bot`）；`GET /onebot/v11/snowluma/lifecycle-state` 使用 `hmac.compare_digest` 且未配置 `onebot_access_token` 时恒拒 401；`display_active` 在 `snowluma_display.screen()` `try...finally` 内维护。
- **M3（既有测试兼容）**：`command.py` 用 `getattr(args, "disable", False)`；`LocalBot.state()` 查询 `snowluma` 仍只用 `compose(..., ['ps', ...])` 且容忍缺少 `.env`；单参 `deploy/snowluma.sh <image>` 保持与 `LocalBot.enableSnowLuma` 逐调用一致；`LocalBot.stop()` 与 `Remote.logs()` 仅在 `snowluma` 已启用/存在时传 `snowluma`。
- **L1（桌面端空值与远端状态门控）**：`Platforms.tsx` `summary()` 先判断 `health.healthy === false && health.last_error_category`；SSH 远端启停控件按远端事实 `loginAvailable || health.enabled` 门控而非 `local.data`；明确说明断线期间从未建立过会话的新私聊用户无法通过 `get_friend_msg_history` 主动发现。

---

## 1. 背景与实证根因分析

对照 `Yuki`、`Yuki-Desktop` 与实镜像 `yuki:arm64-snowluma-2.1.1`（及 `YuanYeYouTao/SnowLuma` 源码），五类生命周期问题根因如下：

### 1.1 QQ relaunch 与 supervisor 双进程
- 实镜像 `/etc/supervisord.conf` 中 `[program:qq]`（及 `/root/start.sh` 生成的 `[program:qq-extra-*]`）直接执行 `qq --no-sandbox %(ENV_SNOWLUMA_QQ_FLAGS)s`（`/usr/bin/qq -> /opt/QQ/qq`），`autorestart=true`、`startsecs=3`。
- QQ（Electron）触发 `app.relaunch(); app.exit(0)` 时，新 `/opt/QQ/qq` 脱离原进程组（`setsid()`/双 fork），原主进程退出。`supervisord` 误判退出并立即拉起第二个同 `HOME` QQ 实例：引发双进程抢锁/双 hook 冲突，或新进程命中 `SingletonLock` 秒退致 supervisor `FATAL`；且 `stopasgroup=true` 无法停止 `setsid()` 后的 relaunch 进程。
- 容器重建（新 hostname）或异常崩溃后，持久卷 `/app/.config/QQ/` 残留 `SingletonLock`/`SingletonCookie`/`SingletonSocket`，导致新容器内 QQ 拒绝启动。

### 1.2 健康状态与 OneBot 在线真实性
- 容器层：`docker-compose.yml` 中 `snowluma` 无 `healthcheck`，且 `/root/start.sh` 裸后台启动 `Xvfb`/`fluxbox`/`x11vnc` 无崩溃恢复。
- Bot / OneBot 层：SnowLuma 发送 `meta_event(heartbeat/lifecycle)`（携带 `status.online`、`status.good`、`interval`）与 `notice(bot_status: online/offline)`，Yuki 完全未消费；首次启用未扫码时 `platform_health` 返回 `enabled=False` 致桌面端显示「未设置」；桌面端 `Platforms.tsx` `summary()` 被 `health.connected` 短路而掩盖 `healthy === false` 的异常原因。

### 1.3 独立启停与恢复
- `deploy/snowluma.sh` 仅支持单参 `<image>` 同时重启 `bot snowluma`，缺少独立 `start`/`stop`/`restart`/`disable`/`status`/`logs`。
- `Yuki-Desktop` `LocalBot.start()`/`stop()` 漏管已启用的 `snowluma`，且本地与 SSH 均无独立 SnowLuma 启停/重启/停用入口；`remote.logs()` 不含 `snowluma`。

### 1.4 内存管控与安全定期重启
- `docker-compose.yml` 中 `snowluma` 无内存上限，缺少进程 RSS 监控、定期维护重启及 VNC/消息静默安全闸门。

### 1.5 断线漏消息与重消息
- SnowLuma `WsClientAdapter.onEvent()` 在断连期间直接丢弃事件；Yuki `_render_snowluma_config()` 硬编码 `reconnectIntervalMs: 30000`；Uvicorn 默认 `ws_ping_interval=20s, ws_ping_timeout=20s` 致半开连接残留最长 40s 引发重连被 `1008 provider_conflict` 拒绝；重连后未通过既有 `CORE_ONEBOT_ACTIONS`（`get_group_msg_history`/`get_friend_msg_history`）补拉断线窗口遗漏消息。

---

## 2. 架构设计方案（修订版）

### 2.1 运行时载荷交付（只读命名卷，零提权/零宿主挂载漂移）
- 在 `docker-compose.yml` 新增顶层 Compose 局部命名卷 `snowluma-runtime: {}`（同 `sandbox-run: {}`）：
  - `bot`（在 `docker-compose.yml` 与 `docker-compose.local.yml` 均配置）读写挂载 `snowluma-runtime:/run/yuki-snowluma-runtime`；
  - `snowluma` 只读挂载 `snowluma-runtime:/usr/local/lib/yuki-snowluma:ro`。
- `src/yuki/deployment_setup/snowluma_runtime.py` 提供纯 Python 物化函数 `materialize_snowluma_runtime(directory: Path)`，原子写入 `entrypoint.sh`、`qq_supervise.py`、`lifecycle_watchdog.py`、`healthcheck.py`（`0755`/`0644`）。
- `scripts/start.sh` 在 `bot` 启动时（启用 `snowluma` profile 或任何启动前均可直接执行，零成本）调用 `yuki render-snowluma-config` 同步写入 `/run/yuki-snowluma-runtime`（不依赖 `snowluma` profile 是否后续变更，保证卷内脚本始终最新且 `root:root` 只读于 `snowluma`）。
- `snowluma` 容器 `command` 执行：
  ```sh
  if [ -x /usr/local/lib/yuki-snowluma/entrypoint.sh ]; then
    exec /usr/local/lib/yuki-snowluma/entrypoint.sh
  fi
  if [ -f /opt/noVNC/utils/novnc_proxy ]; then
    ln -sf /bin/true /opt/noVNC/utils/novnc_proxy
  fi
  exec /root/start.sh
  ```
- `entrypoint.sh`（作为 root 运行，读取 `:ro` 卷，不可被 `snowluma` UID 1000 篡改）：
  1. 禁用 `/opt/noVNC/utils/novnc_proxy`；
  2. 安装 `/usr/local/bin/qq` 符号链接指向 `/usr/local/lib/yuki-snowluma/qq_supervise.py`（`$PATH` 中 `/usr/local/bin` 优先于 `/usr/bin/qq`）；
  3. 生成 `/etc/supervisor/conf.d/yuki-lifecycle.conf`（`[program:yuki-lifecycle]`，调用 `python3 /usr/local/lib/yuki-snowluma/lifecycle_watchdog.py`）；
  4. `exec /root/start.sh`。

### 2.2 QQ Subreaper 包装器（`qq_supervise.py`）
- 启动流程：
  1. 解析真实 QQ 可执行文件（`SNOWLUMA_REAL_QQ_BIN` 或 `/opt/QQ/qq`，回退 `/usr/bin/qq` 并排除自身 `realpath`）；
  2. 扫描 `/proc` 查找同 `HOME` 存活主 QQ 进程（可执行路径匹配且 cmdline 不含 `--type=`、状态非 `Z`）：若存在上次异常残留孤儿，先向其发 `SIGTERM`（最多等 3s 后 `SIGKILL`）确保单实例；随后清理 `$HOME/.config/QQ/SingletonLock`、`SingletonCookie`、`SingletonSocket`；
  3. 调用 `libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)`；
  4. 启动真实 QQ 子进程并透传参数，记录受管 PID 集合。
- 运行期监控循环：
  1. 循环 `waitpid(-1, WNOHANG)` 回收所有退出子进程（无僵尸），收集退出 PID；
  2. 递归遍历 `/proc/<pid>/stat` `(pid, ppid)` 找出当前包装器 PID 的**全部非僵尸后代**，筛出存活主 QQ 进程（不含 `--type=`）；
  3. 原主 QQ 退出但后代中已有新主 QQ（`app.relaunch()`，含 `setsid()` / 双 fork）→ 收养并记录 `qq_relaunch_adopted`，继续运行，`supervisord` 绝不拉起第二实例；
  4. 无存活主 QQ 时：若退出码为 0 给予 2.0s relaunch 过渡窗轮询，若非零给予 0.5s；仍无主 QQ 则终止全部剩余辅助后代（`--type=*`），清理仅属于本包装器已退出 PID 的 `$SNOWLUMA_HOOK_RUNTIME_DIR/mojo.<pid>.*.sock`，按原退出码退出交由 `supervisord` 重启。
- 优雅停止（收到 `SIGTERM`/`SIGINT`）：
  1. 向当前全部存活后代发送 `SIGTERM`；
  2. 最多等待 **6.0s**（严格低于 `supervisord` 默认 `stopwaitsecs=10`）；
  3. 对仍存活后代发 `SIGKILL`，最多 **2.0s** 回收；
  4. 清理本 `HOME` 的 `Singleton*` 锁与已退出后代的 `mojo.<pid>.*.sock`，退出 0（总耗时 ≤ 8s）。

### 2.3 容器健康检查与 Bot 侧 OneBot 在线健康
- **容器 `HEALTHCHECK`**（`docker-compose.yml` `interval: 15s, timeout: 5s, retries: 5, start_period: 30s`）：
  - 执行 `python3 /usr/local/lib/yuki-snowluma/healthcheck.py`（禁用代理 `ProxyHandler({})`）：
    1. `supervisorctl -c /etc/supervisord.conf status` 中 `snowluma`、`qq` 及全部已配置 `qq-extra-*` 均为 `RUNNING`；
    2. X11 套接字 `/tmp/.X11-unix/X<N>` 存在且 TCP `5900` 处于 `LISTEN`；
    3. `http://127.0.0.1:${SNOWLUMA_WEBUI_PORT:-5099}/api/auth/state`（或 `/robots.txt`）返回 HTTP 200；
    4. 按 `HOME` 统计存活主 QQ 进程数均 `== 1`（不存在双主进程）。
  - 未扫码登录 QQ（OneBot 尚未连接）视为正常健康容器。
- **Bot 侧 `OneBotConnectionMonitor`（`src/yuki/adapters/onebot/lifecycle.py`）**：
  - 维护 per-handle 运行态：`bot`、绑定的确切 `websocket`、`self_id`、`connected_at`、`last_activity_at`、`last_heartbeat_at`、`heartbeat_interval_ms`、`online`、`good`、`last_success_at`；以及 per-`self_id` 的 `disconnected_at` 与全局 `in_flight_count`、`last_message_activity_at`、`display_active_count`（由 `snowluma_display.screen()` `try...finally` 维护）。
  - 消费 OneBot 事件（在 `src/yuki/plugins/ai_chat/metadata.py` 挂载 `on_metaevent` 与 `bot_status` `on_notice`，以及在 `matcher.py` / `sender.py` 追踪 `in_flight_count` 与活跃时间）：
    - `meta_event` (`lifecycle` / `heartbeat`) 更新 `online`、`good`、`interval`、`last_heartbeat_at`、`last_success_at`；
    - `notice` (`notice_type="bot_status"`, `sub_type="online"|"offline"`) 更新 `online`。
  - 后台心跳巡检任务（随 `ApplicationContainer.start()` / `close()` 启停）：
    - 对静默超过 `max(75s, 2.5 * interval)` 的连接发起 5s 超时 `get_status` 探测；成功则刷新 `online/good/last_heartbeat_at`；失败/超时且确认 `adapter.bots.get(self_id) is bot`（校验确切句柄防竞态）则关闭死 `websocket(1001, "heartbeat_timeout")`，释放 `ProviderConnectionGuard` 与 `GatewayConnectionRegistry`。
  - 健康源投影：仅在 `settings.onebot_access_token` 非空或 `snowluma_display.configured()` 时注册为 `gateway_health_sources["qq"]`，**以 `GatewayConnectionRegistry` 为活跃句柄真值源**叠加监控遥测（不开额外 DB 宽查询）：
    - 有活跃 `qq` 连接：多账号聚合——任一账号 `online is False` → `healthy=False, last_error_category="qq_offline"`；任一 `good is False` → `healthy=False, last_error_category="snowluma_receive_stalled"`；任一心跳过期 → `healthy=False, last_error_category="heartbeat_stale"`；否则 `healthy=True, last_error_category=None`。
    - 无活跃 `qq` 连接：
      - 若 `snowluma_configured`（`COMPOSE_PROFILES` 含 `snowluma` 或 `SNOWLUMA_VNC_HOST` 非空）：曾断连 → `enabled=True, running=False, healthy=False, last_error_category="disconnected"`；首次刚启用尚未连接过 → `enabled=True, running=False, healthy=None, last_error_category=None`（等待登录）。
      - 若非 `snowluma_configured`（如已 `disable`）：曾在本进程断连 → `enabled=True, running=False, healthy=False, last_error_category="disconnected"`；否则 → `enabled=False, running=False, healthy=None, last_error_category=None`。
  - `src/yuki/health.py`：
    - `status="ok"` 条件将 `item.owner["healthy"]` 修正为 `item.owner["healthy"] is not False`（与 Watchdog 一致，不因 `healthy=None` 误判降级）；
    - `onebot_connected = bool(gateways["qq"].connected and gateways["qq"].healthy is not False)`；`gateways["qq"]` 保持 `{enabled, running, healthy}` 三键。
  - **Bot 内部静默状态端点**：`GET /onebot/v11/snowluma/lifecycle-state`，使用 `hmac.compare_digest` 校验 `Authorization: Bearer <ONEBOT_ACCESS_TOKEN>`（token 未配置时恒拒 401），返回 `{connected, online, good, in_flight_count, quiet_seconds, display_active}`。
  - **Uvicorn WebSocket keepalive**：`src/yuki/main.py` 传入 `ws_ping_interval=10.0, ws_ping_timeout=10.0`。

### 2.4 内存管控与安全定期重启（`lifecycle_watchdog.py` + Compose）
- `docker-compose.yml` 为 `snowluma` 增加：
  - `mem_limit: ${SNOWLUMA_MEMORY_LIMIT:-4g}`（设 `0` 表示不设硬上限）；
  - `environment` 透传：`SNOWLUMA_MEMORY_SOFT_LIMIT_MIB`（默认 `2048`）、`SNOWLUMA_RESTART_INTERVAL_HOURS`（默认 `24`）、`SNOWLUMA_RESTART_QUIET_SECONDS`（默认 `120`）、`SNOWLUMA_RESTART_MAX_DEFER_SECONDS`（默认 `1800`）、`SNOWLUMA_RESTART_COOLDOWN_SECONDS`（默认 `600`）。
- `lifecycle_watchdog.py`（每 15s 一轮，禁用代理）：
  1. 首次健康时从 `/proc/<x11vnc_pid>/cmdline` 记录真实 `x11vnc` 启动命令；后续若 `x11vnc` 退出且 `Xvfb` 仍活则以原参数恢复；若 `Xvfb` 退出则停止 `supervisord` 交由 Docker 重建恢复。
  2. 累加全部 `qq`（及其子进程）与 `snowluma` 进程 `VmRSS`（排除 page cache）；连续 3 次超过 `SNOWLUMA_MEMORY_SOFT_LIMIT_MIB`（>0）且超过冷却期触发待重启 `memory_soft_limit`；距上次启动/重启满 `SNOWLUMA_RESTART_INTERVAL_HOURS`（>0）触发待重启 `periodic`。
  3. 安全闸门：
     - 查 `/proc/net/tcp` & `/proc/net/tcp6` 本地端口 `5900` 是否有 `ESTABLISHED` 连接 → 有则绝不重启；
     - 从 `/app/data/config/onebot.json` 的 `yuki` `wsClients` 项解析 Bot HTTP 地址（`ws(s)://...` → `http(s)://.../onebot/v11/snowluma/lifecycle-state`）与 `accessToken`，请求 Bot 静默状态（3s 超时）：`display_active=true` 或 `in_flight_count > 0` 则顺延；`quiet_seconds < SNOWLUMA_RESTART_QUIET_SECONDS` 且未超 `SNOWLUMA_RESTART_MAX_DEFER_SECONDS` 则顺延；Bot 不可达时降级仅核本地 VNC 空闲。
  4. 安全有序重启：`supervisorctl -c /etc/supervisord.conf stop snowluma` → `stop qq`（及 `qq-extra-*`）→ 清理死 `mojo.*.*.sock` → `start qq`（及 `qq-extra-*`）→ 等 2s → `start snowluma`，更新状态文件 `/tmp/yuki-snowluma-lifecycle.json`。

### 2.5 断线漏重消息修复（`OneBotReconnectCatchup` + 去重保障）
- `_render_snowluma_config()` 默认 `reconnectIntervalMs` 改为 `int(os.getenv("SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS", "5000"))`（并保留非 `yuki` 客户端）。
- `src/yuki/adapters/onebot/catchup.py`（由 `on_bot_connect` 绑定 Presence 后异步调度，按 `presence_id` 串行化、可随 disconnect/close 取消，**绝不在 SQLite 写事务内调用 OneBot API**）：
  1. 连接后等待 2s（测试可配置 `settle_seconds`）让在途实时推送先落账；
  2. 计算补拉起点 `since`：
     - 有本进程 `disconnected_at` → `disconnected_at - 30s`；
     - 冷启动首次连接 → 查该 Presence 在 `chat_events` 的 `max(occurred_at)`；无任何历史事件（全新部署）直接返回不补拉；否则 `max(last_occurred_at - 30s, now - max_age)`（`ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS` 默认 `3600`，`0` 关闭）。
  3. 纯读会话查询该 Presence 的候选会话：
     - 群：`SpaceBindingIngestRouteModel(ingest_presence_id == presence_id, paused == False)` JOIN `SpaceBindingModel(status == "active", platform == "qq")` JOIN `CanonicalSpaceModel(enabled == True)`；
     - 私聊：`CanonicalConversationModel(kind == "private")` JOIN `IdentityBindingModel(status == "active", platform == "qq")` 且当前根 `CanonicalPersonModel.enabled == True`（按该会话最新事件时间倒序上限 50；注明断线期间从未建立过会话的新私聊用户无法经 `get_friend_msg_history` 主动发现）；
     - 同时读取每个会话的 `/ai new` generation 边界时间（通过 `last_generation_change_event_id` / `starts_after_event_id` 查 `ChatEventModel.occurred_at`）。
  4. 逐会话调用 `get_group_msg_history(group_id=int(gid), count=20)` / `get_friend_msg_history(user_id=int(uid), count=20)`（单会话失败记日志跳过，不中断其余会话），按 `time` 升序过滤：
     - 跳过无有效 `message_id`、自发消息（`str(user_id) == str(bot.self_id)`）、`occurred_at < max(since, generation_floor)`；
     - 保留载荷原 `sub_type`（仅缺失时群默认 `"normal"`、私聊默认 `"friend"`），构造成标准 OneBot `GroupMessageEvent` / `PrivateMessageEvent` 经 `normalize_event()` 投影；
     - 跳过 `CommandName.FORGETME`（永不重放隐私删除指令）；
     - **只读预去重**：查 `CanonicalEventReceiptModel`（按 `ingress_account_id` + `transport_namespace` + `ingress_key`，不限 `event_type`，含已隐私删除的 receipt）与 `ChatEventModel.native_message_id`——已存在即跳过；
     - 未存在则送入 `container.processor.handle(inbound, OneBotSender(bot, event))`；若并发竞态触发 `CanonicalIdentityError("receipt_conflict")` 且此时 receipt 已落账则静默视为已去重。

### 2.6 独立启停与跨仓控制（`Yuki` + `Yuki-Desktop`）
- **`Yuki`**：
  - `yuki setup snowluma` 增加 `--disable`（`command.py` 使用 `getattr(args, "disable", False)` 兼容旧测试）；`disable_snowluma()` 移除 `COMPOSE_PROFILES` 中的 `snowluma`、清空等于 `"snowluma"` 的 `SNOWLUMA_VNC_HOST`，保留 `SNOWLUMA_IMAGE`、`ONEBOT_ACCESS_TOKEN`、`SNOWLUMA_VNC_PASSWORD` 及全部 `./snowluma-*` 数据目录。
  - `_validate_gateway_configuration()` 校验新增 `SNOWLUMA_MEMORY_*` / `SNOWLUMA_RESTART_*` / `SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS` 参数合法性。
  - `deploy/snowluma.sh`：
    - 单参非子命令（`<image>`）保持与 `LocalBot.enableSnowLuma` 逐调用一致的两条 Compose 命令；
    - 子命令 `enable <image>`、`start`（`up -d --no-deps snowluma`）、`stop`（`stop snowluma`）、`restart`（`up -d --no-deps --force-recreate snowluma`）、`disable`（先优雅 `stop` + `rm -f snowluma`，再 `yuki setup snowluma --disable`，再 `up -d --no-deps bot`）、`status`（只读 JSON/摘要）、`logs [N]`。
- **`Yuki-Desktop`**：
  - `src/main/local-bot.ts`：
    - 解析 `.env`（不存在时容错返回未启用）识别 `snowluma` profile；
    - `start()` 在启用 `snowluma` 时跟随拉起 `snowluma`（不阻塞 `bot`）；`stop()` 在启用/存在 `snowluma` 时一并停止 `snowluma`（未启用时不传 `snowluma` 避免 `no such service`）；
    - `state()` 补充 `snowluma?: { configured: boolean; enabled: boolean; running: boolean; health?: string }`，Compose 查询只使用 `compose(..., ['ps', ...])` 兼容既有测试；
    - 新增 `startSnowLuma()`、`stopSnowLuma()`、`restartSnowLuma()`、`disableSnowLuma()`（顺序与 `deploy/snowluma.sh` 严格一致）。
  - `src/main/remote.ts` + `src/shared/snowluma.ts` + `src/shared/ssh.ts`：
    - 新增 `snowLumaAction(id, action)` 执行 `cd <dir> && <sudo>sh deploy/snowluma.sh <action>`；
    - `logs(id)` 在 `snowluma` 容器存在时附加其日志（未启用时不报错）。
  - `src/renderer/views/Platforms.tsx` + 三语 locales：
    - 修复 `summary()`：先判断 `if (health.healthy === false && health.last_error_category) return errorText(t, health.last_error_category)`，新增 `qq_offline`、`snowluma_receive_stalled`、`heartbeat_stale`、`disconnected` 三语译文；
    - 在 `here || overSsh` 的 SnowLuma 设置弹窗中（本地按 `local.data?.snowluma?.enabled || loginAvailable`，远端按 `loginAvailable || health.enabled`）提供独立「启动 / 停止 / 重启 / 停用」操作，不改变 URL-only 模式与视觉结构。

---

## 3. 先行失败用例清单（写代码前冻结）

- **F1（QQ relaunch 与双进程）**：F1.1 `setsid()` relaunch 不产双进程/不 `FATAL`；F1.2 连续两次 relaunch 正常收养无僵尸；F1.3 真崩溃清理 `--type=*` 辅助子进程与本子树死 `mojo.<pid>.*.sock`；F1.4 `SIGTERM` 终止 `setsid()` relaunch 后代且总耗时 < 10s 并清锁；F1.5 残留异主机 `SingletonLock` 与残余同 `HOME` 孤儿恢复；F1.6 多账号 `HOME` 隔离不互杀。
- **F2（健康与 OneBot 在线）**：F2.1 `qq`/`snowluma`/`x11vnc` 异常或同 `HOME` 双主进程时 `healthcheck.py` 判不健康；F2.2 未扫码登录时 `healthcheck.py` 判健康且 `/healthz` 不因 `healthy=None` 降级；F2.3 `online=false` / `bot_status offline` 上报 `qq_offline` 且 `onebot_connected=false` 且桌面端不被 `connected` 掩盖；F2.4 `good=false` 上报 `snowluma_receive_stalled`；F2.5 心跳超时探活失败后按确切句柄关闭死 WS 释放冲突占位（不误关新连接）；F2.6 保持 #785 鉴权与拒绝重复活跃连接契约；F2.7 停用 SnowLuma 后不永久误报 `disconnected`，App-only 部署 `qq.enabled=false`。
- **F3（独立启停与恢复）**：F3.1 `start`/`stop`/`restart` 不触碰 `bot`/`manager`；F3.2 `disable` 先优雅停删 `snowluma` 再改 `.env`、保留 `./snowluma-*` 数据与其他 profile；F3.3 `LocalBot.start()`/`stop()` 对已启用 `snowluma` 同步启停、对 App-only 不报错；F3.4 本地与 SSH 独立操作项目/转义/命令正确；F3.5 单参 `deploy/snowluma.sh <image>` 与 `LocalBot.enableSnowLuma` 逐调用一致且 `test_deployment_setup.py` / `platforms.test.ts` 全绿。
- **F4（内存与安全定期重启）**：F4.1 `mem_limit` 支持默认 `4g` 与 `0`（不限）且 `snowluma-runtime` 卷在两份 Compose 均配置（`snowluma` 侧 `:ro` 防提权）；F4.2 VNC 5900 活跃或 Bot `display_active`/`in_flight_count > 0`/未满静默窗时顺延重启；F4.3 连续超软阈值或周期到期且空闲时按 `stop snowluma → stop qq → start qq → start snowluma` 顺序重启且受冷却期防抖；F4.4 `/onebot/v11/snowluma/lifecycle-state` 恒定时间鉴权，无 token 拒 401；F4.5 `x11vnc` 崩溃按原参数恢复、`Xvfb` 崩溃干净退出交 Docker 恢复。
- **F5（断线漏重消息）**：F5.1 `render-snowluma-config` 写 `reconnectIntervalMs=5000` 且保留非 `yuki` 客户端；F5.2 断线期间群/私聊新消息重连后经 `OneBotSender` 补拉入账并处理；F5.3 断线前旧消息、已实时入账消息（含 rkey URL 差异）、已隐私删除 receipt 均不重放/不抛 `receipt_conflict`；F5.4 并发实时+补拉同 `message_id`（含不同 `sub_type`）零重复入账与回复；F5.5 自发消息、未启用/暂停/非本 Presence 群、`/ai new` 前消息、`/ai forgetme` 命令、全新无历史 Presence 均不被误补拉；F5.6 单会话 `get_*_msg_history` 失败不阻塞其他会话或断连。

---

## 4. 无头隔离 E2E 验证与 Artifact 计划

严格无桌面弹窗（不抢用户焦点）、零线上接触、零真实 QQ 账号数据、零外发消息：
1. **真实 Docker 隔离 E2E（使用 `yuki:arm64-snowluma-2.1.1` 镜像 + 隔离临时目录 + 受控模拟 QQ，无真实账号）**：验证 `snowluma-runtime:ro` 权限隔离、QQ `setsid()` relaunch 防双进程、`SIGTERM` 8s 内全回收、残留 `SingletonLock` 恢复、`healthcheck.py` 正常/故障/双进程检测、`lifecycle_watchdog.py` VNC 顺延与安全有序重启、`deploy/snowluma.sh` 独立启停/停用保数据。产出 JSON artifact。
2. **真实 ASGI + SQLite + 模拟 OneBot 反向 WS 隔离 E2E（Yuki）**：验证 #785 鉴权/冲突、心跳/离线/停滞/僵尸释放、`lifecycle-state` 鉴权与静默计数、断线补拉 + 并发去重 + `/ai forgetme` 隐私保护 + `/ai new` generation 边界 + Compose/Release 校验。产出 JSON artifact。
3. **Yuki-Desktop 无头隔离验证**：`npm run typecheck`、`npm run lint`、`npm run build`、Vitest 全量含扩展的 `platforms.test.ts`（含与真实 `Yuki-snowluma-lifecycle/deploy/snowluma.sh` 逐调用核对、本地启停跟随、独立启停/停用、SSH 命令、无 `.env` 容错、SnowLuma `summary()` 错误优先级验证）并产出 JSON artifact；因 macOS 上 Electron Playwright 套件会弹出可见桌面窗口抢焦点，本轮遵守“禁止弹窗抢焦点”约束不启动有头 Electron GUI 窗口，在未测项中明确列明。
