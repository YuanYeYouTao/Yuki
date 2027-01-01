# Desktop 本机部署与远程入口

Desktop 的“在本机部署 Yuki”启动同一份 Bot 和个人 API，使用 Linux Docker 容器。
它不安装 QQ/TG/飞书，不附带模型；持久工作环境由同一 Compose 中的 `manager` 服务提供，默认 `desktop` 档。
本机 Codex 另由独立 Agent Connector 接入，不能把两者当作同一个服务。

## 本机 App-only

完整桌面包携带与所支持后端匹配的部署模板和明确镜像引用。用户选择目录、角色名、本人名称、
模型与本机端口后，Desktop 调用镜像里的 `yuki setup desktop-configure`，复用现有 setup 配置、
模型 Profile、operator 和 SOUL 写入；密钥通过 stdin 传递，保存在该部署的私有 `.env`。
模型不鉴权时可留空 API Key，对应 Profile 明确不声明 `api_key_env`；声明了密钥变量但缺值仍是配置错误。
Docker 中的同机模型需可从容器访问，Desktop 将用户明确输入的 loopback 主机转为 `host.docker.internal`。

首次沿 `init-db --character-name` 初始化，再启动原 Compose 服务。数据目录已有数据库时沿正常迁移，
不重命名角色。后端的 `desktop-pair` 命令只在所选容器内复用原 operator API，
以原 `person_request_id` 创建或读取明确选择的 Person。新安装明确提供 `superuser_request_id`
时才调用原超管 grant；未提供时只以原 `pair_request_id` 签 chat 码，不改变超管资格。
旧安装重连不生成新的授权 UUID；新安装的授权 UUID 随安装信息持久化后沿用。
已有 grant 回执沿原 CAS revision、UUID 和原命令指纹重放；不猜新 revision，不换请求重授。
成功授予后即使后来撤权，重放旧请求也只返回原结果，不恢复超管；已有超管的显式 grant 不推进人物版本。
这只适用于可信本机部署命令；一般远程配对、重连、改址或旧 owner 历史不自动授予超管。
不创建 owner 授权，也不再接受旧 `owner_request_id`。
operator 凭据不成为聊天 token，不要求先有平台账号。

`docker-compose.local.yml` 与原 Compose 合用，只发布 `127.0.0.1:<所选端口>:8080`，
不绑定公网；`manager` 与 Bot 用同一镜像，组号沿 `YUKI_LOCAL_GID`。首次启动前运行 `deploy/sandbox/prepare.sh` 创建数据卷。需支持 `!override` 的 Compose（2.24.4+）。
每份 Desktop 管理的目录使用独立 Compose project，配置/journal 与真实实例身份保留。
已有其他部署的目录不被静默接管；可连接原服务，或给新部署选另一目录。
关闭 Desktop 不删除数据；“停止本机服务”只停止这份实例的 Bot。

本机模板把 Desktop 的 POSIX UID/GID 传给原容器启动脚本，数据仍属于选择目录的用户；
Windows 没有宿主 POSIX 身份时使用镜像原有的 10001。启动脚本仍完成原目录准备后降权运行，
不要求宿主 UID 在容器里另建用户。未设置时服务器原有部署也继续使用 10001。

本机 HTTP/WS 无需购买域名。部署写完、容器 running、健康、配对和实际模型可用是不同结果；
模型验证必须有真实请求证据，不能以 healthz 或填写了 Key 代替。

## 替换 Bot 与接续

1. 先在原部署项目准备目标镜像并核对迁移、卷、工作区和 Manager 兼容性。Desktop 管理的项目从原连接更新。手动维护兼容同库且只替换 Bot 的部署时，使用原 Compose 项目、配置文件和环境执行 `docker compose up -d --no-deps bot`。提前准备镜像能缩短离线窗口。保留独立网关进程和原数据卷，同一 SQLite 库只启动一个 Bot。
2. 空闲采样后依然可能进来新请求。经正常退出让原进程收拢连接、在途工作并释放实例锁。平台收到、应用观测、消息入账、Work 接纳和发送确认分别核对。切换时中断的普通无 Work 对话不会自动重买模型请求。已接纳工作按原 Work、累计预算和执行回执接续。外部已受理但丢失结果时检查原操作，不重复派发。
3. 更新后用原项目的 `docker compose ps` 和 `docker compose logs --since 10m bot` 核对版本、启动、连接、补收和原任务恢复。核对 `/healthz` 的实际状态与网关。针对特定消息，对照平台时间、应用首次观测、内部事件、接纳与确认回执。已重连或看到较晚的消息均不证明旧消息已全部补收。
4. 若要回退，先核对旧版本能否读取当前迁移、配置、协议和回执。兼容才沿原项目切回旧镜像，保留新输入和现有数据。不兼容时先保全切换后的事实，在隔离环境核实升级指南中的恢复路径。

