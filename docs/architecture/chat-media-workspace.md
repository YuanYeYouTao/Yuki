# 当前聊天媒体与发送合同

这页描述源码中的当前实现。上线状态以实际镜像、数据库迁移和切换记录为准。

## 普通文件与交付快照

普通文件的读写、搜索、目录、移动、删除和局部编辑统一走持久终端，使用正常 Linux
文件语义；不再提供 `workspace_list/read/write/search/patch/mkdir/move/delete`，也不保留
旧 artifact 的公开目录、分页文本读取和删除兼容接口。终端操作不要求工作区版本或 CAS。

模型侧用 [`view_file`](../../src/yuki/workspace/tools.py) 选读媒体，用 `copy_file` 复制文件（来源三选一：path 可带 device、artifact_id、event_id 加
attachment）。文字、图片、文件与表情统一通过 `send` 发送；文件传单个
`file={"path":"/workspace/result.png"}` 或 `file={"artifact_id":"…"}`。`name` 可选，`device` 只搭配 `path`。`as_file` 放在 `file` 外层。图片默认显示为聊天图片，`as_file=true` 或非图片时按
文件发送（QQ 群走 `upload_group_file`，私聊走 `send_private_msg` 的 `file` 段）；程序内部冻结不可变 artifact 后沿原
Social 出口交付。没有独立发布或发文件的模型工具，也没有旧发送别名。
Social 在写事务外校验快照长度与 SHA-256，适配器借用同一只读句柄。重启后只为原计划中待发的
附件段重新打开并核对版本。OneBot 普通文件分块复制至共享卷，调用结束后清理，取消时先等写入退出。
图片按完整三字节组分块编码，协议仍要求在单次调用内传完整 Base64 字符串。Telegram 和飞书
沿原 multipart 请求分块读取，QQ 官方按平台给出的分块顺序上传。平台结果未知时不自动重发。
终端后来改写或删除原文件，不改变已经发布的快照与投递回执。发布与普通 artifact 读回
没有固定 200 MiB 单文件、512 MiB 总量或 1000 对象配额；真实磁盘和平台传输错误照实返回。
模型看图的字节与帧数预算属于实际输入准备，不等于发布文件的容量。

不可变存储仍保存原来源、内容哈希与引用，供 Social 发送、插件媒体投递、Client 下载和
短状态使用。旧导入和 checkout 迁移入口已退役；引用回收不依赖已删除的对象配额。普通文件
工具退出不删除历史快照、私有工具结果或原已确认执行回执，旧外置页按原 `result_ref`
读取，不重新读取今天的文件。

## 媒体引用与读取

入站消息在原位置留下 `[图片附件0]`、`[视频附件0]` 或 `[文件附件0：名称]` 等稳定文字标记。编号对应 `chat_events.id` 加附件序号（存储列 `attachment_index`；本轮附件索引与 `view_file`／`copy_file` 的参数名为 `attachment`）：接入在同一短事务写入真实 segment 位置、canonical Conversation、generation 和媒体元数据。标记只说明附件存在，不表示 Yuki 已看过内容。公共历史只有附件句柄（这些标记），不放 URL、网关文件 ID、Base64、缓存状态或缓存路径；当前激活的 `[本轮附件索引]` 只在本轮 `current_inputs` 尾部（接在触发之后，不冻结），可提供共享沙箱的真实文件路径或尚在下载的目录，不把待缓存冒充已读。

原生编辑在同一个原事件更新正文、提及与附件索引。仅 caption 或位置变化时复用同一媒体的原缓存期限；替换媒体后当前索引改指新原件，旧下载不得覆盖新来源。历史附件解析前后核当前来源、路径及内容版本，文档正文不能搭配另一版本的哈希。已经冻结的请求与工具结果保留原件；旧版本缓存沿原文件寿命回收，来源被遗忘或删除时不继续保留。

当前消息入账后，Host 为每个实际图片、视频、文件与音频准备同一份本次原件引用，供缓存、明确读取、ASR 和原生表情收藏共享下载。大件流式落盘，各消费者按自己的真实输入预算读取；不按 URL 跨事件缓存。Main 首次请求不等待下载、像素解码、视频采帧、文档解析、永久收藏或索引描述。后台发表仍核对原实际来源，编辑不能把旧字节接到新附件上；实际下载、复制与清理沿原 owner 收拢，不让取消后的物理 I/O 脱离生命周期。

