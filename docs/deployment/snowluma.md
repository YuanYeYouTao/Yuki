# SnowLuma Provider 部署（自备镜像）

Yuki 不再支持 NapCat，当前附带的 QQ/OneBot v11 Provider 为 SnowLuma。QQ 不默认安装。现有 GatewayProvider、
Catalog、Registry 与 OneBot 合同继续保留，其他网关实现沿这些既有接口接入，无需新建抽象层。
Yuki 的 Presence、Conversation、Memory 和路由保存在 Bot 自己的身份与数据层，不属于任何 Provider。
更换网关实现不复制业务 owner、重置会话或迁移记忆。

## 启用

SnowLuma 上游已停止公开维护，原公开镜像已无法拉取。Yuki 不发布、不转存 SnowLuma 镜像，也不以
第三方转存作为默认来源。准备一个你自己能拉取的镜像（平台 amd64/arm64 与内容由你负责），在部署目录运行：

```bash
sh deploy/snowluma.sh registry.example.com/you/snowluma:your-tag
```

它在 `.env` 中把 `snowluma` 加入 `COMPOSE_PROFILES`（保留其他扩展 profile），写入 `SNOWLUMA_IMAGE`
与 `SNOWLUMA_VNC_HOST=snowluma`，首次启用时生成 `ONEBOT_ACCESS_TOKEN` 与 `SNOWLUMA_VNC_PASSWORD`，
然后执行 `docker compose up -d bot snowluma`。重复运行只换镜像，已有 token 与密码不变；`.env` 保持
原属主与 0600 权限。部署叠加了其他 Compose 文件时，用 `COMPOSE_FILE` 指定，例如本机部署：
`COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml sh deploy/snowluma.sh <镜像>`。
Yuki Desktop 在本机或经 SSH 启用 SnowLuma 时运行的就是这一条命令。

写入由 Bot 镜像里的 `yuki setup snowluma --deployment-root <目录> --image <镜像>` 完成，与交互
`yuki setup` 聊天平台页选择 SnowLuma 写入同样的值。同一个 QQ 只能有一条活动连接，Adapter 与 Registry
会拒绝重复连接，新连接不会挤掉旧连接。Adapter 先核 `ONEBOT_ACCESS_TOKEN` 再占用账号，没有正确
token 的连接直接因 token 被拒，不占用账号，也不会因账号已在线而得到不同的拒绝结果。

Desktop 的「QQ 登入」只在 Bot 环境显式配置了 `SNOWLUMA_VNC_HOST` 时出现。SnowLuma 部署在别处时，
不运行上面的脚本，在 `.env` 写它的 VNC 地址 `SNOWLUMA_VNC_HOST` 与 `SNOWLUMA_VNC_PORT`（默认 5900），
反向 WebSocket 连到 Bot 的 `/onebot/v11/snowluma/ws` 并使用同一个 `ONEBOT_ACCESS_TOKEN`。

## 首次登录

SnowLuma 启动后：

1. 在已配对管理员的 Yuki Desktop 打开电脑窗口，选择 **QQ 登入**。
2. 在 QQ 窗口扫码登录。
3. 打开 `http://127.0.0.1:5099` 检查 SnowLuma WebUI 与账号状态。
4. 按界面要求自行阅读并确认 SnowLuma、QQ 的协议和隐私事项。Yuki 安装器不会代替操作者接受。
5. 运行只读契约检查：

   ```bash
   docker compose exec bot yuki gateway doctor --provider snowluma
   ```

doctor 只报告 Yuki 依赖的 OneBot v11 核心 action、反向 WebSocket 路径和静态能力合同，不发送
消息、不调用 Provider 私有 API，也不读取 token、Cookie 或 QQ 登录数据。实际连接的 Provider、
ConnectionGeneration 和能力会由运行时 Registry 投影给控制面。

## QQ 画面与 WebUI

QQ 与 Yuki 沙箱各有自己的画面。桌面窗口通过 Yuki 的认证连接查看 QQ 登录码，选择接管后可操作 QQ，
关闭查看或切换屏幕会结束这次 QQ 输入授权。Bot 连接 `SNOWLUMA_VNC_HOST:SNOWLUMA_VNC_PORT`
（附带服务为 `snowluma:5900`），并用 `SNOWLUMA_VNC_PASSWORD` 认证。Yuki 的 Compose 模板在启动镜像时禁用独立的 noVNC 网页转发；
容器内也不再监听 6081。QQ 的虚拟显示与 x11vnc 继续运行，原生 VNC 不发布到宿主。
5099 管理 WebUI 继续由 `SNOWLUMA_WEBUI_BIND_ADDRESS` 和 `SNOWLUMA_WEBUI_HOST_PORT` 控制。