QQ 通过 OneBot 反向 WebSocket 收实时推送。断开期间能否补到，取决于原账号实际能查到的历史。重连后只向已知且当前可用的目标请求历史页。新私聊、超出页范围、平台查询失败或已失效的附件都有可能无法恢复。日志 `onebot_catchup_complete` 报告本次目标数和处理结果，`errors` 包含读取或回放错误，不能据此推算缺失消息总数。其他平台按[各自的接收和重投能力](../architecture/platform-adapters.md)核对。

## 已有网络入口

Desktop 使用从当前电脑可访问的 Yuki base URL，网络连接与 App 配对分别处理。
用户已有的 SSH 转发、VPN 或 Tailscale 网络继续由原工具管理；桌面不另起隧道、安装 VPN，
也不因为普通断网重建配对。公网或私网远端 Connector 仍使用 HTTPS/WSS；SSH 转发到
本机 loopback 时可沿原 HTTP/WS 地址连接。

SSH 的目标端口取服务器实际发布的 Bot 端口或原反代入口，不把容器的 8080 当作宿主端口。
隧道、VPN 恢复后，原地址不变时可使用「重新连接」接回；普通 SSE 断线也会自动重连。
服务器不可达、登录失效、版本不匹配分别处理，不能仅因网络不可达就要求重新配对。
改用另一条可达线路时，Desktop 在原 Yuki 的「設定 → 連線」修改客户端地址，保留原登录和聊天入口。
电脑 Connector 的地址在「設定 → 這台電腦」独立保存，两处不自动同步，也不要求地址相同。
地址保存和实际连通分别报告；同一原设备换线不需要清配置、清 journal 或重新配对。

## 可选的 Tailscale 私有接入

服务器宿主机和使用者电脑分别安装官方 Tailscale，登录获准互通的同一 tailnet。
在运行 Bot 的服务器上核对实际 `127.0.0.1` 发布端口及原 Serve 映射，再用 Serve 的根路径
代理整个 Bot，供 Desktop 的 HTTP/SSE、Connector 的 WSS 和其他已有路径共用。
现有 HTTPS、SSH loopback 和本机部署仍可继续使用，Tailscale 不成为配对或连接电脑的前置条件。

逐步命令、HTTPS/MagicDNS 同意、现有服务保护和分项验证见
[Tailscale 接入指南](tailscale-connection.zh-CN.md)；也可复制其中的[AI 配置说明](tailscale-connection.zh-CN.md#请-ai-协助配置)。
Serve 在服务器执行，不在使用者电脑执行，不使用 Funnel，也不安装到 Bot 容器或 Yuki 安装包中。

## 服务器的 HTTPS/WSS

公网连接器复用 Yuki 原域名和 443。现有反向代理应把 `/client/v1/` 与 `/agents/v1/`
都转发到原 Bot，并允许 WebSocket Upgrade 与长连接，不为 Agent 再开一个端口。
电脑只主动连接服务器，普通用户不需要 SSH 或电脑入站端口。

没有现成代理时，可由部署者选择并固定 Caddy 2 镜像，准备真实域名/DNS，将
`config/Caddyfile.example` 复制为 `config/Caddyfile`，在 `.env` 填 `YUKI_CADDY_IMAGE`
和 `YUKI_PUBLIC_HOST`，用 `docker-compose.https.yml` 叠加启动。
域名应已指向这台服务器，80/443 应可供该代理使用；已有代理占用端口时复用原代理。
Caddy 的 `reverse_proxy` 支持 WebSocket；证书由其正常 HTTPS 配置管理。
见 [Caddy 官方反向代理说明](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)。

```sh
docker compose -f docker-compose.yml -f docker-compose.https.yml up -d
```

`CLIENT_PUBLIC_URL` 填该实例真实可访问的客户端 base URL，仅用于生成配对链接（安装器、
`deploy/pair.sh` 与私聊 `/ai link`）。
它不创建 DNS/TLS/代理，不改变 Provider 路由或授权；不填仍可使用原码加明确地址。
部署有路径前缀时，代理和这个 base URL 必须对应同一前缀，不能只修改生成的链接。
验收需在同一 HTTPS authority 上完成配对及 WSS hello/catalog；GET meta 成功不代表 Upgrade 已接通。

## 开发与本地验证

Desktop 用显式后端 checkout 生成模板，镜像固定为对应 commit 的 `desktop-<sha>`，不浮动拉 main。
本地开发可明确传入自己构建的 image，示例见 Desktop README。镜像构建、CI 原生包、
正式签名/Release、真实模型和生产部署分别记录。所有自动测试只管理自己的临时目录/Compose project，
不修改用户已有容器、账号或原生会话。