原件在缓存卷的临时目录落盘，写入时取得文件头、大小和摘要。发布前按文件身份、大小和修改时间核对，同盘原子移动到正式路径，保留单个文件链接供 Manager 读取。打开文件与移动共用该附件自己的锁，已打开的读者沿原文件描述符读完，后来的读者从新路径打开。跨设备或同一份预览需要发布到另一版本时，在目标目录流式复制并核对原摘要，完成后原子改名，旧版寿命不变。已经落盘的 App 上传直接按原版本读取。临时目录随本次消息的读取者回收，进程重启后由原缓存清理流程回收遗留文件。

Bot 是原件缓存的唯一 writer 与清理 owner。Host 的 `data/conversation-media-cache` 同份目录只读映射到共享环境 `/inputs/media-cache`，各会话的 Agent 可直接读或复制，Main 的终端不获得 Bot 数据库、Host 私有目录或凭据。普通缓存文件位于 `v1/<conversation-id>/<event-id>/<index>-<sha256>.<verified-ext>`，App 原上传沿 `v1/uploads/` 保存。没有双份持久缓存，也不把媒体原件塞进持久 HOME。部署 Manager 需显式配置 `YUKI_MANAGER_MEDIA_CACHE`；已有环境的挂载不会因更新 Python 文件自动出现，升级按原私有 checkpoint 保留 rootFS 后明确替换一次环境，见[持久环境](../operations/persistent-environment.zh-CN.md)。

成功缓存后固定保留 24 小时，访问不续期；启动及周期清理按原期限删除文件。删除、遗忘导致原来源消失时，元数据与托管缓存一并清退；已经显式复制到共享工作区或图库的普通文件沿自己的生命周期保存。不再有单文件 200 MiB、单会话 512 MiB、全局 4 GiB 或待处理达到 32 就跳过的接纳门槛。真实网络、平台及磁盘错误照实返回，不从网关容器本地路径读文件。期限是文件生命周期：清理前仍存在的原件可读，实际删除后不重新下载以重置寿命，也不为终端叠加到期读取门禁。

选读成功的像素属于该次工具结果；原 Work 的不可变协议资料可继续保存和恢复，不依赖临时缓存文件仍存在。模型派发仍核原事件、附件归属、内容 hash 和实际来源版本；遗忘、删除原事件或替换原件会使旧来源失效。新一次读取仍核真实缓存及期限，不能凭已归档图片重新下载过期原件。共享图片不导入另一 Conversation 的文本历史，也不以当前 Conversation 再次拒绝已获准的文件读取。

平台实际提供的贴纸缩略图由同一缓存 owner 在后台保存到原件所在目录，文件名保留预览元数据 hash 与原件名。显式读取、原生表情收藏的可选描述共享本次预览下载；缓存命中后不要求原接收连接在线。预览沿原件的 `cached_at` 和 24 小时期限清理，首次或重复查看不续期，遗忘同时清掉原件和预览。只有图注或位置变化时复用原预览，真实缩略图变化不复用旧像素。缩略图下载失败只影响预览，已经成功缓存或收藏的原件继续保留；首次 Main 不等待这项后台工作。

清理每轮最多只读发现 128 条过期元数据，短 writer 重新核验状态、期限、generation 和已发布
文件名后标为 expired。文件 GC 在线程中按固定目录层级流式推进，每页最多 128 项、路径容量
64 KiB，并在文件系统调用之间检查 100 ms 时间预算；不读取媒体正文或一次加载全部缓存路径。
已经开始的单个系统调用仍受操作系统 I/O 时延限制。扫描位置只保存在进程内，重启重新扫描；
积压通过后续轮次清理，已删或被遗忘的来源不能触发重新下载。
每页只查询候选内部事件及文件名的引用。GC 与最终发布共用锁，并在删除前复核 lstat 的文件
身份、类型、大小和修改时间；未过期引用、刚替换的文件和其他来源仍保留。取消等待中的 GC
先结束当前线程页，再释放锁，不能让后台 unlink 与新发布竞争。正在写入的暂存文件由实际 owner 引用保留，mtime 变旧不证明写入已经结束。

主 Agent 的 `read_chat` 按当前会话浏览、筛选检索或 around 邻文返回真实内部事件 ID，附件以 `attachment` 标序号。自动聊天上下文仍认原 Conversation、generation 与起点。显式历史查询可读当前获准的跨平台永久账本，不受 `/ai new` 的上下文 floor 截断，结果逐条保原入口来源，详见[聊天记录读取](chat-history.md)。