## 旧部署配置处理

安装器不会替换已有的 managed Compose 文件，环境合并也会保留未知字段。仅删除源码模板、
重新运行安装器，不会从旧部署的 Compose 或 `.env` 中清除 NapCat 支持。

按[3.9.0 升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v3.9.0/docs/upgrade-3.9.0.md#旧-napcat-部署配置)，先确认实际项目与全部 Compose
覆盖文件，再用既有配置编辑方式去掉旧 `napcat` service、专属挂载、`NAPCAT_*` 环境项及
`COMPOSE_PROFILES` 中的 `napcat`。其他扩展 profile、共享 social transfer 和 SnowLuma 配置须保留。
旧 `data/setup/gateway-action.json` 没有执行消费者，核对目录后可以清理该遗留标记；它不是待执行
的切换或恢复任务。

若实际部署仍运行旧网关，停用前单独核对容器、QQ 账号和授权范围，确认旧连接已从 Registry 注销
后再连接同一 QQ。配置编辑不等于容器已停止，也不自动取得删除 QQ HOME、备份或插件的授权。
保留历史 `ingress_provider` 和内部身份；重新连接只改变连接事实，不复制记忆或重建业务 owner。

## SnowLuma 多账号

一个 SnowLuma 容器可以运行多个不同 QQ；为每个额外账号配置独立 HOME，例如：

```dotenv
SNOWLUMA_EXTRA_QQ_HOMES=/app/qq-accounts/qq-b,/app/qq-accounts/qq-c
SNOWLUMA_SHM_SIZE=2gb
```

这些路径必须位于 `/app/qq-accounts/` 下，且不能重复。每个 HOME 对应一个 QQ，不能让多个 QQ
共享 HOME。多账号会显著增加内存占用，至少把默认 1 GB 共享内存提高到 2 GB，并按实际账号数
继续评估。

## 独立启停和可选维护

附带的 `snowluma` 服务可以独立启动、停止或重建。这三个操作不会重启 `bot` 和 `manager`。

```bash
sh deploy/snowluma.sh start      # 仅启动 snowluma
sh deploy/snowluma.sh stop       # 仅停止 snowluma（Bot 与沙箱继续运行）
sh deploy/snowluma.sh restart    # 仅重建/重启 snowluma
sh deploy/snowluma.sh disable    # 从 .env 停用，停删 snowluma 后刷新 Bot，保留 QQ 数据与凭据
sh deploy/snowluma.sh status     # 只读查看容器、supervisor、QQ 进程数与内存 RSS
sh deploy/snowluma.sh logs 200   # 查看 snowluma 日志
```

`disable` 先运行 Bot 的 `yuki setup snowluma --disable`。旧版不支持该命令或写入失败时，现有容器继续运行。配置写入成功后，显式选中 `snowluma` profile 停删容器，再让 Bot 读取新配置。中途失败可在纠正故障后重试，停用过程不删除数据卷。

Bot 将监管脚本写入共享卷 `snowluma-runtime`，由 SnowLuma 只读挂载。无需修改或转存 SnowLuma 镜像。

- **QQ relaunch 单进程监管**：`/usr/local/bin/qq` subreaper 包装器收养 QQ 内部 `relaunch`（含 `setsid()`），避免 `supervisord` 误判退出拉起双进程或进入 `FATAL`，并在启动与停止时按 `HOME` 清理残留 `SingletonLock` 与死 hook 套接字。
- **容器健康与 OneBot 在线投影**：`snowluma` 配置只读 `HEALTHCHECK`（核查 `supervisord`、`qq`/`snowluma`、X11、`x11vnc`、WebUI 与单主 QQ 进程，未扫码登录前视为正常容器）；Bot 侧消费 OneBot `heartbeat`/`lifecycle`/`bot_status` 并在心跳超时探活失败后按确切句柄释放僵尸连接，向 `/healthz`、`/admin/v1/health`、`/admin/v1/platforms` 与 Yuki Desktop 真实反映在线、离线或接收停滞状态。
- **内存上限** 由 `SNOWLUMA_MEMORY_LIMIT` 控制，默认 `4g`，设为 `0` 不限。Docker 硬限制与下述可选维护相互独立。

### 自动重启

按内存和按时间重启默认都关闭。需要时可分别将 `SNOWLUMA_MEMORY_SOFT_LIMIT_MIB` 设为正的 MiB 数，或将 `SNOWLUMA_RESTART_INTERVAL_HOURS` 设为正的小时数。设回 `0` 即可关闭对应触发条件。更改部署配置后重建 SnowLuma 容器使其生效。

只有 QQ 和 SnowLuma 的进程 RSS 持续达到指定值，或周期已到，才检查空闲状态。VNC 仍有人连接、Bot 无法报告空闲状态、桌面登录画面仍打开、存在在途操作或静默时间不足时均推迟。默认静默 `120` 秒（`SNOWLUMA_RESTART_QUIET_SECONDS`），两次尝试间默认冷却 `600` 秒（`SNOWLUMA_RESTART_COOLDOWN_SECONDS`）。旧的 `SNOWLUMA_RESTART_MAX_DEFER_SECONDS` 不再生效。维护会依次停 SnowLuma、停 QQ、启动 QQ、启动 SnowLuma，期间 QQ 连接会短暂中断。重新登录与消息恢复取决于实际账号和网关。任何启停命令返回失败都会记录 `restart_failed`，不会增加成功次数。成功次数只说明监管进程接受了这次启停，QQ 是否在线仍需查看 OneBot 状态。

### 断线期间的消息

反向 WebSocket 默认每 5 秒重连一次（`SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS`）。连接恢复后，Bot 按当前接收账号，对已启用且未暂停的 QQ 群和最多 50 个近期私聊，各请求一次最近 20 条历史消息。只有可寻址的数字群号和 QQ 号参与补拉，缺少有效号码的历史记录不占私聊名额。群名不能代替群号探测成员资格，原有归属保持不变。即使路由检查报错，仍在线且已绑定的连接也会尝试补拉。若 WebSocket 一直连接，QQ 重新上线或恢复接收也会触发补拉。

Bot 冷启动时以启动前已入账的最后消息时间为准。启动后实时收到的新消息不会缩短这次回看范围。补拉期间再次掉线，重连后会继续从最早未完成的断线时段查起。`ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS` 默认 `3600`，控制回看的最早时间，设为 `0` 可关闭。新私聊对方尚无历史时无法由此发现。繁忙会话可能超过单页范围，无法保证补齐全部漏信。

补拉核实来源与当前会话边界，跳过已处理消息、已删除内容的回执和 `/ai forgetme`。历史消息与实时推送并发到达时，共用原入账事务和发送资格。

## 故障恢复

- 不同 QQ 往返切换后，如果旧群没有响应，先区分群 `enabled` 设置与路由 `paused` 状态。无需按
  两账号共同群交集删除或关闭旧群；账号不在该群时保持不可达即可。历史暂停可由超管在目标群
  单独发送 `/ai on` 恢复，不能用普通聊天自动解除管理员暂停。恢复会检查当前账号确实在群内，
  有多个候选且无法确定接入账号时拒绝抢占。不会清空 Conversation、公共 compact 检查点或 Memory。
- 查看状态：`docker compose ps --all bot snowluma`，沿用部署时的全部 Compose 参数。
- 查看 SnowLuma 日志：`docker compose logs --tail 200 snowluma`
- 查看 Bot 日志：`docker compose logs --tail 200 bot`
- 如果发送报错但网关仍在线，先区分网关动作异常与 Bot 写库失败。按原操作查看回执，OneBot 数字返回码记作 `onebot_action_failed_<数字>`，负数带 `neg_`。不要据此补发。网关可能在平台接收消息之后才报错。
- 若网关日志出现 SQLite 异常，记录进程起始时间、涉及的动作、磁盘空间和错误时段。用只读连接分别检查该镜像实际使用的数据库（含正在使用的 WAL），运行 `PRAGMA integrity_check`。检查正常只说明这个快照通过，不据此补写历史成功。不要删除登录目录或单独移除 WAL。确有必要重启网关时先核对在途操作，恢复后观察新发送的真实回执。
- `/app/data`、`/app/.config`、`/app/.local/share` 与额外账号 HOME 都是持久登录数据，不要提交
  Git，也不要在升级时删除。

SnowLuma 的 Provider 私有 action 不属于 Yuki 跨 Provider 合同。不支持的 action 应由底层
OneBot 调用明确失败，调用方不能把失败当成成功。

实现只依赖通用 OneBot v11 动作、反向 WebSocket 路径和上文的 VNC 画面；上游文档已停止维护，
自备镜像的配置结构以该镜像为准。