`view_file` 与 `copy_file` 都能按内部 `event_id` 和从零开始的 `attachment` 直接读取原件。入站附件沿原 keeper 和媒体缓存读取。Yuki 发出的附件按出站 keeper 对应槽位的 `artifact_id` 和版本读取不可变快照，原件缺失时不按同名路径替代。已确认的复制按原调用回执返回，不重新读取来源或覆盖目标。共享文件的访问不另加当前 Conversation、generation 或 floor 的限制，也不向调用者拼入另一会话的上下文。图片与视频选读后才进入原 Main 的原生视觉输入。文档可以复制到工作区后用终端读取。附件工具不调用独立 Qwen，也不扣辅助模型请求。

已知引用复用原 keeper 的内部事件与附件；Yuki 的出站图片沿真实不可变 artifact。原消息从未入账但当前确实观察到引用附件时，`source_snapshot_json` 只保存这一实际 segment，并在本次真实事件下追加附件槽，当前索引标明 `reply_observed`；引用文本存为本事件 `yuki_context` 段的 `reply_text` 快照（历史写 `回复:账本外消息`，正文只在本轮尾部展开，`read_chat` 以 `quote` 返回，遗忘被引用者时清除）。Yuki 发出的群文件没有平台消息 ID，出站事件记录上传返回的 `file_id`；入站引用未关联、被引用者是 Yuki 且引用段带 `file_id` 时，按它在同会话 Yuki 出站事件里唯一匹配，多于一个视为不明确，从不按文件名或内容匹配。私聊文件经 `send_private_msg` 的 `file` 段发出，回执带平台消息 ID。不从平台消息号制造过去事件、作者或对话。快照在首次 writer 前序列化，编辑沿原内部引用事实处理，不在写事务解析整份历史。

附件工具命中缓存时直接读取原件；未缓存的原生文件按原事件的 `ingress_presence_id` 取得原接收连接，由 Provider 的 `media(handle)` 下载。当前工具所在账号不能替代原接收账号；公共 URL、内联资料和已有缓存不要求原连接在线。

QQ 普通文件缺少下载地址时，OneBot 适配器可用原文件段的 `file_id` 在原私聊或群补查地址。私聊的 `file_hash` 和群文件的 `busid` 随原段提供时传给网关，返回的地址沿同一条 HTTP 下载路径读取。

## 已观察媒体与历史

合并转发在外层原事件保留标记、原 segments 和内部事件 ID。公共历史只读已入账事件，明确
observed 覆盖；Main 显式调用 `read_chat(around=外层事件 ID)` 时，沿外层事件的原接收连接读取
第一层（规则见[工具内核](tool-kernel.md#合并转发读取)）。内层媒体作为外层事件的观察附件槽登记，
不下载、不读取，`view_file` 按原接收账号与原件缓存按需读取。原已付请求与历史工具结果不追溯改写。

入场不展开 forward，不递归读取内层媒体、人物或记忆。全部外层图片、视频、贴纸和文件在首次 Main 输入只提供实际附件元信息；有正文、无正文和明确引用都沿同一份索引（只在本轮尾部），附件存在不等于已经读取。旧 `AttachmentInputService`、自动 NativeInput、文档预加载及固定视觉失败回复整条链已退役，没有新的自动开关或关键词分流。

共同媒体链消费 PlatformMediaGateway 的真实字节或可关闭流。QQ get_image/get_record、SILK、Telegram getFile 与凭据留在适配器；共同缓存和 ASR 复用原件，不伪造 OneBot 调用，也不把平台 file_id 跨端当文件。QQ `get_record(out_format=mp3)` 缓存平台实际交付的音频，不声称取得原 SILK。TG voice/audio 保存实际下载字节。

## Agent 选取媒体与主链输入

明确选读当前、引用、历史附件与工作区看图复用 `NativeMediaPreparer`、已有图片解码器和视频采帧器；首次 Main 不自动调用这些准备器。
裸图片字节由同一解码器计算原件哈希，包装层不再预先重复扫描；下载器提供的期望哈希仍核验，
不改变像素、来源、帧次序或预算。
GIF 按真实字节识别，包含 Telegram animation 的缺 MIME 或误扩展名情况，保留有界代表帧。

视频优先由主模型自己看。Profile 声明了 `video_input` 时，[`VideoWatcher`](../../src/yuki/vision/video.py) 用聊天路由另发一次请求，
把整段视频连同声音交给它，`view_file` 返回文字回答（`mode: video`）。另发一次而不放进聊天，聊天的可复用前缀、固定工具和图片预算都不变，视频也不进历史与检查点；
这次请求按同一用量账本记录，在 Work 内计入该 Work 的请求数。不超过 7.4 MB 的 H.264 MP4 按原字节发送，
其他编码、QuickTime 容器或更大的文件先在本机压成一份 MP4，按时长分配码率，声音保留。看完后重新核对附件来源。
模型没有声明、供应商拒绝、回答为空或压缩失败时改为采帧：保留实际采帧秒数，不声称分析音轨。时长上限对两条路都有效。
历史视频使用本轮运行时
时长、间隔与帧数预算。图片原件读取最多 20 MiB，prepared 图片仍受配置的字节预算；缓存
没有经验接纳配额不代表一次看图可以无限读取内存。解码、文件读取和采帧不进入
SQLite writer。没有 `image_input` 时如实报告未读，不暗中调用 Qwen 或换模型。

`view_file` 的来源三选一在执行处单点检查（`choose_one_source`），另带可选 `question`；不要求先调用已退役的文件读取工具；`/inputs/media-cache/` 与 `/workspace/` 都沿现有桥读取。Manager 通过实际源目录 FD 核验路径、软链接/硬链接和真实内容版本，
返回冻结字节；这次读取不发布 artifact，也不修改文件。已发布 artifact 必须不可变。
工作区视频因控制通道的读取预算同样限制为 20 MiB；超限明确拒绝。Agent 可自行先用终端
生成较小文件/代表帧，再选择它查看，Host 不为其自动扫描全部工作文件或图片。

私有 `PreparedMediaData` / `ToolExecutionResult.images` 将像素与小型 JSON 回执分开。Runner
先按原工具调用顺序配对本批全部文字回执，再追加含原 call_id 的 Host 媒体观察，交给原固定
主模型继续。承载图片的 `user` 是协议角色，不新增真人消息、账本事件或用户授权。恢复同一调用时沿原回执取不可变媒体。新调用重新检查实际来源，不能借另一调用的同参结果跳过检查。公开文字回执、普通历史和展示不包含 Base64。
长循环中超出帧/字节上限的最旧观察在每次请求组装时改为带 call_id 与句柄或路径的文字，
见[结果预算](tool-results.md#工具图像与长循环)。

`view_file` 按文件内容识别格式，不看扩展名：可读 JPEG（手机常见的 MPO 只取主图）、PNG、
WebP、GIF；其他格式或损坏文件返回 `unsupported_format`／`corrupt_image`，说明识别出的格式并
提示可先用 `run_command` 转成 PNG。`/home/yuki/workspace` 与 `/workspace` 是同一目录；路径不在其下（例如 `/tmp`）返回
`path_outside_workspace` 并说明可读位置；路径错误、附件超过 24 小时、来源暂时不可达和
复制未确认分别报告。

普通请求和压缩请求取得模型名额后，都要核验实际携带图片的来源。通过聊天附件选读已发送图片时，观察和 Work journal 保留原内部事件与附件序号。派发前同时核验出站 keeper、对应槽位的 artifact ID 和版本，以及不可变快照。即使像素相同，也不能用另一次直接读取 artifact 的授权代替附件来源。入站图片按原 keeper 和内容 hash 复核，已选像素不要求临时原件文件仍存在。工作区路径仍核实际版本。

共享媒体不受本轮 Conversation、generation 或 floor 限制。上下文来源检查只核实际聊天输入，不因附图而把另一会话的事件变成本轮历史依赖。Work journal 保存选中图片、原 call_id 与顺序，工具回执已落地而 paired 检查点未落地时按原回执恢复，不重新下载、搜索或执行已确认效果。普通下一轮不自动带入旧图，私有检查点只用于原执行恢复。

原生续写按适配器合并相邻消息之前的载荷条目位置关联原始来源。进入检查点的图片只在私有封装中补存仍在载荷中的来源字段，原像素沿用检查点本身的内容。恢复时按原位置和帧序取回来源，重新核验。裁掉的旧观察不再参与检查，保留的每处来源仍须有效。旧检查点缺少工具图来源时保留观察文字并提示无法核验；不能用同名路径、同号调用或相同像素的其他图片补认。固定输入单独核对。

业务换链沿私有检查点仍携带的工具图继续，含未发送的增量。换链后进入首部的 Host 观察仍按工具图计量与复核。
其后若有淘汰或撤权，检查点只保留实际发送的文字。冷恢复和原进程内换链都不重新选择这些像素，原公共输入与已付请求保持原样。

获准工具图片使用同一纯准备器进入原生输入，工具图片归入原
读取授权的私有 artifact。`read_result` 对图片 Artifact 自动返回像素；`structure=true` 只返回图片 manifest。来源权限、owner、generation、有效期和字节完整性在读取前后及派发前
复核，不把任意 URL 当成可读取文件。插件自己拥有的媒体 handle 不因此开放跨插件读取；
SDK `vision.analyze_current_media` 是另一个明确授予 `VISION_ANALYZE` 的辅助合同。
它按实际原件内容 hash、问题和模型配置复用观察；同一事件编辑换图后读取新原件，同图不重复购买分析。
插件工具本次显式返回 `PluginResult/ToolResult.media_artifacts` 才接入主模型；普通插件媒体句柄不自动附图。Host 保留实际插件、manifest revision、原工具与 TTL/hash，
派发前重验当前批准、精确委托及原文件；归档副本不延长授权。

Bot 与 sandbox Manager 的媒体读取实现须配套更新。来源、文件版本、GIF、采帧与
原生请求配对可离线核验；实际 Provider 图片能力、端到端速度和 QQ 自然流量分别验收。

`copy_file` 按同一真实内部来源显式复制原件，来源三选一：`event_id` + `attachment`（聊天附件）、`path`（Yuki 环境中的文件；带 `device` 时是该本人电脑上的文件）或 `artifact_id`（已发布或已发送的不可变文件）；目标 `destination` 在全局持久工作区，或 `to_device` 指定的电脑（见下文“本机设备文件”）。成功返回 `{destination, size, sha256}`，未确认返回 `status: "unknown"` 与核对说明。也可直接用终端从共享缓存 `cp` 到自己的目录。临时原件仍按原时间清理，持久副本自由编辑。保存与原生表情收藏共用 Manager 私有流式复制：直接从只读缓存复制到最终文件，同次读取核源哈希、原子覆盖目标，不产生永久中转 artifact；`path` 来源写入环境同样走这条复制，`source_key` 为 `path:<path>`。`artifact_id` 与本人电脑文件写入 Yuki 环境走 Manager 私有流式写入 `workspace_write`（见下文“本机设备文件”）。普通目标覆盖不要求目标 CAS。保存先读原 request 回执；成功后源过期、目标被用户改写或删除，都不会重拷。未知写入保持原未知事实。共享 Agent 文件范围不增加插件 SDK 的批准权限，插件 handle 仍沿自身合同。

`send(file={path})` 用原 Conversation、执行与 call ID 派生稳定发布子键，Manager 先查发布回执再接触可变路径。发布后中断、原件删除或改写，恢复仍用原冻结版本；已完成、部分完成或未知派发不自动重发。实际 artifact、文件名、版本沿原 Social 计划和回执交给 Work、Client 与效果汇总，原模型参数和指纹不被覆写。分段结果按原计划逐项报告，不以第一步的位置猜测文件成功。历史领域 action 与原回执保持，不注册成可执行工具。

## 入站语音

群内入账和缓存原件不触发识别。直接请求、原工作等待及符合条件的普通接话沿[输入发布](main-agent-runtime.md#输入发布与恢复)
准备语音。仅观察的语音仍有原事件和附件，未经转写的部分没有供历史检索和记忆取证的文字。
后续明确引用时仍可按原件可用性识别，引用者的消息只存对应的 `reply` 段。

ASR 沿配置的下载大小、单段时长、队列并发及整个入站准备截止时间处理音频。
按真实附件顺序转写当前和引用语音，不固定只取三段，也不把已识别的长文字报告为无语音。
引用语音先读同会话原事件已存的本身转写（只认其 `current` 段，按原事件片段位置对应），
已有就直接作为本条的 `reply` 段，不再付一次 ASR；原事件没有转写（未识别、识别失败或编辑后已清空）才转写。
`asr.protocol` 明确选择 `chat_completions`（默认 Qwen `input_audio`）、
`audio_transcriptions`（`/audio/transcriptions` multipart 已转码音频、model 与纯转写 prompt，读取 `text`），
或 `deepseek`（`/tools/asr`，只收 WAV）、`minimax`（`/speech_to_text`）、`xai`（`/stt`）、`gemini`（`generateContent` 内联音频）；
连接和模型沿实际配置，不按模型名猜协议，不失败改路或重试付费调用。ASR 配置重启后生效。
Provider 响应继续受实际读取字节预算和完整性检查约束；保存及读取原转写保留全部文字和来源。
部分失败保留已完成转写并报告真实错误，空转写仍为 no_speech。
ASR 与视频的临时目录、文件读写和清理在共享事件循环外完成；取消等实际文件操作收拢后再清理原件。

## 共享表情目录与后台配图

平台明确标记的表情从本次共享原件直接收藏到持久环境的 `/workspace/stickers/<platform>/files/`，不再次下载；QQ 只有编号的内置 face 保留文字语义。原生贴纸标记和实际 MIME/动画格式分开保存，Telegram WEBP/TGS/WEBM 原件不以静态图片解码成功作为收藏条件。普通图片可通过现有保存桥显式放入对应平台目录，原目的路径不被静默改写。平台目录是编目用途，原事件/人物来源独立保留，不按账号或群再拆库。旧 collector、worker、候选池、采用/作用域、容量替换、冷却、拼图和专属插件 facade 已退役。

原生贴纸已有实际内容哈希时，当前附件资料和获准的 `read_chat` 结果可给出 `sticker_index_candidate`。它只定位工作区内可能存在的索引。复用前须按索引的 `relative_path` 查证原件。首次呈现不等后台收藏，也不据此声称收藏成功。

原图与 `stickers/<platform>/index/<asset-id>.json` 是唯一图库资料源，短 tags 与长 description/OCR 分开。Main 与 Qwen 自由编辑相同文件；Yuki 主业务库不保存资产、标签、来源或倒排资料。每平台 `search.sqlite3` 是可删除重建的派生缓存。独立 helper 在原持久环境运行，Main 可直接 update/rebuild/search；Manager 调同一实现，Host 不直接连接用户可编辑路径的 SQLite。任意终端编辑后新标签在 update/rebuild 完成后可搜；命中项重读当前 JSON 和原件，不全库扫描、不从缓存回写旧资料。冷构建不冒充无候选，也不阻塞正文。连接声明 `shared_stickers` 的路由（桌面 App：以普通图片显示任何平台收藏的表情）在全部平台目录中检索，只取 `image/*` 资产，按命中词数取最佳；其余路由（QQ、Telegram、飞书、ACP）只用本平台目录与原生格式。自动选图只使用明确的 goal/emotion，中文连续段与其他语言词、原生 emoji 分别取词，不把混合标签中的英文拆成单字；分词格式变化沿派生缓存版本重建，原图与 JSON 不变。

Main 主动收藏聊天图片时，直接沿 `copy_file` 把原件存入 `stickers/<platform>/files/<filename>`，不必为了保存再先看图。已有工作区图片也可用普通 `cp` 放进去。随后在自己的终端增量编目这一张：

```sh
python /opt/yuki-runtime/sticker_index.py --workspace /workspace update stickers/qq/files/开心.png --tag 开心 --tag 赞同
```

`update` 接受原图或已有的 `index/<asset-id>.json`，平台取实际目录名，无 QQ/TG 白名单。返回内部资产 ID 和真实文件路径；同平台同字节保同一份资料。显式 `--tag` 替换短 tags，可重复指定；不带 `--tag` 保留当前 tags、description 和 OCR，不清空人工资料。Main 可直接编辑同一个 JSON 的标签、描述和 OCR 后执行 `update`，不需要 Host、额外工具、Qwen 或重新付费。

维护跟随实际文件操作：单图收藏或单份 JSON 编辑后 `update`；批量复制、删除、移动、改名后执行 `rebuild --platform <platform>`。例如：

```sh
python /opt/yuki-runtime/sticker_index.py --workspace /workspace rebuild --platform qq
python /opt/yuki-runtime/sticker_index.py --workspace /workspace search --platform qq 开心
```

这些是显式文件操作的收尾，不新增 watcher、定时扫描或维护状态表。删除图片后已失效候选会在命中时剔除；新图片或新标签在实际 `update/rebuild` 后进入检索。终端 `search` 和后台选图一样，缺失、损坏或尚未完整构建的 cache 按实际本地重建结果继续；热查询不重建、不扫描全库。批量跨平台复制时同时复制相应 JSON 可主动携带原标签；仅复制原图只建立最小资料。表情选择与发图不等待 Main 做额外维护。

首次完整 JSON 原子创建的赢家可后台补一次描述，由能看图的主模型完成，主模型看不了图时由独立 Vision 完成；没有配置、解码失败、请求失败或关闭不阻止收藏，不隐式重试 HTTP。合法大尺寸原件保存和最小编目不依赖像素解码成功。普通文件保存没有图库后置 hook，Main 自行用终端编目。共享复制前只读核原事件/附件/segments，会话重置不撤销原件的收藏资格；接纳后普通完成或遗忘不回滚共享原件，不另建来源表或接纳状态。原件访问已按用户要求统一共享，各 Conversation 的文本历史与人物归属仍按原合同。

重复原生表情先核原事件与附件来源，再按已发表原件哈希查询当前图库；已有有效原图与编目时复用资料，不再次读取、解析缓存原件或请求描述。首次收藏才读取原件、核实际哈希并直接复制；原生贴纸标记可补到已有普通图片资料，原标签和描述保持。首次收藏的可选描述是一次付费视觉调用，走 VisionService 的同一排队、全局并发和发送者按人/按群限流，原件或预览按 `vision_max_download_bytes` 有上限地读取并核哈希；被限流、排队拒绝或超过读取上限的表情照常收藏、不带描述，之后不补买（#762）。Manager 的显式媒体读取同次读取核内容版本与文件变化，不预先完整扫描一遍原件。

`send.sticker`（`{goal, emotion?}`）表示可选配图意图。图文的配图输入与首条正文发送 claim 在同一短事务保存原来源，[后台任务](../../src/yuki/emoji/delivery.py)可先选图并冻结文件，发图前再核正文是否已结束派发；Main 不等待选图或发图，正文后也不另开接纳写事务。正文的明确失败或未知不会删除配图意图；分段后续预检退出沿原父回执记录实际停止，不把未派发子项伪装成已发送。纯配图返回接纳事实，不能冒充已投递。独立配图提交后沿原意图 ID 启动，和恢复扫描共享同一执行者。初次启动、未确认提交或正文变化仍唤醒扫描。若选图完成时正文尚未结束，只复核本条来源，期间收到的变化在执行者退出后补查。无新变化时不因单条选图结束而重扫队列。图片沿原 Social 服务使用独立稳定派生键与不可变 artifact，发送结果只认原 Social 回执，不追加进已开始的正文分段计划。普通 Main/Work 完成不撤销已接纳配图，真实取消、换代和撤权在原 claim 边界处理；已 claim 中断保留未知，不自动重发。公共图片记录仅有表情标记和短 tags，长描述不进入公共历史或自动摘要。恢复与 Work 效果查询复用原 Social 实际分步回执，父 PREPARED 不否认已成功子项；已派发或未知不因图库或 Manager 失效而重发。纯图提及/引用交给原图片计划，有正文时仅正文提醒一次。

普通聊天的图文与纯配图都不要求先登记 Work。工具结果采集中的空 Work ID 只表示没有任务，不参与任务取消检查或 Work 效果绑定；配图仍保存原 Social 意图与发送回执。存在真实 Work 时保留原任务身份、效果归属及实际取消事实。

明确指定的 artifact 图片和普通文件保持原同步发送语义。QQ 小表情沿 OneBot 原生 `image.data.sub_type=1`，普通图片不附此字段。Telegram 原生贴纸使用 `sendSticker`，GIF 配图使用动画发送，明确的 GIF 文件仍使用 `sendDocument`；无原生跨端转换的格式按实际传输结果报告，不伪造静态替代图。

图片、视频、原生贴纸及普通文件入站均只提供附件资料，后台保原件缓存；Main 按需沿 `view_file` 或沙箱路径读取，也可用 `copy_file` 直接保存原件。没有自动像素准备、视频采帧或文档展开，不隐式调用独立视觉模型。WebM 与 MP4 沿共用视频采帧器产生真实帧。TGS 原件继续保存和原生发送；Main 只读取平台实际提供并随原附件保存的缩略图，明确标注静态预览，不把动画 JSON 冒充图片。缺少预览时保留原生 emoji 与格式资料，不能宣称已看过像素；后续读取仍沿原内部事件、附件索引、来源版本和实际文件。

旧 Telegram 事件即使保存为 IMAGE、文件名为 sticker 且没有 MIME，当前、引用、缓存、历史与 Workspace 仍按原件字节识别 TGS/WebM。读取修正不改写原事件 segments、冻结正文或已付请求；TGS 无真实预览时只提供元信息，WebM 使用共用实际采帧器。

## 定时发送

普通图片仅在传输派发时构造 OneBot 媒体段；公开聊天账本与日志不保存 Base64 或本地路径。
私有恢复媒体按原 Work 的配额、引用和备份合同保存，不据此取得再次发送资格。
Genie 出站 record 构造已退出；历史 record、真实转写和已接受回执继续按原来源读取。

自动化 TaskSpec 到期激活共同 Main，发送仍用 `send` 和原 canonical Social 路由。模型需要表情时使用同一工具的结构化参数。配图遵循[同一发送时序](#共享表情目录与后台配图)。App 本地成功是同一事务里的事件和回执；飞书资源上传失败且尚未调用消息接口记为未发，进入消息接口后的超时仍是未知。语音合成与出站录音已退役，入站 ASR 和历史 record 继续读取。历史终态脚本和回执只读保留，不猜测或重发外部效果。自动化主 Agent 的 OneBot 辅助网关禁止直接 `send_*` 和 `upload_*`。插件通知仍走插件自身的持久 outbox 和授权传输；本地账本不要求外部消息号，已发送的 outbox 记下真实 event。


## 本机设备文件

`view_file`、`send(file)` 与 `copy_file` 的 `device` 一律表示**源**文件所属电脑；`copy_file` 的目标电脑另用 `to_device`，来源可以是附件、环境 `path`、`artifact_id`，或带 `device` 的本人电脑 `path`；四种来源都可写入 Yuki 环境或任一本人电脑。`to_device` 也可以是别人授权传文件的电脑（授权 ID），这时 `destination` 只取文件名，位置由那台电脑决定，以返回的 `path` 为准，见[让别人和我的电脑互传文件](client-api.md#让别人和我的电脑互传文件)。来源的 `device` 也可以是同一个授权 ID，这时只能读那台电脑 `Yuki-Received` 里的文件。不传继续使用 Yuki 自己的环境。本机读取保所选原文件句柄/版本、内容 hash 和内部传输 ID，64KiB 分片只穿过同一 WSS，不写入模型文本。媒体读取沿原尺寸预算，发送成果不借此限定普通文件大小。模型参数在工具边界翻成服务层 `WorkspaceService.copy_file` 的参数。

写入本人电脑时，`transfer_id` 就是原调用的 invocation key。先查 Connector 的原传输回执：成功原样返回、不读源；从未记录才读源；其余一律保持未知，不重传。读源时各类来源在上传前都已知 size 与 sha256：`path` 经 Manager `files_read` 流（Manager 先取快照再发头部，Bot 不落临时文件，按头部 size 读满，短读报 `source_stream_incomplete`；Manager 未回头部即断开报 `source_file_unavailable`）；`artifact_id` 按 ID 打开不可变 blob（可变旧 artifact 报 `artifact_not_immutable`，与 `send(artifact_id)` 同一条件）；附件沿原事件与序号读取缓存原件。Connector 末片核整文件 sha256 后才替换目标。未确认的写入返回 `status: unknown`，附源 sha256 并说明目标目录可能残留 `.yuki-transfer-*.part`。此处经 Manager `files_read` 读取的环境 `path` 只接受 `/workspace` 下的普通文件，符号链接与硬链接被 Manager 拒绝。带 `device` 的 `path` 经同一设备文件桥读取：先 stat 拿到所选版本的 size 与 sha256，再按 64 KiB 原分片读取，Bot 不落临时文件、不另算整文件哈希，结束后 release；源在途中改变时 Connector 报 `file_changed`。

`artifact_id` 与本人电脑文件写入 Yuki 环境时，Manager 请求 ID 同样是原调用的 invocation key，`source_key` 为 `artifact:<id>` 或 `device:<设备>:<path>`。先查 Manager 原回执（`workspace_copy_result`）：有记录原样返回、不读源；从未记录才读源。Bot 随后向 Manager 私有流 `workspace_write` 声明 destination、source_key、size 与 sha256：Manager 在读第一个字节前把该请求持久为未知，再回 `ready`；同 ID 已有回执时直接回原回执、不收字节，同 ID 不同参数报 `idempotency_conflict`。Manager 把收到的字节写入目标目录的 `.yuki-write-*` 临时文件，核整文件 sha256 后原子替换（不符报 `version_conflict`，目标不变），写入结果更新原回执。Bot 中途停止推送时 Manager 记 `source_stream_incomplete` 并删除临时文件；Manager 在接收途中重启时原回执保持未知（`file_mutation_unknown_read_current_version`），目标目录可能残留 `.yuki-write-*`，由模型在环境终端核对后以新调用重传，不盲目重跑。目标在 `/workspace` 之外、目标是已有目录等早期失败也先收完声明的字节再回答，Bot 读到的是确定失败而不是断流。父目录自动创建，已有文件被覆盖。

本机 inspect 的真实像素进入原私有媒体 tool_handle，已付输入与 Work journal 保原来源，不为每次截图建立长期公开快照。send 沿原确定 artifact ID/source_key 冻结一次文件；恢复先认已保存原件，后续修改或删除本机路径不改变原发送。附件保存先核原 event/index，再查同传输原回执；只有传输从未记录时才读取附件缓存。两条路径共享设备传输，原身份、未知和不可变发送仍由原领域处理。
